"""MySQL main store using the shared credential, quota and billing repositories."""
from contextlib import contextmanager
from datetime import datetime
import hashlib
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from src.storage.main_mysql import MySQLDatabase, connection_args, sync_connection
from src.storage.recent_monitor_cache import RecentMonitorCache
from src.storage.refresh_import_queue import RefreshImportQueue
from src.storage.sqlite_manager import SQLiteManager
from log import log


DDL = Path(__file__).resolve().parents[2] / "scripts/mysql/main_tables.sql"


async def install_schema(conn):
    lock = hashlib.sha256(connection_args()["db"].encode()).hexdigest()[:32]
    async with conn.cursor() as cur:
        await cur.execute("SELECT GET_LOCK(%s, 30)", (f"gcli-schema-{lock}",))
        if (await cur.fetchone())[0] != 1:
            raise RuntimeError("Timed out waiting for MySQL schema initialization")
        try:
            await cur.execute("CREATE TABLE IF NOT EXISTS main_schema_versions (version INT PRIMARY KEY) ENGINE=InnoDB")
            await cur.execute("SELECT MAX(version) FROM main_schema_versions")
            version = (await cur.fetchone())[0]
            if version == 1:
                # v1 库不会重跑主 DDL，新增的观测表在这里幂等补齐。
                await cur.execute(_RELAY_FAILURES_DDL)
                await cur.execute(_UPGRADE_COLUMNS_DDL)
                await conn.commit()
                return
            if version is not None:
                raise RuntimeError("Unsupported MySQL main schema version")
            for statement in DDL.read_text().split(";"):
                if statement.strip():
                    await cur.execute(statement)
            await cur.execute("""
                INSERT INTO api_keys (id,name,key_prefix,kind,status,currency,quota_period_start)
                VALUES ('env','环境配置密钥','env','environment','active',%s,%s)
                ON DUPLICATE KEY UPDATE id=api_keys.id
            """, (os.getenv("BILLING_CURRENCY", "CNY"), datetime.now(ZoneInfo("Asia/Shanghai")).date().isoformat()))
            await cur.execute("INSERT INTO main_schema_versions VALUES (1)")
            await conn.commit()
        finally:
            await cur.execute("SELECT RELEASE_LOCK(%s)", (f"gcli-schema-{lock}",))


# 老库升级用：与 scripts/mysql/main_tables.sql 中同名表保持一致。
_RELAY_FAILURES_DDL = """
CREATE TABLE IF NOT EXISTS antigravity_relay_failures (
  id BIGINT AUTO_INCREMENT PRIMARY KEY,
  created_at DOUBLE NOT NULL,
  credential_name VARCHAR(255) NOT NULL,
  status_code INT NULL,
  tag VARCHAR(64) NOT NULL,
  reason TEXT NOT NULL,
  KEY idx_relay_failure_time (created_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_0900_bin
"""



# v1 老库缺的列：MySQL 不支持 ADD COLUMN IF NOT EXISTS，用 information_schema 判定。
_UPGRADE_COLUMNS_DDL = """
SET @ddl = (SELECT IF(
  (SELECT COUNT(*) FROM information_schema.columns
   WHERE table_schema = DATABASE() AND table_name = 'antigravity_warmup_accounts'
     AND column_name = 'stage_started_at') = 0,
  'ALTER TABLE antigravity_warmup_accounts ADD COLUMN stage_started_at DOUBLE NOT NULL DEFAULT 0',
  'DO 0'));
PREPARE stmt FROM @ddl; EXECUTE stmt; DEALLOCATE PREPARE stmt;
SET @ddl2 = (SELECT IF(
  (SELECT COUNT(*) FROM information_schema.columns
   WHERE table_schema = DATABASE() AND table_name = 'antigravity_egress_reservations'
     AND column_name = 'reason') = 0,
  'ALTER TABLE antigravity_egress_reservations ADD COLUMN reason VARCHAR(64) NOT NULL DEFAULT ''account_deleted''',
  'DO 0'));
PREPARE stmt2 FROM @ddl2; EXECUTE stmt2; DEALLOCATE PREPARE stmt2;
SET @ddl3 = (SELECT IF(
  (SELECT COUNT(*) FROM information_schema.columns
   WHERE table_schema = DATABASE() AND table_name = 'antigravity_account_health'
     AND column_name = 'first_403_at') = 0,
  'ALTER TABLE antigravity_account_health ADD COLUMN first_403_at DOUBLE NULL',
  'DO 0'));
PREPARE stmt3 FROM @ddl3; EXECUTE stmt3; DEALLOCATE PREPARE stmt3;
SET @ddl4 = (SELECT IF(
  (SELECT COUNT(*) FROM information_schema.columns
   WHERE table_schema = DATABASE() AND table_name = 'api_keys'
     AND column_name = 'thinking_policy') = 0,
  'ALTER TABLE api_keys ADD COLUMN thinking_policy LONGTEXT NOT NULL DEFAULT (''inherit'')',
  'DO 0'));
PREPARE stmt4 FROM @ddl4; EXECUTE stmt4; DEALLOCATE PREPARE stmt4;
"""

class MySQLManager(SQLiteManager):
    main_mysql = True

    async def initialize(self):
        async with self._lock:
            if self._initialized:
                return
            self._credentials_dir = os.getenv("CREDENTIALS_DIR", "./creds")
            self._db_path = database = MySQLDatabase()
            await database.open()
            try:
                async with database.pool.acquire() as conn:
                    await install_schema(conn)
                self.refresh_import_queue = RefreshImportQueue(database, self._credentials_dir)
                await self._load_config_cache()
                if not self._config_loaded:
                    raise RuntimeError("MySQL configuration load failed")
                self.recent_cache = RecentMonitorCache(database, None, self.monitor_excluded_accounts())
                stats_dsn = os.getenv("MODEL_STATS_POSTGRES_DSN")
                if stats_dsn:
                    from src.storage.pg_model_stats import PostgresModelStats
                    self._pg_stats = await PostgresModelStats.open(stats_dsn)
                await self._complete_ready_warmups()
                self._initialized = True
                log.info("MySQL main store ready")
            except BaseException:
                await database.close()
                raise

    async def close(self):
        if self._initialized:
            try:
                await super().close()
            finally:
                await self._db_path.close()

    async def _claim_billing_request(self, db, request_id, now, expires_at):
        # The transaction holds main_write_lock until both the day and quota are updated.
        await db.execute("DELETE FROM billing_request_dedupe WHERE request_id=? AND expires_at<?", (request_id, now))
        await db.execute("DELETE FROM billing_request_dedupe WHERE expires_at<? ORDER BY expires_at,request_id LIMIT 500", (now,))
        row = await (await db.execute("SELECT 1 FROM billing_request_dedupe WHERE request_id=?", (request_id,))).fetchone()
        if row:
            return False
        await db.execute("INSERT INTO billing_request_dedupe(request_id,created_at,expires_at) VALUES (?,?,?)",
                         (request_id, now, expires_at))
        return True

    @contextmanager
    def _claim_transaction(self):
        with sync_connection() as db:
            db.execute("BEGIN IMMEDIATE")
            yield db

    @staticmethod
    def _call_record_aggregation_source(since_ts, until_ts):
        return "call_records"
