"""
SQLite 存储管理器
"""

import asyncio
import json
import os
import sqlite3
from contextlib import closing, contextmanager
import time
from time import monotonic, sleep
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import aiosqlite

from src.request_timing import measured_db_lock
from src.storage import recent_monitor_cache
from src.storage.main_config import AGY_BASE_PROMPT_DEFAULT_MARKER, AGY_BASE_PROMPT_KEY
from src.storage.monitor_history import MonitorHistory, install as install_monitor_history
from src.storage.sqlite_pragmas import BUSY_TIMEOUT_MS, apply_sync_pragmas, connect as sqlite_connect

from log import log
from src.api_key_schedule import ApiKeySchedule, LIMIT_FIELDS
from src.rate_limits import selection_usage_resume_at
import inspect
from src.operational_audit import make_event, reference
from src.credential_revision import credential_snapshot, next_credential_revision, checked_state_updates
from src.storage.antigravity_warmup_store import AntigravityWarmupStore
from src.storage.antigravity_telemetry_store import AntigravityTelemetryStore
from src.storage.call_record_content import decode_details, encode_details
from src.storage.refresh_import_queue import RefreshImportQueue


def _decode_config_value(raw):
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


FAIR_ROUTING_CATCHUP_WINDOW = 32
EXCLUSIVE_PROBE_RETRY_SECONDS = 60
# Only definite eligibility failures and undiagnosed probe errors skip selection.
# A failed IP echo read is advisory; readiness still validates the bound route.
_EXCLUSIVE_PROBE_FAILURE = """(h.eligibility_status = 'geo_blocked' OR (
    h.eligibility_status = 'error' AND COALESCE(h.eligibility_reason, '') NOT IN (
        'IP echo read failed: ReadError', 'IP echo read failed: ReadTimeout',
        'IP check failed: ValueError: ReadError', 'IP check failed: ValueError: ReadTimeout'
    )))"""
# 5xx 的就地冷却时长不在存储层决定：档位由 ``src.antigravity_failure_policy``
# 唯一给出（账号级 5xx 取配置，侧车合成 502 只压一跳）。存储层只负责把给定的
# 窗口写进 ``transient_hold_until``，不再自行做阶梯试探或改档，避免同一个故障
# 被链路层和存储层按两套口径处置。
# 5xx 冷却（``transient_hold_until``）只负责「停跑一段」，到期直接回到轮转。
# 2026-12-01 起不再保留「5xx 到期 → 转养号」的档位常量：养号只服务于
# **新导入账号**，见 ``_force_warmup_for_new_credential``。
ROUTING_WINDOW_SECONDS = 60
PROXY_EXPIRY_LEAD_SECONDS = 24 * 3600


class SelectedAntigravityCredential(dict):
    """One selection's trusted routing evidence, separate from persisted credential JSON."""

    def __init__(self, data, filename, network, health):
        super().__init__(data)
        self.filename = filename
        self.network = network
        self.health = health


def _active_model_cooldowns(
    model_cooldowns: Dict[str, Any], current_time: float
) -> Dict[str, float]:
    """Return only cooldowns that still block a model."""
    if not isinstance(model_cooldowns, dict):
        return {}
    return {
        model: float(until)
        for model, until in model_cooldowns.items()
        if isinstance(until, (int, float)) and until > current_time
    }


def _visible_error_codes(
    error_codes: List[Any], *, mode: str, active_cooldowns: Dict[str, float]
) -> List[Any]:
    """Hide transient Antigravity 429 after its model cooldown expires."""
    codes = list(error_codes) if isinstance(error_codes, list) else []
    if mode != "antigravity" or active_cooldowns:
        return codes
    return [code for code in codes if str(code) != "429"]


