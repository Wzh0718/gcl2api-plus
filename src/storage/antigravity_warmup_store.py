"""SQLite persistence for Antigravity dynamic warmup state and leases."""

import json
import os
import time
from typing import Any, Dict, List, Optional

from src.storage.sqlite_pragmas import connect as sqlite_connect


class AntigravityWarmupStore:
    @staticmethod
    def _default_warmup_state(filename: str) -> Dict[str, Any]:
        from src.antigravity_dynamic_warmup import (
            DEFAULT_WARMUP_CONFIG,
            normalize_warmup_config,
            warmup_selectable,
        )

        config = normalize_warmup_config(DEFAULT_WARMUP_CONFIG)
        return {
            "credential_name": filename,
            "status": "off",
            "level": 0,
            "success_count": 0,
            "window_started_at": None,
            "next_start_at": 0.0,
            "config": config,
            "selectable": warmup_selectable("off"),
        }

    async def _complete_ready_warmups(self) -> None:
        """Progress is derived from the persisted start time, not legacy levels."""
        return

    async def get_antigravity_warmup(self, filename: str) -> Dict[str, Any]:
        self._ensure_initialized()
        filename = os.path.basename(filename)
        # Persisted stage_started_at is the observation origin across restarts.
        async with sqlite_connect(self._db_path, single_select=True) as db:
            async with db.execute(
                """SELECT COALESCE(w.status, 'off'), COALESCE(w.level, 0),
                          COALESCE(w.success_count, 0), w.window_started_at,
                          COALESCE(w.next_start_at, 0), COALESCE(w.config_json, '{}'),
                          COALESCE(w.stage_started_at, 0), COALESCE(c.created_at, 0)
                   FROM antigravity_credentials c
                   LEFT JOIN antigravity_warmup_accounts w
                     ON w.credential_name = c.filename
                   WHERE c.filename = ?""",
                (filename,),
            ) as cursor:
                row = await cursor.fetchone()
        if not row:
            return self._default_warmup_state(filename)
        from src.antigravity_dynamic_warmup import (
            normalize_warmup_config,
            warmup_limits,
            warmup_schedule,
            warmup_selectable,
        )

        config = normalize_warmup_config(json.loads(row[5] or "{}"))
        schedule = warmup_schedule(config, float(row[6] or 0), row[0])
        return {
            "credential_name": filename,
            "status": schedule["status"],
            "level": schedule["level"],
            "success_count": row[2],
            "window_started_at": row[3],
            "next_start_at": row[4],
            "stage_started_at": row[6],
            "created_at": float(row[7] or 0),
            "config": config,
            "limits": warmup_limits(config, progress=schedule["progress"]),
            "schedule": schedule,
            "selectable": warmup_selectable(row[0]),
        }

    async def set_antigravity_warmup(
        self,
        filenames: List[str],
        action: str,
        config: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Dict[str, Any]]:
        self._ensure_initialized()
        from src.antigravity_dynamic_warmup import normalize_warmup_config

        names = [os.path.basename(str(name)) for name in filenames]
        if not names:
            raise ValueError("至少选择一个养号账号")
        if action not in {"start", "cancel", "resume", "complete", "restart", "forbid"}:
            raise ValueError(f"不支持的养号操作: {action}")
        now = time.time()
        defaults = await self.get_config("antigravity_warmup_defaults", {})
        results: Dict[str, Dict[str, Any]] = {}
        async with sqlite_connect(self._db_path) as db:
            placeholders = ",".join("?" for _ in names)
            async with db.execute(
                f"SELECT filename FROM antigravity_credentials WHERE filename IN ({placeholders})",
                names,
            ) as cursor:
                existing = {row[0] for row in await cursor.fetchall()}
            missing = set(names) - existing
            if missing:
                for name in names:
                    if name in missing:
                        results[name] = {"status": "missing", "changed": False}
                    else:
                        results[name] = {
                            "status": "ok",
                            "changed": False,
                            "state": self._default_warmup_state(name),
                        }
                return results

            await db.execute("BEGIN IMMEDIATE")
            try:
                for name in names:
                    async with db.execute(
                        """SELECT status, config_json FROM antigravity_warmup_accounts
                           WHERE credential_name = ?""",
                        (name,),
                    ) as cursor:
                        row = await cursor.fetchone()
                    previous_status = row[0] if row else "off"
                    previous_config = json.loads(row[1] or "{}") if row else {}
                    status = previous_status
                    changed = False
                    level = 0
                    success_count = 0
                    window_started_at = now
                    # 只有 start/restart 重置本档起点；resume/complete 等沿用原值。
                    stage_started_at = 0.0
                    effective_config = previous_config
                    if action in {"start", "restart"}:
                        status = "warming"
                        # start/restart 是「按当前默认值重新开始」：base 取 defaults。
                        # 用 previous_config 当 base 会让新导入账号（导入时已被强制
                        # 登记过一次）永远继承那份 L0 配置，面板默认值再也改不动它。
                        effective_config = normalize_warmup_config(config, base=defaults)
                        changed = True
                    elif action == "cancel":
                        if previous_status in {"warming", "paused", "active"}:
                            status = "cancelled"
                            changed = True
                        else:
                            async with db.execute(
                                """SELECT level, success_count, window_started_at
                                   FROM antigravity_warmup_accounts
                                   WHERE credential_name = ?""",
                                (name,),
                            ) as cursor:
                                progress = await cursor.fetchone()
                            if progress:
                                level, success_count, window_started_at = progress
                    elif action == "resume":
                        if previous_status in {"cancelled", "paused"}:
                            status = "warming"
                            changed = True
                        async with db.execute(
                            """SELECT level, success_count, window_started_at
                               FROM antigravity_warmup_accounts
                               WHERE credential_name = ?""",
                            (name,),
                        ) as cursor:
                            progress = await cursor.fetchone()
                        if progress:
                            level, success_count, window_started_at = progress
                    elif action == "complete":
                        if previous_status in {"warming", "paused"}:
                            status = "active"
                            changed = True
                        async with db.execute(
                            """SELECT level, success_count, window_started_at
                               FROM antigravity_warmup_accounts
                               WHERE credential_name = ?""",
                            (name,),
                        ) as cursor:
                            progress = await cursor.fetchone()
                        if progress:
                            level, success_count, window_started_at = progress
                    elif action == "forbid":
                        status = "account_forbidden"
                        changed = previous_status != status

                    effective_config = normalize_warmup_config(effective_config)
                    await db.execute(
                        """INSERT INTO antigravity_warmup_accounts (
                               credential_name, status, level, success_count,
                               window_started_at, stage_started_at, config_json, updated_at
                           ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                           ON CONFLICT(credential_name) DO UPDATE SET
                               status = excluded.status,
                               level = excluded.level,
                               success_count = excluded.success_count,
                               window_started_at = excluded.window_started_at,
                               stage_started_at = CASE
                                   WHEN excluded.stage_started_at > 0
                                   THEN excluded.stage_started_at
                                   ELSE antigravity_warmup_accounts.stage_started_at END,
                               next_start_at = CASE WHEN excluded.stage_started_at > 0
                                   THEN 0 ELSE antigravity_warmup_accounts.next_start_at END,
                               config_json = excluded.config_json,
                               updated_at = excluded.updated_at""",
                        (
                            name,
                            status,
                            level,
                            success_count,
                            window_started_at,
                            now if action in {"start", "restart"} else 0.0,
                            json.dumps(effective_config),
                            now,
                        ),
                    )
                    results[name] = {
                        "status": "ok" if changed else "already_inactive",
                        "changed": changed,
                    }
                await db.commit()
            except Exception:
                await db.rollback()
                raise

        for name in names:
            results[name]["state"] = await self.get_antigravity_warmup(name)
        return results

    async def acquire_antigravity_warmup_lease(
        self,
        filename: str,
        ip_key: str = "",
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        from src.antigravity_dynamic_warmup import (
            normalize_warmup_config,
            warmup_limits,
            warmup_schedule,
            warmup_selectable,
        )

        filename = os.path.basename(filename)
        now = time.time() if now is None else float(now)
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                async with db.execute(
                    """SELECT status, level, next_start_at, config_json, stage_started_at
                       FROM antigravity_warmup_accounts WHERE credential_name = ?""",
                    (filename,),
                ) as cursor:
                    account = await cursor.fetchone()
                if not account or account[0] in {"off", "cancelled"}:
                    await db.commit()
                    return {"enabled": False, "acquired": True, "lease_id": None}
                if not warmup_selectable(account[0]):
                    await db.commit()
                    return {
                        "enabled": True,
                        "acquired": False,
                        "reason": account[0],
                        "retry_after": 0,
                    }

                config = normalize_warmup_config(json.loads(account[3] or "{}"))
                schedule = warmup_schedule(config, float(account[4] or 0), account[0], now=now)
                limits = warmup_limits(config, progress=schedule["progress"])
                await db.execute(
                    "UPDATE antigravity_warmup_accounts SET status = ?, level = ? WHERE credential_name = ?",
                    (schedule["status"], schedule["level"], filename),
                )
                await db.execute(
                    "DELETE FROM antigravity_warmup_leases WHERE expires_at <= ?",
                    (now,),
                )
                async with db.execute(
                    "SELECT COUNT(*) FROM antigravity_warmup_leases WHERE credential_name = ?",
                    (filename,),
                ) as cursor:
                    account_inflight = (await cursor.fetchone())[0]
                if account_inflight >= limits["account_concurrency"]:
                    await db.rollback()
                    return {
                        "enabled": True,
                        "acquired": False,
                        "reason": "account_concurrency",
                        "retry_after": 0,
                    }
                retry_after = max(account[2] - now, 0)
                if retry_after > 0:
                    await db.commit()
                    reason = "account_interval"
                    return {
                        "enabled": True,
                        "acquired": False,
                        "reason": reason,
                        "retry_after": retry_after,
                    }

                lease_id = os.urandom(16).hex()
                await db.execute(
                    """UPDATE antigravity_warmup_accounts
                       SET next_start_at = ?, updated_at = ? WHERE credential_name = ?""",
                    (now + limits["account_interval"], now, filename),
                )
                await db.execute(
                    """INSERT INTO antigravity_warmup_leases (
                           lease_id, credential_name, ip_key, created_at, expires_at
                       ) VALUES (?, ?, ?, ?, ?)""",
                    (
                        lease_id,
                        filename,
                        "",  # Legacy NOT NULL column; no IP grouping.
                        now,
                        now + limits["lease_ttl_seconds"],
                    ),
                )
                await db.commit()
                return {"enabled": True, "acquired": True, "lease_id": lease_id}
            except Exception:
                await db.rollback()
                raise

    async def release_antigravity_warmup_lease(self, lease_id: Optional[str]) -> bool:
        self._ensure_initialized()
        if not lease_id:
            return True
        async with sqlite_connect(self._db_path) as db:
            cursor = await db.execute(
                "DELETE FROM antigravity_warmup_leases WHERE lease_id = ?",
                (lease_id,),
            )
            await db.commit()
        return cursor.rowcount > 0

    async def record_antigravity_warmup_result(
        self,
        lease_id: Optional[str],
        outcome: str,
        *,
        now: Optional[float] = None,
    ) -> bool:
        self._ensure_initialized()
        if not lease_id:
            return False
        now = time.time() if now is None else float(now)
        async with sqlite_connect(self._db_path) as db:
            await db.execute("BEGIN IMMEDIATE")
            try:
                async with db.execute(
                    """SELECT credential_name FROM antigravity_warmup_leases
                       WHERE lease_id = ?""",
                    (lease_id,),
                ) as cursor:
                    lease = await cursor.fetchone()
                if not lease:
                    await db.rollback()
                    return False
                filename = lease[0]
                await db.execute(
                    "DELETE FROM antigravity_warmup_leases WHERE lease_id = ?",
                    (lease_id,),
                )

                async with db.execute(
                    "SELECT status FROM antigravity_warmup_accounts WHERE credential_name = ?",
                    (filename,),
                ) as cursor:
                    account = await cursor.fetchone()
                if not account or account[0] not in {"warming", "active"}:
                    await db.commit()
                    return True
                if outcome == "success":
                    await db.execute(
                        "UPDATE antigravity_warmup_accounts SET success_count = success_count + 1 WHERE credential_name = ?",
                        (filename,),
                    )
                elif outcome == "rate_limited":
                    # Retain the short retry cooldown without resetting observation progress.
                    await db.execute(
                        "UPDATE antigravity_warmup_accounts SET next_start_at = MAX(next_start_at, ?) WHERE credential_name = ?",
                        (now + 60, filename),
                    )
                elif outcome == "paused":
                    await db.execute(
                        """UPDATE antigravity_warmup_accounts
                           SET status = 'paused', updated_at = ? WHERE credential_name = ?""",
                        (now, filename),
                    )
                elif outcome == "forbidden":
                    await db.execute(
                        """UPDATE antigravity_warmup_accounts
                           SET status = 'account_forbidden', updated_at = ?
                           WHERE credential_name = ?""",
                        (now, filename),
                    )
                await db.commit()
                return True
            except Exception:
                await db.rollback()
                raise

    async def list_antigravity_warmup(self) -> Dict[str, Dict[str, Any]]:
        self._ensure_initialized()
        from src.antigravity_dynamic_warmup import (
            normalize_warmup_config,
            warmup_limits,
            warmup_schedule,
            warmup_selectable,
        )

        accounts: Dict[str, Dict[str, Any]] = {}
        async with sqlite_connect(self._db_path) as db:
            async with db.execute(
                """SELECT c.filename, COALESCE(w.status, 'off'),
                          COALESCE(w.level, 0), COALESCE(w.success_count, 0),
                          w.window_started_at, COALESCE(w.next_start_at, 0),
                          COALESCE(w.config_json, '{}'), c.user_email,
                          COALESCE(w.stage_started_at, 0), c.created_at,
                          h.last_403_at, COALESCE(h.last_403_category, '')
                   FROM antigravity_credentials c
                   LEFT JOIN antigravity_warmup_accounts w
                     ON w.credential_name = c.filename
                   LEFT JOIN antigravity_account_health h
                     ON h.credential_name = c.filename
                   ORDER BY c.filename"""
            ) as cursor:
                rows = await cursor.fetchall()
            for row in rows:
                config = normalize_warmup_config(json.loads(row[6] or "{}"))
                schedule = warmup_schedule(config, float(row[8] or 0), row[1])
                accounts[row[0]] = {
                    "credential_name": row[0],
                    "user_email": row[7],
                    "status": schedule["status"],
                    "level": schedule["level"],
                    "success_count": row[3],
                    "window_started_at": row[4],
                    "next_start_at": row[5],
                    "config": config,
                    "limits": warmup_limits(config, progress=schedule["progress"]),
                    "schedule": schedule,
                    "selectable": warmup_selectable(row[1]),
                    "stage_started_at": row[8],
                    "created_at": row[9],
                    "last_403_at": row[10],
                    "last_403_category": row[11],
                }

        return {"accounts": accounts}
