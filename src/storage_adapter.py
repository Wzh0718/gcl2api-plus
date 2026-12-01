"""Main storage adapter for credentials, request admission and billing."""

import asyncio
import json
import os
from typing import Any, Dict, List, Optional, Protocol, Tuple

from log import log


class StorageBackend(Protocol):
    """存储后端协议"""

    async def initialize(self) -> None:
        """初始化存储后端"""
        ...

    async def close(self) -> None:
        """关闭存储后端"""
        ...

    # 凭证管理
    async def store_credential(
        self, filename: str, credential_data: Dict[str, Any], mode: str = "geminicli",
        *, import_network: Optional[Dict[str, str]] = None,
    ) -> bool:
        """存储凭证数据"""
        ...

    async def compare_and_swap_credential(self, filename, expected, replacement, mode="geminicli", *, state_updates=None, lease_owner=None) -> bool: ...

    async def acquire_refresh_lease(self, filename, owner, mode="geminicli", *, ttl=60) -> str: ...

    async def renew_refresh_lease(self, filename, owner, mode="geminicli", *, ttl=60) -> bool: ...

    async def release_refresh_lease(self, filename, owner, mode="geminicli", *, cooldown=0) -> None: ...

    async def get_credential(self, filename: str, mode: str = "geminicli") -> Optional[Dict[str, Any]]:
        """获取凭证数据"""
        ...

    async def list_credentials(self, mode: str = "geminicli") -> List[str]:
        """列出所有凭证文件名"""
        ...

    async def delete_credential(self, filename: str, mode: str = "geminicli") -> bool:
        """删除凭证"""
        ...

    # 状态管理
    async def update_credential_state(self, filename: str, state_updates: Dict[str, Any], mode: str = "geminicli") -> bool:
        """更新凭证状态"""
        ...

    async def get_credential_state(self, filename: str, mode: str = "geminicli") -> Dict[str, Any]:
        """获取凭证状态"""
        ...

    async def get_all_credential_states(self, mode: str = "geminicli") -> Dict[str, Dict[str, Any]]:
        """获取所有凭证状态"""
        ...

    async def mark_credential_selected(
        self,
        filename: str,
        *,
        mode: str = "antigravity",
        expected_call_count: Optional[int] = None,
    ) -> bool:
        """原子推进凭证公平调度计数。"""
        ...

    # 配置管理
    async def migrate_agy_base_prompt_default(self) -> None:
        ...

    async def set_config(self, key: str, value: Any) -> bool:
        """设置配置项"""
        ...

    async def get_config(self, key: str, default: Any = None) -> Any:
        """获取配置项"""
        ...

    async def get_all_config(self) -> Dict[str, Any]:
        """获取所有配置"""
        ...

    async def delete_config(self, key: str) -> bool:
        """删除配置项"""
        ...

    async def create_proxy_group(self, **kwargs) -> Dict[str, Any]: ...
    async def get_proxy_group(self, group_id: int) -> Dict[str, Any]: ...
    async def list_proxy_groups(self) -> List[Dict[str, Any]]: ...
    async def update_proxy_group(self, group_id: int, **updates) -> Dict[str, Any]: ...
    async def delete_proxy_group(self, group_id: int) -> bool: ...
    async def import_proxy_group_nodes(self, group_id: int, nodes: List[Dict[str, str]], replace: bool = False) -> Dict[str, Any]: ...
    async def select_proxy_group_node(self, group_id: int, advance: bool = True) -> Optional[Dict[str, Any]]: ...
    async def list_free_proxy_import_nodes(self, group_id: int) -> List[Tuple[int, str]]: ...
    async def count_proxy_import_nodes_held_by_reservations(self, group_id: int) -> int: ...
    async def reserve_proxy_import_node(self, group_id: int, node_id: int, proxy_url: str, egress_ip: str, lease_id: str) -> bool: ...
    async def release_proxy_import_node(self, lease_id: str) -> None: ...
    async def resolve_credential_network(self, filename: str, mode: str = "antigravity") -> Dict[str, Any]: ...
    async def batch_update_credential_network(self, filenames: List[str], **kwargs) -> Dict[str, Any]: ...
    async def get_antigravity_account_health(self, filename: str) -> Dict[str, Any]: ...
    async def update_antigravity_account_health(self, filename: str, **updates) -> Dict[str, Any]: ...
    async def hold_antigravity_transient(self, filename: str, seconds: float = 43200, status_code: Optional[int] = None, *, relay_failure: bool = False) -> float: ...
    async def demote_antigravity_rotation(self, filename: str, steps: int = 2) -> int: ...
    async def record_antigravity_relay_failure(self, credential_name: str, tag: str, reason: str = "", status_code: Optional[int] = None) -> None: ...
    async def list_antigravity_relay_failures(self, limit: int = 20, window_seconds: float = 86400) -> Dict[str, Any]: ...
    async def recover_expired_transient_holds(self) -> list[str]: ...
    async def detach_antigravity_egress(self, filename: str, cooldown_seconds: int = 300) -> Dict[str, Any]: ...
    async def reserve_antigravity_egress(self, credential_name: str, egress_ip: str, reason: str = "account_deleted", *, expires_at: Optional[float] = None) -> float: ...
    async def release_antigravity_egress_reservations(self, *, egress_ips: Optional[List[str]] = None, reasons: Optional[List[str]] = None, release_all: bool = False, now: Optional[float] = None) -> List[Dict[str, Any]]: ...
    async def proxy_pool_overview(self) -> Dict[str, Any]: ...
    async def list_quarantine_accounts(self, limit: int = 500) -> List[Dict[str, Any]]: ...
    async def antigravity_ban_age_samples(self, limit: int = 5000) -> Dict[str, Any]: ...
    async def account_timeline(self, filename: str, limit: int = 50) -> List[Dict[str, Any]]: ...
    async def list_disabled_tos_credentials(self, limit: int = 1000) -> List[Dict[str, Any]]: ...
    async def disabled_token_refresh_candidates(self, limit: int = 200, *, exclude_quarantined: bool = True) -> List[str]: ...
    async def invalidate_antigravity_proxy_binding(self, filename: str, cooldown_seconds: int = 300, *, require_replacement: bool = False) -> bool: ...
    async def disable_orphan_proxy_nodes(self, group_id: int, keep_urls: set) -> int: ...
    async def rebind_expired_proxy_accounts(self, group_id: int, *, now: Optional[float] = None, live_urls: Optional[set] = None) -> Dict[str, Any]: ...