class SQLiteManager(AntigravityWarmupStore, AntigravityTelemetryStore):
    """SQLite 数据库管理器"""

    # 状态字段常量
    STATE_FIELDS = {
        "error_codes",
        "error_messages",
        "disabled",
        "last_success",
        "user_email",
        "model_cooldowns",
        "preview",
        "tier",
        "enable_credit",
    }

    # 所有必需的列定义（用于自动校验和修复）
    REQUIRED_COLUMNS = {
        "credentials": [
            ("disabled", "INTEGER DEFAULT 0"),
            ("error_codes", "TEXT DEFAULT '[]'"),
            ("error_messages", "TEXT DEFAULT '[]'"),
            ("last_success", "REAL"),
            ("user_email", "TEXT"),
            ("model_cooldowns", "TEXT DEFAULT '{}'"),
            ("preview", "INTEGER DEFAULT 1"),
            ("tier", "TEXT DEFAULT 'pro'"),
            ("rotation_order", "INTEGER DEFAULT 0"),
            ("call_count", "INTEGER DEFAULT 0"),
            ("created_at", "REAL DEFAULT (unixepoch())"),
            ("updated_at", "REAL DEFAULT (unixepoch())")
        ],
        "antigravity_credentials": [
            ("disabled", "INTEGER DEFAULT 0"),
            ("error_codes", "TEXT DEFAULT '[]'"),
            ("error_messages", "TEXT DEFAULT '[]'"),
            ("last_success", "REAL"),
            ("user_email", "TEXT"),
            ("model_cooldowns", "TEXT DEFAULT '{}'"),
            ("tier", "TEXT DEFAULT 'pro'"),
            ("enable_credit", "INTEGER DEFAULT 0"),
            ("usage_limit_disabled", "INTEGER NOT NULL DEFAULT 0"),
            ("usage_resume_at", "INTEGER NOT NULL DEFAULT 0"),
            ("usage_limit_overrides", "TEXT NOT NULL DEFAULT '{}'"),
            ("transient_hold_until", "REAL NOT NULL DEFAULT 0"),
            ("transient_error_count", "INTEGER NOT NULL DEFAULT 0"),
            ("transient_error_at", "REAL NOT NULL DEFAULT 0"),
            ("proxy_mode", "TEXT DEFAULT 'inherit'"),
            ("proxy_url", "TEXT"),
            ("proxy_group_id", "INTEGER"),
            ("bound_proxy_node_id", "INTEGER"),
            ("fixed_proxy_ip", "TEXT"),
            ("proxy_bound_at", "REAL"),
            ("rotation_order", "INTEGER DEFAULT 0"),
            ("call_count", "INTEGER DEFAULT 0"),
            ("routing_window_started_at", "REAL"),
            ("routing_window_count", "INTEGER DEFAULT 0"),
            ("routing_turn", "INTEGER DEFAULT 0"),
            ("created_at", "REAL DEFAULT (unixepoch())"),
            ("updated_at", "REAL DEFAULT (unixepoch())")
        ],
        "proxy_groups": [
            # 补列时保留历史共享绑定，由一次性迁移检查后再开启独占。
            ("exclusive_assignment", "INTEGER NOT NULL DEFAULT 0")
        ],
        "proxy_group_nodes": [
            ("expires_at", "REAL")
        ],
        "credential_model_stats": [
            ("upstream_total_seconds", "REAL NOT NULL DEFAULT 0"),
            ("upstream_timed_count", "INTEGER NOT NULL DEFAULT 0"),
            ("gateway_total_seconds", "REAL NOT NULL DEFAULT 0"),
            ("gateway_timed_count", "INTEGER NOT NULL DEFAULT 0")
        ],
        "credential_model_stats_daily": [
            ("upstream_total_seconds", "REAL NOT NULL DEFAULT 0"),
            ("upstream_timed_count", "INTEGER NOT NULL DEFAULT 0"),
            ("gateway_total_seconds", "REAL NOT NULL DEFAULT 0"),
            ("gateway_timed_count", "INTEGER NOT NULL DEFAULT 0")
        ]
    }

    main_postgres = False
    main_mysql = False

    def __init__(self):
        self._db_path = None
        self._credentials_dir = None
        self.monitor_history = None
        self.recent_cache = None
        self._initialized = False
        self._lock = asyncio.Lock()
        self._selection_lock = asyncio.Lock()
        self._success_write_lock = asyncio.Lock()
        self._stats_write_lock = asyncio.Lock()
        self._pg_stats = None
        self._success_reader = None

        # 逐条调用记录的后台批量写队列（见 enqueue_call_record）。
        self._call_queue: Optional[asyncio.Queue] = None
        self._call_writer: Optional[asyncio.Task] = None
        self._call_dropped = 0
        # 写入与「读前刷写」互斥：否则 flush 看不到协程已经扣押在手的批次。
        self._call_lock = asyncio.Lock()
        # 协程已从队列取走、还没落盘的批次数；flush 需要等它归零。
        self._call_inflight = 0

        # 内存配置缓存 - 初始化时加载一次
        self._config_cache: Dict[str, Any] = {}
        self._config_loaded = False

    async def initialize(self) -> None:
        """初始化 SQLite 数据库"""
        if self._initialized:
            return

        async with self._lock:
            if self._initialized:
                return

            try:
                # 获取凭证目录
                self._credentials_dir = os.getenv("CREDENTIALS_DIR", "./creds")
                self._db_path = os.path.join(self._credentials_dir, "credentials.db")
                self.refresh_import_queue = RefreshImportQueue(self._db_path, self._credentials_dir)

                # 确保目录存在
                os.makedirs(self._credentials_dir, exist_ok=True)

                # 创建数据库和表
                async with sqlite_connect(self._db_path) as db:
                    # 启用 WAL 模式（提升并发性能）
                    await db.execute("PRAGMA journal_mode=WAL")
                    await db.execute("PRAGMA foreign_keys=ON")

                    # 检查并自动修复数据库结构
                    await self._ensure_schema_compatibility(db)

                    # 创建表
                    await self._create_tables(db)
                    await self.refresh_import_queue.create_schema(db)
                    await self._migrate_proxy_group_exclusive_default(db)

                    # 旧版托管密钥只有不可逆哈希；新增密文字段后，新建密钥可在
                    # 管理面板中安全取回。旧记录保持 NULL 并明确标记不可恢复。
                    await self._migrate_api_key_secret_ciphertext(db)
                    await self._migrate_api_key_claude_credential(db)
                    await self._migrate_api_key_prompt_policy(db)
                    await self._migrate_api_key_limits(db)

                    # billing_daily 的联合主键需要包含调用方密钥。旧表不能通过
                    # ALTER COLUMN 修改主键，因此使用一次性事务迁移并回填环境密钥。
                    await self._migrate_billing_daily_api_keys(db)

                    # 已用额度同时记录金额和 Tokens。旧库补列后按当前额度周期
                    # 的日账单回填一次，后续由账单事务精确累计和重置。
                    await self._migrate_api_key_quota_tokens(db)

                    # 逐请求记录补充上游真实执行模型（modelVersion）列，
                    # 用于「请求模型 vs 实际模型」逐条对比。
                    await self._migrate_call_records_upstream_model(db)

                    # 逐请求记录补充客户端原始请求模型列，用于
                    # 「原始请求 → 网关执行（降级后）→ 上游物理模型」三段对比。
                    await self._migrate_call_records_request_model(db)
                    await self._migrate_call_records_content(db)
                    await self._migrate_call_records_timing(db)

                    # 修复可能包含路径的凭证文件名
                    await self._repair_credential_filenames(db)

                    # 旧版本只记录账单、不推进 call_count。使用已有账单请求数
                    # 初始化调度负载，让历史使用较少的账号有界地优先补齐。
                    await self._backfill_credential_call_counts(db)

                    # Rollup tables, triggers and legacy work markers become visible atomically.
                    await db.commit()
                    await db.execute("BEGIN IMMEDIATE")
                    await install_monitor_history(db, postgres=False)
                    cache_id = await recent_monitor_cache.install(db, False)
                    await db.commit()

                # 加载配置到内存
                await self._load_config_cache()

                dsn = os.getenv("MODEL_STATS_POSTGRES_DSN")
                if dsn:
                    from src.storage.pg_model_stats import PostgresModelStats
                    self._pg_stats = await PostgresModelStats.open(dsn)
                    try:
                        self._success_reader = await aiosqlite.connect(self._db_path)
                        await self._success_reader.execute("PRAGMA query_only=ON")
                    except BaseException:
                        await self.close()
                        raise
                    log.info("Model statistics writes use PostgreSQL")
                self.recent_cache = recent_monitor_cache.RecentMonitorCache(self._db_path, cache_id, self.monitor_excluded_accounts())
                self.monitor_history = MonitorHistory(self._db_path)
                await self._complete_ready_warmups()
                self._initialized = True
                log.info(f"SQLite storage initialized at {self._db_path}")

            except Exception as e:
                log.error(f"Error initializing SQLite: {e}")
                raise

    async def _ensure_schema_compatibility(self, db: aiosqlite.Connection) -> None:
        """
        确保数据库结构兼容，自动修复缺失的列
        """
        try:
            # 检查每个表
            for table_name, columns in self.REQUIRED_COLUMNS.items():
                # 检查表是否存在
                async with db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                    (table_name,)
                ) as cursor:
                    if not await cursor.fetchone():
                        log.debug(f"Table {table_name} does not exist, will be created")
                        continue

                # 获取现有列
                async with db.execute(f"PRAGMA table_info({table_name})") as cursor:
                    existing_columns = {row[1] for row in await cursor.fetchall()}

                # 添加缺失的列
                added_count = 0
                for col_name, col_def in columns:
                    if col_name not in existing_columns:
                        try:
                            await db.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
                            log.info(f"Added missing column {table_name}.{col_name}")
                            added_count += 1
                        except Exception as e:
                            log.error(f"Failed to add column {table_name}.{col_name}: {e}")

                if added_count > 0:
                    log.info(f"Table {table_name}: added {added_count} missing column(s)")

        except Exception as e:
            log.error(f"Error ensuring schema compatibility: {e}")
            # 不抛出异常，允许继续初始化

    async def _create_tables(self, db: aiosqlite.Connection):
        """创建数据库表和索引"""
        # Shared across workers using this database; no OAuth network I/O in transactions.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS credential_refresh_leases (
                mode TEXT NOT NULL,
                filename TEXT NOT NULL,
                owner TEXT NOT NULL,
                expires_at REAL NOT NULL,
                PRIMARY KEY (mode, filename)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS credential_audit_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                event_json TEXT NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_credential_audit_time ON credential_audit_events(created_at)")
        # 侧车传输层失败（上游一个字节都没回）留痕：与「上游 5xx」分开统计，
        # 面板设置页直接展示，避免这类抖动只能去翻日志。
        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_relay_failures (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at REAL NOT NULL,
                credential_name TEXT NOT NULL,
                status_code INTEGER,
                tag TEXT NOT NULL,
                reason TEXT NOT NULL
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_relay_failure_time ON antigravity_relay_failures(created_at)")
        # 凭证表
        await db.execute("""
            CREATE TABLE IF NOT EXISTS credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT UNIQUE NOT NULL,
                credential_data TEXT NOT NULL,

                -- 状态字段
                disabled INTEGER DEFAULT 0,
                error_codes TEXT DEFAULT '[]',
                error_messages TEXT DEFAULT '[]',
                last_success REAL,
                user_email TEXT,

                -- 模型级 CD 支持 (JSON: {model_name: cooldown_timestamp})
                model_cooldowns TEXT DEFAULT '{}',

                -- preview 状态 (只对 geminicli 有效，默认为 true)
                preview INTEGER DEFAULT 1,

                -- tier 状态 (只对 geminicli 有效，默认为 pro)
                tier TEXT DEFAULT 'pro',

                -- 轮换相关
                rotation_order INTEGER DEFAULT 0,
                call_count INTEGER DEFAULT 0,

                -- 时间戳
                created_at REAL DEFAULT (unixepoch()),
                updated_at REAL DEFAULT (unixepoch())
            )
        """)

        # Antigravity 凭证表（结构相同但独立存储）
        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_credentials (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                filename TEXT UNIQUE NOT NULL,
                credential_data TEXT NOT NULL,

                -- 状态字段
                disabled INTEGER DEFAULT 0,
                error_codes TEXT DEFAULT '[]',
                error_messages TEXT DEFAULT '[]',
                last_success REAL,
                user_email TEXT,

                -- 模型级 CD 支持 (JSON: {model_name: cooldown_timestamp})
                model_cooldowns TEXT DEFAULT '{}',

                -- tier 状态 (默认为 pro)
                tier TEXT DEFAULT 'pro',

                -- 是否启用信用额度模式（仅 antigravity，有效值 0/1）
                enable_credit INTEGER DEFAULT 0,
                usage_limit_disabled INTEGER NOT NULL DEFAULT 0,
                usage_resume_at INTEGER NOT NULL DEFAULT 0,
                usage_limit_overrides TEXT NOT NULL DEFAULT '{}',

                -- 上游 5xx 的就地冷却与错误计数（不改变 disabled）
                transient_hold_until REAL NOT NULL DEFAULT 0,
                transient_error_count INTEGER NOT NULL DEFAULT 0,
                transient_error_at REAL NOT NULL DEFAULT 0,

                -- 账号级代理：inherit/custom/direct/group
                proxy_mode TEXT NOT NULL DEFAULT 'inherit',
                proxy_url TEXT,
                proxy_group_id INTEGER,
                bound_proxy_node_id INTEGER,
                fixed_proxy_ip TEXT,
                proxy_bound_at REAL,

                -- 轮换相关
                rotation_order INTEGER DEFAULT 0,
                call_count INTEGER DEFAULT 0,
                routing_window_started_at REAL,
                routing_window_count INTEGER DEFAULT 0,
                routing_turn INTEGER DEFAULT 0,

                -- 时间戳
                created_at REAL DEFAULT (unixepoch()),
                updated_at REAL DEFAULT (unixepoch())
            )
        """)

        # 创建索引 - 普通凭证表
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_disabled
            ON credentials(disabled)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_rotation_order
            ON credentials(rotation_order)
        """)

        # 创建索引 - Antigravity 凭证表
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ag_disabled
            ON antigravity_credentials(disabled)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ag_rotation_order
            ON antigravity_credentials(rotation_order)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ag_routing_turn
            ON antigravity_credentials(routing_turn)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ag_proxy_group
            ON antigravity_credentials(proxy_group_id)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_ag_bound_proxy_node
            ON antigravity_credentials(bound_proxy_node_id)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_warmup_accounts (
                credential_name TEXT PRIMARY KEY,
                status TEXT NOT NULL DEFAULT 'off',
                level INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                window_started_at REAL,
                next_start_at REAL NOT NULL DEFAULT 0,
                config_json TEXT NOT NULL DEFAULT '{}',
                stage_started_at REAL NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT (unixepoch()),
                updated_at REAL NOT NULL DEFAULT (unixepoch())
            )
        """)
        # 按天推进的养号阶梯：每档需要「驻留时长 + 本档成功数」双条件。
        async with db.execute("PRAGMA table_info(antigravity_warmup_accounts)") as cursor:
            warmup_columns = {row[1] for row in await cursor.fetchall()}
        if warmup_columns and "stage_started_at" not in warmup_columns:
            # 两个实例同时升级同一库时，先通过 PRAGMA 的一方会先 ADD COLUMN，
            # 后到者拿到 duplicate column；这是幂等语义，不是错误。
            try:
                await db.execute(
                    "ALTER TABLE antigravity_warmup_accounts "
                    "ADD COLUMN stage_started_at REAL NOT NULL DEFAULT 0"
                )
                log.info("Added stage_started_at to antigravity_warmup_accounts")
            except Exception as exc:  # noqa: BLE001
                if "duplicate column" not in str(exc).lower():
                    raise
            await db.execute(
                "UPDATE antigravity_warmup_accounts SET stage_started_at = ? "
                "WHERE stage_started_at = 0",
                (time.time(),),
            )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_warmup_ip_groups (
                ip_key TEXT PRIMARY KEY,
                level INTEGER NOT NULL DEFAULT 0,
                success_count INTEGER NOT NULL DEFAULT 0,
                window_started_at REAL,
                next_start_at REAL NOT NULL DEFAULT 0,
                config_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL DEFAULT (unixepoch()),
                updated_at REAL NOT NULL DEFAULT (unixepoch())
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_warmup_leases (
                lease_id TEXT PRIMARY KEY,
                credential_name TEXT NOT NULL,
                ip_key TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_warmup_leases_account
            ON antigravity_warmup_leases(credential_name, expires_at)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_warmup_leases_ip
            ON antigravity_warmup_leases(ip_key, expires_at)
        """)

        # 代理组配置独立于 OAuth 凭证 JSON，支持运行时导入和切换。
        await db.execute("""
            CREATE TABLE IF NOT EXISTS proxy_groups (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                description TEXT NOT NULL DEFAULT '',
                strategy TEXT NOT NULL DEFAULT 'round_robin',
                enabled INTEGER NOT NULL DEFAULT 1,
                exclusive_assignment INTEGER NOT NULL DEFAULT 1,
                cursor INTEGER NOT NULL DEFAULT 0,
                created_at REAL NOT NULL DEFAULT (unixepoch()),
                updated_at REAL NOT NULL DEFAULT (unixepoch())
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS proxy_group_nodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                group_id INTEGER NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                proxy_url TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                failure_count INTEGER NOT NULL DEFAULT 0,
                cooldown_until REAL,
                last_used_at REAL,
                expires_at REAL,
                created_at REAL NOT NULL DEFAULT (unixepoch()),
                updated_at REAL NOT NULL DEFAULT (unixepoch()),
                UNIQUE(group_id, proxy_url),
                FOREIGN KEY(group_id) REFERENCES proxy_groups(id) ON DELETE CASCADE
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_proxy_group_nodes_group
            ON proxy_group_nodes(group_id, enabled, id)
        """)
        await db.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_ag_fixed_proxy_ip
            ON antigravity_credentials(fixed_proxy_ip) WHERE fixed_proxy_ip IS NOT NULL
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_proxy_import_leases (
                lease_id TEXT PRIMARY KEY,
                node_id INTEGER NOT NULL UNIQUE,
                egress_ip TEXT NOT NULL UNIQUE,
                expires_at REAL NOT NULL
            )
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_account_health (
                credential_name TEXT PRIMARY KEY,
                egress_ip TEXT,
                egress_country TEXT,
                binding_status TEXT NOT NULL DEFAULT 'unchecked',
                eligibility_status TEXT NOT NULL DEFAULT 'unchecked',
                eligibility_reason TEXT,
                eligibility_checked_at REAL,
                last_403_category TEXT,
                last_403_reason TEXT,
                last_403_at REAL,
                first_403_at REAL,
                updated_at REAL NOT NULL DEFAULT (unixepoch())
            )
        """)

        # 首次 403 时刻：`last_403_at` 每轮健康检查都会覆盖，单独留一份。
        async with db.execute("PRAGMA table_info(antigravity_account_health)") as cursor:
            health_columns = {row[1] for row in await cursor.fetchall()}
        if health_columns and "first_403_at" not in health_columns:
            try:
                await db.execute(
                    "ALTER TABLE antigravity_account_health ADD COLUMN first_403_at REAL"
                )
                log.info("Added first_403_at to antigravity_account_health")
            except Exception as exc:  # noqa: BLE001 - 并发升级幂等
                if "duplicate column" not in str(exc).lower():
                    raise

        # Deleted accounts reserve their last observed public exit for seven days.
        # Keep this separate from health: late probes must not extend the hold.
        await db.execute("""
            CREATE TABLE IF NOT EXISTS antigravity_egress_reservations (
                credential_name TEXT NOT NULL,
                egress_ip TEXT NOT NULL,
                deleted_at REAL NOT NULL,
                expires_at REAL NOT NULL,
                reason TEXT NOT NULL DEFAULT 'account_deleted',
                PRIMARY KEY (credential_name, egress_ip)
            )
        """)
        await db.execute("""CREATE INDEX IF NOT EXISTS idx_ag_egress_reservations_ip
                            ON antigravity_egress_reservations(egress_ip, expires_at)""")
        # 保留期原因：区分「删号」与「TOS 隔离」。老库补列，默认按删号口径。
        async with db.execute("PRAGMA table_info(antigravity_egress_reservations)") as cursor:
            reservation_columns = {row[1] for row in await cursor.fetchall()}
        if reservation_columns and "reason" not in reservation_columns:
            try:
                await db.execute(
                    "ALTER TABLE antigravity_egress_reservations "
                    "ADD COLUMN reason TEXT NOT NULL DEFAULT 'account_deleted'"
                )
                log.info("Added reason column to antigravity_egress_reservations")
            except Exception as exc:  # noqa: BLE001 - 并发升级下的幂等语义
                if "duplicate column" not in str(exc).lower():
                    raise
        # Legacy orphans have no reliable deletion timestamp. Start one bounded
        # hold at migration, then remove the orphan so restarts cannot renew it.
        migration_time = time.time()
        await db.execute("""
            INSERT OR IGNORE INTO antigravity_egress_reservations
                (credential_name, egress_ip, deleted_at, expires_at)
            SELECT h.credential_name, h.egress_ip, ?, ?
            FROM antigravity_account_health h
            WHERE h.egress_ip IS NOT NULL AND h.egress_ip <> ''
              AND NOT EXISTS (SELECT 1 FROM antigravity_credentials a
                              WHERE a.filename = h.credential_name)
        """, (migration_time, migration_time + 7 * 86400))
        await db.execute("""DELETE FROM antigravity_account_health
            WHERE NOT EXISTS (SELECT 1 FROM antigravity_credentials a
                              WHERE a.filename = credential_name)""")

        # 配置表
        await db.execute("""
            CREATE TABLE IF NOT EXISTS config (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at REAL DEFAULT (unixepoch())
            )
        """)

        # 下游 API 密钥保留哈希用于请求认证，密文用于面板内后续复制。固定 env
        # 行代表仍由 API_PASSWORD/PASSWORD 提供的兼容密钥，不保存其原文或哈希。
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_keys (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL UNIQUE COLLATE NOCASE,
                key_prefix TEXT NOT NULL UNIQUE,
                secret_hash TEXT UNIQUE,
                secret_ciphertext TEXT,
                kind TEXT NOT NULL CHECK(kind IN ('managed', 'environment')),
                status TEXT NOT NULL DEFAULT 'active'
                    CHECK(status IN ('active', 'disabled', 'revoked')),
                quota_amount TEXT,
                quota_used TEXT NOT NULL DEFAULT '0.00000000',
                quota_tokens_used INTEGER NOT NULL DEFAULT 0,
                currency TEXT NOT NULL DEFAULT 'CNY',
                reset_mode TEXT NOT NULL DEFAULT 'manual'
                    CHECK(reset_mode IN ('manual', 'monthly')),
                quota_period_start TEXT NOT NULL,
                expires_at REAL,
                last_used_at REAL,
                last_reset_at REAL,
                revoked_at REAL,
                created_at REAL NOT NULL DEFAULT (unixepoch()),
                updated_at REAL NOT NULL DEFAULT (unixepoch()),
                CHECK(
                    (kind = 'environment' AND secret_hash IS NULL)
                    OR (kind = 'managed' AND secret_hash IS NOT NULL)
                )
            )
        """)
        await db.execute(
            """INSERT OR IGNORE INTO api_keys(
                   id, name, key_prefix, secret_hash, kind, status,
                   quota_amount, quota_used, currency, reset_mode, quota_period_start
               ) VALUES ('env', '环境配置密钥', 'env', NULL, 'environment', 'active',
                         NULL, '0.00000000', ?, 'manual', ?)""",
            (
                os.getenv("BILLING_CURRENCY", "CNY") or "CNY",
                datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat(),
            ),
        )
        await db.execute("""
            CREATE TABLE IF NOT EXISTS api_key_quota_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                api_key_id TEXT NOT NULL,
                event_type TEXT NOT NULL CHECK(event_type IN ('manual_reset', 'monthly_reset')),
                amount_before TEXT NOT NULL,
                amount_after TEXT NOT NULL,
                created_at REAL NOT NULL DEFAULT (unixepoch()),
                FOREIGN KEY(api_key_id) REFERENCES api_keys(id) ON DELETE RESTRICT
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_api_keys_status
            ON api_keys(status, kind, created_at)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_api_key_quota_events_key
            ON api_key_quota_events(api_key_id, created_at)
        """)

        # 计费相关表只属于 SQLite 单库版。费用使用文本保存，避免 SQLite REAL
        # 在八位小数累计时引入二进制浮点误差。
        await db.execute("""
            CREATE TABLE IF NOT EXISTS billing_prices (
                model TEXT PRIMARY KEY,
                input_price TEXT NOT NULL DEFAULT '0.00000000',
                output_price TEXT NOT NULL DEFAULT '0.00000000',
                cache_price TEXT NOT NULL DEFAULT '0.00000000',
                currency TEXT NOT NULL DEFAULT 'CNY',
                updated_at REAL NOT NULL DEFAULT (unixepoch())
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS billing_daily (
                billing_date TEXT NOT NULL,
                api_key_id TEXT NOT NULL DEFAULT 'env',
                credential_name TEXT NOT NULL,
                model TEXT NOT NULL,
                currency TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_tokens INTEGER NOT NULL DEFAULT 0,
                thought_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                input_cost TEXT NOT NULL DEFAULT '0.00000000',
                output_cost TEXT NOT NULL DEFAULT '0.00000000',
                cache_cost TEXT NOT NULL DEFAULT '0.00000000',
                total_cost TEXT NOT NULL DEFAULT '0.00000000',
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                unknown_usage_count INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT (unixepoch()),
                PRIMARY KEY (billing_date, api_key_id, credential_name, model, currency),
                FOREIGN KEY(api_key_id) REFERENCES api_keys(id) ON DELETE RESTRICT
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS billing_request_dedupe (
                request_id TEXT PRIMARY KEY,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_billing_daily_date
            ON billing_daily(billing_date)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_billing_daily_credential
            ON billing_daily(credential_name, billing_date)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_billing_daily_model
            ON billing_daily(model, billing_date)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_billing_dedupe_expiry
            ON billing_request_dedupe(expires_at)
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS credential_model_stats (
                mode TEXT NOT NULL,
                credential_name TEXT NOT NULL,
                model_name TEXT NOT NULL,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                last_status INTEGER,
                upstream_total_seconds REAL NOT NULL DEFAULT 0,
                upstream_timed_count INTEGER NOT NULL DEFAULT 0,
                gateway_total_seconds REAL NOT NULL DEFAULT 0,
                gateway_timed_count INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT (unixepoch()),
                PRIMARY KEY (mode, credential_name, model_name)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS credential_model_stats_daily (
                mode TEXT NOT NULL,
                stat_date TEXT NOT NULL,
                credential_name TEXT NOT NULL,
                model_name TEXT NOT NULL,
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                last_status INTEGER,
                upstream_total_seconds REAL NOT NULL DEFAULT 0,
                upstream_timed_count INTEGER NOT NULL DEFAULT 0,
                gateway_total_seconds REAL NOT NULL DEFAULT 0,
                gateway_timed_count INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT (unixepoch()),
                PRIMARY KEY (mode, stat_date, credential_name, model_name)
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_model_stats_daily_date
            ON credential_model_stats_daily(mode, stat_date)
        """)

        await db.execute("""
            CREATE TABLE IF NOT EXISTS call_records (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                request_id TEXT NOT NULL,
                created_at REAL NOT NULL,
                api_key_id TEXT NOT NULL DEFAULT 'env',
                credential_name TEXT NOT NULL DEFAULT '',
                channel TEXT NOT NULL DEFAULT 'antigravity',
                model_name TEXT NOT NULL DEFAULT '',
                request_model TEXT NOT NULL DEFAULT '',
                upstream_model TEXT NOT NULL DEFAULT '',
                task_type TEXT NOT NULL DEFAULT 'chat',
                success INTEGER NOT NULL DEFAULT 0,
                status_code INTEGER,
                gateway_seconds REAL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_tokens INTEGER NOT NULL DEFAULT 0,
                thought_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                total_cost TEXT NOT NULL DEFAULT '0.00000000',
                currency TEXT NOT NULL DEFAULT 'CNY'
            )
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_call_records_created
            ON call_records(created_at)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_call_records_key_created
            ON call_records(api_key_id, created_at)
        """)
        await db.execute("""
            CREATE INDEX IF NOT EXISTS idx_call_records_cred_created
            ON call_records(credential_name, created_at)
        """)

        await self._create_telemetry_tables(db)
        log.debug("SQLite tables and indexes created")

    async def _migrate_proxy_group_exclusive_default(self, db: aiosqlite.Connection) -> None:
        """仅首次升级时收敛历史组，后续保留用户明确选择的共享策略。"""
        marker = "_migration_proxy_groups_exclusive_default_v1"
        async with db.execute("SELECT 1 FROM config WHERE key = ?", (marker,)) as cursor:
            if await cursor.fetchone():
                return

        # 已有共享绑定的组保持原状，避免迁移直接改变线上出口。
        cursor = await db.execute("""
            UPDATE proxy_groups SET exclusive_assignment = 1
            WHERE exclusive_assignment = 0
              AND id NOT IN (
                SELECT proxy_group_id FROM antigravity_credentials
                WHERE proxy_group_id IS NOT NULL AND bound_proxy_node_id IS NOT NULL
                GROUP BY proxy_group_id, bound_proxy_node_id
                HAVING COUNT(*) > 1
              )
        """)
        if cursor.rowcount:
            log.info(f"[PROXY] 已将 {cursor.rowcount} 个代理组收敛为独占出口（一账号一节点）")
        async with db.execute("""
            SELECT DISTINCT g.id, g.name FROM proxy_groups g
            JOIN antigravity_credentials a ON a.proxy_group_id = g.id
            WHERE a.bound_proxy_node_id IS NOT NULL
            GROUP BY g.id, a.bound_proxy_node_id
            HAVING COUNT(*) > 1
        """) as cursor:
            conflicting = await cursor.fetchall()
        if conflicting:
            names = ", ".join(f"#{row[0]} {row[1]}" for row in conflicting)
            log.warning(
                "[PROXY] 以下代理组仍存在共享节点绑定，未自动切换为独占："
                f"{names}；请先在面板解除重复绑定"
            )
        # 和上面的更新在同一初始化事务提交，失败时不会留下完成标记。
        await db.execute("INSERT INTO config (key, value) VALUES (?, 'true')", (marker,))

    async def _migrate_api_key_secret_ciphertext(
        self, db: aiosqlite.Connection
    ) -> None:
        """Add encrypted-secret storage without fabricating legacy plaintext."""
        async with db.execute("PRAGMA table_info(api_keys)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if columns and "secret_ciphertext" not in columns:
            await db.execute(
                "ALTER TABLE api_keys ADD COLUMN secret_ciphertext TEXT"
            )
            log.info("Added encrypted secret storage to api_keys")

    async def _migrate_api_key_claude_credential(self, db: aiosqlite.Connection) -> None:
        async with db.execute("PRAGMA table_info(api_keys)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "claude_credential_name" not in columns:
            await db.execute("ALTER TABLE api_keys ADD COLUMN claude_credential_name TEXT NOT NULL DEFAULT ''")

    async def _migrate_api_key_prompt_policy(self, db: aiosqlite.Connection) -> None:
        async with db.execute("PRAGMA table_info(api_keys)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if "prompt_fusion_mode" not in columns:
            await db.execute("ALTER TABLE api_keys ADD COLUMN prompt_fusion_mode TEXT NOT NULL DEFAULT 'inherit'")
        if "allowed_model" not in columns:
            await db.execute("ALTER TABLE api_keys ADD COLUMN allowed_model TEXT NOT NULL DEFAULT ''")
        if "thinking_policy" not in columns:
            # 并发初始化时两个连接可能同时通过上面的列检查，后到的 ALTER
            # 会报 duplicate column；这种竞争不算失败。
            try:
                await db.execute("ALTER TABLE api_keys ADD COLUMN thinking_policy TEXT NOT NULL DEFAULT 'inherit'")
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise

    async def _migrate_api_key_limits(self, db: aiosqlite.Connection) -> None:
        async with db.execute("PRAGMA table_info(api_keys)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        definitions = {
            "limit_enabled": "INTEGER NOT NULL DEFAULT 0",
            **dict.fromkeys(LIMIT_FIELDS, "INTEGER"),
            "limit_period_start": "REAL",
            "limit_period_used": "INTEGER NOT NULL DEFAULT 0",
        }
        for field, definition in definitions.items():
            if field not in columns:
                await db.execute(f"ALTER TABLE api_keys ADD COLUMN {field} {definition}")
        await db.execute("""CREATE TABLE IF NOT EXISTS api_key_recent_requests (
            key_id TEXT NOT NULL, admitted_at REAL NOT NULL)""")
        await db.execute("""CREATE INDEX IF NOT EXISTS idx_key_recent_requests
            ON api_key_recent_requests(key_id, admitted_at)""")

    async def _migrate_call_records_upstream_model(
        self, db: aiosqlite.Connection
    ) -> None:
        """Add the upstream-model column for request-vs-actual model对比。"""
        async with db.execute("PRAGMA table_info(call_records)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if columns and "upstream_model" not in columns:
            await db.execute(
                "ALTER TABLE call_records ADD COLUMN upstream_model TEXT NOT NULL DEFAULT ''"
            )
            log.info("Added upstream_model column to call_records")

    async def _migrate_call_records_request_model(
        self, db: aiosqlite.Connection
    ) -> None:
        """Add the original-request-model column for降级前三段对比。"""
        async with db.execute("PRAGMA table_info(call_records)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if columns and "request_model" not in columns:
            await db.execute(
                "ALTER TABLE call_records ADD COLUMN request_model TEXT NOT NULL DEFAULT ''"
            )
            log.info("Added request_model column to call_records")

    async def _migrate_call_records_timing(self, db: aiosqlite.Connection) -> None:
        async with db.execute("PRAGMA table_info(call_records)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        for name, kind in (("timing_id", "TEXT"), ("upstream_first_byte_seconds", "REAL"),
                           ("downstream_first_byte_seconds", "REAL"), ("response_total_seconds", "REAL"),
                           ("upstream_response_seconds", "REAL"), ("downstream_send_seconds", "REAL"),
                           ("timing_details", "TEXT")):
            if name not in columns:
                await db.execute(f"ALTER TABLE call_records ADD COLUMN {name} {kind}")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_call_records_timing_id "
                         "ON call_records(timing_id) WHERE timing_id IS NOT NULL")

    async def _migrate_call_records_content(self, db: aiosqlite.Connection) -> None:
        # 生产实测（2026-11-20）：该索引 554 MB，占 call_records 全部索引的 47%，
        # 每次 INSERT 都要维护这棵最大的 B-tree；而它只服务面板「点开单条详情」。
        # 详情查询改用主键 id（零额外索引成本），这里把旧索引删掉。
        # 一次性操作：已删除后再次启动是 no-op。
        await db.execute("DROP INDEX IF EXISTS idx_call_records_request_id")
        async with db.execute("PRAGMA table_info(call_records)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        for name in ("request_features", "request_details"):
            if name not in columns:
                await db.execute(f"ALTER TABLE call_records ADD COLUMN {name} TEXT NOT NULL DEFAULT '{{}}'")

    async def _migrate_billing_daily_api_keys(self, db: aiosqlite.Connection) -> None:
        """Upgrade the legacy billing primary key without losing aggregates."""
        async with db.execute("PRAGMA table_info(billing_daily)") as cursor:
            columns = await cursor.fetchall()
        if not columns:
            return
        if any(row[1] == "api_key_id" for row in columns):
            await db.execute(
                "CREATE INDEX IF NOT EXISTS idx_billing_daily_api_key ON billing_daily(api_key_id, billing_date)"
            )
            return

        await db.execute("""
            CREATE TABLE billing_daily_v2 (
                billing_date TEXT NOT NULL,
                api_key_id TEXT NOT NULL DEFAULT 'env',
                credential_name TEXT NOT NULL,
                model TEXT NOT NULL,
                currency TEXT NOT NULL,
                input_tokens INTEGER NOT NULL DEFAULT 0,
                output_tokens INTEGER NOT NULL DEFAULT 0,
                cache_tokens INTEGER NOT NULL DEFAULT 0,
                thought_tokens INTEGER NOT NULL DEFAULT 0,
                total_tokens INTEGER NOT NULL DEFAULT 0,
                input_cost TEXT NOT NULL DEFAULT '0.00000000',
                output_cost TEXT NOT NULL DEFAULT '0.00000000',
                cache_cost TEXT NOT NULL DEFAULT '0.00000000',
                total_cost TEXT NOT NULL DEFAULT '0.00000000',
                success_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                unknown_usage_count INTEGER NOT NULL DEFAULT 0,
                updated_at REAL NOT NULL DEFAULT (unixepoch()),
                PRIMARY KEY (billing_date, api_key_id, credential_name, model, currency),
                FOREIGN KEY(api_key_id) REFERENCES api_keys(id) ON DELETE RESTRICT
            )
        """)
        await db.execute("""
            INSERT INTO billing_daily_v2(
                billing_date, api_key_id, credential_name, model, currency,
                input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens,
                input_cost, output_cost, cache_cost, total_cost,
                success_count, failed_count, unknown_usage_count, updated_at
            )
            SELECT billing_date, 'env', credential_name, model, currency,
                   input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens,
                   input_cost, output_cost, cache_cost, total_cost,
                   success_count, failed_count, unknown_usage_count, updated_at
            FROM billing_daily
        """)
        await db.execute("DROP TABLE billing_daily")
        await db.execute("ALTER TABLE billing_daily_v2 RENAME TO billing_daily")
        await db.execute("CREATE INDEX idx_billing_daily_date ON billing_daily(billing_date)")
        await db.execute(
            "CREATE INDEX idx_billing_daily_credential ON billing_daily(credential_name, billing_date)"
        )
        await db.execute("CREATE INDEX idx_billing_daily_model ON billing_daily(model, billing_date)")
        await db.execute("CREATE INDEX idx_billing_daily_api_key ON billing_daily(api_key_id, billing_date)")
        log.info("Migrated billing_daily to API-key-aware schema")

    async def _migrate_api_key_quota_tokens(
        self, db: aiosqlite.Connection
    ) -> None:
        """Add the per-quota-period token counter and backfill existing keys once."""
        async with db.execute("PRAGMA table_info(api_keys)") as cursor:
            columns = {row[1] for row in await cursor.fetchall()}
        if not columns or "quota_tokens_used" in columns:
            return

        await db.execute(
            "ALTER TABLE api_keys ADD COLUMN quota_tokens_used INTEGER NOT NULL DEFAULT 0"
        )
        await db.execute(
            """UPDATE api_keys
               SET quota_tokens_used = COALESCE((
                   SELECT SUM(billing_daily.total_tokens)
                   FROM billing_daily
                   WHERE billing_daily.api_key_id = api_keys.id
                     AND billing_daily.billing_date >= api_keys.quota_period_start
               ), 0)"""
        )
        environment_costs: Dict[str, Decimal] = {}
        async with db.execute(
            """SELECT api_keys.id, billing_daily.total_cost
               FROM api_keys
               JOIN billing_daily ON billing_daily.api_key_id = api_keys.id
               WHERE api_keys.kind = 'environment'
                 AND billing_daily.billing_date >= api_keys.quota_period_start"""
        ) as cursor:
            async for api_key_id, total_cost in cursor:
                environment_costs[api_key_id] = (
                    environment_costs.get(api_key_id, Decimal("0"))
                    + Decimal(str(total_cost or "0"))
                )
        for api_key_id, total_cost in environment_costs.items():
            await db.execute(
                "UPDATE api_keys SET quota_used = ? WHERE id = ?",
                (
                    f"{total_cost.quantize(Decimal('0.00000001')):.8f}",
                    api_key_id,
                ),
            )
        log.info("Added and backfilled quota token counters for API keys")

    async def _backfill_credential_call_counts(
        self, db: aiosqlite.Connection
    ) -> None:
        """Seed fair-routing counters from persisted billing request totals."""
        await db.execute(
            """WITH usage AS (
                   SELECT credential_name,
                          SUM(success_count + failed_count) AS request_count
                   FROM billing_daily
                   GROUP BY credential_name
               ), peak AS (
                   SELECT COALESCE(MAX(request_count), 0) AS max_request_count
                   FROM usage
               )
               UPDATE antigravity_credentials
               SET call_count = MAX(
                   COALESCE(call_count, 0),
                   COALESCE((
                       SELECT request_count
                       FROM usage
                       WHERE usage.credential_name =
                             antigravity_credentials.filename
                   ), 0),
                   MAX(
                       (SELECT max_request_count FROM peak) - ?,
                       0
                   )
               )""",
            (FAIR_ROUTING_CATCHUP_WINDOW,),
        )

    async def _repair_credential_filenames(self, db: aiosqlite.Connection):
        """
        修复凭证数据库中可能包含路径的文件名，确保所有文件名都是 basename
        """
        try:
            repaired_count = 0

            # 修复 credentials 表
            async with db.execute("SELECT filename FROM credentials") as cursor:
                rows = await cursor.fetchall()
                for (filename,) in rows:
                    basename = os.path.basename(filename)
                    if basename != filename:
                        # 检查是否会产生冲突
                        async with db.execute(
                            "SELECT COUNT(*) FROM credentials WHERE filename = ?",
                            (basename,)
                        ) as check_cursor:
                            count = (await check_cursor.fetchone())[0]

                        if count == 0:
                            # 无冲突，直接更新
                            await db.execute(
                                "UPDATE credentials SET filename = ? WHERE filename = ?",
                                (basename, filename)
                            )
                            repaired_count += 1
                            log.info(f"Repaired credential filename: {filename} -> {basename}")
                        else:
                            # 有冲突，删除带路径的旧记录（保留 basename 的记录）
                            await db.execute(
                                "DELETE FROM credentials WHERE filename = ?",
                                (filename,)
                            )
                            repaired_count += 1
                            log.warning(f"Removed duplicate credential with path: {filename} (kept {basename})")

            # 修复 antigravity_credentials 表
            async with db.execute("SELECT filename FROM antigravity_credentials") as cursor:
                rows = await cursor.fetchall()
                for (filename,) in rows:
                    basename = os.path.basename(filename)
                    if basename != filename:
                        # 检查是否会产生冲突
                        async with db.execute(
                            "SELECT COUNT(*) FROM antigravity_credentials WHERE filename = ?",
                            (basename,)
                        ) as check_cursor:
                            count = (await check_cursor.fetchone())[0]

                        if count == 0:
                            # 无冲突，直接更新
                            await db.execute(
                                "UPDATE antigravity_credentials SET filename = ? WHERE filename = ?",
                                (basename, filename)
                            )
                            repaired_count += 1
                            log.info(f"Repaired antigravity credential filename: {filename} -> {basename}")
                        else:
                            # 有冲突，删除带路径的旧记录（保留 basename 的记录）
                            await db.execute(
                                "DELETE FROM antigravity_credentials WHERE filename = ?",
                                (filename,)
                            )
                            repaired_count += 1
                            log.warning(f"Removed duplicate antigravity credential with path: {filename} (kept {basename})")

            if repaired_count > 0:
                log.info(f"Repaired {repaired_count} credential filename(s)")
            else:
                log.debug("No credential filenames need repair")

        except Exception as e:
            log.error(f"Error repairing credential filenames: {e}")
            # 不抛出异常，允许继续初始化

    async def _load_config_cache(self):
        """加载配置到内存缓存（仅在初始化时调用一次）"""
        if self._config_loaded:
            return

        try:
            async with sqlite_connect(self._db_path) as db:
                async with db.execute("SELECT key, value FROM config") as cursor:
                    rows = await cursor.fetchall()

                for key, value in rows:
                    self._config_cache[key] = _decode_config_value(value)

            self._config_loaded = True
            log.debug(f"Loaded {len(self._config_cache)} config items into cache")

        except Exception as e:
            log.error(f"Error loading config cache: {e}")
            self._config_cache = {}

    async def close(self) -> None:
        """关闭数据库连接"""
        if self.monitor_history is not None:
            await self.monitor_history.close()
        writer = self._call_writer
        if writer is not None:
            writer.cancel()
            try:
                await writer
            except (asyncio.CancelledError, Exception):
                pass
            self._call_writer = None
        try:
            await self.flush_call_records()
        except Exception as exc:
            log.warning(f"[CALL MONITOR] 关闭前写入剩余调用记录失败: {type(exc).__name__}")
        if self.recent_cache is not None:
            await self.recent_cache.close()
        if self._success_reader is not None:
            await self._success_reader.close()
            self._success_reader = None
        if self._pg_stats is not None:
            await self._pg_stats.pool.close()
            self._pg_stats = None
        self._initialized = False
        log.debug("SQLite storage closed")

    def _ensure_initialized(self):
        """确保已初始化"""
        if not self._initialized:
            raise RuntimeError("SQLite manager not initialized")

    @staticmethod
    def _money_e8_sql(column: str) -> str:
        """Convert canonical non-negative eight-decimal text using SQLite integer arithmetic."""
        return (
            f"(CAST(SUBSTR({column}, 1, LENGTH({column}) - 9) AS INTEGER) * 100000000 "
            f"+ CAST(SUBSTR({column}, -8) AS INTEGER))"
        )

    def _get_table_name(self, mode: str) -> str:
        """根据 mode 获取对应的表名"""
        if mode == "antigravity":
            return "antigravity_credentials"
        elif mode == "geminicli":
            return "credentials"
        else:
            raise ValueError(f"Invalid mode: {mode}. Must be 'geminicli' or 'antigravity'")

    # ============ SQL 方法 ============

    async def get_next_available_credential(
        self,
        mode: str = "geminicli",
        model_name: Optional[str] = None,
        exclude_filenames: Optional[List[str]] = None,
        credential_name: Optional[str] = None,
        health_policy=None,
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """
        获取一个可用凭证（负载均衡）
        - 未禁用
        - 如果提供了 model_name，还会检查模型级冷却和preview状态
        - GeminiCLI 保持随机选择；Antigravity 使用原子逐请求轮转

        Args:
            mode: 凭证模式 ("geminicli" 或 "antigravity")
            model_name: 完整模型名（如 "gemini-2.0-flash-exp", "gemini-3-flash-preview"）
        """
        self._ensure_initialized()

        try:
            table_name = self._get_table_name(mode)
            excluded = [
                os.path.basename(str(name))
                for name in (exclude_filenames or [])
                if str(name).strip()
            ]
            try:
                candidate_limit = min(
                    max(int(os.getenv("CREDENTIAL_CANDIDATE_LIMIT", "32")), 1),
                    32,
                )
            except ValueError:
                candidate_limit = 32

            if mode == "antigravity":
                # 排队发生在打开 aiosqlite 连接之前，避免同进程高并发同时
                # 占用大量 FD，并绕开 SQLite busy_timeout 的退避延迟。
                return await self._get_next_antigravity_credential(
                    model_name=model_name,
                    excluded=excluded,
                    candidate_limit=candidate_limit,
                    credential_name=credential_name,
                    health_policy=health_policy,
                )

            async with sqlite_connect(self._db_path) as db:
                current_time = time.time()
                params: List[Any] = []
                where_sql = "disabled = 0"
                order_sql = "RANDOM()"
                if credential_name:
                    where_sql += " AND filename = ?"
                    params.append(credential_name)
                if model_name:
                    json_path = '$."' + model_name.replace("\\", "\\\\").replace('"', '\\"') + '"'
                    where_sql += " AND (json_extract(model_cooldowns, ?) IS NULL OR json_extract(model_cooldowns, ?) <= ?)"
                    params.extend((json_path, json_path, current_time))
                    is_preview_model = "preview" in model_name.lower()
                    if is_preview_model:
                        where_sql += " AND preview = 1"
                    else:
                        order_sql = "CASE WHEN preview = 0 THEN 0 ELSE 1 END, RANDOM()"
                if excluded:
                    where_sql += f" AND filename NOT IN ({','.join('?' for _ in excluded)})"
                    params.extend(excluded)
                async with db.execute(f"""
                    SELECT filename, credential_data, model_cooldowns, preview
                    FROM {table_name}
                    WHERE {where_sql}
                    ORDER BY {order_sql}
                    LIMIT {candidate_limit}
                """, params) as cursor:
                    row = await cursor.fetchone()
                if not row:
                    return None
                filename, credential_json, _, _ = row
                return filename, json.loads(credential_json)

        except Exception as e:
            log.error(f"Error getting next available credential (mode={mode}, model_name={model_name}): {e}")
            return None

    async def _get_next_antigravity_credential(
        self,
        *,
        model_name: Optional[str],
        excluded: List[str],
        candidate_limit: int,
        credential_name: Optional[str] = None,
        health_policy=None,
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """Atomically take an eligible account from the queue and move it to the tail."""
        selection_usage_resume_at.set(0)
        attempted = set(excluded)
        for _ in range(candidate_limit):
            options = {"health_policy": health_policy} if health_policy is not None else {}
            row, resume_at, dormant = await self._claim_next(model_name, attempted, credential_name, **options)
            if row is None:
                selection_usage_resume_at.set(resume_at)
                return None
            if dormant:
                attempted.add(row[0])
                continue
            filename, credential_json, _, enable_credit, proxy_mode, proxy_url, proxy_group_id = row[:7]
            credential_data = json.loads(credential_json)
            credential_data["enable_credit"] = bool(enable_credit)
            credential_data["proxy_mode"] = proxy_mode or "inherit"
            credential_data["proxy_url"] = proxy_url
            credential_data["proxy_group_id"] = proxy_group_id
            if len(row) > 7:
                network, health = row[7:]
                if network is not None:
                    if (network.get("fixed_proxy_ip") or network["proxy_mode"] == "group") and not network.get("proxy_url"):
                        attempted.add(filename)
                        continue
                    credential_data.update(network)
                    return filename, SelectedAntigravityCredential(credential_data, filename, network, health)
            if credential_data["proxy_mode"] == "group":
                if not proxy_group_id:
                    attempted.add(filename)
                    continue
                network = await self.resolve_credential_network(
                    filename, mode="antigravity"
                )
                if not network.get("proxy_url"):
                    attempted.add(filename)
                    continue
                credential_data.update(network)
            return filename, credential_data
        return None

    async def _claim_next(self, model_name, attempted, credential_name, health_policy=None):
        async with measured_db_lock(self._selection_lock, "selection_lock_wait", "selection_locked_work"):
            worker = asyncio.create_task(asyncio.to_thread(
                self._claim_antigravity_row, model_name, attempted, credential_name, health_policy
            ))
            try:
                return await asyncio.shield(worker)
            except asyncio.CancelledError:
                # A running sqlite3 call cannot be cancelled. Release the slot
                # only after its transaction and connection have closed.
                await worker
                raise

    _CREDENTIAL_ORDER = "COALESCE(routing_turn, 0), COALESCE(rotation_order, 0), filename"
    _SELECT_CREDENTIAL = f"""
                SELECT filename, credential_data, model_cooldowns,
                       enable_credit, proxy_mode, proxy_url,
                       proxy_group_id
                FROM antigravity_credentials
                WHERE {{where_sql}} AND usage_resume_at <= ?
                ORDER BY {_CREDENTIAL_ORDER}
                LIMIT 1
            """
    _RESUME_CREDENTIAL = """
                    SELECT MIN(usage_resume_at) FROM antigravity_credentials
                    WHERE {where_sql} AND usage_resume_at > ?
                """
    _ADVANCE_TURN_SQL = """UPDATE antigravity_credentials
                   SET call_count = COALESCE(call_count, 0) + 1,
                       routing_turn = (SELECT COALESCE(MAX(routing_turn), 0) + 1
                                       FROM antigravity_credentials),
                       routing_window_count = CASE
                           WHEN COALESCE(routing_window_started_at, 0) <= ? THEN 1
                           ELSE COALESCE(routing_window_count, 0) + 1
                       END,
                       routing_window_started_at = CASE
                           WHEN COALESCE(routing_window_started_at, 0) <= ? THEN ?
                           ELSE routing_window_started_at
                       END,
                       updated_at = unixepoch()
                   WHERE filename = {target}"""
    _ADVANCE_TURN = _ADVANCE_TURN_SQL.format(target="?")

    @staticmethod
    def _claim_filter(model_name, attempted, credential_name, current_time, *, include_held=False, health_policy=None):
        params: List[Any] = [current_time, current_time]
        where_sql = """disabled = 0
            AND (
                COALESCE(proxy_mode, 'inherit') <> 'group'
                OR EXISTS (
                    SELECT 1
                    FROM proxy_groups pg
                    JOIN proxy_group_nodes pn ON pn.group_id = pg.id
                    WHERE pg.id = proxy_group_id
                      AND pg.enabled = 1
                      AND pn.enabled = 1
                      AND (fixed_proxy_ip IS NULL OR pn.id = bound_proxy_node_id)
                      AND (pn.cooldown_until IS NULL OR pn.cooldown_until <= ?)
                      AND (pn.expires_at IS NULL OR pn.expires_at > ?)
                )
            )
            AND NOT EXISTS (
                SELECT 1 FROM antigravity_warmup_accounts w
                WHERE w.credential_name = antigravity_credentials.filename
                  AND w.status IN ('paused', 'account_forbidden')
            )"""
        if not include_held:
            where_sql += " AND COALESCE(transient_hold_until, 0) <= ?"
            params.append(current_time)
        # The exclusive gate would reject these recent results after claiming.
        # Leave other accounts all their selection attempts; recheck this route
        # after a short interval even when the success TTL is much longer.
        where_sql += f""" AND NOT EXISTS (
            SELECT 1 FROM antigravity_account_health h
            WHERE h.credential_name = antigravity_credentials.filename
              AND {_EXCLUSIVE_PROBE_FAILURE}
              AND h.eligibility_checked_at BETWEEN ? AND ?
              AND (fixed_proxy_ip IS NOT NULL OR EXISTS (
                SELECT 1 FROM proxy_groups g WHERE g.id = proxy_group_id
                  AND g.exclusive_assignment = 1
              ))
        )"""
        params.extend((current_time - EXCLUSIVE_PROBE_RETRY_SECONDS, current_time))
        if health_policy is not None:
            predicate, health_params = SQLiteManager._health_ready_filter(health_policy, current_time)
            where_sql += f" AND ({predicate})"
            params.extend(health_params)
        if credential_name:
            where_sql += " AND filename = ?"
            params.append(credential_name)
        if model_name:
            json_path = '$."' + model_name.replace("\\", "\\\\").replace('"', '\\"') + '"'
            where_sql += " AND (json_extract(model_cooldowns, ?) IS NULL OR json_extract(model_cooldowns, ?) <= ?)"
            params.extend((json_path, json_path, current_time))
        if attempted:
            attempted_list = sorted(attempted)
            where_sql += f" AND filename NOT IN ({','.join('?' for _ in attempted_list)})"
            params.extend(attempted_list)

        return where_sql, [*params, current_time]

    def _claim_antigravity_row(self, model_name, attempted, credential_name, health_policy=None):
        from src.antigravity_pacing import is_dormant

        now = time.time()
        where, params = self._claim_filter(model_name, attempted, credential_name, now, health_policy=health_policy)
        cutoff = now - ROUTING_WINDOW_SECONDS
        with self._claim_transaction() as db:
            row = db.execute(self._SELECT_CREDENTIAL.format(where_sql=where), params).fetchone()
            if row is None:
                resume, = db.execute(self._RESUME_CREDENTIAL.format(where_sql=where), params).fetchone()
                return None, resume or 0, False
            if is_dormant(row[0]):
                return row, 0, True
            db.execute(self._ADVANCE_TURN, (cutoff, cutoff, now, row[0]))
            db.commit()
            return row, 0, False

    @contextmanager
    def _claim_transaction(self):
        with closing(sqlite3.connect(self._db_path, isolation_level=None)) as db:
            apply_sync_pragmas(db)
            # A single claimant per manager competes with unrelated SQLite writers.
            # Long SQLite busy-handler sleeps leave the whole FIFO stalled.
            deadline = monotonic() + BUSY_TIMEOUT_MS / 1000
            db.execute("PRAGMA busy_timeout=2")
            while True:
                try:
                    db.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.OperationalError as exc:
                    if exc.sqlite_errorcode != sqlite3.SQLITE_BUSY or monotonic() >= deadline:
                        raise
                    sleep(0.001)
            db.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            yield db

    async def mark_credential_selected(
        self,
        filename: str,
        *,
        mode: str = "antigravity",
        expected_call_count: Optional[int] = None,
    ) -> bool:
        """Atomically move a claimed image account to the routing queue tail."""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        table_name = self._get_table_name(mode)
        where_sql = "filename = ? AND disabled = 0"
        params: List[Any] = [filename]
        if expected_call_count is not None:
            where_sql += " AND COALESCE(call_count, 0) = ?"
            params.append(max(int(expected_call_count), 0))

        routing_sql = ""
        routing_params: List[Any] = []
        if mode == "antigravity":
            current_time = time.time()
            routing_cutoff = current_time - ROUTING_WINDOW_SECONDS
            where_sql += " AND usage_resume_at <= unixepoch()"
            routing_sql = """ , routing_turn = (
                                    SELECT COALESCE(MAX(routing_turn), 0) + 1
                                    FROM antigravity_credentials
                                ), routing_window_count = CASE
                                    WHEN COALESCE(routing_window_started_at, 0) <= ? THEN 1
                                    ELSE COALESCE(routing_window_count, 0) + 1
                                END,
                                routing_window_started_at = CASE
                                    WHEN COALESCE(routing_window_started_at, 0) <= ? THEN ?
                                    ELSE routing_window_started_at
                                END"""
            routing_params.extend((routing_cutoff, current_time, routing_cutoff))
        params = [*routing_params, *params]

        try:
            async with measured_db_lock(self._selection_lock, "selection_lock_wait", "selection_locked_work"):
                async with sqlite_connect(self._db_path) as db:
                    if self.main_mysql:
                        await db.execute("BEGIN IMMEDIATE")
                    if self.main_postgres:
                        await db.execute("SELECT pg_advisory_xact_lock(72210440)")
                    result = await db.execute(
                        f"""UPDATE {table_name}
                            SET call_count = COALESCE(call_count, 0) + 1
                                {routing_sql},
                                updated_at = unixepoch()
                            WHERE {where_sql}""",
                        params,
                    )
                    await db.commit()
                    return result.rowcount == 1
        except Exception as e:
            log.error(f"Error marking credential selected {filename}: {e}")
            return False

    async def get_available_credentials_list(self) -> List[str]:
        """
        获取所有可用凭证列表
        - 未禁用
        - 按轮换顺序排序
        """
        self._ensure_initialized()

        try:
            async with sqlite_connect(self._db_path) as db:
                async with db.execute("""
                    SELECT filename
                    FROM credentials
                    WHERE disabled = 0
                    ORDER BY rotation_order ASC
                """) as cursor:
                    rows = await cursor.fetchall()
                    return [row[0] for row in rows]

        except Exception as e:
            log.error(f"Error getting available credentials list: {e}")
            return []

    # ============ StorageBackend 协议方法 ============

    async def _audit_credential(self, db, filename, mode, operation, old=None, new=None, *, outcome="committed", expected=None, state_updates=None):
        # Same transaction as the mutation; rolled-back writes leave no success audit.
        caller = inspect.currentframe().f_back
        while caller is not None and os.path.basename(caller.f_code.co_filename) in ("sqlite_manager.py", "storage_adapter.py"):
            caller = caller.f_back
        event = make_event("credential_write", account_ref=reference(filename), mode=mode,
                           source=caller.f_code.co_name if caller is not None else "unknown",
                           state_fields=",".join(sorted(state_updates or {})),
                           operation=operation, outcome=outcome, committed=outcome == "committed",
                           old_revision_ref=reference((old or {}).get("_credential_revision")),
                           new_revision_ref=reference((new or {}).get("_credential_revision")),
                           expected_revision_ref=reference((expected or {}).get("_credential_revision")))
        await db.execute("INSERT INTO credential_audit_events(created_at,event_json) VALUES (?,?)",
                         (event["created_at"], json.dumps(event)))
        # Indexed, bounded history: 30 days and at most 100,000 small rows.
        await db.execute("DELETE FROM credential_audit_events WHERE created_at < ?", (time.time()-30*86400,))
        await db.execute("""DELETE FROM credential_audit_events WHERE id <= (
            SELECT cutoff FROM (SELECT MAX(id)-100000 AS cutoff FROM credential_audit_events) AS audit_limit
        )""")

    async def store_credential(
        self, filename: str, credential_data: Dict[str, Any], mode: str = "geminicli",
        *, import_network: Optional[Dict[str, str]] = None,
    ) -> bool:
        """存储或更新凭证"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)
        # proxy_mode/proxy_url are columns, never duplicate account proxy secrets
        # inside the credential JSON blob.
        persisted_credential_data = next_credential_revision(credential_data)
        persisted_credential_data.pop("proxy_mode", None)
        persisted_credential_data.pop("proxy_url", None)
        persisted_credential_data.pop("proxy_group_id", None)
        persisted_credential_data.pop("proxy_node_id", None)
        persisted_credential_data.pop("bound_proxy_node_id", None)

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path) as db:
                await db.execute("BEGIN IMMEDIATE")
                # 检查凭证是否存在
                async with db.execute(f"""
                    SELECT disabled, error_codes, last_success, user_email,
                           rotation_order, call_count, credential_data
                    FROM {table_name} WHERE filename = ?
                """, (filename,)) as cursor:
                    existing = await cursor.fetchone()

                if import_network is not None:
                    if mode != "antigravity" or existing:
                        return False
                    async with db.execute(
                        """SELECT 1 FROM antigravity_credentials
                           WHERE json_extract(credential_data, '$.refresh_token') IN (?, ?)
                           LIMIT 1""",
                        (import_network.get("refresh_token"), persisted_credential_data.get("refresh_token")),
                    ) as cursor:
                        if await cursor.fetchone():
                            raise ValueError("凭证已导入")

                if existing:
                    # 更新现有凭证（保留状态）
                    await db.execute(f"""
                        UPDATE {table_name}
                        SET credential_data = ?,
                            updated_at = unixepoch()
                        WHERE filename = ?
                    """, (json.dumps(persisted_credential_data), filename))
                else:
                    # 插入新凭证
                    async with db.execute(f"""
                        SELECT COALESCE(MAX(rotation_order), -1) + 1 FROM {table_name}
                    """) as cursor:
                        row = await cursor.fetchone()
                        next_order = row[0]

                    initial_call_count = 0
                    if mode == "antigravity":
                        async with db.execute(f"""
                            SELECT COALESCE(MAX(call_count), 0)
                            FROM {table_name}
                        """) as cursor:
                            row = await cursor.fetchone()
                            max_call_count = max(int(row[0] or 0), 0)
                            initial_call_count = max(
                                max_call_count - FAIR_ROUTING_CATCHUP_WINDOW,
                                0,
                            )

                    await db.execute(f"""
                        INSERT INTO {table_name}
                        (filename, credential_data, rotation_order, call_count,
                         last_success)
                        VALUES (?, ?, ?, ?, ?)
                    """, (
                        filename,
                        json.dumps(persisted_credential_data),
                        next_order,
                        initial_call_count,
                        time.time(),
                    ))

                if import_network is not None:
                    egress_ip = await self._apply_import_network(db, filename, import_network)
                    if import_network.get("queue_item_id"):
                        await self.refresh_import_queue.finish_success(
                            db, int(import_network["queue_item_id"]), import_network["queue_lease_id"],
                            filename, import_network.get("email"), egress_ip,
                        )

                await self._audit_credential(db, filename, mode, "store",
                                             json.loads(existing[6]) if existing else None,
                                             persisted_credential_data)
                await db.commit()
                created_new = bool(not existing and mode == "antigravity")

        except Exception as e:
            log.error(f"Error storing credential {filename}: {e}")
            return False

        if created_new:
            await self._force_warmup_for_new_credential(filename)
        log.debug(f"Stored credential: {filename} (mode={mode})")
        return True

    async def _force_warmup_for_new_credential(self, filename: str) -> None:
        """新导入账号强制进入养号梯子（头 ramp_hours 小时低量）。

        生产事故：12-01 那批号导入 3 分钟后就以 242 次/小时满载，51 分钟后整批
        403 TOS，且 `antigravity_warmup_accounts` 里没有它们任何一行；活下来的
        11-20 批 16/17 个号都进过梯子。所以这里**不看开关**：只要是通过凭证写入
        路径新增的 antigravity 账号（面板上传 / OAuth 授权 / 导入队列），一律进
        level 0，并把小时预算压到 ``NEW_ACCOUNT_WARMUP_CONFIG["hourly_cap"]``。
        失败只记日志：养号登记不该让「导入账号」这个动作整体失败。
        """
        try:
            from src.antigravity_dynamic_warmup import NEW_ACCOUNT_WARMUP_CONFIG

            result = await self.set_antigravity_warmup(
                [filename], "start", config=dict(NEW_ACCOUNT_WARMUP_CONFIG)
            )
            state = (result or {}).get(os.path.basename(filename)) or {}
            log.warning(
                f"[WARMUP] 新账号 {filename} 已强制进入养号 level 0"
                f"（{NEW_ACCOUNT_WARMUP_CONFIG['hourly_cap']} 次/小时，"
                f"{NEW_ACCOUNT_WARMUP_CONFIG['ramp_hours']} 小时内渐进放量，"
                f"changed={state.get('changed')}）"
            )
        except Exception as exc:  # noqa: BLE001 - 登记失败不阻塞导入
            log.warning(f"[WARMUP] 新账号 {filename} 登记养号失败: {type(exc).__name__}: {exc}")

    async def acquire_refresh_lease(self, filename, owner, mode="geminicli", *, ttl=60):
        """Return acquired/busy/cooldown using the database clock and one writer transaction."""
        self._ensure_initialized()
        self._get_table_name(mode)
        if not owner or ttl <= 0:
            raise ValueError("Lease requires an owner and positive TTL")
        filename = os.path.basename(filename)
        async with sqlite_connect(self._db_path) as db:
            # Contended waiters use reads only; avoid taking SQLite's writer
            # lock on every poll. Expiry/acquisition is still decided atomically below.
            async with db.execute("""
                SELECT owner FROM credential_refresh_leases
                WHERE mode=? AND filename=?
                  AND expires_at > (julianday('now') - 2440587.5) * 86400
            """, (mode, filename)) as cursor:
                active = await cursor.fetchone()
            if active is not None:
                return "acquired" if active[0] == owner else "busy" if active[0] else "cooldown"
            await db.execute("BEGIN IMMEDIATE")
            if self.main_mysql:
                await db.execute(
                    "DELETE FROM credential_refresh_leases WHERE mode=? AND filename=? AND expires_at<=UNIX_TIMESTAMP(NOW(6))",
                    (mode, filename),
                )
                await db.execute(
                    """INSERT INTO credential_refresh_leases(mode,filename,owner,expires_at)
                       VALUES (?,?,?,UNIX_TIMESTAMP(NOW(6))+?) ON DUPLICATE KEY UPDATE owner=credential_refresh_leases.owner""",
                    (mode, filename, owner, ttl),
                )
            else:
                await db.execute("""
                    INSERT INTO credential_refresh_leases (mode, filename, owner, expires_at)
                    VALUES (?, ?, ?, (julianday('now') - 2440587.5) * 86400 + ?)
                    ON CONFLICT(mode, filename) DO UPDATE SET
                        owner=excluded.owner, expires_at=excluded.expires_at
                    WHERE credential_refresh_leases.expires_at <= (julianday('now') - 2440587.5) * 86400
                """, (mode, filename, owner, ttl))
            async with db.execute(
                "SELECT owner FROM credential_refresh_leases WHERE mode=? AND filename=?",
                (mode, filename),
            ) as cursor:
                row = await cursor.fetchone()
            await db.commit()
        return "acquired" if row[0] == owner else "busy" if row[0] else "cooldown"

    async def renew_refresh_lease(self, filename, owner, mode="geminicli", *, ttl=60):
        self._ensure_initialized()
        self._get_table_name(mode)
        if not owner or ttl <= 0:
            raise ValueError("Lease requires an owner and positive TTL")
        async with sqlite_connect(self._db_path) as db:
            cursor = await db.execute("""
                UPDATE credential_refresh_leases
                SET expires_at=(julianday('now') - 2440587.5) * 86400 + ?
                WHERE mode=? AND filename=? AND owner=?
                  AND expires_at > (julianday('now') - 2440587.5) * 86400
            """, (ttl, mode, os.path.basename(filename), owner))
            await db.commit()
            return cursor.rowcount == 1

    async def release_refresh_lease(self, filename, owner, mode="geminicli", *, cooldown=0):
        self._ensure_initialized()
        self._get_table_name(mode)
        if not owner or cooldown < 0:
            raise ValueError("Lease requires an owner and nonnegative cooldown")
        async with sqlite_connect(self._db_path) as db:
            args = (mode, os.path.basename(filename), owner)
            if cooldown:
                await db.execute("""
                    UPDATE credential_refresh_leases SET owner='',
                        expires_at=(julianday('now') - 2440587.5) * 86400 + ?
                    WHERE mode=? AND filename=? AND owner=?
                      AND expires_at > (julianday('now') - 2440587.5) * 86400
                """, (cooldown, *args))
            else:
                await db.execute(
                    "DELETE FROM credential_refresh_leases WHERE mode=? AND filename=? AND owner=?", args
                )
            await db.commit()

    async def compare_and_swap_credential(self, filename, expected, replacement, mode="geminicli", *, state_updates=None, lease_owner=None):
        """Update only an existing, unchanged authorization; never upsert."""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        table = self._get_table_name(mode)
        state = checked_state_updates(state_updates)
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            if lease_owner is not None:
                async with db.execute("""
                    SELECT 1 FROM credential_refresh_leases
                    WHERE mode=? AND filename=? AND owner=?
                      AND expires_at > (julianday('now') - 2440587.5) * 86400
                """, (mode, filename, lease_owner)) as cursor:
                    if await cursor.fetchone() is None:
                        await self._audit_credential(db, filename, mode, "cas", outcome="lease_rejected", expected=expected)
                        await db.commit()
                        return False
            async with db.execute(f"SELECT credential_data FROM {table} WHERE filename = ?", (filename,)) as cursor:
                row = await cursor.fetchone()
            if row is None or json.loads(row[0]) != credential_snapshot(expected):
                await self._audit_credential(db, filename, mode, "cas",
                                             json.loads(row[0]) if row else None,
                                             outcome="revision_conflict" if row else "deleted", expected=expected)
                await db.commit()
                return False
            data = next_credential_revision(credential_snapshot(replacement))
            assignments = ["credential_data = ?", "updated_at = unixepoch()"]
            values = [json.dumps(data)]
            for field, value in state.items():
                assignments.append(f"{field} = ?")
                values.append(json.dumps(value) if isinstance(value, (dict, list)) else value)
            values.append(filename)
            await db.execute(f"UPDATE {table} SET {', '.join(assignments)} WHERE filename = ?", values)
            await self._audit_credential(db, filename, mode, "cas", expected, data, expected=expected, state_updates=state)
            await db.commit()
            return True

    async def get_credential(self, filename: str, mode: str = "geminicli") -> Optional[Dict[str, Any]]:
        """获取凭证数据"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path) as db:
                # 精确匹配
                async with db.execute(f"""
                    SELECT credential_data FROM {table_name} WHERE filename = ?
                """, (filename,)) as cursor:
                    row = await cursor.fetchone()
                    if row:
                        return json.loads(row[0])

                return None

        except Exception as e:
            log.error(f"Error getting credential {filename}: {e}")
            return None

    _NETWORK_COLUMNS = """a.proxy_mode, a.proxy_url, a.proxy_group_id,
                          a.bound_proxy_node_id, n.name, n.proxy_url,
                          a.fixed_proxy_ip IS NOT NULL OR COALESCE(g.exclusive_assignment, 0) <> 0,
                          COALESCE(g.enabled = 1 AND n.enabled = 1 AND n.group_id = a.proxy_group_id
                            AND (n.cooldown_until IS NULL OR n.cooldown_until <= unixepoch())
                            AND (n.expires_at IS NULL OR n.expires_at > unixepoch()), FALSE),
                          a.fixed_proxy_ip, n.expires_at"""
    _NETWORK_JOINS = """LEFT JOIN proxy_group_nodes n ON n.id = a.bound_proxy_node_id
                   LEFT JOIN proxy_groups g ON g.id = a.proxy_group_id"""

    async def get_credential_network(self, filename: str, mode: str = "antigravity") -> Dict[str, Any]:
        """读取账号级代理配置，不返回完整凭证内容。"""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        if mode != "antigravity":
            return {
                "proxy_mode": "inherit",
                "proxy_url": None,
                "proxy_group_id": None,
                "bound_proxy_node_id": None,
            }
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(
                f"SELECT {self._NETWORK_COLUMNS} FROM antigravity_credentials a "
                f"{self._NETWORK_JOINS} WHERE a.filename = ?",
                (filename,),
            ) as cursor:
                row = await cursor.fetchone()
        return self._network_from_row(row)

    @staticmethod
    def _network_from_row(row):
        if not row:
            return {
                "proxy_mode": "inherit",
                "proxy_url": None,
                "proxy_group_id": None,
                "bound_proxy_node_id": None,
            }
        return {
            "proxy_mode": row[0] or "inherit",
            "proxy_url": row[1],
            "proxy_group_id": row[2],
            "bound_proxy_node_id": row[3],
            "bound_proxy_node_name": row[4],
            "bound_proxy_url": row[5],
            "exclusive_assignment": bool(row[6]),
            "bound_proxy_available": bool(row[7]),
            "fixed_proxy_ip": row[8],
            "bound_proxy_expires_at": row[9],
        }

    @staticmethod
    def _resolved_network(network, *, rotate_expiring=True):
        """Return a usable binding snapshot, or None when a new node must be selected."""
        if network.get("fixed_proxy_ip"):
            available = network["bound_proxy_available"]
            return {
                **network,
                "proxy_url": network["bound_proxy_url"] if available else None,
                "proxy_node_id": network["bound_proxy_node_id"] if available else None,
                "proxy_node_name": network["bound_proxy_node_name"] if available else None,
            }
        if network["proxy_mode"] == "group" and network.get("proxy_group_id"):
            expires_at = network.get("bound_proxy_expires_at")
            if network.get("bound_proxy_available") and (
                not rotate_expiring or expires_at is None
                or expires_at > time.time() + PROXY_EXPIRY_LEAD_SECONDS
            ):
                # The joined snapshot already establishes that this binding can
                # be reused. Take the writer lock only when a change is possible.
                return {
                    **network,
                    "proxy_url": network["bound_proxy_url"],
                    "proxy_node_id": network["bound_proxy_node_id"],
                    "proxy_node_name": network["bound_proxy_node_name"],
                    "proxy_expires_at": expires_at,
                }
            return None
        return network

    async def resolve_credential_network(self, filename: str, mode: str = "antigravity") -> Dict[str, Any]:
        """Resolve and persist the effective account proxy at request time."""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        network = await self.get_credential_network(filename, mode=mode)
        if mode != "antigravity":
            return network
        resolved = self._resolved_network(network)
        if resolved is not None:
            return resolved
        if network["proxy_mode"] == "group" and network.get("proxy_group_id"):
            async with sqlite_connect(self._db_path) as db:
                await db.execute("BEGIN IMMEDIATE")
                async with db.execute(
                    """SELECT proxy_group_id, bound_proxy_node_id
                       FROM antigravity_credentials WHERE filename = ?""",
                    (filename,),
                ) as cursor:
                    binding_row = await cursor.fetchone()
                if not binding_row or not binding_row[0]:
                    await db.rollback()
                    network["proxy_url"] = None
                    return network

                group_id = int(binding_row[0])
                bound_node_id = binding_row[1]
                selected_node = None
                if bound_node_id:
                    current_time = time.time()
                    async with db.execute(
                        """SELECT id, name, proxy_url, expires_at FROM proxy_group_nodes
                           WHERE id = ? AND group_id = ? AND enabled = 1
                             AND (cooldown_until IS NULL OR cooldown_until <= ?)
                             AND (expires_at IS NULL OR expires_at > ?)""",
                        (int(bound_node_id), group_id, current_time, current_time),
                    ) as cursor:
                        row = await cursor.fetchone()
                    if row:
                        selected_node = {
                            "id": row[0], "name": row[1], "proxy_url": row[2], "expires_at": row[3]
                        }

                # A still-valid sticky binding is kept unless a known, longer-lived
                # spare exists. This also avoids cycling through same-batch expiry.
                if selected_node and selected_node["expires_at"] is not None:
                    if selected_node["expires_at"] <= current_time + PROXY_EXPIRY_LEAD_SECONDS:
                        replacement = await self._select_proxy_group_node(
                            db, group_id, commit=False, credential_name=filename,
                            min_expires_at=current_time + PROXY_EXPIRY_LEAD_SECONDS,
                        )
                        if replacement:
                            selected_node = replacement
                        else:
                            network["proxy_expiry_warning"] = "no_replacement"

                if selected_node is None:
                    selected_node = await self._select_proxy_group_node(
                        db,
                        group_id,
                        advance=True,
                        commit=False,
                        credential_name=filename,
                    )
                if (selected_node["id"] if selected_node else None) != bound_node_id:
                    await db.execute(
                        """UPDATE antigravity_credentials
                           SET bound_proxy_node_id = ?, proxy_bound_at = ?, updated_at = unixepoch()
                           WHERE filename = ?""",
                        (selected_node["id"] if selected_node else None, time.time(), filename),
                    )
                    # An IP change invalidates health evidence for the old binding.
                    await db.execute(
                        """UPDATE antigravity_account_health
                           SET egress_ip = NULL, egress_country = NULL,
                               binding_status = 'unchecked', eligibility_status = 'unchecked',
                               eligibility_reason = NULL, eligibility_checked_at = NULL,
                               updated_at = unixepoch() WHERE credential_name = ?""",
                        (filename,),
                    )
                await db.commit()
            if selected_node:
                network.update(
                    {
                        "proxy_url": selected_node["proxy_url"],
                        "proxy_node_id": selected_node["id"],
                        "bound_proxy_node_id": selected_node["id"],
                        "proxy_node_name": selected_node["name"],
                        "proxy_expires_at": selected_node.get("expires_at"),
                    }
                )
            else:
                network.update(proxy_url=None, proxy_node_id=None, bound_proxy_node_id=None,
                               bound_proxy_url=None, bound_proxy_node_name=None)
        return network

    @staticmethod
    def _health_ready_filter(policy, now):
        """SQL equivalent of the cached health gate; never performs network I/O.

        Opt in only for inference claims. Administrative callers can still claim
        unchecked accounts. The tuple is (enabled, ttl_seconds, echo_configured).
        """
        enabled, ttl, echo = policy
        exclusive = """(fixed_proxy_ip IS NOT NULL OR EXISTS (
            SELECT 1 FROM proxy_groups g WHERE g.id = proxy_group_id
            AND g.exclusive_assignment = 1))"""
        read_failure = """(h.eligibility_status = 'error'
            AND h.binding_status IN ('unchecked', 'proxy_failed')
            AND h.eligibility_reason IN (
                'IP echo read failed: ReadError', 'IP echo read failed: ReadTimeout',
                'IP check failed: ValueError: ReadError', 'IP check failed: ValueError: ReadTimeout')
            AND COALESCE(h.last_403_category, '') = ''
            AND bound_proxy_node_id IS NOT NULL)"""
        sql = f"""((? = 0 AND NOT {exclusive}) OR EXISTS (
            SELECT 1 FROM antigravity_account_health h
            WHERE h.credential_name = antigravity_credentials.filename
              AND h.eligibility_checked_at BETWEEN ? AND ?
              AND h.binding_status <> 'proxy_drift'
              AND h.eligibility_status <> 'account_blocked'
              AND (NOT {exclusive} OR (? = 1
                AND (h.eligibility_status NOT IN ('geo_blocked', 'error')
                     OR h.eligibility_checked_at >= ?)
                AND ((h.binding_status = 'healthy' AND h.eligibility_status = 'eligible'
                      AND (fixed_proxy_ip IS NULL OR fixed_proxy_ip = h.egress_ip))
                     OR {read_failure})))
        ))"""
        return sql, [int(enabled), now - max(int(ttl), 0), now, int(echo),
                     now - min(max(int(ttl), 0), EXCLUSIVE_PROBE_RETRY_SECONDS)]

    async def health_ready_credential_names(self, policy):
        self._ensure_initialized()
        where, params = self._health_ready_filter(policy, time.time())
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(
                f"SELECT filename FROM antigravity_credentials WHERE disabled = 0 AND ({where})", params,
            ) as cursor:
                return {row[0] for row in await cursor.fetchall()}

    async def health_refresh_candidates(self, policy, *, limit=256, credential_name=None):
        """Persisted timestamps are the durable queue; oldest checks run first."""
        self._ensure_initialized()
        enabled, ttl, echo = policy
        # No echo endpoint can establish health; don't repeatedly hit upstream.
        if not echo:
            return []
        now = time.time()
        # Reserve a third of the TTL (up to ten minutes) for rate-limited probes.
        interval = max(1, int(ttl) - min(600, max(1, int(ttl) // 3)))
        name_filter = " AND a.filename = ?" if credential_name is not None else ""
        params = [int(enabled), now, now, min(interval, EXCLUSIVE_PROBE_RETRY_SECONDS), interval]
        if credential_name is not None:
            params.append(credential_name)
        params.append(limit)
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(f"""
                SELECT a.filename FROM antigravity_credentials a
                LEFT JOIN antigravity_account_health h ON h.credential_name = a.filename
                LEFT JOIN proxy_groups g ON g.id = a.proxy_group_id
                WHERE a.disabled = 0
                  AND (? = 1 OR a.fixed_proxy_ip IS NOT NULL OR g.exclusive_assignment = 1)
                  AND NOT EXISTS (SELECT 1 FROM antigravity_warmup_accounts w
                      WHERE w.credential_name = a.filename AND w.status IN ('paused', 'account_forbidden'))
                  AND (h.eligibility_checked_at IS NULL OR h.eligibility_checked_at > ?
                       OR h.eligibility_checked_at <= ? - CASE
                           WHEN h.eligibility_status IN ('geo_blocked', 'error')
                             OR h.binding_status <> 'healthy'
                           THEN ? ELSE ? END)
                {name_filter}
                ORDER BY COALESCE(h.eligibility_checked_at, 0), a.filename LIMIT ?
            """, params) as cursor:
                return [row[0] for row in await cursor.fetchall()]

    async def get_antigravity_account_health(self, filename: str) -> Dict[str, Any]:
        """Return persisted network/eligibility state for one Antigravity account."""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        async with sqlite_connect(self._db_path, single_select=True) as db:
            return await self._read_account_health(db, filename)

    @staticmethod
    async def _read_account_health(db, filename):
        columns = (
            "credential_name", "egress_ip", "egress_country", "binding_status",
            "eligibility_status", "eligibility_reason", "eligibility_checked_at",
            "last_403_category", "last_403_reason", "last_403_at", "updated_at",
            "first_403_at",
        )
        async with db.execute(
            f"SELECT {', '.join(columns)} FROM antigravity_account_health WHERE credential_name = ?",
            (filename,),
        ) as cursor:
            row = await cursor.fetchone()
        if row:
            return dict(zip(columns, row))
        return {
            "credential_name": filename,
            "egress_ip": None,
            "egress_country": None,
            "binding_status": "unchecked",
            "eligibility_status": "unchecked",
            "eligibility_reason": None,
            "eligibility_checked_at": None,
            "last_403_category": None,
            "last_403_reason": None,
            "last_403_at": None,
            "updated_at": None,
            "first_403_at": None,
        }

    async def is_antigravity_egress_ip_in_use(
        self, filename: str, egress_ip: str
    ) -> bool:
        self._ensure_initialized()
        filename = os.path.basename(filename)
        async with sqlite_connect(self._db_path) as db:
            return await self._egress_ip_in_use(db, egress_ip, filename)

    async def _egress_ip_in_use(
        self, db: aiosqlite.Connection, egress_ip: str, filename: str,
        *, exclude_lease: str = "",
    ) -> bool:
        now = time.time()
        async with db.execute(
            """SELECT 1 FROM antigravity_credentials a
               LEFT JOIN antigravity_account_health h ON h.credential_name = a.filename
               WHERE a.filename <> ? AND (a.fixed_proxy_ip = ? OR h.egress_ip = ?)
               UNION ALL
               SELECT 1 FROM antigravity_egress_reservations
               WHERE egress_ip = ? AND credential_name <> ? AND expires_at > ?
               UNION ALL
               SELECT 1 FROM antigravity_proxy_import_leases
               WHERE egress_ip = ? AND lease_id <> ? AND expires_at > ?
               LIMIT 1""",
            (filename, egress_ip, egress_ip, egress_ip, filename, now, egress_ip, exclude_lease, now),
        ) as cursor:
            return await cursor.fetchone() is not None

    async def update_antigravity_account_health(
        self, filename: str, *, expected_network=None, expected_revision=None,
        check_started_at=None, **updates: Any
    ) -> Dict[str, Any]:
        """Persist selected health fields without storing credentials or proxy secrets."""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        allowed = {
            "egress_ip", "egress_country", "binding_status", "eligibility_status",
            "eligibility_reason", "eligibility_checked_at", "last_403_category",
            "last_403_reason", "last_403_at", "first_403_at",
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"Unsupported account health fields: {sorted(unknown)}")
        binding_status = updates.get("binding_status")
        # quarantined：403 隔离后出口已释放，面板与候选查询据此区分「死号」。
        if binding_status not in {
            None, "unchecked", "healthy", "proxy_drift", "proxy_failed", "quarantined"
        }:
            raise ValueError("Invalid binding_status")
        eligibility_status = updates.get("eligibility_status")
        if eligibility_status not in {
            None, "unchecked", "eligible", "geo_blocked", "account_blocked",
            "validation_required", "error"
        }:
            raise ValueError("Invalid eligibility_status")

        now = time.time()
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            row_lock = " FOR UPDATE" if getattr(self, "main_postgres", False) or getattr(self, "main_mysql", False) else ""
            async with db.execute(
                "SELECT 1 FROM antigravity_credentials WHERE filename = ?" + row_lock,
                (filename,),
            ) as cursor:
                if not await cursor.fetchone():
                    raise ValueError(f"Antigravity credential not found: {filename}")
            current = await self._read_account_health(db, filename)
            if expected_network is not None:
                from src.credential_revision import REVISION_KEY
                async with db.execute(
                    f"SELECT a.credential_data, {self._NETWORK_COLUMNS} "
                    f"FROM antigravity_credentials a {self._NETWORK_JOINS} WHERE a.filename = ?",
                    (filename,),
                ) as cursor:
                    snapshot = await cursor.fetchone()
                # Validate the current, still-usable binding without applying
                # the proactive rotation threshold or choosing a replacement.
                live = self._resolved_network(self._network_from_row(snapshot[1:]), rotate_expiring=False)
                route_fields = ("proxy_mode", "proxy_url", "proxy_group_id",
                                "bound_proxy_node_id", "fixed_proxy_ip", "exclusive_assignment")
                changed = (
                    live is None
                    or any(live.get(field) != expected_network.get(field) for field in route_fields)
                    or json.loads(snapshot[0]).get(REVISION_KEY) != expected_revision
                    or (check_started_at is not None and any(
                        (current.get(field) or 0) > check_started_at
                        for field in ("eligibility_checked_at", "last_403_at")
                    ))
                )
                if changed:
                    log.info(f"[HEALTH REFRESH] discarded superseded check: credential={filename}")
                    return current
            values = {key: current.get(key) for key in allowed}
            values.update(updates)
            await db.execute(
                """INSERT INTO antigravity_account_health(
                       credential_name, egress_ip, egress_country, binding_status,
                       eligibility_status, eligibility_reason, eligibility_checked_at,
                       last_403_category, last_403_reason, last_403_at, first_403_at, updated_at
                   ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(credential_name) DO UPDATE SET
                       egress_ip = excluded.egress_ip,
                       egress_country = excluded.egress_country,
                       binding_status = excluded.binding_status,
                       eligibility_status = excluded.eligibility_status,
                       eligibility_reason = excluded.eligibility_reason,
                       eligibility_checked_at = excluded.eligibility_checked_at,
                       last_403_category = excluded.last_403_category,
                       last_403_reason = excluded.last_403_reason,
                       last_403_at = excluded.last_403_at,
                       first_403_at = COALESCE(
                           antigravity_account_health.first_403_at, excluded.first_403_at),
                       updated_at = excluded.updated_at""",
                (
                    filename, values["egress_ip"], values["egress_country"],
                    values["binding_status"], values["eligibility_status"],
                    values["eligibility_reason"], values["eligibility_checked_at"],
                    values["last_403_category"], values["last_403_reason"],
                    values["last_403_at"], values.get("first_403_at"), now,
                ),
            )
            await db.commit()
        return await self.get_antigravity_account_health(filename)

    async def detach_antigravity_egress(
        self, filename: str, cooldown_seconds: int = 300
    ) -> Dict[str, Any]:
        """Detach one account's exit, covering both group nodes and fixed IPs.

        ``invalidate_antigravity_proxy_binding`` refuses when the account pins a
        ``fixed_proxy_ip``; quarantined TOS accounts use exactly that mode, so
        their node binding survived the first backfill. This clears the node,
        the fixed IP and the observed egress in one transaction and cools the
        released node briefly.
        """
        self._ensure_initialized()
        filename = os.path.basename(filename)
        now = time.time()
        cooldown_until = now + max(int(cooldown_seconds), 0)
        result: Dict[str, Any] = {"node_id": None, "fixed_proxy_ip": "", "detached": False}
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT bound_proxy_node_id, fixed_proxy_ip FROM antigravity_credentials
                   WHERE filename = ?""",
                (filename,),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                await db.rollback()
                return result
            node_id, fixed_ip = row[0], row[1] or ""
            result["node_id"] = int(node_id) if node_id else None
            result["fixed_proxy_ip"] = fixed_ip
            if node_id:
                await db.execute(
                    """UPDATE proxy_group_nodes
                       SET failure_count = failure_count + 1,
                           cooldown_until = ?, updated_at = ?
                       WHERE id = ?""",
                    (cooldown_until, now, int(node_id)),
                )
            await db.execute(
                """UPDATE antigravity_credentials
                   SET bound_proxy_node_id = NULL, fixed_proxy_ip = NULL,
                       proxy_bound_at = ?, updated_at = ?
                   WHERE filename = ?""",
                (now, now, filename),
            )
            await db.execute(
                """UPDATE antigravity_account_health
                   SET egress_ip = NULL, egress_country = NULL,
                       binding_status = 'quarantined', updated_at = ?
                   WHERE credential_name = ?""",
                (now, filename),
            )
            await db.commit()
        result["detached"] = bool(node_id or fixed_ip)
        return result

    async def reserve_antigravity_egress(
        self,
        credential_name: str,
        egress_ip: str,
        reason: str = "account_deleted",
        *,
        expires_at: Optional[float] = None,
    ) -> float:
        """Reserve one exit IP so it is not reassigned before ``expires_at``.

        ``expires_at = now`` keeps the audit row but frees the IP immediately;
        that is the "direct release" path used for accounts whose TOS suspension
        predates the quarantine feature.
        """
        self._ensure_initialized()
        filename = os.path.basename(credential_name)
        now = time.time()
        deadline = now if expires_at is None else float(expires_at)
        async with sqlite_connect(self._db_path) as db:
            await db.execute(
                """INSERT INTO antigravity_egress_reservations
                       (credential_name, egress_ip, deleted_at, expires_at, reason)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(credential_name, egress_ip) DO UPDATE SET
                       deleted_at = excluded.deleted_at,
                       expires_at = excluded.expires_at,
                       reason = excluded.reason""",
                (filename, egress_ip, now, deadline, reason),
            )
            await db.commit()
        return deadline

    async def release_antigravity_egress_reservations(
        self,
        *,
        egress_ips: Optional[List[str]] = None,
        reasons: Optional[List[str]] = None,
        release_all: bool = False,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """End retention holds early so those exits become importable again.

        Same "direct release" semantics as ``reserve_antigravity_egress`` with
        ``expires_at = now``: the audit row stays, the hold stops applying. Only
        rows still inside their hold are touched, so a repeated call is a no-op
        and cannot rewrite history that already expired.

        Selection is deliberate: either explicit exits, explicit hold reasons,
        or the explicit ``release_all`` switch. No filters means nothing is
        released, never "everything".
        """
        self._ensure_initialized()
        # Whole seconds on purpose: hold readers compare against unixepoch(),
        # so a fractional release stamp would keep the row "held" for the rest
        # of that second.
        stamp = float(int(time.time() if now is None else now))
        clauses = ["expires_at > ?"]
        filters: List[str] = []
        params: List[Any] = []
        if not release_all:
            if egress_ips:
                filters.append(f"egress_ip IN ({','.join('?' for _ in egress_ips)})")
                params.extend(dict.fromkeys(egress_ips))
            if reasons:
                filters.append(f"reason IN ({','.join('?' for _ in reasons)})")
                params.extend(dict.fromkeys(reasons))
            if not filters:
                return []
            clauses.append("(" + " OR ".join(filters) + ")")
        where = " AND ".join(clauses)
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                f"""SELECT credential_name, egress_ip, reason, expires_at
                    FROM antigravity_egress_reservations WHERE {where}""",
                (stamp, *params),
            ) as cursor:
                rows = await cursor.fetchall()
            if not rows:
                await db.commit()
                return []
            await db.execute(
                f"""UPDATE antigravity_egress_reservations
                    SET expires_at = ?, reason = 'manual_release'
                    WHERE {where}""",
                (stamp, stamp, *params),
            )
            released = [
                {
                    "credential": name,
                    "egress_ip": ip,
                    "previous_reason": reason,
                    "previous_expires_at": expires_at,
                }
                for name, ip, reason, expires_at in rows
            ]
            event = {
                "event": "egress_reservation_release",
                "created_at": stamp,
                "count": len(released),
                "reason_filter": ",".join(dict.fromkeys(reasons or []))[:200],
                "egress_ips": ",".join(str(item["egress_ip"]) for item in released)[:1000],
                "release_all": bool(release_all),
            }
            await db.execute(
                "INSERT INTO credential_audit_events(created_at,event_json) VALUES (?,?)",
                (stamp, json.dumps(event)),
            )
            await db.commit()
        return released

    async def proxy_pool_overview(self) -> Dict[str, Any]:
        """Nodes + their bound account + active egress reservations, in one read."""
        self._ensure_initialized()
        now = time.time()
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute("""
                SELECT n.id, n.group_id, n.name, n.proxy_url, n.enabled,
                       n.failure_count, n.cooldown_until, n.expires_at,
                       c.filename, c.user_email
                FROM proxy_group_nodes n
                LEFT JOIN antigravity_credentials c ON c.bound_proxy_node_id = n.id
                ORDER BY n.group_id, n.id
            """) as cursor:
                node_rows = await cursor.fetchall()
            async with db.execute("""
                SELECT credential_name, egress_ip, expires_at, reason
                FROM antigravity_egress_reservations WHERE expires_at > ?
            """, (now,)) as cursor:
                reservation_rows = await cursor.fetchall()

        reservations: Dict[str, Dict[str, Any]] = {}
        for name, ip, expires_at, reason in reservation_rows:
            reservations[ip] = {
                "credential": name,
                "expires_at": expires_at,
                "reason": reason,
            }

        nodes: List[Dict[str, Any]] = []
        for (
            node_id, group_id, name, proxy_url, enabled,
            failure_count, cooldown_until, expires_at, filename, email,
        ) in node_rows:
            host = ""
            if proxy_url:
                tail = proxy_url.rsplit("@", 1)[-1]
                host = tail.split(":", 1)[0] if ":" in tail else tail
            if expires_at is not None and float(expires_at) < now:
                state = "expired"
            elif float(cooldown_until or 0) > now:
                state = "cooling"
            elif filename:
                state = "bound"
            elif host and host in reservations:
                state = "reserved"
            else:
                state = "free"
            nodes.append(
                {
                    "id": node_id,
                    "group_id": group_id,
                    "name": name,
                    "egress_ip": host,
                    "enabled": bool(enabled),
                    "failure_count": int(failure_count or 0),
                    "cooldown_until": float(cooldown_until or 0),
                    "expires_at": float(expires_at) if expires_at is not None else None,
                    "credential": filename or "",
                    "email": email or "",
                    "state": state,
                    "reservation": reservations.get(host),
                }
            )
        return {
            "now": now,
            "nodes": nodes,
            "reservations": reservations,
            "counts": {
                state: len([n for n in nodes if n["state"] == state])
                for state in ("bound", "free", "expired", "cooling", "reserved")
            },
            "total": len(nodes),
        }

    async def list_quarantine_accounts(
        self, limit: int = 500, *, usage_days: int = 7
    ) -> List[Dict[str, Any]]:
        """Disabled accounts that were taken out by a 403, with their exit state.

        `call_count` 是公平轮转的分发计数：新号导入时会被追平到
        `池前沿 - FAIR_ROUTING_CATCHUP_WINDOW`，所以它对「这个号到底用了多少」
        没有解释力（同一个批次导入的号拿到的值完全相同）。
        真正可读的用量口径取 ``billing_daily`` 的近 `usage_days` 天聚合，
        随行返回 `calls_7d` / `tokens_7d`；调用方不要再拿 call_count 当用量看。
        """
        self._ensure_initialized()
        # 用量取 billing_daily（按 日 × 账号 × 模型 预聚合，几千行）；直查
        # call_records 近 7 天要扫 38 万行（生产实测 340ms+），面板每次打开都付
        # 这个代价不值得。两条写入路径实测差异 <0.1%，见
        # reports/tos-403-vs-callcount-2026-12-01.md。
        usage_cutoff = (
            datetime.now(ZoneInfo("Asia/Shanghai")).date()
            - timedelta(days=max(int(usage_days), 1) - 1)
        ).isoformat()
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute("""
                SELECT a.filename, a.user_email, a.error_codes, a.call_count,
                       a.created_at, a.updated_at,
                       COALESCE(h.last_403_category, '') AS category,
                       h.last_403_at, COALESCE(h.egress_ip, '') AS egress_ip,
                       COALESCE(h.binding_status, '') AS binding_status,
                       a.bound_proxy_node_id, h.first_403_at
                FROM antigravity_credentials a
                LEFT JOIN antigravity_account_health h ON h.credential_name = a.filename
                WHERE a.disabled <> 0
                  AND (
                        COALESCE(h.last_403_category, '') <> ''
                     OR COALESCE(a.error_codes, '') LIKE '%403%'
                  )
                ORDER BY COALESCE(h.last_403_at, a.updated_at) DESC
                LIMIT ?
            """, (int(limit),)) as cursor:
                rows = await cursor.fetchall()
            async with db.execute("""
                SELECT egress_ip, expires_at, reason FROM antigravity_egress_reservations
            """) as cursor:
                res_rows = await cursor.fetchall()
            async with db.execute("""
                SELECT credential_name,
                       COALESCE(SUM(success_count + failed_count), 0),
                       COALESCE(SUM(total_tokens), 0)
                FROM billing_daily
                WHERE billing_date >= ?
                GROUP BY credential_name
            """, (usage_cutoff,)) as cursor:
                usage_rows = await cursor.fetchall()
        res = {
            ip: {"expires_at": float(exp or 0), "reason": reason}
            for ip, exp, reason in res_rows
        }
        usage = {
            name: (int(calls or 0), int(tokens or 0))
            for name, calls, tokens in usage_rows
        }
        items = []
        for (
            filename, email, codes, calls, created_at, updated_at,
            category, last_403_at, egress_ip, binding_status, node_id, first_403_at,
        ) in rows:
            reservation = res.get(egress_ip or "")
            used_calls, used_tokens = usage.get(filename, (0, 0))
            items.append(
                {
                    "credential": filename,
                    "email": email or "",
                    "error_codes": codes or "",
                    # 轮转计数（含导入时的池前沿追平），不是用量。
                    "call_count": int(calls or 0),
                    "calls_7d": used_calls,
                    "tokens_7d": used_tokens,
                    "usage_days": int(usage_days),
                    "created_at": float(created_at or 0),
                    "disabled_at": float(updated_at or 0),
                    "category": category,
                    "last_403_at": float(last_403_at or 0),
                    "egress_ip": egress_ip or "",
                    "binding_status": binding_status or "",
                    # 隔离动作是否真的解绑了出口（无保留记录也算已释放）。
                    "binding_released": (binding_status or "") == "quarantined" and not node_id,
                    # 停用时间优先取首次 403；历史数据没有该字段时退回最近一次 403。
                    "stopped_at": float(first_403_at or last_403_at or updated_at or 0),
                    "first_403_at": float(first_403_at or 0),
                    "reservation": reservation,
                }
            )
        return items

    async def antigravity_ban_age_samples(self, limit: int = 5000) -> Dict[str, Any]:
        """「养号后多久封号」的样本：导入时间、首次 403 时刻，以及是否养过号。

        口径是账号生命周期而不是当前隔离池——已复检解禁、已恢复轮转的账号
        仍然计入，否则直方图会随复检结果漂移，看不出真实的寿命分布。

        `warmed` 用来把「养过号」和「没养号」分成两组对照：判定看**是否真的走过
        阶梯**（升过档或有过本档成功），而不是「有没有 warmup 行/状态是否离开 off」——
        2026-12-01 起新号导入即强制登记 L0，按后者判会让所有号都算养过号，
        对照组直接消失。中途 cancel 但已经升过档的仍算养过号，因为它确实吃了养号期。
        同时回报缺 `first_403_at` 的 403 历史账号数，供面板标注覆盖率。
        """
        self._ensure_initialized()
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute("""
                SELECT a.created_at, h.first_403_at,
                       CASE WHEN w.credential_name IS NULL THEN 0 ELSE 1 END
                FROM antigravity_credentials a
                JOIN antigravity_account_health h ON h.credential_name = a.filename
                LEFT JOIN antigravity_warmup_accounts w
                       ON w.credential_name = a.filename
                      AND (
                            w.level > 0
                         OR w.success_count > 0
                      )
                WHERE COALESCE(h.first_403_at, 0) > 0
                ORDER BY h.first_403_at DESC
                LIMIT ?
            """, (int(limit),)) as cursor:
                rows = await cursor.fetchall()
            async with db.execute("""
                SELECT COUNT(*),
                       COALESCE(SUM(CASE WHEN w.credential_name IS NULL THEN 0 ELSE 1 END), 0)
                FROM antigravity_credentials a
                LEFT JOIN antigravity_account_health h ON h.credential_name = a.filename
                LEFT JOIN antigravity_warmup_accounts w
                       ON w.credential_name = a.filename
                      AND (
                            w.level > 0
                         OR w.success_count > 0
                      )
                WHERE COALESCE(h.first_403_at, 0) <= 0
                  AND (
                        COALESCE(h.last_403_at, 0) > 0
                     OR COALESCE(a.error_codes, '') LIKE '%403%'
                  )
            """) as cursor:
                missing_row = await cursor.fetchone()
        missing_total, missing_warmed = missing_row or (0, 0)
        return {
            "samples": [
                {
                    "created_at": float(created_at or 0),
                    "first_403_at": float(banned_at or 0),
                    "warmed": bool(warmed),
                }
                for created_at, banned_at, warmed in rows
            ],
            "missing": int(missing_total or 0),
            "missing_warmed": int(missing_warmed or 0),
        }

    async def account_timeline(self, filename: str, limit: int = 50) -> List[Dict[str, Any]]:
        """Merge the durable timestamps we have for one account into event rows."""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        events: List[Dict[str, Any]] = []
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute("""
                SELECT a.created_at, a.updated_at, a.disabled, a.error_codes, a.call_count,
                       COALESCE(h.last_403_category, ''), h.last_403_at,
                       COALESCE(h.egress_ip, ''), COALESCE(h.binding_status, ''),
                       w.status, w.level, w.created_at
                FROM antigravity_credentials a
                LEFT JOIN antigravity_account_health h ON h.credential_name = a.filename
                LEFT JOIN antigravity_warmup_accounts w ON w.credential_name = a.filename
                WHERE a.filename = ?
            """, (filename,)) as cursor:
                row = await cursor.fetchone()
            async with db.execute("""
                SELECT min(created_at), max(created_at), count(*)
                FROM call_records WHERE credential_name = ?
            """, (filename,)) as cursor:
                calls = await cursor.fetchone()
            async with db.execute("""
                SELECT deleted_at, expires_at, reason FROM antigravity_egress_reservations
                WHERE credential_name = ? ORDER BY deleted_at DESC LIMIT 3
            """, (filename,)) as cursor:
                reservations = await cursor.fetchall()
        if not row:
            return events
        (
            created_at, updated_at, disabled, codes, call_count,
            category, last_403_at, egress_ip, binding_status,
            warmup_status, warmup_level, warmup_created_at,
        ) = row
        if created_at:
            events.append({"at": float(created_at), "kind": "imported", "title": "导入账号"})
        if warmup_created_at:
            events.append(
                {
                    "at": float(warmup_created_at),
                    "kind": "warmup",
                    "title": f"进入养号（{warmup_status or '-'} L{warmup_level or 0}）",
                }
            )
        if calls and calls[0]:
            events.append(
                {
                    "at": float(calls[0]),
                    "kind": "first_call",
                    "title": "首次调用",
                    "detail": f"累计 {int(calls[2] or 0)} 次",
                }
            )
        if last_403_at:
            events.append(
                {
                    "at": float(last_403_at),
                    "kind": "403",
                    "title": f"403 · {category or 'unknown'}",
                    "detail": egress_ip or "",
                }
            )
        for deleted_at, expires_at, reason in reservations:
            events.append(
                {
                    "at": float(deleted_at or 0),
                    "kind": "released",
                    "title": f"释放出口（{(reason or 'unknown')}）",
                    "detail": f"保留至 {time.strftime('%m-%d %H:%M', time.localtime(float(expires_at or 0)))}"
                    if expires_at
                    else "",
                }
            )
        if disabled:
            events.append(
                {
                    "at": float(updated_at or 0),
                    "kind": "disabled",
                    "title": f"停用（{binding_status or 'binding unknown'}）",
                    "detail": codes or "",
                }
            )
        events.sort(key=lambda e: e["at"])
        return events[-limit:]

    async def list_disabled_tos_credentials(
        self, limit: int = 1000
    ) -> List[Dict[str, Any]]:
        """Disabled accounts whose deny is account-level (TOS), for quarantine backfill."""
        self._ensure_initialized()
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute("""
                SELECT a.filename,
                       COALESCE(h.egress_ip, '') AS egress_ip,
                       COALESCE(h.last_403_category, '') AS category
                FROM antigravity_credentials a
                LEFT JOIN antigravity_account_health h ON h.credential_name = a.filename
                WHERE a.disabled <> 0
                  AND (
                        COALESCE(h.last_403_category, '') = 'account_forbidden'
                     OR COALESCE(a.error_codes, '') LIKE '%403%'
                  )
                ORDER BY a.updated_at ASC, a.filename
                LIMIT ?
            """, (int(limit),)) as cursor:
                rows = await cursor.fetchall()
        return [
            {"filename": row[0], "egress_ip": row[1], "category": row[2]}
            for row in rows
        ]

    async def disabled_token_refresh_candidates(
        self, limit: int = 200, *, exclude_quarantined: bool = True
    ) -> List[str]:
        """Disabled accounts that are still worth refreshing a token for.

        Only recoverable disable reasons qualify: TOS/401 (account-level denial)
        and quarantined rows are excluded — their refresh token cannot recover
        the account, and each attempt would just add another rejected request.
        """
        self._ensure_initialized()
        quarantine_clause = (
            "AND COALESCE(h.binding_status, '') <> 'quarantined'"
            if exclude_quarantined
            else ""
        )
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(f"""
                SELECT a.filename FROM antigravity_credentials a
                LEFT JOIN antigravity_account_health h ON h.credential_name = a.filename
                WHERE a.disabled <> 0
                  AND COALESCE(h.last_403_category, '') NOT IN
                      ('account_forbidden', 'validation_required', 'auth_invalid')
                  AND COALESCE(a.error_codes, '') NOT LIKE '%403%'
                  AND COALESCE(a.error_codes, '') NOT LIKE '%401%'
                  AND NOT EXISTS (SELECT 1 FROM antigravity_warmup_accounts w
                      WHERE w.credential_name = a.filename
                        AND w.status IN ('paused', 'account_forbidden'))
                  {quarantine_clause}
                ORDER BY a.updated_at ASC, a.filename LIMIT ?
            """, (int(limit),)) as cursor:
                return [row[0] for row in await cursor.fetchall()]

    async def invalidate_antigravity_proxy_binding(
        self, filename: str, cooldown_seconds: int = 300, *, require_replacement: bool = False
    ) -> bool:
        """Release one group binding and briefly cool its failed node."""
        self._ensure_initialized()
        filename = os.path.basename(filename)
        now = time.time()
        cooldown_until = now + max(int(cooldown_seconds), 0)
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT proxy_mode, bound_proxy_node_id, proxy_group_id, fixed_proxy_ip
                   FROM antigravity_credentials WHERE filename = ?""",
                (filename,),
            ) as cursor:
                row = await cursor.fetchone()
            if not row or row[0] != "group" or not row[1] or row[3]:
                await db.rollback()
                return False
            node_id = int(row[1])
            await db.execute(
                """UPDATE proxy_group_nodes
                   SET failure_count = failure_count + 1,
                       cooldown_until = ?, updated_at = ?
                   WHERE id = ?""",
                (cooldown_until, now, node_id),
            )
            replacement = None
            if require_replacement:
                replacement = await self._select_proxy_group_node(
                    db, int(row[2]), commit=False, credential_name=filename
                )
                if not replacement or replacement["id"] == node_id:
                    # Includes the old node cooldown and group cursor: leave all intact.
                    await db.rollback()
                    return False
            await db.execute(
                """UPDATE antigravity_credentials
                   SET bound_proxy_node_id = ?, proxy_bound_at = ?, updated_at = ?
                   WHERE filename = ?""",
                (replacement["id"] if replacement else None, now, now, filename),
            )
            await db.execute(
                """UPDATE antigravity_account_health
                   SET egress_ip = NULL, egress_country = NULL,
                       binding_status = 'unchecked',
                       eligibility_status = 'unchecked',
                       eligibility_reason = NULL,
                       eligibility_checked_at = NULL,
                       updated_at = ?
                   WHERE credential_name = ?""",
                (now, filename),
            )
            await db.commit()
        return True

    async def create_proxy_group(
        self,
        name: str,
        description: str = "",
        strategy: str = "round_robin",
        enabled: bool = True,
        exclusive_assignment: bool = True,
    ) -> Dict[str, Any]:
        """Create a proxy group and return its public shape."""
        self._ensure_initialized()
        name = str(name or "").strip()
        if not name:
            raise ValueError("代理组名称不能为空")
        if strategy not in {"round_robin", "random", "failover"}:
            raise ValueError("代理组策略必须是 round_robin、random 或 failover")
        async with sqlite_connect(self._db_path) as db:
            try:
                cursor = await db.execute(
                    """INSERT INTO proxy_groups(
                           name, description, strategy, enabled, exclusive_assignment
                       ) VALUES (?, ?, ?, ?, ?)""" + ("" if self.main_mysql else " RETURNING id"),
                    (
                        name,
                        str(description or "").strip(),
                        strategy,
                        int(bool(enabled)),
                        int(bool(exclusive_assignment)),
                    ),
                )
            except Exception as exc:
                if "UNIQUE" in str(exc).upper() or (self.main_mysql and exc.args[:1] == (1062,)):
                    raise ValueError("代理组名称已存在") from exc
                raise
            group_id = cursor.lastrowid if self.main_mysql else (await cursor.fetchone())[0]
            await db.commit()
        return await self.get_proxy_group(int(group_id))

    async def _proxy_expiry_summary(self, db: aiosqlite.Connection, group_id: int) -> Dict[str, int]:
        """Count known expiries and whether expiring bindings have enough spares."""
        now = time.time()
        cutoff = now + PROXY_EXPIRY_LEAD_SECONDS
        async with db.execute(
            """SELECT
                   COUNT(CASE WHEN n.expires_at IS NOT NULL THEN 1 END),
                   COUNT(CASE WHEN n.enabled = 1 AND n.expires_at > ? AND n.expires_at <= ? THEN 1 END),
                   COUNT(CASE WHEN n.enabled = 1 AND n.expires_at <= ? THEN 1 END),
                   COUNT(CASE WHEN n.enabled = 1 AND n.expires_at > ?
                     AND (n.cooldown_until IS NULL OR n.cooldown_until <= ?)
                     AND (g.exclusive_assignment = 0 OR NOT EXISTS (
                         SELECT 1 FROM antigravity_credentials a WHERE a.bound_proxy_node_id = n.id
                     )) THEN 1 END)
               FROM proxy_group_nodes n JOIN proxy_groups g ON g.id = n.group_id
               WHERE n.group_id = ?""",
            (now, cutoff, now, cutoff, now, group_id),
        ) as cursor:
            known, expiring, expired, spares = await cursor.fetchone()
        async with db.execute(
            """SELECT COUNT(*), COALESCE(MAX(g.exclusive_assignment), 0)
               FROM antigravity_credentials a
               JOIN proxy_group_nodes n ON n.id = a.bound_proxy_node_id
               JOIN proxy_groups g ON g.id = a.proxy_group_id
               WHERE a.proxy_mode = 'group' AND a.proxy_group_id = ? AND n.expires_at <= ?""",
            (group_id, cutoff),
        ) as cursor:
            due, exclusive = await cursor.fetchone()
        shortage = max(due - spares, 0) if exclusive else (due if not spares else 0)
        return {
            "expiry_known_node_count": known,
            "expiring_node_count": expiring,
            "expired_node_count": expired,
            "expiry_replacement_shortage": shortage,
        }

    async def get_proxy_group(self, group_id: int) -> Dict[str, Any]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                """SELECT id, name, description, strategy, enabled,
                          exclusive_assignment, cursor, created_at, updated_at
                   FROM proxy_groups WHERE id = ?""",
                (int(group_id),),
            ) as cursor:
                row = await cursor.fetchone()
            if not row:
                raise ValueError("代理组不存在")
            async with db.execute(
                """SELECT id, name, proxy_url, enabled, failure_count,
                          cooldown_until, last_used_at, created_at, updated_at, expires_at
                   FROM proxy_group_nodes WHERE group_id = ? ORDER BY id""",
                (int(group_id),),
            ) as cursor:
                nodes = await cursor.fetchall()
            async with db.execute(
                "SELECT COUNT(*) FROM antigravity_credentials WHERE proxy_mode = 'group' AND proxy_group_id = ?",
                (int(group_id),),
            ) as cursor:
                assigned_count = (await cursor.fetchone())[0]
            expiry_summary = await self._proxy_expiry_summary(db, int(group_id))
        node_count = len(nodes)
        now = time.time()
        enabled_node_count = sum(1 for node in nodes if node[3] and (node[9] is None or node[9] > now))
        return {
            **expiry_summary,
            "id": row[0],
            "name": row[1],
            "description": row[2],
            "strategy": row[3],
            "enabled": bool(row[4]),
            "exclusive_assignment": bool(row[5]),
            "cursor": row[6],
            "created_at": row[7],
            "updated_at": row[8],
            "assigned_account_count": assigned_count,
            "node_count": node_count,
            "enabled_node_count": enabled_node_count,
            "nodes": [
                {
                    "id": node[0],
                    "name": node[1],
                    "proxy_url": node[2],
                    "enabled": bool(node[3]),
                    "failure_count": node[4],
                    "cooldown_until": node[5],
                    "last_used_at": node[6],
                    "created_at": node[7],
                    "updated_at": node[8],
                    "expires_at": node[9],
                }
                for node in nodes
            ],
        }

    async def list_proxy_groups(self) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                """SELECT g.id, g.name, g.description, g.strategy, g.enabled,
                          g.exclusive_assignment, g.cursor, g.created_at, g.updated_at,
                          COUNT(n.id) AS node_count,
                          COALESCE(SUM(CASE WHEN n.enabled = 1 AND (n.expires_at IS NULL OR n.expires_at > unixepoch()) THEN 1 ELSE 0 END), 0) AS enabled_node_count,
                          (SELECT COUNT(*) FROM antigravity_credentials a
                           WHERE a.proxy_mode = 'group' AND a.proxy_group_id = g.id) AS assigned_account_count
                   FROM proxy_groups g
                   LEFT JOIN proxy_group_nodes n ON n.group_id = g.id
                   GROUP BY g.id
                   ORDER BY g.name, g.id
                   LIMIT 100"""
            ) as cursor:
                rows = await cursor.fetchall()
            groups: List[Dict[str, Any]] = []
            for row in rows:
                expiry_summary = await self._proxy_expiry_summary(db, row[0])
                async with db.execute(
                    """SELECT id, name, proxy_url, enabled, failure_count,
                              cooldown_until, last_used_at, created_at, updated_at, expires_at
                       FROM proxy_group_nodes WHERE group_id = ? ORDER BY id LIMIT 3""",
                    (row[0],),
                ) as cursor:
                    node_rows = await cursor.fetchall()
                groups.append(
                    {
                        **expiry_summary,
                        "id": row[0],
                        "name": row[1],
                        "description": row[2],
                        "strategy": row[3],
                        "enabled": bool(row[4]),
                        "exclusive_assignment": bool(row[5]),
                        "cursor": row[6],
                        "created_at": row[7],
                        "updated_at": row[8],
                        "node_count": row[9],
                        "enabled_node_count": row[10],
                        "assigned_account_count": row[11],
                        "nodes": [
                            {
                                "id": node[0],
                                "name": node[1],
                                "proxy_url": node[2],
                                "enabled": bool(node[3]),
                                "failure_count": node[4],
                                "cooldown_until": node[5],
                                "last_used_at": node[6],
                                "created_at": node[7],
                                "updated_at": node[8],
                                "expires_at": node[9],
                            }
                            for node in node_rows
                        ],
                    }
                )
        return groups

    async def update_proxy_group(self, group_id: int, **updates: Any) -> Dict[str, Any]:
        self._ensure_initialized()
        allowed = {"name", "description", "strategy", "enabled", "exclusive_assignment"}
        values = {key: value for key, value in updates.items() if key in allowed and value is not None}
        if not values:
            return await self.get_proxy_group(group_id)
        if "name" in values:
            values["name"] = str(values["name"]).strip()
            if not values["name"]:
                raise ValueError("代理组名称不能为空")
        if "strategy" in values and values["strategy"] not in {"round_robin", "random", "failover"}:
            raise ValueError("代理组策略必须是 round_robin、random 或 failover")
        if "enabled" in values:
            values["enabled"] = int(bool(values["enabled"]))
        if "exclusive_assignment" in values:
            values["exclusive_assignment"] = int(bool(values["exclusive_assignment"]))
        values["updated_at"] = time.time()
        assignments = ", ".join(f"{key} = ?" for key in values)
        params = list(values.values()) + [int(group_id)]
        async with sqlite_connect(self._db_path) as db:
            if values.get("exclusive_assignment"):
                async with db.execute(
                    """SELECT bound_proxy_node_id FROM antigravity_credentials
                       WHERE proxy_group_id = ? AND bound_proxy_node_id IS NOT NULL
                       GROUP BY bound_proxy_node_id HAVING COUNT(*) > 1 LIMIT 1""",
                    (int(group_id),),
                ) as cursor:
                    if await cursor.fetchone():
                        raise ValueError("代理组已有共享节点绑定，请先解除重复绑定再启用独占")
            try:
                result = await db.execute(
                    f"UPDATE proxy_groups SET {assignments} WHERE id = ?", params
                )
            except Exception as exc:
                if "UNIQUE" in str(exc).upper() or (self.main_mysql and exc.args[:1] == (1062,)):
                    raise ValueError("代理组名称已存在") from exc
                raise
            if result.rowcount == 0:
                raise ValueError("代理组不存在")
            await db.commit()
        return await self.get_proxy_group(group_id)

    async def delete_proxy_group(self, group_id: int) -> bool:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM antigravity_credentials WHERE proxy_mode = 'group' AND proxy_group_id = ?",
                (int(group_id),),
            ) as cursor:
                assigned_count = (await cursor.fetchone())[0]
            if assigned_count:
                raise ValueError("代理组仍被 Antigravity 账号使用，请先批量切换账号代理")
            # foreign_keys is a per-connection SQLite setting. Delete nodes
            # explicitly so this remains correct even on connections where the
            # pragma was not enabled.
            await db.execute(
                "DELETE FROM proxy_group_nodes WHERE group_id = ?", (int(group_id),)
            )
            result = await db.execute("DELETE FROM proxy_groups WHERE id = ?", (int(group_id),))
            await db.commit()
        return result.rowcount > 0

    async def import_proxy_group_nodes(
        self, group_id: int, nodes: List[Dict[str, str]], replace: bool = False
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        if not nodes:
            raise ValueError("至少提供一个代理节点")
        async with sqlite_connect(self._db_path) as db:
            if replace:
                await db.execute("BEGIN IMMEDIATE")
            async with db.execute("SELECT id FROM proxy_groups WHERE id = ?", (int(group_id),)) as cursor:
                if not await cursor.fetchone():
                    raise ValueError("代理组不存在")
            if replace:
                async with db.execute(
                    """SELECT n.proxy_url FROM proxy_group_nodes n
                       JOIN antigravity_credentials a ON a.bound_proxy_node_id = n.id
                       WHERE n.group_id = ? AND a.fixed_proxy_ip IS NOT NULL""",
                    (int(group_id),),
                ) as cursor:
                    fixed_urls = {row[0] for row in await cursor.fetchall()}
                if not fixed_urls.issubset({node["proxy_url"] for node in nodes}):
                    raise ValueError("不能移除仍有账号固定绑定的节点")
                # 替换导入会重建普通节点，先在同一事务内清理引用和健康状态。
                removable_nodes = """
                    SELECT id FROM proxy_group_nodes
                    WHERE group_id = ? AND id NOT IN (
                        SELECT bound_proxy_node_id FROM antigravity_credentials
                        WHERE fixed_proxy_ip IS NOT NULL AND bound_proxy_node_id IS NOT NULL
                    )
                """
                group_params = (int(group_id),)
                if self.main_mysql:
                    # Prevent MySQL from merging the source into the mutated target.
                    removable_nodes = f"SELECT id FROM ({removable_nodes} LIMIT 18446744073709551615) AS removable"

                await db.execute(
                    f"""UPDATE antigravity_account_health
                        SET egress_ip = NULL, egress_country = NULL,
                            binding_status = 'unchecked', eligibility_status = 'unchecked',
                            eligibility_reason = NULL, eligibility_checked_at = NULL,
                            updated_at = unixepoch()
                        WHERE credential_name IN (
                            SELECT filename FROM antigravity_credentials
                            WHERE bound_proxy_node_id IN ({removable_nodes})
                        )""",
                    group_params,
                )
                await db.execute(
                    f"""UPDATE antigravity_credentials
                        SET bound_proxy_node_id = NULL, updated_at = unixepoch()
                        WHERE bound_proxy_node_id IN ({removable_nodes})""",
                    group_params,
                )
                await db.execute(
                    f"DELETE FROM proxy_group_nodes WHERE id IN ({removable_nodes})",
                    group_params,
                )
            imported_count = 0
            updated_count = 0
            for node in nodes:
                proxy_url = node["proxy_url"]
                name = str(node.get("name") or "").strip()
                async with db.execute(
                    "SELECT id FROM proxy_group_nodes WHERE group_id = ? AND proxy_url = ?",
                    (int(group_id), proxy_url),
                ) as cursor:
                    existing = await cursor.fetchone()
                if existing:
                    await db.execute(
                        """UPDATE proxy_group_nodes SET name = ?, enabled = 1,
                           expires_at = COALESCE(?, expires_at),
                           updated_at = unixepoch() WHERE id = ?""",
                        (name, node.get("expires_at"), existing[0]),
                    )
                    updated_count += 1
                else:
                    await db.execute(
                        """INSERT INTO proxy_group_nodes(group_id, name, proxy_url, expires_at)
                           VALUES (?, ?, ?, ?)""",
                        (int(group_id), name, proxy_url, node.get("expires_at")),
                    )
                    imported_count += 1
            await db.execute("UPDATE proxy_groups SET updated_at = unixepoch() WHERE id = ?", (int(group_id),))
            await db.commit()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                "SELECT COUNT(*) FROM proxy_group_nodes WHERE group_id = ?", (int(group_id),)
            ) as cursor:
                node_count = (await cursor.fetchone())[0]
        return {
            "group_id": int(group_id),
            "imported_count": imported_count,
            "updated_count": updated_count,
            "node_count": node_count,
        }

    async def select_proxy_group_node(
        self, group_id: int, advance: bool = True
    ) -> Optional[Dict[str, Any]]:
        """按组的切换策略挑选一个可用节点（供导入等无账号场景使用）。"""
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            return await self._select_proxy_group_node(
                db, int(group_id), advance=advance, commit=True
            )

    _FREE_IMPORT_NODES = """
        FROM proxy_group_nodes n
        JOIN proxy_groups g ON g.id = n.group_id
        WHERE g.enabled = 1 AND n.enabled = 1
          AND (n.cooldown_until IS NULL OR n.cooldown_until <= unixepoch())
          AND (n.expires_at IS NULL OR n.expires_at > unixepoch())
          AND NOT EXISTS (
              SELECT 1 FROM antigravity_credentials a
              LEFT JOIN proxy_group_nodes bound ON bound.id = a.bound_proxy_node_id
              WHERE bound.proxy_url = n.proxy_url
                 OR (a.proxy_mode = 'custom' AND a.proxy_url = n.proxy_url)
          )
          AND NOT EXISTS (
              SELECT 1 FROM antigravity_proxy_import_leases lease
              JOIN proxy_group_nodes reserved ON reserved.id = lease.node_id
              WHERE reserved.proxy_url = n.proxy_url AND lease.expires_at > unixepoch()
          )
    """

    @staticmethod
    def _proxy_node_host(proxy_url: str) -> str:
        try:
            return (urlsplit(str(proxy_url)).hostname or "").strip().lower()
        except ValueError:
            return ""

    @staticmethod
    async def _proxy_import_reservation_holds(db) -> set:
        async with db.execute(
            "SELECT egress_ip FROM antigravity_egress_reservations WHERE expires_at > unixepoch()"
        ) as cursor:
            held = {(row[0] or "").strip().lower() for row in await cursor.fetchall()}
        held.discard("")
        return held

    async def list_free_proxy_import_nodes(self, group_id: int) -> List[Tuple[int, str]]:
        """Return importable nodes, skipping exits still held by deleted accounts.

        A deleted account keeps its last observed public exit for seven days
        (`antigravity_egress_reservations`). `reserve_proxy_import_node` rejects
        those nodes anyway, so probing them only burns the import budget (one
        probe per MIN_INTERVAL) and made large pools look like "no free exit".
        The node host is what the proxy dials; for PX6 individual proxies it is
        the public exit itself, so a host match is treated as held.
        """
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            held = await self._proxy_import_reservation_holds(db)
            async with db.execute(
                f"""SELECT n.id, n.proxy_url {self._FREE_IMPORT_NODES}
                    AND n.group_id = ? ORDER BY RANDOM()""",
                (group_id,),
            ) as cursor:
                nodes = await cursor.fetchall()
        if not held:
            return nodes
        return [
            (node_id, proxy_url) for node_id, proxy_url in nodes
            if self._proxy_node_host(proxy_url) not in held
        ]

    async def count_proxy_import_nodes_held_by_reservations(self, group_id: int) -> int:
        """Count importable nodes whose exit is still inside a deletion hold."""
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            held = await self._proxy_import_reservation_holds(db)
            if not held:
                return 0
            async with db.execute(
                f"""SELECT n.proxy_url {self._FREE_IMPORT_NODES}
                    AND n.group_id = ?""",
                (group_id,),
            ) as cursor:
                urls = [row[0] for row in await cursor.fetchall()]
        return sum(1 for url in urls if self._proxy_node_host(url) in held)

    async def reserve_proxy_import_node(
        self, group_id: int, node_id: int, proxy_url: str, egress_ip: str, lease_id: str,
    ) -> bool:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                f"""SELECT 1 {self._FREE_IMPORT_NODES}
                    AND n.group_id = ? AND n.id = ? AND n.proxy_url = ?""",
                (group_id, node_id, proxy_url),
            ) as cursor:
                if not await cursor.fetchone():
                    return False
            if await self._egress_ip_in_use(db, egress_ip, ""):
                return False
            await db.execute("DELETE FROM antigravity_proxy_import_leases WHERE expires_at <= unixepoch()")
            await db.execute(
                """INSERT INTO antigravity_proxy_import_leases (lease_id, node_id, egress_ip, expires_at)
                   VALUES (?, ?, ?, unixepoch() + 180)""",
                (lease_id, node_id, egress_ip),
            )
            await db.commit()
            return True

    async def release_proxy_import_node(self, lease_id: str) -> None:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute("DELETE FROM antigravity_proxy_import_leases WHERE lease_id = ?", (lease_id,))
            await db.commit()

    async def _apply_import_network(
        self, db: aiosqlite.Connection, filename: str, network: Dict[str, str],
    ) -> Optional[str]:
        lease_id = network.get("lease_id")
        if not lease_id:
            proxy_url = network.get("proxy_url")
            await db.execute(
                """UPDATE antigravity_credentials SET proxy_mode = ?, proxy_url = ?, user_email = ?
                   WHERE filename = ?""",
                ("custom" if proxy_url else "inherit", proxy_url, network.get("email"), filename),
            )
            return None

        async with db.execute(
            """SELECT n.group_id, n.id, lease.egress_ip
               FROM antigravity_proxy_import_leases lease
               JOIN proxy_group_nodes n ON n.id = lease.node_id
               JOIN proxy_groups g ON g.id = n.group_id
               WHERE lease.lease_id = ? AND lease.expires_at > unixepoch()
                 AND n.enabled = 1 AND g.enabled = 1
                 AND (n.expires_at IS NULL OR n.expires_at > unixepoch())
                 AND (n.cooldown_until IS NULL OR n.cooldown_until <= unixepoch())""",
            (lease_id,),
        ) as cursor:
            binding = await cursor.fetchone()
        if not binding:
            raise ValueError("出口预留已失效")
        group_id, node_id, egress_ip = binding
        if await self._egress_ip_in_use(db, egress_ip, filename, exclude_lease=lease_id):
            raise ValueError("出口 IP 已被分配")
        await db.execute(
            """UPDATE antigravity_credentials
               SET proxy_mode = 'group', proxy_group_id = ?, bound_proxy_node_id = ?,
                   fixed_proxy_ip = ?, proxy_bound_at = unixepoch(), user_email = ?
               WHERE filename = ?""",
            (group_id, node_id, egress_ip, network.get("email"), filename),
        )
        await db.execute(
            """INSERT INTO antigravity_account_health (credential_name, egress_ip)
               VALUES (?, ?)""",
            (filename, egress_ip),
        )
        await db.execute("DELETE FROM antigravity_proxy_import_leases WHERE lease_id = ?", (lease_id,))
        return egress_ip

    async def _select_proxy_group_node(
        self, db: aiosqlite.Connection, group_id: int, advance: bool = True,
        commit: bool = True, credential_name: str = "",
        min_expires_at: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        current_time = time.time()
        async with db.execute(
            "SELECT strategy, enabled, exclusive_assignment, cursor FROM proxy_groups WHERE id = ?",
            (int(group_id),),
        ) as cursor:
            group = await cursor.fetchone()
        if not group or not group[1]:
            return None
        strategy, exclusive, group_cursor = group[0], bool(group[2]), group[3]
        occupied_sql = ""
        params: List[Any] = [int(group_id), current_time]
        expiry_sql = "AND (expires_at IS NULL OR expires_at > ?)"
        params.append(current_time)
        if min_expires_at is not None:
            expiry_sql = "AND expires_at > ?"
            params[-1] = min_expires_at
        if exclusive:
            occupied_sql = """AND NOT EXISTS (
                SELECT 1 FROM antigravity_credentials a
                WHERE a.bound_proxy_node_id = proxy_group_nodes.id
                  AND a.filename <> ?
            )"""
            params.append(credential_name)
        async with db.execute(
            f"""SELECT id, name, proxy_url, expires_at FROM proxy_group_nodes
               WHERE group_id = ? AND enabled = 1
                 AND (cooldown_until IS NULL OR cooldown_until <= ?)
                 AND NOT EXISTS (
                     SELECT 1 FROM antigravity_proxy_import_leases lease
                     JOIN proxy_group_nodes reserved ON reserved.id = lease.node_id
                     WHERE reserved.proxy_url = proxy_group_nodes.proxy_url
                       AND lease.expires_at > unixepoch()
                 )
                 AND NOT EXISTS (
                     SELECT 1 FROM antigravity_credentials a
                     JOIN proxy_group_nodes bound ON bound.id = a.bound_proxy_node_id
                     WHERE a.fixed_proxy_ip IS NOT NULL AND bound.proxy_url = proxy_group_nodes.proxy_url
                 )
                 {expiry_sql}
                 {occupied_sql}
               ORDER BY id""",
            params,
        ) as cursor:
            nodes = await cursor.fetchall()
        if not nodes:
            return None
        # A deleted account keeps its last observed exit for seven days
        # (`antigravity_egress_reservations`). Assigning that exit to another
        # account fails the IP-drift gate on its first health check, leaving the
        # account enabled yet never selected. The import path already skips
        # these exits; assignment must agree with the same rule.
        held_exits = await self._proxy_import_reservation_holds(db)
        if held_exits:
            nodes = [n for n in nodes if self._proxy_node_host(n[2]) not in held_exits]
            if not nodes:
                return None
        # Prefer nodes outside the expiry window for fresh/hard-failure bindings.
        preferred = [n for n in nodes if n[3] is None or n[3] > current_time + PROXY_EXPIRY_LEAD_SECONDS]
        nodes = preferred or nodes
        if strategy == "random":
            import random
            selected = random.choice(nodes)
        elif strategy == "failover":
            selected = nodes[0]
        else:
            selected = nodes[int(group_cursor or 0) % len(nodes)]
        if not selected:
            return None
        if advance and strategy == "round_robin":
            await db.execute(
                "UPDATE proxy_groups SET cursor = ?, updated_at = unixepoch() WHERE id = ?",
                ((int(group_cursor or 0) + 1) % len(nodes), int(group_id)),
            )
        if advance:
            await db.execute(
                "UPDATE proxy_group_nodes SET last_used_at = ?, updated_at = unixepoch() WHERE id = ?",
                (current_time, selected[0]),
            )
        if advance and commit:
            await db.commit()
        return {"id": selected[0], "name": selected[1], "proxy_url": selected[2], "expires_at": selected[3]}

    async def update_credential_network(
        self, filename: str, proxy_mode: str = "inherit", proxy_url: Optional[str] = None,
        mode: str = "antigravity", proxy_group_id: Optional[int] = None,
    ) -> bool:
        """更新账号级代理配置。"""
        self._ensure_initialized()
        if mode != "antigravity":
            raise ValueError("账号代理只适用于 antigravity")
        if proxy_mode not in {"inherit", "custom", "direct", "group"}:
            raise ValueError("proxy_mode 必须是 inherit、custom、direct 或 group")
        if proxy_mode == "custom" and not proxy_url:
            raise ValueError("custom 代理模式必须提供 proxy_url")
        if proxy_mode == "group":
            if not proxy_group_id:
                raise ValueError("group 代理模式必须提供 proxy_group_id")
            async with sqlite_connect(self._db_path) as db:
                async with db.execute("SELECT id FROM proxy_groups WHERE id = ?", (int(proxy_group_id),)) as cursor:
                    if not await cursor.fetchone():
                        raise ValueError("代理组不存在")
        if proxy_mode != "custom":
            proxy_url = None
        if proxy_mode != "group":
            proxy_group_id = None
        filename = os.path.basename(filename)
        async with sqlite_connect(self._db_path) as db:
            result = await db.execute(
                """UPDATE antigravity_credentials
                   SET proxy_mode = ?, proxy_url = ?, proxy_group_id = ?,
                       bound_proxy_node_id = NULL, fixed_proxy_ip = NULL, updated_at = unixepoch()
                   WHERE filename = ?""",
                (proxy_mode, proxy_url, proxy_group_id, filename),
            )
            await db.execute(
                """UPDATE antigravity_account_health
                   SET egress_ip = NULL, egress_country = NULL,
                       binding_status = 'unchecked', eligibility_status = 'unchecked',
                       eligibility_reason = NULL, eligibility_checked_at = NULL,
                       updated_at = unixepoch()
                   WHERE credential_name = ?""",
                (filename,),
            )
            await db.commit()
        return result.rowcount > 0

    async def disable_orphan_proxy_nodes(
        self, group_id: int, keep_urls: set
    ) -> int:
        """停用「本轮同步结果里没有、且没有账号绑定」的旧节点。

        PX6 换 IP 后旧节点记录会留在库里；不清掉的话组内会越积越多，
        而且 ``expires_at`` 未知的旧节点仍可能被选中。有账号绑定的节点
        保持原样，由 :meth:`rebind_expired_proxy_accounts` 负责迁移。
        """
        self._ensure_initialized()
        if not keep_urls:
            return 0
        async with sqlite_connect(self._db_path) as db:
            placeholders = ",".join(["?"] * len(keep_urls))
            result = await db.execute(
                f"""UPDATE proxy_group_nodes SET enabled = 0, updated_at = unixepoch()
                    WHERE group_id = ? AND enabled = 1
                      AND proxy_url NOT IN ({placeholders})
                      AND id NOT IN (
                          SELECT bound_proxy_node_id FROM antigravity_credentials
                          WHERE bound_proxy_node_id IS NOT NULL
                      )""",
                (int(group_id), *keep_urls),
            )
            await db.commit()
            return result.rowcount or 0

    async def rebind_expired_proxy_accounts(
        self, group_id: int, *, now: Optional[float] = None,
        live_urls: Optional[set] = None,
    ) -> Dict[str, Any]:
        """把绑定在「已过期 / 已停用」节点上的账号迁到同组可用节点。

        背景：PX6 的出口 IP 有租期，节点记录里的 ``expires_at`` 一旦到期，
        选节点逻辑会把它排除，但**已经硬绑定的账号不会自己挪窝**——继续拿
        过期 URL 出网，表现为大面积代理失败。这里把这类账号主动迁走。

        约束：
        - 只在同一代理组内迁；
        - 新节点必须未过期（``expires_at`` 为空或 > now）、启用、不在冷却；
        - 组开启 ``exclusive_assignment`` 时，跳过已被其他账号占用的节点；
        - 没有可用节点时把账号标成 ``proxy_failed`` 并写明原因，不静默留旧 IP。

        传入 ``live_urls``（本轮 PX6 授权列表）时，**绑定的节点 URL 不在列表里**
        也算失效：早期手工归并的节点 ``expires_at`` 为空，只能靠授权列表判断
        供应商是否还认这个 IP。

        返回 ``{"rebound": [...], "unassignable": [...], "checked": n}``。
        """
        self._ensure_initialized()
        current = float(now if now is not None else time.time())
        rebound: List[Dict[str, Any]] = []
        unassignable: List[Dict[str, Any]] = []
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                "SELECT exclusive_assignment FROM proxy_groups WHERE id = ?", (int(group_id),)
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                raise ValueError("代理组不存在")
            exclusive = bool(row[0])
            live_clause = ""
            params: List[Any] = [int(group_id), current]
            if live_urls:
                placeholders = ",".join(["?"] * len(live_urls))
                live_clause = f"OR n.proxy_url NOT IN ({placeholders})"
                params.extend(sorted(live_urls))
            async with db.execute(
                f"""SELECT a.filename, a.bound_proxy_node_id, n.name, n.proxy_url, n.expires_at, n.enabled
                    FROM antigravity_credentials a
                    JOIN proxy_group_nodes n ON n.id = a.bound_proxy_node_id
                    WHERE a.proxy_mode = 'group' AND a.proxy_group_id = ?
                      AND (
                          n.enabled = 0
                          OR (n.expires_at IS NOT NULL AND n.expires_at <= ?)
                          {live_clause}
                      )""",
                tuple(params),
            ) as cursor:
                stale = await cursor.fetchall()
            if not stale:
                await db.rollback()
                return {"checked": 0, "rebound": [], "unassignable": []}

            async with db.execute(
                """SELECT n.id, n.name, n.proxy_url
                   FROM proxy_group_nodes n
                   WHERE n.group_id = ? AND n.enabled = 1
                     AND (n.expires_at IS NULL OR n.expires_at > ?)
                     AND (n.cooldown_until IS NULL OR n.cooldown_until <= ?)
                   ORDER BY (n.expires_at IS NULL) DESC, n.expires_at DESC, n.id""",
                (int(group_id), current, current),
            ) as cursor:
                candidates = [tuple(r) for r in await cursor.fetchall()]

            async with db.execute(
                """SELECT bound_proxy_node_id FROM antigravity_credentials
                   WHERE bound_proxy_node_id IS NOT NULL AND proxy_mode = 'group'
                     AND proxy_group_id = ?""",
                (int(group_id),),
            ) as cursor:
                occupied = {r[0] for r in await cursor.fetchall()}

            for filename, node_id, node_name, node_url, expires_at, enabled in stale:
                label = node_name or f"#{node_id}"
                if live_urls and node_url not in live_urls:
                    reason = f"节点 {label} 已不在 PX6 授权列表"
                elif not enabled:
                    reason = f"节点 {label} 已停用"
                else:
                    reason = "节点 %s 已于 %s 到期" % (
                        label,
                        datetime.fromtimestamp(
                            float(expires_at), timezone(timedelta(hours=8))
                        ).strftime("%Y-%m-%d %H:%M"),
                    )
                pick = None
                for cand in candidates:
                    if exclusive and cand[0] in occupied:
                        continue
                    pick = cand
                    break
                if pick is None:
                    unassignable.append({"filename": filename, "reason": reason})
                    await db.execute(
                        """INSERT INTO antigravity_account_health(credential_name, binding_status,
                               eligibility_status, eligibility_reason, eligibility_checked_at, updated_at)
                           VALUES (?, 'proxy_failed', 'eligible', ?, unixepoch(), unixepoch())
                           ON CONFLICT(credential_name) DO UPDATE SET
                               binding_status = 'proxy_failed',
                               eligibility_reason = excluded.eligibility_reason,
                               updated_at = unixepoch()""",
                        (filename, f"{reason}；组内暂无可用节点，请检查 PX6 授权或补充节点"),
                    )
                    continue
                await db.execute(
                    """UPDATE antigravity_credentials
                       SET bound_proxy_node_id = ?, proxy_bound_at = ?, updated_at = unixepoch()
                       WHERE filename = ?""",
                    (pick[0], current, filename),
                )
                # 出口 IP 属于账号健康表；换绑后旧值作废，等下一次探测回填。
                await db.execute(
                    "UPDATE antigravity_account_health SET egress_ip = NULL WHERE credential_name = ?",
                    (filename,),
                )
                occupied.discard(node_id)
                occupied.add(pick[0])
                note = f"{reason}，已切换到 {pick[1] or ('节点 #%d' % pick[0])}"
                await db.execute(
                    """INSERT INTO antigravity_account_health(credential_name, binding_status,
                           eligibility_status, eligibility_reason, eligibility_checked_at, updated_at)
                       VALUES (?, 'proxy_rebound', 'eligible', ?, unixepoch(), unixepoch())
                       ON CONFLICT(credential_name) DO UPDATE SET
                           binding_status = 'proxy_rebound',
                           eligibility_reason = excluded.eligibility_reason,
                           updated_at = unixepoch()""",
                    (filename, note),
                )
                rebound.append({
                    "filename": filename, "from_node_id": node_id, "from_node_name": node_name,
                    "to_node_id": pick[0], "to_node_name": pick[1], "reason": reason,
                })
            await db.commit()
        if rebound:
            log.info(
                f"[PX6] 代理组 {group_id} 换绑 {len(rebound)} 个账号"
                f"（无可用节点 {len(unassignable)} 个）"
            )
        return {"checked": len(stale), "rebound": rebound, "unassignable": unassignable}

    async def batch_update_credential_network(
        self,
        filenames: List[str],
        proxy_mode: str = "inherit",
        proxy_url: Optional[str] = None,
        proxy_group_id: Optional[int] = None,
        mode: str = "antigravity",
    ) -> Dict[str, Any]:
        """Atomically assign one network policy to multiple Antigravity accounts."""
        self._ensure_initialized()
        if mode != "antigravity":
            raise ValueError("账号代理只适用于 antigravity")
        names = list(dict.fromkeys(os.path.basename(str(name)) for name in filenames if str(name).strip()))
        if not names:
            raise ValueError("至少选择一个凭证")
        if proxy_mode not in {"inherit", "custom", "direct", "group"}:
            raise ValueError("proxy_mode 必须是 inherit、custom、direct 或 group")
        if proxy_mode == "custom" and not proxy_url:
            raise ValueError("custom 代理模式必须提供 proxy_url")
        if proxy_mode == "group" and not proxy_group_id:
            raise ValueError("group 代理模式必须提供 proxy_group_id")
        if proxy_mode != "custom":
            proxy_url = None
        if proxy_mode != "group":
            proxy_group_id = None
        async with sqlite_connect(self._db_path) as db:
            if proxy_group_id:
                async with db.execute("SELECT id FROM proxy_groups WHERE id = ?", (int(proxy_group_id),)) as cursor:
                    if not await cursor.fetchone():
                        raise ValueError("代理组不存在")
            # Stay below conservative SQLite bind-variable limits while keeping
            # validation and updates inside one transaction.
            chunks = [names[index:index + 400] for index in range(0, len(names), 400)]
            found = set()
            for chunk in chunks:
                placeholders = ",".join("?" for _ in chunk)
                async with db.execute(
                    f"SELECT filename FROM antigravity_credentials WHERE filename IN ({placeholders})",
                    chunk,
                ) as cursor:
                    found.update(row[0] for row in await cursor.fetchall())
            missing = [name for name in names if name not in found]
            if missing:
                return {"updated_count": 0, "total_count": len(names), "missing": missing}
            for chunk in chunks:
                placeholders = ",".join("?" for _ in chunk)
                await db.execute(
                    f"""UPDATE antigravity_credentials
                        SET proxy_mode = ?, proxy_url = ?, proxy_group_id = ?,
                            bound_proxy_node_id = NULL, fixed_proxy_ip = NULL, updated_at = unixepoch()
                        WHERE filename IN ({placeholders})""",
                    [proxy_mode, proxy_url, proxy_group_id, *chunk],
                )
                await db.execute(
                    f"""UPDATE antigravity_account_health
                        SET egress_ip = NULL, egress_country = NULL,
                            binding_status = 'unchecked', eligibility_status = 'unchecked',
                            eligibility_reason = NULL, eligibility_checked_at = NULL,
                            updated_at = unixepoch()
                        WHERE credential_name IN ({placeholders})""",
                    chunk,
                )
            await db.commit()
        return {"updated_count": len(names), "total_count": len(names), "missing": []}

    # ============ 下游 API 密钥管理 ============

    API_KEY_COLUMNS = (
        "id", "name", "key_prefix", "secret_hash", "secret_ciphertext",
        "kind", "status",
        "quota_amount", "quota_used", "quota_tokens_used", "currency", "reset_mode",
        "quota_period_start", "expires_at", "last_used_at", "last_reset_at",
        "revoked_at", "created_at", "updated_at", "claude_credential_name",
        "prompt_fusion_mode", "allowed_model", "thinking_policy", "limit_enabled", *LIMIT_FIELDS,
    )

    @classmethod
    def _api_key_record(cls, row: Tuple[Any, ...]) -> Dict[str, Any]:
        return dict(zip(cls.API_KEY_COLUMNS, row))

    async def create_api_key_record(self, **values: Any) -> Dict[str, Any]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute(
                """INSERT INTO api_keys(
                    id, name, key_prefix, secret_hash, secret_ciphertext, kind, status,
                    quota_amount, quota_used, quota_tokens_used, currency, reset_mode,
                    quota_period_start, expires_at, created_at, updated_at, claude_credential_name, prompt_fusion_mode, allowed_model, thinking_policy
                ) VALUES (?, ?, ?, ?, ?, 'managed', 'active', ?, '0.00000000', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    values["id"], values["name"], values["key_prefix"],
                    values["secret_hash"], values["secret_ciphertext"],
                    values.get("quota_amount"),
                    values["currency"], values["reset_mode"],
                    values["quota_period_start"], values.get("expires_at"),
                    values["now"], values["now"], values.get("claude_credential_name", ""),
                    values.get("prompt_fusion_mode", "inherit"), values.get("allowed_model", ""),
                    values.get("thinking_policy", "inherit"),
                ),
            )
            await db.commit()
        record = await self.get_api_key_record(values["id"], include_secret=True)
        if record is None:
            raise RuntimeError("密钥创建后读取失败")
        return record

    async def get_api_key_record(
        self, api_key_id: str, *, include_secret: bool = False
    ) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(
                f"SELECT {', '.join(self.API_KEY_COLUMNS)} FROM api_keys WHERE id = ?",
                (api_key_id,),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        result = self._api_key_record(row)
        if not include_secret:
            result.pop("secret_hash", None)
            result["secret_available"] = bool(
                result.pop("secret_ciphertext", None)
            )
        return result

    async def get_api_key_by_prefix(self, key_prefix: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"SELECT {', '.join(self.API_KEY_COLUMNS)} FROM api_keys WHERE key_prefix = ? AND kind = 'managed'",
                (key_prefix,),
            ) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        result = self._api_key_record(row)
        # Request authentication needs the one-way hash, never the retrievable
        # ciphertext. Keep the encrypted secret out of this hot path.
        result.pop("secret_ciphertext", None)
        return result

    async def list_api_key_records(
        self,
        *,
        page: int = 1,
        page_size: int = 50,
        status: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        page = max(int(page), 1)
        page_size = min(max(int(page_size), 1), 100)
        offset = (page - 1) * page_size
        where = ""
        params: List[Any] = []
        if status:
            where = " WHERE status = ?"
            params.append(status)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(f"SELECT COUNT(*) FROM api_keys{where}", params) as cursor:
                total = int((await cursor.fetchone())[0])
            async with db.execute(
                f"""SELECT {', '.join(self.API_KEY_COLUMNS)} FROM api_keys{where}
                    ORDER BY CASE kind WHEN 'environment' THEN 0 ELSE 1 END,
                             created_at DESC, name COLLATE NOCASE ASC
                    LIMIT ? OFFSET ?""",
                [*params, page_size, offset],
            ) as cursor:
                rows = await cursor.fetchall()
        items = []
        for row in rows:
            item = self._api_key_record(row)
            item.pop("secret_hash", None)
            item["secret_available"] = bool(
                item.pop("secret_ciphertext", None)
            )
            items.append(item)
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "has_more": offset + page_size < total,
        }

    async def update_api_key_record(self, api_key_id: str, **updates: Any) -> Dict[str, Any]:
        self._ensure_initialized()
        allowed = {
            "name", "status", "quota_amount", "currency", "reset_mode",
            "quota_period_start", "expires_at", "claude_credential_name", "prompt_fusion_mode", "allowed_model", "thinking_policy", "limit_enabled", *LIMIT_FIELDS,
        }
        unknown = set(updates) - allowed
        if unknown:
            raise ValueError(f"不支持的密钥字段: {', '.join(sorted(unknown))}")
        if not updates:
            record = await self.get_api_key_record(api_key_id)
            if record is None:
                raise KeyError(api_key_id)
            return record
        assignments = [f"{field} = ?" for field in updates]
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                "SELECT kind, status FROM api_keys WHERE id = ?", (api_key_id,)
            ) as cursor:
                existing = await cursor.fetchone()
            if existing is None:
                raise KeyError(api_key_id)
            if existing[0] == "environment":
                raise ValueError("环境配置密钥为只读")
            if existing[1] == "revoked":
                raise ValueError("已吊销密钥不能修改")
            result = await db.execute(
                f"UPDATE api_keys SET {', '.join(assignments)}, updated_at = unixepoch() WHERE id = ?",
                [*updates.values(), api_key_id],
            )
            if result.rowcount == 0:
                raise KeyError(api_key_id)
            await db.commit()
        record = await self.get_api_key_record(api_key_id)
        if record is None:
            raise KeyError(api_key_id)
        return record

    async def set_api_key_batch_limits(self, key_ids: list[str], limits: dict) -> int:
        ids = list(dict.fromkeys(key_ids))
        fields = ("limit_enabled", *LIMIT_FIELDS)
        assignments = ", ".join(f"{field} = ?" for field in fields)
        placeholders = ", ".join("?" for _ in ids)
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            cursor = await db.execute(
                f"UPDATE api_keys SET {assignments}, updated_at = unixepoch() "
                f"WHERE id IN ({placeholders}) AND kind = 'managed' AND status <> 'revoked'",
                [*(limits[field] for field in fields), *ids],
            )
            if cursor.rowcount != len(ids):
                await db.rollback()
                raise ValueError("所选密钥含只读、已吊销或不存在的密钥，请刷新后重新选择")
            await db.commit()
            return cursor.rowcount

    async def admit_api_key_request(self, api_key_id: str, now: float | None = None) -> str | None:
        """Serialize admissions across workers sharing the credentials database."""
        async with sqlite_connect(self._db_path) as db:
            if not self.main_postgres:
                await db.execute("BEGIN IMMEDIATE")
            timestamp = time.time() if now is None else now
            period, start = ApiKeySchedule().period(timestamp)
            async with db.execute(
                f"""SELECT limit_enabled, {period}_rpm, {period}_total,
                           limit_period_start, limit_period_used FROM api_keys WHERE id = ?"""
                + (" FOR UPDATE" if self.main_postgres else ""),
                (api_key_id,),
            ) as cursor:
                enabled, rpm, total, previous_start, used = await cursor.fetchone()
            if not enabled:
                return None
            used = used if previous_start == start else 0
            if total is not None and used >= total:
                return "时段总额度已耗尽"
            await db.execute("DELETE FROM api_key_recent_requests WHERE key_id = ? AND admitted_at <= ?",
                             (api_key_id, timestamp - 60))
            if rpm is not None:
                async with db.execute("SELECT COUNT(*) FROM api_key_recent_requests WHERE key_id = ?",
                                      (api_key_id,)) as cursor:
                    if (await cursor.fetchone())[0] >= rpm:
                        return "已达每分钟请求上限"
            await db.execute("INSERT INTO api_key_recent_requests VALUES (?, ?)", (api_key_id, timestamp))
            await db.execute("UPDATE api_keys SET limit_period_start = ?, limit_period_used = ? WHERE id = ?",
                             (start, used + 1, api_key_id))
            await db.commit()
            return None

    async def revoke_api_key(self, api_key_id: str) -> bool:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                "SELECT kind FROM api_keys WHERE id = ?", (api_key_id,)
            ) as cursor:
                existing = await cursor.fetchone()
            if existing is None:
                return False
            if existing[0] == "environment":
                raise ValueError("环境配置密钥为只读")
            await db.execute(
                """UPDATE api_keys
                   SET status = 'revoked', revoked_at = COALESCE(revoked_at, unixepoch()),
                       updated_at = unixepoch()
                   WHERE id = ?""",
                (api_key_id,),
            )
            await db.commit()
        return True

    async def rollover_api_key_quota(
        self, api_key_id: str, *, month_start: str, now: float
    ) -> bool:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            if self.main_postgres:
                await db.execute("SELECT pg_advisory_xact_lock_shared(72210439)")
            else:
                await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT kind, reset_mode, quota_period_start, quota_used
                   FROM api_keys WHERE id = ?"""
                + (" AND kind='managed' AND reset_mode='monthly' AND quota_period_start<>? FOR UPDATE"
                   if self.main_postgres else ""),
                (api_key_id, month_start) if self.main_postgres else (api_key_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                await db.commit()
                return False
            should_reset = (
                row[0] == "managed"
                and row[1] == "monthly"
                and row[2] != month_start
            )
            if should_reset:
                before = f"{Decimal(str(row[3] or '0')).quantize(Decimal('0.00000001')):.8f}"
                await db.execute(
                    """INSERT INTO api_key_quota_events(
                           api_key_id, event_type, amount_before, amount_after, created_at
                       ) VALUES (?, 'monthly_reset', ?, '0.00000000', ?)""",
                    (api_key_id, before, now),
                )
                await db.execute(
                    """UPDATE api_keys SET quota_used = '0.00000000', quota_tokens_used = 0,
                           quota_period_start = ?, last_reset_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (month_start, now, now, api_key_id),
                )
            await db.commit()
        return should_reset

    async def rollover_all_api_key_quotas(self, *, month_start: str, now: float) -> int:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT id, quota_used FROM api_keys
                   WHERE kind = 'managed' AND reset_mode = 'monthly'
                     AND quota_period_start != ?""",
                (month_start,),
            ) as cursor:
                rows = await cursor.fetchall()
            for api_key_id, quota_used in rows:
                before = f"{Decimal(str(quota_used or '0')).quantize(Decimal('0.00000001')):.8f}"
                await db.execute(
                    """INSERT INTO api_key_quota_events(
                           api_key_id, event_type, amount_before, amount_after, created_at
                       ) VALUES (?, 'monthly_reset', ?, '0.00000000', ?)""",
                    (api_key_id, before, now),
                )
            if rows:
                await db.execute(
                    """UPDATE api_keys SET quota_used = '0.00000000', quota_tokens_used = 0,
                           quota_period_start = ?, last_reset_at = ?, updated_at = ?
                       WHERE kind = 'managed' AND reset_mode = 'monthly'
                         AND quota_period_start != ?""",
                    (month_start, now, now, month_start),
                )
            await db.commit()
        return len(rows)

    async def reset_api_key_quota(self, api_key_id: str, *, period_start: str, now: float) -> Dict[str, Any]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT kind, status, reset_mode, quota_used
                   FROM api_keys WHERE id = ?""",
                (api_key_id,),
            ) as cursor:
                row = await cursor.fetchone()
            if row is None:
                await db.rollback()
                raise KeyError(api_key_id)
            if row[0] == "environment":
                await db.rollback()
                raise ValueError("环境配置密钥为只读")
            if row[1] == "revoked":
                await db.rollback()
                raise ValueError("已吊销密钥不能重置")
            if row[2] != "manual":
                await db.rollback()
                raise ValueError("只有手动重置模式可以使用重置按钮")
            before = f"{Decimal(str(row[3] or '0')).quantize(Decimal('0.00000001')):.8f}"
            await db.execute(
                """INSERT INTO api_key_quota_events(
                       api_key_id, event_type, amount_before, amount_after, created_at
                   ) VALUES (?, 'manual_reset', ?, '0.00000000', ?)""",
                (api_key_id, before, now),
            )
            await db.execute(
                """UPDATE api_keys SET quota_used = '0.00000000', quota_tokens_used = 0,
                       quota_period_start = ?, last_reset_at = ?, updated_at = ?
                   WHERE id = ?""",
                (period_start, now, now, api_key_id),
            )
            await db.commit()
        record = await self.get_api_key_record(api_key_id)
        if record is None:
            raise KeyError(api_key_id)
        return record

    async def set_api_key_quota_used(self, api_key_id: str, amount: str) -> None:
        """Set the exact quota counter; used by migrations, tests and repair tooling."""
        self._ensure_initialized()
        normalized = f"{Decimal(str(amount)).quantize(Decimal('0.00000001')):.8f}"
        async with sqlite_connect(self._db_path) as db:
            result = await db.execute(
                "UPDATE api_keys SET quota_used = ?, updated_at = unixepoch() WHERE id = ?",
                (normalized, api_key_id),
            )
            if result.rowcount == 0:
                raise KeyError(api_key_id)
            await db.commit()

    async def set_api_key_quota_tokens_used(self, api_key_id: str, tokens: int) -> None:
        """Set the exact token counter; used by tests and repair tooling."""
        self._ensure_initialized()
        normalized = max(int(tokens), 0)
        async with sqlite_connect(self._db_path) as db:
            result = await db.execute(
                "UPDATE api_keys SET quota_tokens_used = ?, updated_at = unixepoch() WHERE id = ?",
                (normalized, api_key_id),
            )
            if result.rowcount == 0:
                raise KeyError(api_key_id)
            await db.commit()

    async def _claim_billing_request(self, db, request_id, now, expires_at):
        inserted = await db.execute(
            """INSERT INTO billing_request_dedupe(request_id, created_at, expires_at)
               VALUES (?, ?, ?) ON CONFLICT(request_id) DO UPDATE SET
                   created_at=excluded.created_at, expires_at=excluded.expires_at
               WHERE billing_request_dedupe.expires_at < excluded.created_at""",
            (request_id, now, expires_at),
        )
        await db.execute(
            f"""DELETE FROM billing_request_dedupe WHERE request_id IN (
                   SELECT request_id FROM billing_request_dedupe
                   WHERE expires_at < ? ORDER BY expires_at, request_id LIMIT 500
               )""",
            (now,),
        )
        return inserted.rowcount != 0

    async def record_billing_usage(
        self,
        *,
        request_id: str,
        billing_date: str,
        credential_name: str,
        model: str,
        currency: str,
        input_tokens: int,
        output_tokens: int,
        cache_tokens: int,
        thought_tokens: int,
        total_tokens: int,
        input_cost: str,
        output_cost: str,
        cache_cost: str,
        total_cost: str,
        success: bool,
        unknown_usage: bool,
        dedupe_ttl_seconds: int,
        api_key_id: str = "env",
    ) -> bool:
        """在一个事务中去重并更新每日累计；返回是否首次记录。"""
        self._ensure_initialized()
        now = time.time()
        expires_at = now + max(int(dedupe_ttl_seconds), 1)
        incoming_costs = tuple(
            f"{Decimal(str(value or '0')).quantize(Decimal('0.00000001')):.8f}"
            for value in (input_cost, output_cost, cache_cost, total_cost)
        )
        daily_key = (billing_date, api_key_id, os.path.basename(credential_name), model, currency)
        if self.main_postgres:
            token_counts = tuple(max(int(n), 0) for n in (input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens))
            args = (request_id, now, expires_at, *daily_key, *token_counts,
                    *(Decimal(value) for value in incoming_costs), int(bool(success)), int(not success), int(bool(unknown_usage)))
            placeholders = ", ".join(["%s"] * len(args))
            (first,) = await self._db_path.single_row(
                f"SELECT gcli_settle_usage({placeholders})", args, operation="record_billing_usage"
            )
            return first
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            if not await self._claim_billing_request(db, request_id, now, expires_at):
                await db.commit()
                return False
            async with db.execute(
                """SELECT input_cost, output_cost, cache_cost, total_cost
                   FROM billing_daily
                   WHERE billing_date = ? AND api_key_id = ? AND credential_name = ? AND model = ? AND currency = ?""",
                daily_key,
            ) as cursor:
                existing_costs = await cursor.fetchone()
            if existing_costs:
                accumulated_costs = tuple(
                    f"{(Decimal(str(current)) + Decimal(incoming)).quantize(Decimal('0.00000001')):.8f}"
                    for current, incoming in zip(existing_costs, incoming_costs)
                )
                await db.execute(
                    """UPDATE billing_daily SET
                        input_tokens = input_tokens + ?, output_tokens = output_tokens + ?,
                        cache_tokens = cache_tokens + ?, thought_tokens = thought_tokens + ?,
                        total_tokens = total_tokens + ?, input_cost = ?, output_cost = ?,
                        cache_cost = ?, total_cost = ?, success_count = success_count + ?,
                        failed_count = failed_count + ?, unknown_usage_count = unknown_usage_count + ?,
                        updated_at = unixepoch()
                       WHERE billing_date = ? AND api_key_id = ? AND credential_name = ? AND model = ? AND currency = ?""",
                    (
                        max(int(input_tokens), 0), max(int(output_tokens), 0), max(int(cache_tokens), 0),
                        max(int(thought_tokens), 0), max(int(total_tokens), 0), *accumulated_costs,
                        1 if success else 0, 0 if success else 1, 1 if unknown_usage else 0, *daily_key,
                    ),
                )
            else:
                await db.execute(
                    """INSERT INTO billing_daily(
                        billing_date, api_key_id, credential_name, model, currency,
                        input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens,
                        input_cost, output_cost, cache_cost, total_cost,
                        success_count, failed_count, unknown_usage_count, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch())""",
                    (
                        *daily_key, max(int(input_tokens), 0), max(int(output_tokens), 0),
                        max(int(cache_tokens), 0), max(int(thought_tokens), 0), max(int(total_tokens), 0),
                        *incoming_costs, 1 if success else 0, 0 if success else 1,
                        1 if unknown_usage else 0,
                    ),
                )
            async with db.execute(
                """SELECT kind, reset_mode, quota_period_start, quota_used, quota_tokens_used
                   FROM api_keys WHERE id = ?""",
                (api_key_id,),
            ) as cursor:
                key_row = await cursor.fetchone()
            if key_row is not None:
                month_start = f"{billing_date[:7]}-01"
                current_used = Decimal(str(key_row[3] or "0"))
                current_tokens_used = max(int(key_row[4] or 0), 0)
                if key_row[0] == "managed" and key_row[1] == "monthly" and key_row[2] != month_start:
                    await db.execute(
                        """INSERT INTO api_key_quota_events(
                               api_key_id, event_type, amount_before, amount_after, created_at
                           ) VALUES (?, 'monthly_reset', ?, '0.00000000', ?)""",
                        (api_key_id, f"{current_used.quantize(Decimal('0.00000001')):.8f}", now),
                    )
                    current_used = Decimal("0")
                    current_tokens_used = 0
                    await db.execute(
                        """UPDATE api_keys SET quota_used = '0.00000000', quota_tokens_used = 0,
                               quota_period_start = ?, last_reset_at = ?, updated_at = ?
                           WHERE id = ?""",
                        (month_start, now, now, api_key_id),
                    )
                charged = (current_used + Decimal(incoming_costs[3])).quantize(Decimal("0.00000001"))
                charged_tokens = current_tokens_used + max(int(total_tokens), 0)
                await db.execute(
                    """UPDATE api_keys SET quota_used = ?, quota_tokens_used = ?,
                           last_used_at = ?, updated_at = ?
                       WHERE id = ?""",
                    (f"{charged:.8f}", charged_tokens, now, now, api_key_id),
                )
            await db.commit()
        return True

    async def upsert_billing_price(
        self, model: str, input_price: str, output_price: str, cache_price: str, currency: str
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute(
                """INSERT INTO billing_prices(model, input_price, output_price, cache_price, currency, updated_at)
                   VALUES (?, ?, ?, ?, ?, unixepoch())
                   ON CONFLICT(model) DO UPDATE SET input_price=excluded.input_price,
                       output_price=excluded.output_price, cache_price=excluded.cache_price,
                       currency=excluded.currency, updated_at=unixepoch()""",
                (model, input_price, output_price, cache_price, currency),
            )
            await db.commit()
        return {"model": model, "input_price": input_price, "output_price": output_price,
                "cache_price": cache_price, "currency": currency}

    async def list_billing_prices(self) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                "SELECT model, input_price, output_price, cache_price, currency, updated_at FROM billing_prices ORDER BY model"
            ) as cursor:
                rows = await cursor.fetchall()
        return [
            {"model": row[0], "input_price": row[1], "output_price": row[2], "cache_price": row[3],
             "currency": row[4], "updated_at": row[5]}
            for row in rows
        ]

    async def delete_billing_price(self, model: str) -> bool:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            result = await db.execute("DELETE FROM billing_prices WHERE model = ? AND model != 'default'", (model,))
            await db.commit()
        return result.rowcount > 0

    async def list_billing_daily_for_reprice(
        self, model: Optional[str], page: int = 1, page_size: int = 500
    ) -> List[Dict[str, Any]]:
        """分页返回需要按新价格重算的历史汇总行。

        model 为具体模型时只取该模型；model 为 None 表示默认价格变更，
        取所有没有独立价格行的模型（它们实际使用 default 价格）。
        """
        self._ensure_initialized()
        page = max(int(page), 1)
        page_size = min(max(int(page_size), 1), 500)
        offset = (page - 1) * page_size
        if model is None:
            where = "model NOT IN (SELECT model FROM billing_prices WHERE model != 'default')"
            params = (page_size, offset)
        else:
            where = "model = ?"
            params = (model, page_size, offset)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"""SELECT billing_date, api_key_id, credential_name, model, currency,
                          input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens
                   FROM billing_daily WHERE {where}
                   ORDER BY billing_date, api_key_id, credential_name, model, currency
                   LIMIT ? OFFSET ?""",
                params,
            ) as cursor:
                rows = await cursor.fetchall()
        keys = ("billing_date", "api_key_id", "credential_name", "model", "currency",
                "input_tokens", "output_tokens", "cache_tokens", "thought_tokens", "total_tokens")
        return [dict(zip(keys, row)) for row in rows]

    async def update_billing_daily_costs(
        self,
        *,
        billing_date: str,
        api_key_id: str,
        credential_name: str,
        model: str,
        currency: str,
        input_cost: str,
        output_cost: str,
        cache_cost: str,
        total_cost: str,
    ) -> bool:
        """按主键重写一行的成本列（价格变更后的历史重算）。"""
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            result = await db.execute(
                """UPDATE billing_daily SET input_cost = ?, output_cost = ?,
                       cache_cost = ?, total_cost = ?, updated_at = unixepoch()
                   WHERE billing_date = ? AND api_key_id = ? AND credential_name = ?
                     AND model = ? AND currency = ?""",
                (
                    input_cost, output_cost, cache_cost, total_cost,
                    billing_date, api_key_id, credential_name, model, currency,
                ),
            )
            await db.commit()
        return result.rowcount > 0

    async def rebuild_api_key_quotas(self) -> int:
        """从 billing_daily 重建每个密钥当前配额周期的已用金额。

        价格重算会改变历史成本，api_keys.quota_used 需要同步重建，
        逻辑与配额计数列的首次回填保持一致（Python 侧 Decimal 求和）。
        """
        self._ensure_initialized()
        usage_by_key: Dict[str, Decimal] = {}
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute(
                """SELECT api_keys.id, billing_daily.total_cost
                   FROM api_keys
                   JOIN billing_daily ON billing_daily.api_key_id = api_keys.id
                   WHERE billing_daily.billing_date >= api_keys.quota_period_start"""
            ) as cursor:
                async for api_key_id, total_cost in cursor:
                    usage_by_key[api_key_id] = (
                        usage_by_key.get(api_key_id, Decimal("0"))
                        + Decimal(str(total_cost or "0"))
                    )
            async with db.execute("SELECT id FROM api_keys") as cursor:
                all_key_ids = [row[0] for row in await cursor.fetchall()]
            for api_key_id in all_key_ids:
                total = usage_by_key.get(api_key_id, Decimal("0"))
                await db.execute(
                    "UPDATE api_keys SET quota_used = ? WHERE id = ?",
                    (f"{total.quantize(Decimal('0.00000001')):.8f}", api_key_id),
                )
            await db.commit()
        return len(all_key_ids)

    @staticmethod
    def _billing_range_dates(range_name: str, today: Optional[date] = None) -> List[str]:
        if range_name not in {"today", "7d", "14d", "30d"}:
            raise ValueError("range 必须是 today、7d、14d 或 30d")
        days = {"today": 1, "7d": 7, "14d": 14, "30d": 30}[range_name]
        today = today or datetime.now(ZoneInfo("Asia/Shanghai")).date()
        return [(today - timedelta(days=offset)).isoformat() for offset in range(days)]

    async def get_billing_summary(
        self, range_name: str = "today", api_key_id: Optional[str] = None
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        dates = self._billing_range_dates(range_name)
        start_date, end_date = dates[-1], dates[0]
        key_filter = " AND api_key_id = ?" if api_key_id else ""
        params: Tuple[Any, ...] = (start_date, end_date, api_key_id) if api_key_id else (start_date, end_date)
        input_cost_e8 = self._money_e8_sql("input_cost")
        output_cost_e8 = self._money_e8_sql("output_cost")
        cache_cost_e8 = self._money_e8_sql("cache_cost")
        total_cost_e8 = self._money_e8_sql("total_cost")
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"""SELECT COALESCE(SUM(input_tokens), 0), COALESCE(SUM(output_tokens), 0),
                          COALESCE(SUM(cache_tokens), 0), COALESCE(SUM(thought_tokens), 0),
                          COALESCE(SUM(total_tokens), 0),
                          COALESCE(SUM({input_cost_e8}), 0),
                          COALESCE(SUM({output_cost_e8}), 0),
                          COALESCE(SUM({cache_cost_e8}), 0),
                          COALESCE(SUM({total_cost_e8}), 0),
                          COALESCE(SUM(success_count), 0), COALESCE(SUM(failed_count), 0),
                          COALESCE(SUM(unknown_usage_count), 0)
                   FROM billing_daily WHERE billing_date BETWEEN ? AND ?""" + key_filter,
                params,
            ) as cursor:
                aggregate = await cursor.fetchone()
            async with db.execute(
                f"""SELECT billing_date, COALESCE(SUM(total_tokens), 0),
                          COALESCE(SUM({total_cost_e8}), 0)
                   FROM billing_daily WHERE billing_date BETWEEN ? AND ?""" + key_filter + """
                   GROUP BY billing_date ORDER BY billing_date ASC LIMIT 30""",
                params,
            ) as cursor:
                trend_rows = await cursor.fetchall()
        costs = [Decimal(int(aggregate[idx] or 0)) / Decimal(100_000_000) for idx in range(5, 9)]
        return {
            "range": range_name, "timezone": "Asia/Shanghai", "dates": dates,
            "input_tokens": int(aggregate[0]), "output_tokens": int(aggregate[1]), "cache_tokens": int(aggregate[2]),
            "thought_tokens": int(aggregate[3]), "total_tokens": int(aggregate[4]),
            "input_cost": f"{costs[0]:.8f}", "output_cost": f"{costs[1]:.8f}",
            "cache_cost": f"{costs[2]:.8f}", "total_cost": f"{costs[3]:.8f}",
            "success_count": int(aggregate[9]), "failed_count": int(aggregate[10]), "unknown_usage_count": int(aggregate[11]),
            "daily_trend": [{"billing_date": row[0], "total_tokens": int(row[1]), "total_cost": f"{Decimal(int(row[2] or 0)) / Decimal(100_000_000):.8f}"} for row in trend_rows],
        }

    async def get_billing_accounts(
        self,
        range_name: str = "today",
        page: int = 1,
        page_size: int = 50,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._get_billing_ranking(
            range_name, page, page_size, "credential_name", api_key_id=api_key_id
        )

    async def get_billing_models(
        self,
        range_name: str = "today",
        page: int = 1,
        page_size: int = 50,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._get_billing_ranking(
            range_name, page, page_size, "model", api_key_id=api_key_id
        )

    async def _get_billing_ranking(
        self,
        range_name: str,
        page: int,
        page_size: int,
        dimension: str,
        *,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if dimension not in {"credential_name", "model"}:
            raise ValueError("unsupported billing dimension")
        dates = self._billing_range_dates(range_name)
        start_date, end_date = dates[-1], dates[0]
        page = max(int(page), 1)
        page_size = min(max(int(page_size), 1), 100)
        offset = (page - 1) * page_size
        key_filter = " AND api_key_id = ?" if api_key_id else ""
        base_params: List[Any] = [start_date, end_date]
        if api_key_id:
            base_params.append(api_key_id)
        total_cost_e8 = self._money_e8_sql("total_cost")
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"SELECT COUNT(*) FROM (SELECT {dimension}, currency FROM billing_daily WHERE billing_date BETWEEN ? AND ?{key_filter} GROUP BY {dimension}, currency) AS ranked_groups",
                base_params,
            ) as cursor:
                total = int((await cursor.fetchone())[0])
            async with db.execute(
                f"""SELECT {dimension}, currency, COALESCE(SUM(total_tokens), 0),
                           COALESCE(SUM({total_cost_e8}), 0),
                           COALESCE(SUM(success_count), 0), COALESCE(SUM(failed_count), 0),
                           COALESCE(SUM(unknown_usage_count), 0)
                    FROM billing_daily WHERE billing_date BETWEEN ? AND ?{key_filter}
                    GROUP BY {dimension}, currency
                    ORDER BY SUM(total_tokens) DESC, {dimension} ASC LIMIT ? OFFSET ?""",
                [*base_params, page_size, offset],
            ) as cursor:
                rows = await cursor.fetchall()
        items = [{dimension: row[0], "currency": row[1], "total_tokens": int(row[2]),
                  "total_cost": f"{Decimal(int(row[3] or 0)) / Decimal(100_000_000):.8f}", "success_count": int(row[4]),
                  "failed_count": int(row[5]), "unknown_usage_count": int(row[6])} for row in rows]
        return {"items": items, "page": page, "page_size": page_size, "total": total, "has_more": offset + page_size < total}

    async def get_billing_keys(
        self, range_name: str = "today", page: int = 1, page_size: int = 50
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        dates = self._billing_range_dates(range_name)
        start_date, end_date = dates[-1], dates[0]
        page = max(int(page), 1)
        page_size = min(max(int(page_size), 1), 100)
        offset = (page - 1) * page_size
        total_cost_e8 = self._money_e8_sql("d.total_cost")
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                """SELECT COUNT(*) FROM (
                       SELECT api_key_id, currency FROM billing_daily
                       WHERE billing_date BETWEEN ? AND ?
                       GROUP BY api_key_id, currency
                   ) AS key_groups""",
                (start_date, end_date),
            ) as cursor:
                total = int((await cursor.fetchone())[0])
            async with db.execute(
                f"""SELECT d.api_key_id, COALESCE(k.name, d.api_key_id),
                          COALESCE(k.key_prefix, ''), d.currency,
                          COALESCE(SUM(d.total_tokens), 0),
                          COALESCE(SUM({total_cost_e8}), 0),
                          COALESCE(SUM(d.success_count), 0),
                          COALESCE(SUM(d.failed_count), 0),
                          COALESCE(SUM(d.unknown_usage_count), 0)
                   FROM billing_daily d
                   LEFT JOIN api_keys k ON k.id = d.api_key_id
                   WHERE d.billing_date BETWEEN ? AND ?
                   GROUP BY d.api_key_id, k.name, k.key_prefix, d.currency
                   ORDER BY SUM(d.total_tokens) DESC, COALESCE(k.name, d.api_key_id) ASC
                   LIMIT ? OFFSET ?""",
                (start_date, end_date, page_size, offset),
            ) as cursor:
                rows = await cursor.fetchall()
        items = [
            {
                "api_key_id": row[0],
                "api_key_name": row[1],
                "key_prefix": row[2],
                "currency": row[3],
                "total_tokens": int(row[4]),
                "total_cost": f"{Decimal(int(row[5] or 0)) / Decimal(100_000_000):.8f}",
                "success_count": int(row[6]),
                "failed_count": int(row[7]),
                "unknown_usage_count": int(row[8]),
            }
            for row in rows
        ]
        return {
            "items": items,
            "page": page,
            "page_size": page_size,
            "total": total,
            "has_more": offset + page_size < total,
        }

    async def list_billing_daily(
        self, days: int = 45, page: int = 1, page_size: int = 500
    ) -> List[Dict[str, Any]]:
        """Return one bounded page for Redis mirror reconstruction."""
        self._ensure_initialized()
        days = min(max(int(days), 1), 45)
        page = max(int(page), 1)
        page_size = min(max(int(page_size), 1), 500)
        offset = (page - 1) * page_size
        cutoff = (datetime.now(ZoneInfo("Asia/Shanghai")).date() - timedelta(days=days - 1)).isoformat()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                """SELECT billing_date, api_key_id, credential_name, model, currency,
                          input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens,
                          input_cost, output_cost, cache_cost, total_cost,
                          success_count, failed_count, unknown_usage_count
                   FROM billing_daily WHERE billing_date >= ?
                   ORDER BY billing_date, api_key_id, credential_name, model, currency
                   LIMIT ? OFFSET ?""",
                (cutoff, page_size, offset),
            ) as cursor:
                rows = await cursor.fetchall()
        keys = ("billing_date", "api_key_id", "credential_name", "model", "currency", "input_tokens", "output_tokens", "cache_tokens", "thought_tokens", "total_tokens", "input_cost", "output_cost", "cache_cost", "total_cost", "success_count", "failed_count", "unknown_usage_count")
        return [dict(zip(keys, row)) for row in rows]

    # ==================== 调用监控：逐条调用记录（call_records） ====================

    _CALL_RECORD_COLUMNS = (
        "id", "request_id", "created_at", "api_key_id", "credential_name", "channel",
        "model_name", "request_model", "upstream_model", "task_type", "success", "status_code", "gateway_seconds",
        "input_tokens", "output_tokens", "cache_tokens", "thought_tokens",
        "total_tokens", "total_cost", "currency", "request_features",
        "timing_id", "upstream_first_byte_seconds", "downstream_first_byte_seconds", "response_total_seconds",
        "upstream_response_seconds", "downstream_send_seconds", "timing_details",
    )

    @classmethod
    def _call_record_row(cls, row: Tuple[Any, ...]) -> Dict[str, Any]:
        item = dict(zip(cls._CALL_RECORD_COLUMNS, row))
        item["success"] = bool(item["success"])
        item["request_features"] = json.loads(item.get("request_features") or "{}")
        item["timing_details"] = decode_details(item.get("timing_details"))
        return item

    # ==================== 调用记录批量写入 ====================
    #
    # 生产实测（2026-11-20）：一个请求收尾要写 5 次独立事务，其中 call_records
    # 先 INSERT 再 UPDATE 同一行；高并发下单写锁串行排队，收尾阶段 p50 17.8s。
    # 这里把逐条记录汇进后台队列，按时间窗口合并成一个事务提交，并且不阻塞
    # 请求返回；队列满时丢遥测（账务不经过这条路径）。
    _CALL_RECORD_INSERT_SQL = (
        "INSERT INTO call_records("
        "request_id, created_at, api_key_id, credential_name, channel, model_name,"
        " request_model, upstream_model, task_type, success, status_code, gateway_seconds,"
        " input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens,"
        " total_cost, currency, request_features, request_details, timing_id,"
        " upstream_first_byte_seconds, downstream_first_byte_seconds,"
        " response_total_seconds, upstream_response_seconds, downstream_send_seconds,"
        " timing_details) VALUES (" + ",".join(["?"] * 28) + ")"
    )

    @staticmethod
    def _call_flush_interval() -> float:
        try:
            return max(float(os.getenv("CALL_RECORD_FLUSH_SECONDS", "0.2")), 0.02)
        except ValueError:
            return 0.2

    @staticmethod
    def _call_flush_batch() -> int:
        try:
            return max(int(os.getenv("CALL_RECORD_FLUSH_BATCH", "200")), 1)
        except ValueError:
            return 200

    def _call_record_queue(self) -> asyncio.Queue:
        if self._call_queue is None:
            try:
                limit = max(int(os.getenv("CALL_RECORD_QUEUE_MAX", "20000")), 100)
            except ValueError:
                limit = 20000
            self._call_queue = asyncio.Queue(maxsize=limit)
        return self._call_queue

    def _ensure_call_writer(self) -> None:
        if self._call_writer is not None and not self._call_writer.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._call_writer = loop.create_task(self._call_record_flush_loop())

    async def enqueue_call_record(
        self, row: Dict[str, Any], request_details: Optional[Dict[str, Any]] = None
    ) -> None:
        """把一条调用记录投递到批量写队列；永不阻塞请求主流程。"""
        self._ensure_initialized()
        self._ensure_call_writer()
        try:
            # 保留行对象引用：收尾阶段（finish_timing）会往同一个 dict 里补计时字段，
            # 复制成新 dict 会让那些字段永远写不进库。
            self._call_record_queue().put_nowait((row, request_details or {}))
        except asyncio.QueueFull:
            self._call_dropped += 1
            if self._call_dropped % 500 == 1:
                log.warning(
                    f"[CALL MONITOR] 写入队列已满，丢弃遥测记录（累计 {self._call_dropped} 条）"
                )

    async def _call_record_flush_loop(self) -> None:
        queue = self._call_record_queue()
        interval = self._call_flush_interval()
        batch_limit = self._call_flush_batch()
        try:
            while True:
                try:
                    first = await asyncio.wait_for(queue.get(), timeout=interval)
                except asyncio.TimeoutError:
                    continue
                # 攒批窗口：拿到第一条后最多再等一个 interval，让同期收尾的
                # 请求汇进同一事务。窗口内 finish_timing 通常已经补齐计时字段，
                # 因此绝大多数记录只需要一次 INSERT。
                self._call_inflight += 1
                batch = [first]
                deadline = time.monotonic() + interval
                while len(batch) < batch_limit:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        break
                    try:
                        batch.append(await asyncio.wait_for(queue.get(), timeout=remaining))
                    except asyncio.TimeoutError:
                        break
                try:
                    async with self._call_lock:
                        await self._write_call_records(batch)
                finally:
                    self._call_inflight -= 1
        except asyncio.CancelledError:
            raise
        finally:
            self._call_writer = None

    async def _write_call_records(self, batch) -> None:
        # 先固化再序列化：从这一刻起这一行不会再被本次 INSERT 带出去，
        # 之后 finish_timing 的补写必须走 UPDATE。否则「params 已生成、
        # 收尾又改了同一个 dict」会静默丢掉计时字段（并发竞态）。
        for row, _ in batch:
            row["_flushed"] = True
        try:
            params = await asyncio.to_thread(self._call_record_params, batch)
            await self._commit_monitor_batch(params)
        except Exception as exc:
            # 没写成功：解除固化，让收尾路径仍有机会补写。
            for row, _ in batch:
                row["_flushed"] = False
            log.warning(
                f"[CALL MONITOR] 批量写入 {len(batch)} 条调用记录失败: {type(exc).__name__}"
            )

    async def _commit_monitor_batch(self, params):
        cache = self.recent_cache
        capture = cache is not None and cache.available
        async with sqlite_connect(self._db_path) as db:
            if capture and not cache.postgres:
                # Keep generated IDs and the database revision in the same transaction.
                await db.execute("BEGIN IMMEDIATE")
            rows = await self._insert_monitor_batch(db, params, capture=capture)
            if capture:
                revision = await cache.revision(db)
            await db.commit()
        if capture:
            cache.publish(revision, 1 if cache.postgres else len(params), rows)

    async def _insert_monitor_batch(self, db, params, *, capture=False):
        await db.executemany(self._CALL_RECORD_INSERT_SQL, params)
        if capture:
            return await (await db.execute(
                f"SELECT {recent_monitor_cache.FIELDS} FROM call_records ORDER BY id DESC LIMIT ?",
                (min(len(params), recent_monitor_cache.LIMIT),),
            )).fetchall()

    @staticmethod
    def _call_record_params(batch) -> List[Tuple[Any, ...]]:
        params: List[Tuple[Any, ...]] = []
        for row, details in batch:
            params.append((
                row.get("request_id"), float(row.get("created_at") or time.time()),
                row.get("api_key_id") or "env",
                os.path.basename(row.get("credential_name") or ""),
                row.get("channel") or "antigravity", row.get("model_name") or "",
                row.get("request_model") or "", row.get("upstream_model") or "",
                row.get("task_type") or "chat", 1 if row.get("success") else 0,
                row.get("status_code"), row.get("gateway_seconds"),
                max(int(row.get("input_tokens") or 0), 0),
                max(int(row.get("output_tokens") or 0), 0),
                max(int(row.get("cache_tokens") or 0), 0),
                max(int(row.get("thought_tokens") or 0), 0),
                max(int(row.get("total_tokens") or 0), 0),
                row.get("total_cost") or "0.00000000", row.get("currency") or "CNY",
                json.dumps(row.get("request_features") or {}, ensure_ascii=False),
                encode_details(details or {}),
                row.get("timing_id"), row.get("upstream_first_byte_seconds"),
                row.get("downstream_first_byte_seconds"), row.get("response_total_seconds"),
                row.get("upstream_response_seconds"), row.get("downstream_send_seconds"),
                encode_details(row.get("timing_details") or {}),
            ))
        return params

    async def flush_call_records(self, timeout: float = 5.0) -> int:
        """把队列里剩余的调用记录写完（关闭/退出时调用）。"""
        queue = self._call_queue
        if queue is None:
            return 0
        written = 0
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            async with self._call_lock:
                batch = []
                while len(batch) < self._call_flush_batch():
                    try:
                        batch.append(queue.get_nowait())
                    except asyncio.QueueEmpty:
                        break
                if batch:
                    await self._write_call_records(batch)
                    written += len(batch)
                    continue
            # 队列空了，但协程可能正扣押着一批在攒批窗口里：等它落盘。
            if self._call_inflight == 0:
                break
            await asyncio.sleep(0.02)
        return written

    async def insert_call_record(
        self,
        *,
        request_id: str,
        created_at: float,
        api_key_id: str = "env",
        credential_name: str = "",
        channel: str = "antigravity",
        model_name: str = "",
        request_model: str = "",
        upstream_model: str = "",
        task_type: str = "chat",
        success: bool,
        status_code: Optional[int] = None,
        gateway_seconds: Optional[float] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_tokens: int = 0,
        thought_tokens: int = 0,
        total_tokens: int = 0,
        total_cost: str = "0.00000000",
        currency: str = "CNY",
        request_features: Optional[Dict[str, Any]] = None,
        request_details: Optional[Dict[str, Any]] = None,
        timing_id: Optional[str] = None,
        upstream_first_byte_seconds: Optional[float] = None,
        downstream_first_byte_seconds: Optional[float] = None,
        response_total_seconds: Optional[float] = None,
        upstream_response_seconds: Optional[float] = None,
        downstream_send_seconds: Optional[float] = None,
        timing_details: Optional[Dict[str, Any]] = None,
    ) -> None:
        """写入一条逐请求调用记录（由调用监控模块调用，计费去重后才触发）。"""
        self._ensure_initialized()
        # Large conversation snapshots must not block the request event loop.
        packed_details = await asyncio.to_thread(encode_details, request_details or {})
        params = (
            request_id, float(created_at), api_key_id or "env",
            os.path.basename(credential_name or ""), channel or "antigravity",
            model_name or "", request_model or "", upstream_model or "", task_type or "chat", 1 if success else 0,
            status_code, gateway_seconds,
            max(int(input_tokens), 0), max(int(output_tokens), 0),
            max(int(cache_tokens), 0), max(int(thought_tokens), 0),
            max(int(total_tokens), 0), total_cost, currency or "CNY",
            json.dumps(request_features or {}, ensure_ascii=False),
            packed_details, timing_id, upstream_first_byte_seconds,
            downstream_first_byte_seconds, response_total_seconds,
            upstream_response_seconds, downstream_send_seconds,
            await asyncio.to_thread(encode_details, timing_details or {}),
        )
        await self._commit_monitor_batch([params])

    async def update_call_record_timing(
        self, timing_id: str, *, downstream_first_byte_seconds: Optional[float],
        response_total_seconds: Optional[float],
        downstream_send_seconds: Optional[float] = None,
        timing_details: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            await db.execute(
                "UPDATE call_records SET downstream_first_byte_seconds = ?, "
                "response_total_seconds = ?, downstream_send_seconds = ?, timing_details = ? WHERE timing_id = ?",
                (downstream_first_byte_seconds, response_total_seconds, downstream_send_seconds,
                 await asyncio.to_thread(encode_details, timing_details or {}), timing_id),
            )
            await db.commit()

    async def get_call_record_content(
        self, request_id: Optional[str] = None, *, record_id: Optional[int] = None
    ) -> Optional[Dict[str, Any]]:
        """读取单条记录的请求详情。

        优先按主键 ``record_id`` 查（无需额外索引）；只有历史链接才回退到
        ``request_id`` 全表扫描——后者在 459 万行库上较慢，仅作兼容。
        """
        self._ensure_initialized()
        await self.flush_call_records()
        columns = ("request_features, request_details, created_at, "
                   "response_total_seconds, gateway_seconds")
        if record_id is not None:
            sql = f"SELECT {columns} FROM call_records WHERE id = ? LIMIT 1"
            params: Tuple[Any, ...] = (int(record_id),)
        else:
            sql = (f"SELECT {columns} FROM call_records "
                   "WHERE request_id = ? ORDER BY id DESC LIMIT 1")
            params = (request_id,)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(sql, params) as cursor:
                row = await cursor.fetchone()
        if row is None:
            return None
        return {"request_id": request_id, "request_features": json.loads(row[0] or "{}"),
                "request_details": await asyncio.to_thread(decode_details, row[1]),
                "_capture_window": {"created_at": row[2], "response_total_seconds": row[3],
                                    "gateway_seconds": row[4]}}

    @staticmethod
    def _call_record_filters(
        since_ts: float,
        until_ts: Optional[float],
        failed_only: bool,
        api_key_id: Optional[str],
    ) -> Tuple[str, List[Any]]:
        clauses = ["created_at >= ?"]
        params: List[Any] = [float(since_ts)]
        if until_ts is not None:
            clauses.append("created_at < ?")
            params.append(float(until_ts))
        if failed_only:
            clauses.append("success = 0")
        if api_key_id:
            clauses.append("api_key_id = ?")
            params.append(api_key_id)
        # 条款封禁（TOS_VIOLATION）账号的调用记录不计入统计：
        # 这类账号已被永久停用，历史失败（曾达数十万次）会污染账号/密钥视图。
        clauses.append(SQLiteManager.monitor_visible_accounts())
        return " AND ".join(clauses), params

    @staticmethod
    def monitor_visible_accounts():
        return f"credential_name NOT IN ({SQLiteManager.monitor_excluded_accounts()})"

    @staticmethod
    def monitor_excluded_accounts():
        return """SELECT a.filename
                FROM antigravity_credentials a
                LEFT JOIN antigravity_account_health h
                       ON h.credential_name = a.filename
                WHERE COALESCE(h.last_403_category, '') = 'account_forbidden'
                   OR lower(COALESCE(h.last_403_reason, '')) LIKE '%terms of service%'
                   OR lower(COALESCE(h.eligibility_reason, '')) LIKE '%terms of service%'
                   OR lower(COALESCE(h.last_403_reason, '')) LIKE '%tos_violation%'
                   OR lower(COALESCE(h.eligibility_reason, '')) LIKE '%tos_violation%'
            """

    async def _monitor_lookup(self, query: str, keys: List[str]) -> list:
        """Batch indexed lookups within SQLite's bind parameter limit."""
        self._ensure_initialized()
        rows = []
        if keys:
            async with sqlite_connect(self._db_path) as db:
                for start in range(0, len(keys), 500):
                    batch = keys[start:start + 500]
                    placeholders = ", ".join("?" for _ in batch)
                    async with db.execute(query.format(keys=placeholders), batch) as cursor:
                        rows.extend(await cursor.fetchall())
        return rows

    async def get_call_monitor_key_names(self, ids: List[str]) -> Dict[str, str]:
        return dict(await self._monitor_lookup(
            "SELECT id, name FROM api_keys WHERE id IN ({keys})", ids
        ))

    async def get_call_monitor_account_metadata(self, names: List[str]) -> Dict[str, Any]:
        """批量读取调用监控所需的账号邮箱、档位和预热状态。"""
        rows = await self._monitor_lookup(
            """SELECT c.filename, c.user_email, c.tier,
                      w.status, w.level, w.success_count, w.config_json
                 FROM antigravity_credentials c
                 LEFT JOIN antigravity_warmup_accounts w ON w.credential_name = c.filename
                WHERE c.filename IN ({keys})""", names
        )
        return {
            name: {
                "user_email": email or "", "tier": tier, "warmup_status": status or "off",
                "warmup_level": int(level or 0), "warmup_success_count": int(successes or 0),
                "warmup_max_level": int(json.loads(config or "{}").get("max_level") or 3),
            }
            for name, email, tier, status, level, successes, config in rows
        }

    async def recent_monitor_snapshot(self, limit: int) -> List[Dict[str, Any]]:
        """Select a fixed tail by primary key before applying monitor exclusions."""
        columns = (
            "id", "created_at", "api_key_id", "credential_name", "model_name",
            "upstream_model", "success", "status_code", "gateway_seconds", "total_cost",
            "currency", "channel", "task_type", "input_tokens", "output_tokens",
            "cache_tokens", "thought_tokens", "total_tokens",
        )
        fields = ", ".join(columns)
        where, params = self._call_record_filters(0, None, False, None)
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(
                f"""SELECT {fields} FROM (
                        SELECT {fields} FROM call_records ORDER BY id DESC LIMIT ?
                    ) AS recent WHERE {where} ORDER BY created_at, id""",
                [limit, *params],
            ) as cursor:
                return [dict(zip(columns, row)) for row in await cursor.fetchall()]

    async def monitor_page_details(self, ids: List[int]) -> List[Dict[str, Any]]:
        if not ids:
            return []
        fields = ", ".join(self._CALL_RECORD_COLUMNS)
        placeholders = ", ".join("?" for _ in ids)
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(
                f"""SELECT {fields} FROM call_records WHERE id IN ({placeholders})
                    ORDER BY created_at DESC, id DESC""", ids,
            ) as cursor:
                return [self._call_record_row(row) for row in await cursor.fetchall()]

    async def list_call_records(
        self,
        *,
        since_ts: float = 0.0,
        until_ts: Optional[float] = None,
        failed_only: bool = False,
        api_key_id: Optional[str] = None,
        limit: int = 200,
        offset: int = 0,
    ) -> List[Dict[str, Any]]:
        """按时间倒序返回逐条调用记录（实时视图，支持 offset 分页）。"""
        self._ensure_initialized()
        where, params = self._call_record_filters(since_ts, until_ts, failed_only, api_key_id)
        columns = ", ".join(self._CALL_RECORD_COLUMNS)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"""SELECT {columns} FROM call_records
                    WHERE {where}
                    ORDER BY created_at DESC, id DESC
                    LIMIT ? OFFSET ?""",
                (*params, min(max(int(limit), 1), 1000), max(int(offset), 0)),
            ) as cursor:
                rows = await cursor.fetchall()
        return [self._call_record_row(row) for row in rows]

    async def list_recent_call_records(self, *, limit: int = 1000) -> List[Dict[str, Any]]:
        """启动预热用：取最近 N 条记录（时间正序返回）。"""
        self._ensure_initialized()
        columns = ", ".join(self._CALL_RECORD_COLUMNS)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"""SELECT {columns} FROM call_records
                    ORDER BY created_at DESC, id DESC
                    LIMIT ?""",
                (min(max(int(limit), 1), 5000),),
            ) as cursor:
                rows = await cursor.fetchall()
        records = [self._call_record_row(row) for row in rows]
        records.reverse()
        return records

    @staticmethod
    def _call_record_aggregation_source(since_ts: float, until_ts: Optional[float]) -> str:
        # GROUP BY can otherwise scan the entire credential/key index.
        if since_ts > 0 or until_ts is not None:
            return "call_records INDEXED BY idx_call_records_created"
        return "call_records"

    async def aggregate_call_records(
        self,
        *,
        group_by: str,
        since_ts: float,
        until_ts: Optional[float] = None,
        failed_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """按 API Key 或账号（凭证）× 模型聚合调用记录。

        group_by 只允许 'api_key_id' 或 'credential_name'。
        每个分组附带最近一次调用的 success/status_code（由独立的倒序查询合并）。
        """
        self._ensure_initialized()
        if group_by not in ("api_key_id", "credential_name"):
            raise ValueError(f"不支持的聚合维度: {group_by}")
        where, params = self._call_record_filters(since_ts, until_ts, failed_only, None)
        if group_by == "credential_name":
            where += " AND credential_name <> ''"
        source = self._call_record_aggregation_source(since_ts, until_ts)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"""SELECT {group_by} AS group_key, model_name,
                        COUNT(*) AS total,
                        SUM(success) AS success_count,
                        SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failed_count,
                        AVG(gateway_seconds) AS avg_gateway_seconds,
                        MAX(created_at) AS last_called_at,
                        SUM(input_tokens) AS input_tokens,
                        SUM(output_tokens) AS output_tokens,
                        SUM(cache_tokens) AS cache_tokens,
                        SUM(thought_tokens) AS thought_tokens,
                        SUM(total_tokens) AS total_tokens,
                        SUM(CAST(total_cost AS REAL)) AS total_cost,
                        MAX(currency) AS currency,
                        MAX(task_type) AS task_type,
                        MAX(channel) AS channel
                   FROM {source}
                   WHERE {where}
                   GROUP BY {group_by}, model_name
                   ORDER BY total DESC, group_key ASC, model_name ASC""",
                tuple(params),
            ) as cursor:
                rows = await cursor.fetchall()
            # 最近状态：倒序扫描有界行数，取每个分组的第一条
            async with db.execute(
                f"""SELECT {group_by} AS group_key, model_name, success, status_code
                   FROM {source}
                   WHERE {where}
                   ORDER BY created_at DESC, id DESC
                   LIMIT 5000""",
                tuple(params),
            ) as cursor:
                recent_rows = await cursor.fetchall()

        last_status: Dict[Tuple[Any, Any], Tuple[bool, Optional[int]]] = {}
        for group_key, model_name, success, status_code in recent_rows:
            key = (group_key, model_name)
            if key not in last_status:
                last_status[key] = (bool(success), status_code)

        result = []
        for row in rows:
            (
                group_key, model_name, total, success_count, failed_count,
                avg_gateway_seconds, last_called_at,
                input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens,
                total_cost, currency, task_type, channel,
            ) = row
            last_success, last_status_code = last_status.get((group_key, model_name), (None, None))
            total = int(total or 0)
            success_count = int(success_count or 0)
            result.append({
                "group_key": group_key,
                "model_name": model_name,
                "total": total,
                "success_count": success_count,
                "failed_count": int(failed_count or 0),
                "success_rate": round(100.0 * success_count / total, 1) if total else None,
                "avg_gateway_seconds": float(avg_gateway_seconds or 0.0),
                "last_called_at": float(last_called_at or 0.0),
                "input_tokens": int(input_tokens or 0),
                "output_tokens": int(output_tokens or 0),
                "cache_tokens": int(cache_tokens or 0),
                "thought_tokens": int(thought_tokens or 0),
                "total_tokens": int(total_tokens or 0),
                "total_cost": f"{float(total_cost or 0.0):.8f}",
                "currency": currency or "CNY",
                "task_type": task_type or "chat",
                "channel": channel or "antigravity",
                "last_success": last_success,
                "last_status_code": last_status_code,
            })
        return result

    async def aggregate_key_account_usage(
        self,
        *,
        since_ts: float,
        until_ts: Optional[float] = None,
        failed_only: bool = False,
    ) -> List[Dict[str, Any]]:
        """按 (API Key, 账号) 聚合调用记录，供「密钥 → 账号」两级视图使用。

        一行是一个「密钥 × 账号」组合：模型不参与分组——账号级路由下同一账号会把
        请求归一到同一个上游物理模型，所以只回填该组合调用量最大的请求模型与上游
        物理模型，供「模型」列展示实际执行结果。
        """
        self._ensure_initialized()
        where, params = self._call_record_filters(since_ts, until_ts, failed_only, None)
        source = self._call_record_aggregation_source(since_ts, until_ts)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"""SELECT api_key_id, credential_name,
                        COUNT(*) AS total,
                        SUM(success) AS success_count,
                        SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END) AS failed_count,
                        AVG(gateway_seconds) AS avg_gateway_seconds,
                        MAX(created_at) AS last_called_at,
                        SUM(input_tokens) AS input_tokens,
                        SUM(output_tokens) AS output_tokens,
                        SUM(cache_tokens) AS cache_tokens,
                        SUM(thought_tokens) AS thought_tokens,
                        SUM(total_tokens) AS total_tokens,
                        SUM(CAST(total_cost AS REAL)) AS total_cost,
                        MAX(currency) AS currency,
                        MAX(task_type) AS task_type,
                        MAX(channel) AS channel
                   FROM {source}
                   WHERE {where}
                   GROUP BY api_key_id, credential_name
                   ORDER BY total DESC, api_key_id ASC, credential_name ASC""",
                tuple(params),
            ) as cursor:
                rows = await cursor.fetchall()
            # 最近状态：倒序扫描有界行数，取每个「密钥 × 账号」的首条
            async with db.execute(
                f"""SELECT api_key_id, credential_name, success, status_code
                   FROM {source}
                   WHERE {where}
                   ORDER BY created_at DESC, id DESC
                   LIMIT 5000""",
                tuple(params),
            ) as cursor:
                recent_rows = await cursor.fetchall()
            # 模型回填：账号级路由下同一账号通常只命中一个上游物理模型
            async with db.execute(
                f"""SELECT api_key_id, credential_name, model_name, upstream_model,
                           COUNT(*) AS calls
                   FROM {source}
                   WHERE {where}
                   GROUP BY api_key_id, credential_name, model_name, upstream_model""",
                tuple(params),
            ) as cursor:
                model_rows = await cursor.fetchall()

        last_status: Dict[Tuple[str, str], Tuple[bool, Optional[int]]] = {}
        for api_key_id, credential_name, success, status_code in recent_rows:
            key = (api_key_id, credential_name)
            if key not in last_status:
                last_status[key] = (bool(success), status_code)

        top_model: Dict[Tuple[str, str], Tuple[str, int]] = {}
        top_upstream: Dict[Tuple[str, str], Tuple[str, int]] = {}
        for api_key_id, credential_name, model_name, upstream_model, calls in model_rows:
            key = (api_key_id, credential_name)
            calls = int(calls or 0)
            model_name = model_name or ""
            upstream_model = upstream_model or ""
            if model_name and (key not in top_model or calls > top_model[key][1]):
                top_model[key] = (model_name, calls)
            if upstream_model and (
                key not in top_upstream or calls > top_upstream[key][1]
            ):
                top_upstream[key] = (upstream_model, calls)

        result: List[Dict[str, Any]] = []
        for row in rows:
            (
                api_key_id, credential_name, total, success_count, failed_count,
                avg_gateway_seconds, last_called_at,
                input_tokens, output_tokens, cache_tokens, thought_tokens, total_tokens,
                total_cost, currency, task_type, channel,
            ) = row
            key = (api_key_id, credential_name)
            last_success, last_status_code = last_status.get(key, (None, None))
            top_model_name, top_model_calls = top_model.get(key, ("", 0))
            top_upstream_model, top_upstream_calls = top_upstream.get(key, ("", 0))
            total = int(total or 0)
            success_count = int(success_count or 0)
            result.append({
                # group_key 保持与 aggregate_call_records 一致：取主维度（密钥）
                "group_key": api_key_id,
                "api_key_id": api_key_id,
                "credential_name": credential_name,
                "total": total,
                "success_count": success_count,
                "failed_count": int(failed_count or 0),
                "success_rate": round(100.0 * success_count / total, 1) if total else None,
                "avg_gateway_seconds": float(avg_gateway_seconds or 0.0),
                "last_called_at": float(last_called_at or 0.0),
                "input_tokens": int(input_tokens or 0),
                "output_tokens": int(output_tokens or 0),
                "cache_tokens": int(cache_tokens or 0),
                "thought_tokens": int(thought_tokens or 0),
                "total_tokens": int(total_tokens or 0),
                "total_cost": f"{float(total_cost or 0.0):.8f}",
                "currency": currency or "CNY",
                "task_type": task_type or "chat",
                "channel": channel or "antigravity",
                "last_success": last_success,
                "last_status_code": last_status_code,
                "top_model": top_model_name,
                "top_model_calls": top_model_calls,
                "top_upstream_model": top_upstream_model,
                "top_upstream_calls": top_upstream_calls,
            })
        return result

    async def count_call_records(
        self,
        *,
        since_ts: float,
        until_ts: Optional[float] = None,
        failed_only: bool = False,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, int]:
        """日志/失败计数与账号、API Key 去重计数（顶部角标 / 分页总数）。"""
        self._ensure_initialized()
        where, params = self._call_record_filters(since_ts, until_ts, failed_only, api_key_id)
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                f"""SELECT COUNT(*),
                        SUM(CASE WHEN success = 0 THEN 1 ELSE 0 END),
                        COUNT(DISTINCT NULLIF(credential_name, '')),
                        COUNT(DISTINCT api_key_id),
                        COUNT(NULLIF(credential_name, '')),
                        COUNT(CASE WHEN success = 0 AND credential_name <> '' THEN 1 END)
                   FROM call_records WHERE {where}""",
                tuple(params),
            ) as cursor:
                row = await cursor.fetchone()
        return {
            "logs": int(row[0] or 0),
            "failed": int(row[1] or 0),
            "accounts": int(row[2] or 0),
            "keys": int(row[3] or 0),
            "account_logs": int(row[4] or 0),
            "account_failed": int(row[5] or 0),
        }

    async def get_call_records_min_ts(self) -> Optional[float]:
        """最早一条调用记录的时间戳（'全部' 范围的 TPS 口径用）。"""
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            async with db.execute("SELECT MIN(created_at) FROM call_records") as cursor:
                row = await cursor.fetchone()
        return float(row[0]) if row and row[0] is not None else None

    async def delete_call_records_before(self, cutoff_ts: float) -> int:
        """删除早于截止时间的调用记录（保留期滚动清理），返回删除条数。"""
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            result = await db.execute(
                "DELETE FROM call_records WHERE created_at < ?", (float(cutoff_ts),)
            )
            await db.commit()
            return int(result.rowcount or 0)

    async def list_credentials(self, mode: str = "geminicli") -> List[str]:
        """列出所有凭证文件名（包括禁用的）"""
        self._ensure_initialized()

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path) as db:
                async with db.execute(f"""
                    SELECT filename FROM {table_name} ORDER BY rotation_order
                """) as cursor:
                    rows = await cursor.fetchall()
                    return [row[0] for row in rows]

        except Exception as e:
            log.error(f"Error listing credentials: {e}")
            return []

    async def delete_credential(self, filename: str, mode: str = "geminicli") -> bool:
        """删除凭证"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path) as db:
                await db.execute("BEGIN IMMEDIATE")
                async with db.execute(f"SELECT credential_data FROM {table_name} WHERE filename=?", (filename,)) as cursor:
                    old_row = await cursor.fetchone()
                deleted_at = time.time()
                if mode == "antigravity" and old_row:
                    await db.execute("""
                        INSERT INTO antigravity_egress_reservations
                            (credential_name, egress_ip, deleted_at, expires_at)
                        SELECT filename, fixed_proxy_ip, ?, ? FROM antigravity_credentials
                        WHERE filename = ? AND fixed_proxy_ip IS NOT NULL
                        ON CONFLICT(credential_name, egress_ip) DO UPDATE SET
                            deleted_at=excluded.deleted_at, expires_at=excluded.expires_at
                    """, (deleted_at, deleted_at + 7 * 86400, filename))
                # 精确匹配删除
                result = await db.execute(f"""
                    DELETE FROM {table_name} WHERE filename = ?
                """, (filename,))
                deleted_count = result.rowcount

                if mode == "antigravity" and deleted_count:
                    await db.execute("""
                        INSERT INTO antigravity_egress_reservations
                            (credential_name, egress_ip, deleted_at, expires_at)
                        SELECT credential_name, egress_ip, ?, ?
                        FROM antigravity_account_health
                        WHERE credential_name = ? AND egress_ip IS NOT NULL
                          AND egress_ip <> ''
                        ON CONFLICT(credential_name, egress_ip) DO UPDATE SET
                            deleted_at=excluded.deleted_at, expires_at=excluded.expires_at
                    """, (deleted_at, deleted_at + 7 * 86400, filename))
                    await db.execute(
                        "DELETE FROM antigravity_account_health WHERE credential_name = ?",
                        (filename,),
                    )

                await self._audit_credential(db, filename, mode, "delete",
                                             json.loads(old_row[0]) if old_row else None,
                                             outcome="committed" if deleted_count else "not_found")
                await db.commit()

                if deleted_count > 0:
                    log.debug(f"Deleted {deleted_count} credential(s): {filename} (mode={mode})")
                    return True
                else:
                    log.warning(f"No credential found to delete: {filename} (mode={mode})")
                    return False

        except Exception as e:
            log.error(f"Error deleting credential {filename}: {e}")
            return False

    async def update_credential_state(self, filename: str, state_updates: Dict[str, Any], mode: str = "geminicli") -> bool:
        """更新凭证状态"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            log.debug(f"[DB] update_credential_state 开始: filename={filename}, state_updates={state_updates}, mode={mode}, table={table_name}")

            # 构建动态 SQL
            set_clauses = []
            values = []

            for key, value in state_updates.items():
                if key in self.STATE_FIELDS:
                    if key == "enable_credit" and mode != "antigravity":
                        continue
                    if key in ("error_codes", "error_messages", "model_cooldowns"):
                        # JSON 字段需要序列化
                        set_clauses.append(f"{key} = ?")
                        values.append(json.dumps(value))
                    else:
                        set_clauses.append(f"{key} = ?")
                        values.append(value)

            if not set_clauses:
                log.info(f"[DB] 没有需要更新的状态字段")
                return True

            set_clauses.append("updated_at = unixepoch()")
            values.append(filename)

            log.debug(f"[DB] SQL参数: set_clauses={set_clauses}, values={values}")

            async with sqlite_connect(self._db_path) as db:
                # 精确匹配更新
                sql_exact = f"""
                    UPDATE {table_name}
                    SET {', '.join(set_clauses)}
                    WHERE filename = ?
                """
                log.debug(f"[DB] 执行精确匹配SQL: {sql_exact}")
                log.debug(f"[DB] SQL参数值: {values}")

                result = await db.execute(sql_exact, values)
                updated_count = result.rowcount
                log.debug(f"[DB] 精确匹配 rowcount={updated_count}")

                # 提交前检查
                log.debug(f"[DB] 准备commit，总更新行数={updated_count}")
                await db.commit()
                log.debug(f"[DB] commit完成")

                success = updated_count > 0
                log.debug(f"[DB] update_credential_state 结束: success={success}, updated_count={updated_count}")
                return success

        except Exception as e:
            log.error(f"[DB] Error updating credential state {filename}: {e}")
            return False

    async def get_credential_state(self, filename: str, mode: str = "geminicli") -> Dict[str, Any]:
        """获取凭证状态（不包含error_messages）"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path, single_select=True) as db:
                # 精确匹配
                if mode == "geminicli":
                    async with db.execute(f"""
                        SELECT disabled, error_codes, last_success, user_email, model_cooldowns, preview, tier
                        FROM {table_name} WHERE filename = ?
                    """, (filename,)) as cursor:
                        row = await cursor.fetchone()

                        if row:
                            error_codes_json = row[1] or "[]"
                            model_cooldowns_json = row[4] or "{}"
                            active_cooldowns = _active_model_cooldowns(
                                json.loads(model_cooldowns_json), time.time()
                            )
                            return {
                                "disabled": bool(row[0]),
                                "error_codes": _visible_error_codes(
                                    json.loads(error_codes_json),
                                    mode=mode,
                                    active_cooldowns=active_cooldowns,
                                ),
                                "last_success": row[2] or time.time(),
                                "user_email": row[3],
                                "model_cooldowns": active_cooldowns,
                                "preview": bool(row[5]) if row[5] is not None else True,
                                "tier": row[6] if row[6] is not None else "pro",
                            }

                    # 返回默认状态
                    return {
                        "disabled": False,
                        "error_codes": [],
                        "last_success": time.time(),
                        "user_email": None,
                        "model_cooldowns": {},
                        "preview": True,
                        "tier": "pro",
                    }
                else:
                    # antigravity 模式
                    async with db.execute(
                        f"""
                        SELECT disabled, error_codes, last_success, user_email, model_cooldowns, tier, enable_credit
                        FROM {table_name} WHERE filename = ?
                    """,
                        (filename,),
                    ) as cursor:
                        row = await cursor.fetchone()

                        if row:
                            error_codes_json = row[1] or "[]"
                            model_cooldowns_json = row[4] or "{}"
                            active_cooldowns = _active_model_cooldowns(
                                json.loads(model_cooldowns_json), time.time()
                            )
                            return {
                                "disabled": bool(row[0]),
                                "error_codes": _visible_error_codes(
                                    json.loads(error_codes_json),
                                    mode=mode,
                                    active_cooldowns=active_cooldowns,
                                ),
                                "last_success": row[2] or time.time(),
                                "user_email": row[3],
                                "model_cooldowns": active_cooldowns,
                                "tier": row[5] if row[5] is not None else "pro",
                                "enable_credit": bool(row[6]) if row[6] is not None else False,
                            }

                    # 返回默认状态
                    return {
                        "disabled": False,
                        "error_codes": [],
                        "last_success": time.time(),
                        "user_email": None,
                        "model_cooldowns": {},
                        "tier": "pro",
                        "enable_credit": False,
                    }

        except Exception as e:
            log.error(f"Error getting credential state {filename}: {e}")
            return {}

    async def get_all_credential_states(self, mode: str = "geminicli") -> Dict[str, Dict[str, Any]]:
        """获取所有凭证状态（不包含error_messages）"""
        self._ensure_initialized()

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path) as db:
                if mode == "geminicli":
                    async with db.execute(f"""
                        SELECT filename, disabled, error_codes, last_success,
                               user_email, model_cooldowns, preview, tier
                        FROM {table_name}
                    """) as cursor:
                        rows = await cursor.fetchall()

                        states = {}
                        current_time = time.time()

                        for row in rows:
                            filename = row[0]
                            error_codes_json = row[2] or "[]"
                            model_cooldowns_json = row[5] or "{}"
                            model_cooldowns = _active_model_cooldowns(
                                json.loads(model_cooldowns_json), current_time
                            )

                            states[filename] = {
                                "disabled": bool(row[1]),
                                "error_codes": _visible_error_codes(
                                    json.loads(error_codes_json),
                                    mode=mode,
                                    active_cooldowns=model_cooldowns,
                                ),
                                "last_success": row[3] or time.time(),
                                "user_email": row[4],
                                "model_cooldowns": model_cooldowns,
                                "preview": bool(row[6]) if row[6] is not None else True,
                                "tier": row[7] if row[7] is not None else "pro",
                            }

                        return states
                else:
                    # antigravity 模式
                    async with db.execute(f"""
                        SELECT c.filename, c.disabled, c.error_codes, c.last_success,
                               c.user_email, c.model_cooldowns, c.tier, c.enable_credit,
                               c.call_count, c.rotation_order, COALESCE(w.status, 'off'),
                               c.routing_window_started_at, c.routing_window_count, c.routing_turn, c.usage_resume_at,
                               c.transient_hold_until,
                               CASE WHEN (c.fixed_proxy_ip IS NOT NULL OR g.exclusive_assignment = 1)
                                    AND {_EXCLUSIVE_PROBE_FAILURE}
                                    THEN h.eligibility_checked_at + {EXCLUSIVE_PROBE_RETRY_SECONDS} END
                        FROM {table_name} c
                        LEFT JOIN proxy_groups g ON g.id = c.proxy_group_id
                        LEFT JOIN antigravity_account_health h ON h.credential_name = c.filename
                        LEFT JOIN antigravity_warmup_accounts w
                          ON w.credential_name = c.filename
                    """) as cursor:
                        rows = await cursor.fetchall()

                        states = {}
                        current_time = time.time()

                        for row in rows:
                            filename = row[0]
                            error_codes_json = row[2] or "[]"
                            model_cooldowns_json = row[5] or "{}"
                            model_cooldowns = _active_model_cooldowns(
                                json.loads(model_cooldowns_json), current_time
                            )

                            states[filename] = {
                                "disabled": bool(row[1]),
                                "error_codes": _visible_error_codes(
                                    json.loads(error_codes_json),
                                    mode=mode,
                                    active_cooldowns=model_cooldowns,
                                ),
                                "last_success": row[3] or time.time(),
                                "user_email": row[4],
                                "model_cooldowns": model_cooldowns,
                                "tier": row[6] if row[6] is not None else "pro",
                                "enable_credit": bool(row[7]) if row[7] is not None else False,
                                "call_count": max(int(row[8] or 0), 0),
                                "rotation_order": max(int(row[9] or 0), 0),
                                "warmup_status": row[10],
                                "usage_resume_at": row[14],
                                "transient_hold_until": row[15],
                                "probe_retry_at": row[16],
                                "routing_turn": max(int(row[13] or 0), 0),
                                "routing_count": (
                                    max(int(row[12] or 0), 0)
                                    if row[11] and row[11] > current_time - ROUTING_WINDOW_SECONDS
                                    else 0
                                ),
                            }

                        return states

        except Exception as e:
            log.error(f"Error getting all credential states: {e}")
            return {}

    async def get_credentials_summary(
        self,
        offset: int = 0,
        limit: Optional[int] = None,
        status_filter: str = "all",
        mode: str = "geminicli",
        error_code_filter: Optional[str] = None,
        cooldown_filter: Optional[str] = None,
        preview_filter: Optional[str] = None,
        tier_filter: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        获取凭证的摘要信息（不包含完整凭证数据）- 支持分页和状态筛选

        Args:
            offset: 跳过的记录数（默认0）
            limit: 返回的最大记录数（None表示返回所有）
            status_filter: 状态筛选（all=全部, enabled=仅启用, disabled=仅禁用）
            mode: 凭证模式 ("geminicli" 或 "antigravity")
            error_code_filter: 错误码筛选（格式如"400"或"403"，筛选包含该错误码的凭证）
            cooldown_filter: 冷却状态筛选（"in_cooldown"=冷却中, "no_cooldown"=未冷却）
            preview_filter: Preview筛选（"preview"=支持preview, "no_preview"=不支持preview，仅geminicli模式有效）
            tier_filter: tier筛选（"free", "plus", "pro", "ultra"）

        Returns:
            包含 items（凭证列表）、total（总数）、offset、limit 的字典
        """
        self._ensure_initialized()

        try:
            # 根据 mode 选择表名
            table_name = self._get_table_name(mode)

            async with sqlite_connect(self._db_path) as db:
                # 先计算全局统计数据（不受筛选条件影响）
                global_stats = {"total": 0, "normal": 0, "disabled": 0}
                async with db.execute(f"""
                    SELECT disabled, COUNT(*) FROM {table_name} GROUP BY disabled
                """) as stats_cursor:
                    stats_rows = await stats_cursor.fetchall()
                    for disabled, count in stats_rows:
                        global_stats["total"] += count
                        if disabled:
                            global_stats["disabled"] = count
                        else:
                            global_stats["normal"] = count

                # 构建WHERE子句
                where_clauses = []
                count_params = []

                if status_filter == "enabled":
                    where_clauses.append("disabled = 0")
                elif status_filter == "disabled":
                    where_clauses.append("disabled = 1")

                filter_value = None
                filter_int = None
                filter_none = False
                if error_code_filter and str(error_code_filter).strip().lower() != "all":
                    if str(error_code_filter).strip().lower() == "none":
                        filter_none = True
                    else:
                        filter_value = str(error_code_filter).strip()
                        try:
                            filter_int = int(filter_value)
                        except ValueError:
                            filter_int = None

                # 构建WHERE子句
                where_clause = ""
                if where_clauses:
                    where_clause = "WHERE " + " AND ".join(where_clauses)

                # 先获取所有数据（用于冷却筛选，因为需要在Python中判断）
                if mode == "geminicli":
                    all_query = f"""
                        SELECT filename, disabled, error_codes, last_success,
                               user_email, rotation_order, model_cooldowns, preview, tier
                        FROM {table_name}
                        {where_clause}
                        ORDER BY rotation_order
                    """
                else:
                    all_query = f"""
                        SELECT a.filename, a.disabled, a.error_codes, a.last_success,
                               a.user_email, a.rotation_order, a.model_cooldowns,
                               a.tier, a.enable_credit, a.proxy_mode, a.proxy_group_id,
                               a.bound_proxy_node_id, n.name,
                               h.egress_ip, h.egress_country, h.binding_status,
                               h.eligibility_status, h.eligibility_checked_at,
                               h.last_403_category, h.last_403_reason,
                               h.eligibility_reason, a.transient_hold_until
                        FROM {table_name} a
                        LEFT JOIN proxy_group_nodes n ON n.id = a.bound_proxy_node_id
                        LEFT JOIN antigravity_account_health h
                               ON h.credential_name = a.filename
                        {where_clause}
                        ORDER BY a.rotation_order
                    """

                async with db.execute(all_query, count_params) as cursor:
                    all_rows = await cursor.fetchall()

                    current_time = time.time()
                    all_summaries = []

                    for row in all_rows:
                        filename = row[0]
                        error_codes_json = row[2] or "[]"
                        model_cooldowns_json = row[6] or "{}"
                        active_cooldowns = _active_model_cooldowns(
                            json.loads(model_cooldowns_json), current_time
                        )
                        error_codes = _visible_error_codes(
                            json.loads(error_codes_json),
                            mode=mode,
                            active_cooldowns=active_cooldowns,
                        )

                        # 筛选无错误的凭证
                        if filter_none:
                            if error_codes:
                                continue

                        if filter_value:
                            match = False
                            for code in error_codes:
                                if code == filter_value or code == filter_int:
                                    match = True
                                    break
                                if isinstance(code, str) and filter_int is not None:
                                    try:
                                        if int(code) == filter_int:
                                            match = True
                                            break
                                    except ValueError:
                                        pass
                            if not match:
                                continue

                        summary = {
                            "filename": filename,
                            "disabled": bool(row[1]),
                            "error_codes": error_codes,
                            "last_success": row[3] or current_time,
                            "user_email": row[4],
                            "rotation_order": row[5],
                            "model_cooldowns": active_cooldowns,
                            "tier": row[8] if mode == "geminicli" and row[8] is not None else (
                                row[7] if mode != "geminicli" and row[7] is not None else "pro"
                            ),
                        }

                        if mode != "geminicli":
                            summary["transient_hold_until"] = row[21]
                            summary["enable_credit"] = bool(row[8]) if row[8] is not None else False
                            summary["proxy_mode"] = row[9] or "inherit"
                            summary["proxy_group_id"] = row[10]
                            summary["bound_proxy_node_id"] = row[11]
                            summary["bound_proxy_node_name"] = row[12]
                            summary["egress_ip"] = row[13]
                            summary["egress_country"] = row[14]
                            summary["binding_status"] = row[15] or "unchecked"
                            summary["eligibility_status"] = row[16] or "unchecked"
                            summary["eligibility_checked_at"] = row[17]
                            summary["last_403_category"] = row[18]
                            # 代理换绑/失败原因（PX6 到期等），供账号列表展示。
                            summary["eligibility_reason"] = row[20] if len(row) > 20 else None
                            # 条款封禁（TOS_VIOLATION）：永久停用，需要提交申诉。
                            tos_text = " ".join(
                                str(part or "") for part in (row[19], row[20])
                            ).lower()
                            summary["tos_banned"] = bool(
                                row[18] == "account_forbidden"
                                or "terms of service" in tos_text
                                or "tos_violation" in tos_text
                            )

                        if mode == "geminicli":
                            summary["preview"] = bool(row[7]) if row[7] is not None else True

                            if preview_filter:
                                preview_value = summary.get("preview", True)
                                if preview_filter == "preview" and not preview_value:
                                    continue
                                elif preview_filter == "no_preview" and preview_value:
                                    continue

                        # 应用tier筛选
                        if tier_filter and tier_filter in ("free", "plus", "pro", "ultra"):
                            if summary["tier"] != tier_filter:
                                continue

                        # 应用冷却筛选
                        if cooldown_filter == "in_cooldown":
                            # 只保留有冷却的凭证
                            if active_cooldowns:
                                all_summaries.append(summary)
                        elif cooldown_filter == "no_cooldown":
                            # 只保留没有冷却的凭证
                            if not active_cooldowns:
                                all_summaries.append(summary)
                        else:
                            # 不筛选冷却状态
                            all_summaries.append(summary)

                    # 应用分页
                    total_count = len(all_summaries)
                    if limit is not None:
                        summaries = all_summaries[offset:offset + limit]
                    else:
                        summaries = all_summaries[offset:]

                    if mode == "antigravity" and summaries:
                        from config import get_dingtalk_alert_threshold, get_dingtalk_alert_window_minutes

                        window = await get_dingtalk_alert_window_minutes()
                        threshold = await get_dingtalk_alert_threshold()
                        # One indexed window scan; successful calls do not erase recent failures.
                        async with db.execute(
                            """SELECT r.credential_name, COUNT(*), MAX(r.created_at)
                               FROM call_records r
                               JOIN antigravity_credentials a ON a.filename = r.credential_name
                               WHERE r.created_at >= ? AND r.channel = 'antigravity'
                                 AND r.status_code = 502 AND r.success = 0
                                 AND r.created_at - COALESCE(r.gateway_seconds, 0)
                                     >= COALESCE(a.proxy_bound_at, 0)
                               GROUP BY r.credential_name""",
                            (time.time() - window * 60,),
                        ) as error_cursor:
                            recent = {row[0]: (row[1], row[2]) for row in await error_cursor.fetchall()}
                        for summary in summaries:
                            count, last_at = recent.get(summary["filename"], (0, None))
                            summary["proxy_502_warning"] = {
                                "count": count, "last_at": last_at,
                                "window_minutes": window, "threshold": threshold,
                                "flagged": count >= threshold,
                            }

                    return {
                        "items": summaries,
                        "total": total_count,
                        "offset": offset,
                        "limit": limit,
                        "stats": global_stats,
                    }

        except Exception as e:
            log.error(f"Error getting credentials summary: {e}")
            return {
                "items": [],
                "total": 0,
                "offset": offset,
                "limit": limit,
                "stats": {"total": 0, "normal": 0, "disabled": 0},
            }

    async def get_duplicate_credentials_by_email(self, mode: str = "geminicli") -> Dict[str, Any]:
        """
        获取按邮箱分组的重复凭证信息（只查询邮箱和文件名，不加载完整凭证数据）
        用于去重操作

        Args:
            mode: 凭证模式 ("geminicli" 或 "antigravity")

        Returns:
            包含 email_groups（邮箱分组）、duplicate_count（重复数量）、no_email_count（无邮箱数量）的字典
        """
        self._ensure_initialized()

        try:
            # 根据 mode 选择表名
            table_name = self._get_table_name(mode)

            async with sqlite_connect(self._db_path) as db:
                # 查询所有凭证的文件名和邮箱（不加载完整凭证数据）
                query = f"""
                    SELECT filename, user_email
                    FROM {table_name}
                    ORDER BY filename
                """

                async with db.execute(query) as cursor:
                    rows = await cursor.fetchall()

                    # 按邮箱分组
                    email_to_files = {}
                    no_email_files = []

                    for filename, user_email in rows:
                        if user_email:
                            if user_email not in email_to_files:
                                email_to_files[user_email] = []
                            email_to_files[user_email].append(filename)
                        else:
                            no_email_files.append(filename)

                    # 找出重复的邮箱组
                    duplicate_groups = []
                    total_duplicate_count = 0

                    for email, files in email_to_files.items():
                        if len(files) > 1:
                            # 保留第一个文件，其他为重复
                            duplicate_groups.append({
                                "email": email,
                                "kept_file": files[0],
                                "duplicate_files": files[1:],
                                "duplicate_count": len(files) - 1,
                            })
                            total_duplicate_count += len(files) - 1

                    return {
                        "email_groups": email_to_files,
                        "duplicate_groups": duplicate_groups,
                        "duplicate_count": total_duplicate_count,
                        "no_email_files": no_email_files,
                        "no_email_count": len(no_email_files),
                        "unique_email_count": len(email_to_files),
                        "total_count": len(rows),
                    }

        except Exception as e:
            log.error(f"Error getting duplicate credentials by email: {e}")
            return {
                "email_groups": {},
                "duplicate_groups": [],
                "duplicate_count": 0,
                "no_email_files": [],
                "no_email_count": 0,
                "unique_email_count": 0,
                "total_count": 0,
            }

    # ============ 配置管理（内存缓存）============

    async def migrate_agy_base_prompt_default(self) -> None:
        """Serialize the one-time upgrade with other workers and explicit panel saves."""
        self._ensure_initialized()
        async with sqlite_connect(self._db_path) as db:
            # The shared adapters translate this into a transaction lock on PG and MySQL.
            await db.execute("BEGIN IMMEDIATE")
            async with db.execute("SELECT key, value FROM config WHERE key IN (?, ?)",
                                  (AGY_BASE_PROMPT_KEY, AGY_BASE_PROMPT_DEFAULT_MARKER)) as cursor:
                values = {key: _decode_config_value(raw) for key, raw in await cursor.fetchall()}
            if AGY_BASE_PROMPT_DEFAULT_MARKER not in values:
                current = values.get(AGY_BASE_PROMPT_KEY)
                if isinstance(current, str):
                    current = current.strip().lower() in ("true", "1", "yes", "on")
                if isinstance(current, (bool, int)) and not current:
                    await db.execute("UPDATE config SET value = ?, updated_at = unixepoch() WHERE key = ?",
                                     ("true", AGY_BASE_PROMPT_KEY))
                    values[AGY_BASE_PROMPT_KEY] = True
                await db.execute("INSERT INTO config (key, value, updated_at) VALUES (?, ?, unixepoch())",
                                 (AGY_BASE_PROMPT_DEFAULT_MARKER, "true"))
                values[AGY_BASE_PROMPT_DEFAULT_MARKER] = True
            await db.commit()
        # Publish the locked snapshot even when another worker already migrated.
        if AGY_BASE_PROMPT_KEY not in values:
            self._config_cache.pop(AGY_BASE_PROMPT_KEY, None)
        self._config_cache.update(values)

    async def set_config(self, key: str, value: Any) -> bool:
        """设置配置（写入数据库 + 更新内存缓存）"""
        self._ensure_initialized()

        try:
            async with sqlite_connect(self._db_path) as db:
                if key in (AGY_BASE_PROMPT_KEY, "antigravity_account_usage"):
                    await db.execute("BEGIN IMMEDIATE")
                if key == AGY_BASE_PROMPT_KEY:
                    # An explicit choice also wins if startup migration failed or was deferred.
                    await db.execute("""INSERT INTO config (key, value, updated_at) VALUES (?, ?, unixepoch())
                                        ON CONFLICT(key) DO NOTHING""", (AGY_BASE_PROMPT_DEFAULT_MARKER, "true"))
                if key == "antigravity_account_usage":
                    async with db.execute("SELECT value FROM config WHERE key = ?", (key,)) as cursor:
                        previous = await cursor.fetchone()
                    if previous is None or json.loads(previous[0]) != value:
                        await db.execute("UPDATE antigravity_credentials SET usage_resume_at = 0 WHERE usage_resume_at > 0")
                await db.execute("""
                    INSERT INTO config (key, value, updated_at)
                    VALUES (?, ?, unixepoch())
                    ON CONFLICT(key) DO UPDATE SET
                        value = excluded.value,
                        updated_at = excluded.updated_at
                """, (key, json.dumps(value)))
                await db.commit()

            # 更新内存缓存
            if key == AGY_BASE_PROMPT_KEY:
                self._config_cache[AGY_BASE_PROMPT_DEFAULT_MARKER] = True
            self._config_cache[key] = value
            return True

        except Exception as e:
            log.error(f"Error setting config {key}: {e}")
            return False

    async def reload_config_cache(self):
        """重新加载配置缓存（在批量修改配置后调用）"""
        self._ensure_initialized()
        self._config_loaded = False
        await self._load_config_cache()
        log.info("Config cache reloaded from database")

    async def get_config(self, key: str, default: Any = None) -> Any:
        """获取配置（从内存缓存）"""
        self._ensure_initialized()
        return self._config_cache.get(key, default)

    async def get_all_config(self) -> Dict[str, Any]:
        """获取所有配置（从内存缓存）"""
        self._ensure_initialized()
        return self._config_cache.copy()

    async def delete_config(self, key: str) -> bool:
        """删除配置"""
        self._ensure_initialized()

        try:
            async with sqlite_connect(self._db_path) as db:
                await db.execute("DELETE FROM config WHERE key = ?", (key,))
                await db.commit()

            # 从内存缓存移除
            self._config_cache.pop(key, None)
            return True

        except Exception as e:
            log.error(f"Error deleting config {key}: {e}")
            return False

    async def get_credential_errors(self, filename: str, mode: str = "geminicli") -> Dict[str, Any]:
        """
        专门获取凭证的错误信息（包含 error_codes 和 error_messages）

        Args:
            filename: 凭证文件名
            mode: 凭证模式 ("geminicli" 或 "antigravity")

        Returns:
            包含 error_codes 和 error_messages 的字典
        """
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path) as db:
                # 精确匹配
                async with db.execute(f"""
                    SELECT error_codes, error_messages FROM {table_name} WHERE filename = ?
                """, (filename,)) as cursor:
                    row = await cursor.fetchone()

                    if row:
                        error_codes_json = row[0] or '[]'
                        error_messages_json = row[1] or '[]'
                        return {
                            "filename": filename,
                            "error_codes": json.loads(error_codes_json),
                            "error_messages": json.loads(error_messages_json),
                        }

                # 凭证不存在，返回空错误信息
                return {
                    "filename": filename,
                    "error_codes": [],
                    "error_messages": [],
                }

        except Exception as e:
            log.error(f"Error getting credential errors {filename}: {e}")
            return {
                "filename": filename,
                "error_codes": [],
                "error_messages": [],
                "error": str(e)
            }

    # ============ 模型级冷却管理 ============

    async def set_model_cooldown(
        self,
        filename: str,
        model_name: str,
        cooldown_until: Optional[float],
        mode: str = "geminicli"
    ) -> bool:
        """
        设置特定模型的冷却时间

        Args:
            filename: 凭证文件名
            model_name: 模型名（完整模型名，如 "gemini-2.0-flash-exp"）
            cooldown_until: 冷却截止时间戳（None 表示清除冷却）
            mode: 凭证模式 ("geminicli" 或 "antigravity")

        Returns:
            是否成功
        """
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            json_path = '$.' + json.dumps(model_name, ensure_ascii=False)
            async with sqlite_connect(self._db_path) as db:
                # 原子修改指定键，避免并发写不同模型时整量 JSON 覆盖。
                if cooldown_until is None:
                    expression = "json_remove(COALESCE(model_cooldowns, '{}'), :path)"
                elif self.main_mysql:
                    expression = """JSON_SET(COALESCE(model_cooldowns,'{}'), :path,
                        CAST(CASE WHEN JSON_TYPE(JSON_EXTRACT(model_cooldowns,:path)) IN ('INTEGER','DOUBLE','DECIMAL')
                             AND JSON_EXTRACT(model_cooldowns,:path) > UNIX_TIMESTAMP()
                             AND JSON_EXTRACT(model_cooldowns,:path) > :deadline
                             THEN JSON_EXTRACT(model_cooldowns,:path) ELSE :deadline_json END AS JSON))"""
                else:
                    # 仅有效的数值截止时间参与比较，短冷却不能缩短既有长冷却。
                    expression = """json_set(COALESCE(model_cooldowns, '{}'), :path,
                        json(CASE
                            WHEN json_type(model_cooldowns, :path) IN ('integer', 'real')
                                 AND json_extract(model_cooldowns, :path) > unixepoch()
                                 AND json_extract(model_cooldowns, :path) > :deadline
                            THEN model_cooldowns -> :path
                            ELSE :deadline_json
                        END))"""
                result = await db.execute(f"""
                    UPDATE {table_name}
                    SET model_cooldowns = {expression},
                        updated_at = unixepoch()
                    WHERE filename = :filename
                """, {
                    "path": json_path,
                    "deadline": cooldown_until,
                    "deadline_json": json.dumps(cooldown_until),
                    "filename": filename,
                })
                await db.commit()
                if result.rowcount == 0:
                    log.warning(f"Credential {filename} not found")
                    return False

                log.debug(f"Set model cooldown: {filename}, model_name={model_name}, cooldown_until={cooldown_until}")
                return True

        except Exception as e:
            log.error(f"Error setting model cooldown for {filename}: {e}")
            return False

    async def clear_all_model_cooldowns(
        self,
        filename: str,
        mode: str = "geminicli"
    ) -> bool:
        """清除某个凭证的所有模型冷却时间"""
        self._ensure_initialized()

        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            async with sqlite_connect(self._db_path) as db:
                result = await db.execute(f"""
                    UPDATE {table_name}
                    SET model_cooldowns = '{{}}',
                        updated_at = unixepoch()
                    WHERE filename = ?
                """, (filename,))
                updated_count = result.rowcount
                await db.commit()

            if updated_count == 0:
                log.warning(f"Credential {filename} not found")
                return False

            log.debug(f"Cleared all model cooldowns: {filename} (mode={mode})")
            return True

        except Exception as e:
            log.error(f"Error clearing all model cooldowns for {filename}: {e}")
            return False

    async def record_late_success(self, filename: str, mode: str = "antigravity") -> None:
        """Observe late success without clearing newer errors, holds or bans."""
        self._ensure_initialized()
        table = self._get_table_name(mode)
        async with sqlite_connect(self._db_path) as db:
            await db.execute(
                f"UPDATE {table} SET last_success = unixepoch() WHERE filename = ?",
                (os.path.basename(filename),),
            )
            await db.commit()

    async def record_success(
        self,
        filename: str,
        model_name: Optional[str] = None,
        mode: str = "geminicli"
    ) -> None:
        """
        成功调用后的条件写入：
        - 只有当前 error_codes 非空时才清除错误并写 last_success
        - Antigravity 仅清除本模型已过期的冷却，保留其他在飞请求新记录的活跃冷却
        - GeminiCLI 保持成功即清除本模型冷却的行为
        通过 SQL WHERE 条件匹配实现
        """
        self._ensure_initialized()
        filename = os.path.basename(filename)

        try:
            table_name = self._get_table_name(mode)
            if self._success_reader is not None and mode == "antigravity":
                # A healthy account needs no write. Read one SQLite snapshot on
                # a shared reader before entering the serialized repair path.
                rows = await self._success_reader.execute_fetchall("""
                    SELECT c.error_codes, c.model_cooldowns, EXISTS (
                        SELECT 1 FROM antigravity_account_health h WHERE h.credential_name = ?
                        AND (h.last_403_category IS NOT NULL OR
                             h.eligibility_status IN ('geo_blocked','account_blocked','validation_required','error')
                             OR h.binding_status IN ('proxy_drift','proxy_failed'))),
                        COALESCE(c.transient_error_count, 0)
                    FROM antigravity_credentials c WHERE c.filename = ?
                """, (filename, filename))
                if rows:
                    errors, raw_cooldowns, unhealthy, transient_count = rows[0]
                    cooldowns = json.loads(raw_cooldowns or '{}')
                    if (errors in (None, '', '[]') and not unhealthy and not transient_count and
                            (model_name not in cooldowns or model_name in _active_model_cooldowns(cooldowns, time.time()))):
                        return
            # 成功响应可能在短时间内大量并发到达。这里只允许一个 SQLite
            # 成功状态事务持有连接，防止 aiosqlite 连接/线程堆积耗尽 nofile。
            async with measured_db_lock(self._success_write_lock, "success_lock_wait", "success_locked_work"):
                async with sqlite_connect(self._db_path) as db:

                    # 条件写入：只有 error_codes 非空时才触发
                    await db.execute(f"""
                        UPDATE {table_name}
                        SET last_success = unixepoch(),
                            error_codes   = '[]',
                            error_messages = '{{}}',
                            updated_at    = unixepoch()
                        WHERE filename = ?
                          AND (error_codes IS NOT NULL AND error_codes != '[]' AND error_codes != '')
                    """, (filename,))

                    # 旧在飞成功不能抹去新 429；Antigravity 仅清过期冷却。
                    if model_name:
                        async with db.execute(f"""
                            SELECT model_cooldowns FROM {table_name} WHERE filename = ?
                        """ + (" FOR UPDATE" if self.main_postgres else ""), (filename,)) as cursor:
                            row = await cursor.fetchone()
                            if row:
                                cooldowns = json.loads(row[0] or '{}')
                                active_cooldowns = _active_model_cooldowns(cooldowns, time.time())
                                if model_name in cooldowns and (
                                    mode != "antigravity" or model_name not in active_cooldowns
                                ):
                                    cooldowns.pop(model_name)
                                    await db.execute(f"""
                                        UPDATE {table_name}
                                        SET model_cooldowns = ?, updated_at = unixepoch()
                                        WHERE filename = ?
                                    """, (json.dumps(cooldowns), filename))

                    if mode == "antigravity":
                        # 一次真实 API 成功比陈旧的 403/地区缓存更可信。清除
                        # 账号级红色状态；本模型仍未到期的冷却不受成功响应影响。
                        await db.execute("""
                            UPDATE antigravity_account_health
                            SET binding_status = CASE
                                    WHEN binding_status IN ('proxy_drift', 'proxy_failed')
                                    THEN 'healthy' ELSE binding_status END,
                                eligibility_status = 'eligible',
                                eligibility_reason = NULL,
                                eligibility_checked_at = unixepoch(),
                                last_403_category = NULL,
                                last_403_reason = NULL,
                                last_403_at = NULL,
                                updated_at = unixepoch()
                            WHERE credential_name = ?
                              AND (
                                  last_403_category IS NOT NULL
                                  OR eligibility_status IN (
                                      'geo_blocked', 'account_blocked',
                                      'validation_required', 'error'
                                  )
                                  OR binding_status IN ('proxy_drift', 'proxy_failed')
                              )
                        """, (filename,))

                        # 一次成功只清计数，不动冷却窗口；放量由 warmup 组件负责
                        await db.execute("""
                            UPDATE antigravity_credentials
                            SET transient_error_count = 0,
                                transient_error_at = 0,
                                updated_at = unixepoch()
                            WHERE filename = ?
                              AND COALESCE(transient_error_count, 0) > 0
                        """, (filename,))

                    await db.commit()

        except Exception as e:
            log.error(f"Error recording success for {filename}: {e}")

    async def recover_expired_transient_holds(self) -> list[str]:
        """冷却到期的账号直接回到轮转，返回本次解除的账号。

        2026-12-01 起**取消**「5xx 冷却到期 → 转入养号 level 0」这一步：

        - 5xx 冷却（默认 12h）本身就是给账号的休息窗口，到期即回到正常轮转；
        - 旧逻辑把每一个吃过 5xx 的号都按到 warmup level 0，等于让「上游抖动」
          变成「账号被降速」，同时污染养号看板的档位分布；
        - 真正需要低量起步的是**新导入的账号**，那条路径已改为导入时强制进养号
          （``_force_warmup_for_new_credential``），与 5xx 无关。

        判定只看冷却窗口本身，不看 ``transient_error_count``：窗口内的任何一次
        成功（例如面板「消息测试」）都会把计数清零，若以计数为前提，到期时
        就匹配不到这些账号，窗口残留、账号一直卡在冷却里。
        """
        self._ensure_initialized()
        now = time.time()
        try:
            async with sqlite_connect(self._db_path) as db:
                if not self.main_postgres:
                    await db.execute("BEGIN IMMEDIATE")
                async with db.execute(
                    """SELECT filename FROM antigravity_credentials
                       WHERE COALESCE(disabled, 0) = 0
                         AND COALESCE(transient_hold_until, 0) > 0
                         AND COALESCE(transient_hold_until, 0) <= ?""",
                    (now,),
                ) as cursor:
                    names = [row[0] for row in await cursor.fetchall()]
                if not names:
                    await db.rollback()
                    return []
                placeholders = ",".join("?" for _ in names)
                await db.execute(
                    f"""UPDATE antigravity_credentials
                        SET transient_hold_until = 0,
                            transient_error_count = 0,
                            transient_error_at = 0,
                            updated_at = ?
                        WHERE filename IN ({placeholders})""",
                    [now, *names],
                )
                await db.commit()
        except Exception as exc:  # noqa: BLE001 - 恢复流程不得影响选号
            log.warning(f"[ANTIGRAVITY TRANSIENT] 冷却到期迁移失败: {type(exc).__name__}: {exc}")
            return []
        log.warning(
            f"[ANTIGRAVITY TRANSIENT] {len(names)} 个账号 5xx 冷却到期，直接回到轮转（不再转养号）"
        )
        return names

    async def demote_antigravity_rotation(self, filename: str, steps: int = 2) -> int:
        """把账号在「账号轮转队列」里往后挪 ``steps`` 位（容量型 503 的软降权）。

        不做冷却、不禁用：该账号仍然可以被选中，只是要等队列里前面的号先轮过。
        用一次容量 503 换一次「排后面」，避免同一个号在窗口内被连着反复选中。
        返回新的 routing_turn；账号不存在或已停用时返回 0。
        """
        self._ensure_initialized()
        filename = os.path.basename(filename)
        steps = max(int(steps), 1)
        table = self._get_table_name("antigravity")
        try:
            async with sqlite_connect(self._db_path) as db:
                if self.main_postgres:
                    await db.execute("BEGIN IMMEDIATE")
                cursor = await db.execute(
                    f"""UPDATE {table}
                        SET routing_turn = (
                                SELECT COALESCE(MAX(routing_turn), 0) + ? FROM {table}
                            ),
                            updated_at = unixepoch()
                        WHERE filename = ? AND disabled = 0""",
                    (steps, filename),
                )
                changed = int(getattr(cursor, "rowcount", 0) or 0)
                await db.commit()
                if not changed:
                    return 0
                async with db.execute(
                    f"SELECT COALESCE(routing_turn, 0) FROM {table} WHERE filename = ?",
                    (filename,),
                ) as probe:
                    row = await probe.fetchone()
                return int((row or [0])[0] or 0)
        except Exception as exc:  # noqa: BLE001 - 降权失败不能影响请求
            log.warning(f"Error demoting rotation for {filename}: {exc}")
            return 0

    async def record_antigravity_relay_failure(
        self,
        credential_name: str,
        tag: str,
        reason: str = "",
        status_code: Optional[int] = None,
    ) -> None:
        """记一次侧车传输层失败（上游未应答）。

        这类失败不代表账号有问题，因此不进 ``error_codes``；但需要在面板可见，
        否则一次连接抖动只能靠翻日志才能发现。
        """
        self._ensure_initialized()
        now = time.time()
        payload = (
            now, credential_name, status_code,
            (tag or "unknown")[:64], (reason or "")[:400],
        )
        try:
            async with sqlite_connect(self._db_path) as db:
                await db.execute(
                    "INSERT INTO antigravity_relay_failures"
                    "(created_at, credential_name, status_code, tag, reason) "
                    "VALUES (?,?,?,?,?)",
                    payload,
                )
                # 7 天窗口、最多 20000 条：抖动是高频低价值事件，不需要长期留存。
                await db.execute(
                    "DELETE FROM antigravity_relay_failures WHERE created_at < ?",
                    (now - 7 * 86400,),
                )
                await db.execute(
                    """DELETE FROM antigravity_relay_failures WHERE id <= (
                           SELECT cutoff FROM (
                               SELECT MAX(id) - 20000 AS cutoff FROM antigravity_relay_failures
                           ) AS relay_limit
                       )"""
                )
                await db.commit()
        except Exception as exc:  # noqa: BLE001 - 留痕失败不能影响请求
            log.debug(f"记录传输层失败事件失败: {exc}")

    async def list_antigravity_relay_failures(
        self, limit: int = 20, window_seconds: float = 86400
    ) -> Dict[str, Any]:
        """返回最近的传输层失败、按 tag 的计数，以及窗口内的总数。"""
        self._ensure_initialized()
        limit = max(1, min(int(limit), 200))
        now = time.time()
        since = now - float(window_seconds)
        items: list[Dict[str, Any]] = []
        buckets: list[Dict[str, Any]] = []
        total = 0
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                "SELECT created_at, credential_name, status_code, tag, reason "
                "FROM antigravity_relay_failures ORDER BY id DESC LIMIT ?",
                (limit,),
            ) as cursor:
                for row in await cursor.fetchall():
                    items.append({
                        "created_at": float(row[0]),
                        "credential_name": row[1],
                        "status_code": int(row[2]) if row[2] is not None else None,
                        "tag": row[3],
                        "reason": row[4],
                    })
            async with db.execute(
                "SELECT tag, COUNT(*) FROM antigravity_relay_failures "
                "WHERE created_at >= ? GROUP BY tag ORDER BY COUNT(*) DESC",
                (since,),
            ) as cursor:
                for row in await cursor.fetchall():
                    buckets.append({"tag": row[0], "count": int(row[1])})
                    total += int(row[1])
        return {
            "items": items,
            "buckets": buckets,
            "total_in_window": total,
            "window_seconds": float(window_seconds),
        }

    async def hold_antigravity_transient(
        self,
        filename: str,
        seconds: float = 600,
        status_code: Optional[int] = None,
        *,
        relay_failure: bool = False,
    ) -> float:
        """把账号放进就地冷却窗口，不改 ``disabled``。

        窗口时长由 ``src.antigravity_failure_policy`` 唯一给出：账号级 5xx 取
        配置 ``antigravity_transient_hold_seconds``（默认 12h），侧车合成的
        传输层失败只压一跳（60s）。存储层不再自行分档或做阶梯试探。

        同一窗口内的重复/并发失败只返回已有截止时间，不叠加、不延长，保证
        「一次故障只产生一个窗口」。``relay_failure`` 为真时窗口被压到
        ``RELAY_HOLD_SECONDS``，且已有窗口保持不延长（传输层失败不归咎账号）。
        """
        self._ensure_initialized()
        filename = os.path.basename(filename)
        now = time.time()
        window = max(float(seconds or 0), 0.0)
        if window <= 0:
            return 0.0
        hold_until = 0.0
        advanced = False
        try:
            async with sqlite_connect(self._db_path) as db:
                # Serialize the read and update of this account's hold window.
                if not self.main_postgres:
                    await db.execute("BEGIN IMMEDIATE")
                async with db.execute(
                    """SELECT COALESCE(transient_hold_until, 0),
                              COALESCE(transient_error_count, 0)
                       FROM antigravity_credentials WHERE filename = ?"""
                    + (" FOR UPDATE" if self.main_postgres else ""),
                    (filename,),
                ) as cursor:
                    row = await cursor.fetchone()
                if row is None:
                    await db.rollback()
                    return 0.0
                current_hold = float(row[0] or 0.0)
                count = max(int(row[1] or 0), 0)
                if current_hold > now:
                    # 窗口已存在：并发失败、重试回环、传输层抖动都不得改写它。
                    await db.rollback()
                    return current_hold
                hold_until = now + window
                await db.execute(
                    """UPDATE antigravity_credentials
                       SET transient_hold_until = ?, transient_error_count = ?,
                           transient_error_at = ?, updated_at = ?
                       WHERE filename = ?""",
                    (hold_until, count + 1, now, now, filename),
                )
                await db.commit()
                advanced = True
            if advanced:
                log.warning(
                    f"[ANTIGRAVITY TRANSIENT] {filename} 上游 {status_code} 触发就地冷却 "
                    f"{int(hold_until - now)}s（不封号）"
                )
        except Exception as e:
            log.error(f"Error holding transient credential {filename}: {e}")
        return hold_until

    async def increment_model_stats(
        self,
        filename: str,
        model_name: str,
        success: bool,
        status_code: Optional[int] = None,
        mode: str = "geminicli",
        upstream_seconds: Optional[float] = None,
        gateway_seconds: Optional[float] = None,
    ) -> None:
        """累计「凭证 × 模型」的调用成功/失败次数（供面板成功率统计）。

        同时写两行：全量累计（credential_model_stats）和按日累计
        （credential_model_stats_daily，stat_date 按北京时间划分，与面板显示一致）。
        upstream_seconds / gateway_seconds 非 None 时累加耗时并 +1 计数（供求均值）。
        """
        self._ensure_initialized()
        if not model_name:
            return
        filename = os.path.basename(filename)
        stat_date = datetime.now(timezone(timedelta(hours=8))).date().isoformat()
        if self._pg_stats is not None:
            await self._pg_stats.increment(mode, stat_date, filename, model_name, success,
                                           status_code, upstream_seconds, gateway_seconds)
            return
        upstream_inc = float(upstream_seconds) if upstream_seconds is not None else 0.0
        upstream_cnt = 1 if upstream_seconds is not None else 0
        gateway_inc = float(gateway_seconds) if gateway_seconds is not None else 0.0
        gateway_cnt = 1 if gateway_seconds is not None else 0

        try:
            # 与成功状态写入同理：串行化轻量统计写入，避免高并发下连接堆积
            async with measured_db_lock(self._stats_write_lock, "model_stats_lock_wait", "model_stats_locked_work"):
                async with sqlite_connect(self._db_path) as db:
                    await db.execute("""
                        INSERT INTO credential_model_stats
                            (mode, credential_name, model_name,
                             success_count, failed_count, last_status,
                             upstream_total_seconds, upstream_timed_count,
                             gateway_total_seconds, gateway_timed_count,
                             updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch())
                        ON CONFLICT (mode, credential_name, model_name) DO UPDATE SET
                            success_count = credential_model_stats.success_count + excluded.success_count,
                            failed_count  = credential_model_stats.failed_count + excluded.failed_count,
                            last_status   = excluded.last_status,
                            upstream_total_seconds = credential_model_stats.upstream_total_seconds + excluded.upstream_total_seconds,
                            upstream_timed_count   = credential_model_stats.upstream_timed_count + excluded.upstream_timed_count,
                            gateway_total_seconds  = credential_model_stats.gateway_total_seconds + excluded.gateway_total_seconds,
                            gateway_timed_count    = credential_model_stats.gateway_timed_count + excluded.gateway_timed_count,
                            updated_at    = excluded.updated_at
                    """, (
                        mode, filename, model_name,
                        1 if success else 0,
                        0 if success else 1,
                        status_code,
                        upstream_inc, upstream_cnt,
                        gateway_inc, gateway_cnt,
                    ))
                    await db.execute("""
                        INSERT INTO credential_model_stats_daily
                            (mode, stat_date, credential_name, model_name,
                             success_count, failed_count, last_status,
                             upstream_total_seconds, upstream_timed_count,
                             gateway_total_seconds, gateway_timed_count,
                             updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, unixepoch())
                        ON CONFLICT (mode, stat_date, credential_name, model_name)
                        DO UPDATE SET
                            success_count = credential_model_stats_daily.success_count + excluded.success_count,
                            failed_count  = credential_model_stats_daily.failed_count + excluded.failed_count,
                            last_status   = excluded.last_status,
                            upstream_total_seconds = credential_model_stats_daily.upstream_total_seconds + excluded.upstream_total_seconds,
                            upstream_timed_count   = credential_model_stats_daily.upstream_timed_count + excluded.upstream_timed_count,
                            gateway_total_seconds  = credential_model_stats_daily.gateway_total_seconds + excluded.gateway_total_seconds,
                            gateway_timed_count    = credential_model_stats_daily.gateway_timed_count + excluded.gateway_timed_count,
                            updated_at    = excluded.updated_at
                    """, (
                        mode, stat_date, filename, model_name,
                        1 if success else 0,
                        0 if success else 1,
                        status_code,
                        upstream_inc, upstream_cnt,
                        gateway_inc, gateway_cnt,
                    ))
                    await db.commit()
        except Exception as e:
            log.error(f"Error incrementing model stats for {filename}/{model_name}: {e}")

    async def get_model_stats(
        self, mode: str = "geminicli", date: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        """读取指定模式下「凭证 × 模型」调用统计。

        date 为 None 时返回全量累计；否则返回该日（YYYY-MM-DD，北京时间）的按日统计。
        每行附带账号邮箱（user_email）和套餐级别（tier），LEFT JOIN 凭证表，缺失时为 None。
        """
        self._ensure_initialized()
        table_name = self._get_table_name(mode)

        try:
            async with sqlite_connect(self._db_path) as db:
                if date:
                    query = f"""
                        SELECT s.credential_name, s.model_name,
                               s.success_count, s.failed_count, s.last_status, s.updated_at,
                               c.user_email, c.tier,
                               s.upstream_total_seconds, s.upstream_timed_count,
                               s.gateway_total_seconds, s.gateway_timed_count
                        FROM credential_model_stats_daily s
                        LEFT JOIN {table_name} c ON c.filename = s.credential_name
                        WHERE s.mode = ? AND s.stat_date = ?
                        ORDER BY s.credential_name, s.model_name
                    """
                    params: tuple = (mode, date)
                else:
                    query = f"""
                        SELECT s.credential_name, s.model_name,
                               s.success_count, s.failed_count, s.last_status, s.updated_at,
                               c.user_email, c.tier,
                               s.upstream_total_seconds, s.upstream_timed_count,
                               s.gateway_total_seconds, s.gateway_timed_count
                        FROM credential_model_stats s
                        LEFT JOIN {table_name} c ON c.filename = s.credential_name
                        WHERE s.mode = ?
                        ORDER BY s.credential_name, s.model_name
                    """
                    params = (mode,)
                async with db.execute(query, params) as cursor:
                    rows = await cursor.fetchall()
                    history = [
                        {
                            "credential_name": row[0],
                            "model_name": row[1],
                            "success_count": row[2],
                            "failed_count": row[3],
                            "last_status": row[4],
                            "updated_at": row[5],
                            "user_email": row[6],
                            "tier": row[7],
                            "upstream_total_seconds": row[8],
                            "upstream_timed_count": row[9],
                            "gateway_total_seconds": row[10],
                            "gateway_timed_count": row[11],
                        }
                        for row in rows
                    ]
                if self._pg_stats is None:
                    return history
                credentials = await db.execute_fetchall(f"SELECT filename,user_email,tier FROM {table_name}")
            return await self._pg_stats.combined(mode, date, history, {name: (email, tier) for name, email, tier in credentials})
        except Exception as e:
            if self._pg_stats is not None:
                raise
            log.error(f"Error reading model stats (mode={mode}, date={date}): {e}")
            return []