class StorageAdapter:
    """主库存储适配器。"""

    def __init__(self):
        self._backend: Optional["StorageBackend"] = None
        self._initialized = False
        self._lock = asyncio.Lock()

    async def initialize(self) -> None:
        """按主库配置初始化 PostgreSQL 或本地 SQLite。"""
        async with self._lock:
            if self._initialized:
                return

            from .storage.main_config import main_backend

            backend = main_backend()
            if backend == "mysql":
                from .storage.mysql_manager import MySQLManager

                self._backend = MySQLManager()
            elif backend == "postgresql":
                from .storage.postgres_manager import PostgresManager

                self._backend = PostgresManager()
            else:
                from .storage.sqlite_manager import SQLiteManager

                self._backend = SQLiteManager()
            await self._backend.initialize()
            log.info(f"Main storage: {type(self._backend).__name__}")

            self._initialized = True

    async def close(self) -> None:
        """关闭存储适配器"""
        if self._backend:
            await self._backend.close()
            self._backend = None
            self._initialized = False

    def _ensure_initialized(self):
        """确保存储适配器已初始化"""
        if not self._initialized or not self._backend:
            raise RuntimeError("Storage adapter not initialized")

    @property
    def refresh_import_queue(self):
        self._ensure_initialized()
        return self._backend.refresh_import_queue

    # ============ 凭证管理 ============

    async def store_credential(
        self, filename: str, credential_data: Dict[str, Any], mode: str = "geminicli",
        *, import_network: Optional[Dict[str, str]] = None,
    ) -> bool:
        """存储凭证数据"""
        self._ensure_initialized()
        if import_network is not None:
            return await self._backend.store_credential(
                filename, credential_data, mode, import_network=import_network,
            )
        return await self._backend.store_credential(filename, credential_data, mode)

    async def compare_and_swap_credential(self, filename, expected, replacement, mode="geminicli", *, state_updates=None, lease_owner=None):
        self._ensure_initialized()
        options = {"state_updates": state_updates}
        if lease_owner is not None:
            options["lease_owner"] = lease_owner
        return await self._backend.compare_and_swap_credential(
            filename, expected, replacement, mode, **options
        )

    async def get_telemetry_account(self, filename=None, *, access_token=None):
        self._ensure_initialized()
        return await self._backend.get_telemetry_account(filename, access_token=access_token)

    async def save_telemetry_event(self, snapshot, event, outcome, status=None, attempts=0):
        self._ensure_initialized()
        return await self._backend.save_telemetry_event(snapshot, event, outcome, status, attempts)

    async def list_telemetry_events(self, timing_ids):
        self._ensure_initialized()
        return await self._backend.list_telemetry_events(timing_ids)

    async def save_telemetry_identity(self, expected, email):
        self._ensure_initialized()
        return await self._backend.save_telemetry_identity(expected, email)

    async def configure_account_telemetry(self, filename, expected, mode, environment):
        self._ensure_initialized()
        return await self._backend.configure_account_telemetry(filename, expected, mode, environment)

    async def record_telemetry_outcome(self, account_id, policy_revision, outcome, status=None):
        self._ensure_initialized()
        return await self._backend.record_telemetry_outcome(account_id, policy_revision, outcome, status)

    async def acquire_refresh_lease(self, filename, owner, mode="geminicli", *, ttl=60):
        self._ensure_initialized()
        return await self._backend.acquire_refresh_lease(filename, owner, mode, ttl=ttl)

    async def renew_refresh_lease(self, filename, owner, mode="geminicli", *, ttl=60):
        self._ensure_initialized()
        return await self._backend.renew_refresh_lease(filename, owner, mode, ttl=ttl)

    async def release_refresh_lease(self, filename, owner, mode="geminicli", *, cooldown=0):
        self._ensure_initialized()
        return await self._backend.release_refresh_lease(filename, owner, mode, cooldown=cooldown)

    async def get_credential(self, filename: str, mode: str = "geminicli") -> Optional[Dict[str, Any]]:
        """获取凭证数据"""
        self._ensure_initialized()
        return await self._backend.get_credential(filename, mode)

    async def list_credentials(self, mode: str = "geminicli") -> List[str]:
        """列出所有凭证文件名"""
        self._ensure_initialized()
        return await self._backend.list_credentials(mode)

    async def delete_credential(self, filename: str, mode: str = "geminicli") -> bool:
        """删除凭证"""
        self._ensure_initialized()
        return await self._backend.delete_credential(filename, mode)

    # ============ 状态管理 ============

    async def update_credential_state(self, filename: str, state_updates: Dict[str, Any], mode: str = "geminicli") -> bool:
        """更新凭证状态"""
        self._ensure_initialized()
        return await self._backend.update_credential_state(filename, state_updates, mode)

    async def get_credential_state(self, filename: str, mode: str = "geminicli") -> Dict[str, Any]:
        """获取凭证状态"""
        self._ensure_initialized()
        return await self._backend.get_credential_state(filename, mode)

    async def get_all_credential_states(self, mode: str = "geminicli") -> Dict[str, Dict[str, Any]]:
        """获取所有凭证状态"""
        self._ensure_initialized()
        return await self._backend.get_all_credential_states(mode)

    async def health_ready_credential_names(self, policy):
        self._ensure_initialized()
        return await self._backend.health_ready_credential_names(policy)

    async def mark_credential_selected(
        self,
        filename: str,
        *,
        mode: str = "antigravity",
        expected_call_count: Optional[int] = None,
    ) -> bool:
        self._ensure_initialized()
        return await self._backend.mark_credential_selected(
            filename,
            mode=mode,
            expected_call_count=expected_call_count,
        )

    async def get_credential_network(self, filename: str, mode: str = "antigravity") -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.get_credential_network(filename, mode)

    async def update_credential_network(
        self,
        filename: str,
        proxy_mode: str = "inherit",
        proxy_url: Optional[str] = None,
        mode: str = "antigravity",
        proxy_group_id: Optional[int] = None,
    ) -> bool:
        self._ensure_initialized()
        return await self._backend.update_credential_network(
            filename, proxy_mode, proxy_url, mode, proxy_group_id
        )

    async def resolve_credential_network(self, filename: str, mode: str = "antigravity") -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.resolve_credential_network(filename, mode)

    async def batch_update_credential_network(self, filenames: List[str], **kwargs) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.batch_update_credential_network(filenames, **kwargs)

    async def get_antigravity_account_health(self, filename: str) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.get_antigravity_account_health(filename)

    async def is_antigravity_egress_ip_in_use(self, filename: str, egress_ip: str) -> bool:
        self._ensure_initialized()
        return await self._backend.is_antigravity_egress_ip_in_use(filename, egress_ip)

    async def update_antigravity_account_health(
        self, filename: str, **updates: Any
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.update_antigravity_account_health(filename, **updates)

    async def hold_antigravity_transient(
        self,
        filename: str,
        seconds: float = 43200,
        status_code: Optional[int] = None,
        *,
        relay_failure: bool = False,
    ) -> float:
        """上游 5xx 的就地冷却：不封号，只在窗口内跳过该账号并累计错误计数。

        ``seconds`` 由 ``src.antigravity_failure_policy`` 按失败来源给出：账号级
        5xx 读配置（默认 43200），侧车合成 502 只压 60 秒。``relay_failure`` 为
        真时表示 502 由侧车合成（上游未应答），不归咎账号。
        """
        self._ensure_initialized()
        return await self._backend.hold_antigravity_transient(
            filename, seconds=seconds, status_code=status_code,
            relay_failure=relay_failure,
        )


    async def record_antigravity_relay_failure(
        self,
        credential_name: str,
        tag: str,
        reason: str = "",
        status_code: Optional[int] = None,
    ) -> None:
        """侧车传输层失败留痕（面板设置页可见，不进 error_codes）。"""
        self._ensure_initialized()
        await self._backend.record_antigravity_relay_failure(
            credential_name, tag, reason, status_code
        )

    async def list_antigravity_relay_failures(
        self, limit: int = 20, window_seconds: float = 86400
    ) -> Dict[str, Any]:
        """最近传输层失败与按 tag 计数。"""
        self._ensure_initialized()
        return await self._backend.list_antigravity_relay_failures(
            limit=limit, window_seconds=window_seconds
        )

    async def demote_antigravity_rotation(self, filename: str, steps: int = 2) -> int:
        """容量型 503 的软降权：把账号在轮转队列里往后挪几步，不写冷却。"""
        self._ensure_initialized()
        return await self._backend.demote_antigravity_rotation(filename, steps=steps)


    async def recover_expired_transient_holds(self) -> list[str]:
        """5xx 冷却到期的账号转入养号（低并发）状态。"""
        self._ensure_initialized()
        return await self._backend.recover_expired_transient_holds()

    async def invalidate_antigravity_proxy_binding(
        self, filename: str, cooldown_seconds: int = 300, *, require_replacement: bool = False
    ) -> bool:
        self._ensure_initialized()
        return await self._backend.invalidate_antigravity_proxy_binding(
            filename, cooldown_seconds, require_replacement=require_replacement
        )

    async def detach_antigravity_egress(self, filename: str, cooldown_seconds: int = 300):
        self._ensure_initialized()
        return await self._backend.detach_antigravity_egress(filename, cooldown_seconds)

    async def reserve_antigravity_egress(
        self, credential_name: str, egress_ip: str, reason: str = "account_deleted",
        *, expires_at: Optional[float] = None,
    ) -> float:
        self._ensure_initialized()
        return await self._backend.reserve_antigravity_egress(
            credential_name, egress_ip, reason, expires_at=expires_at
        )

    async def release_antigravity_egress_reservations(
        self, *, egress_ips: Optional[List[str]] = None,
        reasons: Optional[List[str]] = None, release_all: bool = False,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """End retention holds early so those exits can be imported again."""
        self._ensure_initialized()
        return await self._backend.release_antigravity_egress_reservations(
            egress_ips=egress_ips, reasons=reasons, release_all=release_all, now=now,
        )

    async def disabled_token_refresh_candidates(
        self, limit: int = 200, *, exclude_quarantined: bool = True
    ) -> List[str]:
        self._ensure_initialized()
        return await self._backend.disabled_token_refresh_candidates(
            limit, exclude_quarantined=exclude_quarantined
        )

    async def list_disabled_tos_credentials(self, limit: int = 1000) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.list_disabled_tos_credentials(limit)

    async def proxy_pool_overview(self) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.proxy_pool_overview()

    async def list_quarantine_accounts(self, limit: int = 500) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.list_quarantine_accounts(limit)

    async def antigravity_ban_age_samples(self, limit: int = 5000) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.antigravity_ban_age_samples(limit)

    async def account_timeline(self, filename: str, limit: int = 50) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.account_timeline(filename, limit)

    # PX6 定时同步（src/px6_refresh.py）直接走适配器，必须在此转发，
    # 否则导入密钥后的首轮同步会因 AttributeError 返回 500。
    async def disable_orphan_proxy_nodes(self, group_id: int, keep_urls: set) -> int:
        self._ensure_initialized()
        return await self._backend.disable_orphan_proxy_nodes(group_id, keep_urls)

    async def rebind_expired_proxy_accounts(
        self, group_id: int, *, now: Optional[float] = None, live_urls: Optional[set] = None
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.rebind_expired_proxy_accounts(
            group_id, now=now, live_urls=live_urls
        )

    async def create_proxy_group(self, **kwargs) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.create_proxy_group(**kwargs)

    async def get_proxy_group(self, group_id: int) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.get_proxy_group(group_id)

    async def list_proxy_groups(self) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.list_proxy_groups()

    async def update_proxy_group(self, group_id: int, **updates) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.update_proxy_group(group_id, **updates)

    async def delete_proxy_group(self, group_id: int) -> bool:
        self._ensure_initialized()
        return await self._backend.delete_proxy_group(group_id)

    async def import_proxy_group_nodes(
        self, group_id: int, nodes: List[Dict[str, str]], replace: bool = False
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.import_proxy_group_nodes(group_id, nodes, replace)

    async def select_proxy_group_node(
        self, group_id: int, advance: bool = True
    ) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.select_proxy_group_node(group_id, advance=advance)

    async def list_free_proxy_import_nodes(self, group_id: int) -> List[Tuple[int, str]]:
        self._ensure_initialized()
        return await self._backend.list_free_proxy_import_nodes(group_id)

    async def count_proxy_import_nodes_held_by_reservations(self, group_id: int) -> int:
        """Count importable nodes still inside a deleted account's 7-day hold.

        The panel import path calls this whenever the free list is empty, so the
        adapter must delegate it: a missing entry turned every exhausted-pool
        import into a generic AttributeError instead of the real "reserved"
        reason.
        """
        self._ensure_initialized()
        return await self._backend.count_proxy_import_nodes_held_by_reservations(group_id)

    async def reserve_proxy_import_node(
        self, group_id: int, node_id: int, proxy_url: str, egress_ip: str, lease_id: str,
    ) -> bool:
        self._ensure_initialized()
        return await self._backend.reserve_proxy_import_node(group_id, node_id, proxy_url, egress_ip, lease_id)

    async def release_proxy_import_node(self, lease_id: str) -> None:
        self._ensure_initialized()
        await self._backend.release_proxy_import_node(lease_id)

    async def create_api_key_record(self, **kwargs) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.create_api_key_record(**kwargs)

    async def get_api_key_record(
        self, api_key_id: str, *, include_secret: bool = False
    ) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.get_api_key_record(
            api_key_id, include_secret=include_secret
        )

    async def get_api_key_by_prefix(self, key_prefix: str) -> Optional[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.get_api_key_by_prefix(key_prefix)

    async def list_api_key_records(self, **kwargs) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.list_api_key_records(**kwargs)

    async def update_api_key_record(self, api_key_id: str, **updates) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.update_api_key_record(api_key_id, **updates)

    async def set_api_key_batch_limits(self, key_ids: list[str], limits: dict) -> int:
        self._ensure_initialized()
        return await self._backend.set_api_key_batch_limits(key_ids, limits)

    async def admit_api_key_request(self, api_key_id: str, now: float | None = None) -> str | None:
        self._ensure_initialized()
        return await self._backend.admit_api_key_request(api_key_id, now)

    async def revoke_api_key(self, api_key_id: str) -> bool:
        self._ensure_initialized()
        return await self._backend.revoke_api_key(api_key_id)

    async def rollover_api_key_quota(self, api_key_id: str, **kwargs) -> bool:
        self._ensure_initialized()
        return await self._backend.rollover_api_key_quota(api_key_id, **kwargs)

    async def rollover_all_api_key_quotas(self, **kwargs) -> int:
        self._ensure_initialized()
        return await self._backend.rollover_all_api_key_quotas(**kwargs)

    async def reset_api_key_quota(self, api_key_id: str, **kwargs) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.reset_api_key_quota(api_key_id, **kwargs)

    async def set_api_key_quota_used(self, api_key_id: str, amount: str) -> None:
        self._ensure_initialized()
        await self._backend.set_api_key_quota_used(api_key_id, amount)

    async def record_billing_usage(self, **kwargs) -> bool:
        self._ensure_initialized()
        return await self._backend.record_billing_usage(**kwargs)

    async def upsert_billing_price(self, **kwargs) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.upsert_billing_price(**kwargs)

    async def list_billing_prices(self) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.list_billing_prices()

    async def delete_billing_price(self, model: str) -> bool:
        self._ensure_initialized()
        return await self._backend.delete_billing_price(model)

    async def get_billing_summary(
        self, range_name: str = "today", api_key_id: Optional[str] = None
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.get_billing_summary(range_name, api_key_id=api_key_id)

    async def get_billing_accounts(
        self, range_name: str = "today", page: int = 1, page_size: int = 50,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.get_billing_accounts(
            range_name, page, page_size, api_key_id=api_key_id
        )

    async def get_billing_models(
        self, range_name: str = "today", page: int = 1, page_size: int = 50,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.get_billing_models(
            range_name, page, page_size, api_key_id=api_key_id
        )

    async def get_billing_keys(
        self, range_name: str = "today", page: int = 1, page_size: int = 50
    ) -> Dict[str, Any]:
        self._ensure_initialized()
        return await self._backend.get_billing_keys(range_name, page, page_size)

    async def list_billing_daily(
        self, days: int = 45, page: int = 1, page_size: int = 500
    ) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.list_billing_daily(days, page, page_size)

    async def list_billing_daily_for_reprice(
        self, model: Optional[str], page: int = 1, page_size: int = 500
    ) -> List[Dict[str, Any]]:
        self._ensure_initialized()
        return await self._backend.list_billing_daily_for_reprice(model, page, page_size)

    async def update_billing_daily_costs(self, **kwargs) -> bool:
        self._ensure_initialized()
        return await self._backend.update_billing_daily_costs(**kwargs)

    async def rebuild_api_key_quotas(self) -> int:
        self._ensure_initialized()
        return await self._backend.rebuild_api_key_quotas()

    # ============ 配置管理 ============

    async def migrate_agy_base_prompt_default(self) -> None:
        self._ensure_initialized()
        await self._backend.migrate_agy_base_prompt_default()

    async def set_config(self, key: str, value: Any) -> bool:
        """设置配置项"""
        self._ensure_initialized()
        return await self._backend.set_config(key, value)

    async def get_config(self, key: str, default: Any = None) -> Any:
        """获取配置项"""
        self._ensure_initialized()
        return await self._backend.get_config(key, default)

    async def get_all_config(self) -> Dict[str, Any]:
        """获取所有配置"""
        self._ensure_initialized()
        return await self._backend.get_all_config()

    async def delete_config(self, key: str) -> bool:
        """删除配置项"""
        self._ensure_initialized()
        return await self._backend.delete_config(key)

    # ============ 工具方法 ============

    async def export_credential_to_json(self, filename: str, output_path: str = None) -> bool:
        """将凭证导出为JSON文件"""
        self._ensure_initialized()
        if hasattr(self._backend, "export_credential_to_json"):
            return await self._backend.export_credential_to_json(filename, output_path)
        # MongoDB后端的fallback实现
        credential_data = await self.get_credential(filename)
        if credential_data is None:
            return False

        if output_path is None:
            output_path = f"{filename}.json"

        import aiofiles

        try:
            async with aiofiles.open(output_path, "w", encoding="utf-8") as f:
                await f.write(json.dumps(credential_data, indent=2, ensure_ascii=False))
            return True
        except Exception:
            return False

    async def import_credential_from_json(self, json_path: str, filename: str = None) -> bool:
        """从JSON文件导入凭证"""
        self._ensure_initialized()
        if hasattr(self._backend, "import_credential_from_json"):
            return await self._backend.import_credential_from_json(json_path, filename)
        # MongoDB后端的fallback实现
        try:
            import aiofiles

            async with aiofiles.open(json_path, "r", encoding="utf-8") as f:
                content = await f.read()

            credential_data = json.loads(content)

            if filename is None:
                filename = os.path.basename(json_path)

            return await self.store_credential(filename, credential_data)
        except Exception:
            return False

    def get_backend_type(self) -> str:
        """获取当前存储后端类型"""
        if not self._backend:
            return "none"

        # 检查后端类型
        backend_class_name = self._backend.__class__.__name__
        if backend_class_name == "MySQLManager":
            return "mysql"
        if "SQLite" in backend_class_name or "sqlite" in backend_class_name.lower():
            return "sqlite"
        elif "MongoDB" in backend_class_name or "mongo" in backend_class_name.lower():
            return "mongodb"
        elif "PSQL" in backend_class_name or "Postgres" in backend_class_name or "psql" in backend_class_name.lower():
            return "postgresql"
        else:
            return "unknown"

    async def get_backend_info(self) -> Dict[str, Any]:
        """获取存储后端信息"""
        self._ensure_initialized()

        backend_type = self.get_backend_type()
        info = {"backend_type": backend_type, "initialized": self._initialized}

        # 获取底层存储信息
        if hasattr(self._backend, "get_database_info"):
            try:
                db_info = await self._backend.get_database_info()
                info.update(db_info)
            except Exception as e:
                info["database_error"] = str(e)
        else:
            backend_type = self.get_backend_type()
            if backend_type == "sqlite":
                info.update(
                    {
                        "database_path": getattr(self._backend, "_db_path", None),
                        "credentials_dir": getattr(self._backend, "_credentials_dir", None),
                    }
                )
            elif backend_type == "mongodb":
                info.update(
                    {
                        "database_name": getattr(self._backend, "_db", {}).name if hasattr(self._backend, "_db") else None,
                    }
                )
            elif backend_type == "postgresql":
                info.update(
                    {
                        "schema": getattr(getattr(self._backend, "_db_path", None), "schema", None),
                    }
                )

        return info


# 全局存储适配器实例
_storage_adapter: Optional[StorageAdapter] = None


async def get_storage_adapter() -> StorageAdapter:
    """获取全局存储适配器实例"""
    global _storage_adapter

    if _storage_adapter is None:
        _storage_adapter = StorageAdapter()
    await _storage_adapter.initialize()

    return _storage_adapter


async def close_storage_adapter():
    """关闭全局存储适配器"""
    global _storage_adapter

    if _storage_adapter:
        await _storage_adapter.close()
        _storage_adapter = None
