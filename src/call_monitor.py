"""逐请求调用监控：内存环形缓冲 + SQLite 持久化（滚动保留期）。

设计要点：

- 每个逻辑请求在计费去重通过后记录一次（由 ``BillingRecorder.record`` 触发），
  同时写入内存环形缓冲（实时视图秒开）和 SQLite ``call_records`` 表（重启不丢）。
- SQLite 为历史数据源：账号 / API Key 聚合视图按保留期窗口从库里统计；
  内存缓冲只服务「实时」视图的最新若干条。
- 保留期（默认 30 天，配置项 ``call_records_retention_days``，环境变量
  ``CALL_RECORDS_RETENTION_DAYS``）滚动清理：启动时执行一次，之后随写入节流执行。
"""

from __future__ import annotations

import asyncio
import os
import time
import uuid
from collections import deque
from typing import Any, Dict, List, Optional

from log import log
from src.rate_limits import RateLimit

REALTIME_BUFFER_SIZE = 1000
CLEANUP_INTERVAL_SECONDS = 3600


def _buffer_size() -> int:
    try:
        return max(int(os.getenv("CALL_RECORDS_BUFFER_SIZE", str(REALTIME_BUFFER_SIZE))), 100)
    except ValueError:
        return REALTIME_BUFFER_SIZE


class CallMonitor:
    """逐请求调用记录的采集与读取入口。"""

    def __init__(self, storage: Any):
        self.storage = storage
        self._buffer: deque[Dict[str, Any]] = deque(maxlen=_buffer_size())
        self._lock = asyncio.Lock()
        self._last_cleanup = 0.0
        self._preloaded = False

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------

    def _backend_method(self, name: str):
        backend = getattr(self.storage, "_backend", None)
        return getattr(backend, name, None) if backend is not None else None

    @staticmethod
    def _matches(
        row: Dict[str, Any],
        *,
        since_ts: float = 0.0,
        failed_only: bool = False,
        api_key_id: Optional[str] = None,
    ) -> bool:
        if row.get("created_at", 0.0) < since_ts:
            return False
        if failed_only and row.get("success"):
            return False
        if api_key_id and row.get("api_key_id") != api_key_id:
            return False
        return True

    # ------------------------------------------------------------------
    # 写入
    # ------------------------------------------------------------------

    async def record(
        self,
        *,
        request_id: str,
        api_key_id: str = "env",
        credential_name: str = "",
        channel: str = "antigravity",
        model_name: str = "",
        request_model: str = "",
        upstream_model: str = "",
        task_type: str = "chat",
        success: bool,
        status_code: Optional[int] = None,
        rate_limit: RateLimit | None = None,
        gateway_seconds: Optional[float] = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_tokens: int = 0,
        thought_tokens: int = 0,
        total_tokens: int = 0,
        total_cost: str = "0.00000000",
        currency: str = "CNY",
        created_at: Optional[float] = None,
        upstream_request: Optional[dict] = None,
        text_account_retry: Optional[dict] = None,
        model_fallback: Optional[dict] = None,
    ) -> None:
        """记录一次调用。任何持久化失败都不影响请求主流程。"""
        from src.request_features import build_request_features

        from src.request_timing import request_timing, mark_stage

        mark_stage("monitor_started")
        timing = request_timing.get()
        from src.request_capture import capture_context, capture_managed
        capture = capture_context.get()
        if capture_managed.get() or capture is not None:
            # New inference snapshots live ONLY in the bounded evidence store.
            # Keep a small lookup reference in billing, never duplicate raw text.
            features = {"capture_id": capture.request_id} if capture else {}
            details = {}
            if capture:
                capture.api_key_id = api_key_id
        else:
            features, details = build_request_features(upstream_request)
        if text_account_retry is not None:
            features["text_account_retry"] = text_account_retry
        if model_fallback is not None:
            features["model_fallback"] = model_fallback
        if status_code == 429 and rate_limit is not None:
            features["rate_limit"] = rate_limit.as_dict()
        row: Dict[str, Any] = {
            "request_id": request_id,
            "created_at": float(created_at if created_at is not None else time.time()),
            "api_key_id": api_key_id or "env",
            "credential_name": os.path.basename(credential_name or ""),
            "channel": channel or "antigravity",
            "model_name": model_name or "",
            "request_model": request_model or "",
            "upstream_model": upstream_model or "",
            "task_type": task_type or "chat",
            "success": bool(success),
            "status_code": status_code,
            "gateway_seconds": gateway_seconds,
            "input_tokens": max(int(input_tokens), 0),
            "output_tokens": max(int(output_tokens), 0),
            "cache_tokens": max(int(cache_tokens), 0),
            "thought_tokens": max(int(thought_tokens), 0),
            "total_tokens": max(int(total_tokens), 0),
            "total_cost": total_cost,
            "currency": currency or "CNY",
            "request_features": features,
        }
        if timing is not None:
            timing.monitor = self
            row.update(timing_id=timing.timing_id,
                       upstream_first_byte_seconds=timing.upstream_first_byte_seconds,
                       downstream_first_byte_seconds=timing.downstream_first_byte_seconds,
                       response_total_seconds=timing.response_total_seconds,
                       upstream_response_seconds=timing.upstream_response_seconds,
                       downstream_send_seconds=timing.downstream_send_seconds,
                       timing_details=timing.details())
        async with self._lock:
            self._buffer.append(row)
        # Fold the ordinary metadata-only INSERT and final timing UPDATE into one
        # write after ASGI sends the body. Keep at most one row and no snapshots.
        defer_insert = (timing is not None and timing.defer_monitor_insert
                        and timing.pending_monitor_row is None and not details
                        and timing.downstream_first_byte_seconds is None
                        and timing.request_info.get("transport") != "stream")
        if defer_insert:
            timing.pending_monitor_row = row
        elif timing is not None:
            # 立即入队（row 是同一个对象引用）：批量写协程每 0.2s 落一次盘，
            # 期间 finish_timing() 补的计时字段会跟着这一行一起写出去，
            # 正常路径只需要一次 INSERT。极少数「已被写出去才收尾」的情况
            # 才退化成一次 UPDATE（见 finish_timing）。
            timing.call_row = row
            timing.call_details = details
            await self._enqueue(row, details)
        else:
            # 无计时上下文（非模型请求、脚本调用）：直接落库，读路径立即可见。
            await self._enqueue(row, details, buffered=False)
        agy_upstream_limit = channel == "antigravity" and rate_limit is not None and rate_limit.source == "upstream"
        if status_code is not None and (status_code != 429 or agy_upstream_limit):
            try:
                from src.dingtalk_alert import send_status_frequency_alert

                await send_status_frequency_alert(
                    status_code=status_code,
                    channel=channel,
                    model=model_name or request_model,
                )
            except Exception as exc:
                log.warning(f"[DINGTALK] status alert evaluation failed: {type(exc).__name__}")
        if not defer_insert:
            await self._maybe_cleanup()
        mark_stage("monitor_finished")

    async def _enqueue(
        self,
        row: Dict[str, Any],
        details: Optional[Dict[str, Any]] = None,
        *,
        buffered: bool = True,
    ) -> None:
        """投递调用记录；失败不影响请求主流程。

        ``buffered=True`` 走存储后端的批量队列（正常请求路径，不阻塞返回）；
        ``False`` 直接落库，适用于没有计时上下文的场景。
        """
        try:
            if buffered:
                enqueue = self._backend_method("enqueue_call_record")
                if enqueue is not None:
                    await enqueue(row, details or {})
                    return
            insert = self._backend_method("insert_call_record")
            if insert is not None:
                await insert(**row, request_details=details or {})
        except Exception as exc:
            log.warning(f"[CALL MONITOR] 写入调用记录失败: {type(exc).__name__}")

    async def finish_timing(self, timing) -> None:
        values = {
            "downstream_first_byte_seconds": timing.downstream_first_byte_seconds,
            "response_total_seconds": timing.response_total_seconds,
            "downstream_send_seconds": timing.downstream_send_seconds,
            "timing_details": timing.details(),
        }
        pending = timing.pending_monitor_row
        timing.pending_monitor_row = None
        if pending is not None:
            pending.update(values)
            await self._enqueue(pending, {})
            await self._maybe_cleanup()
        if pending is not None and timing.call_row is None:
            return
        # Existing bounded deque only; no per-request lookup cache is retained.
        async with self._lock:
            for row in self._buffer:
                if row.get("timing_id") == timing.timing_id:
                    row.update(values)
        row = getattr(timing, "call_row", None)
        if row is not None:
            # 计时字段回填到同一个行对象上：若批量协程还没把它写出去，
            # 下次 flush 就会带上完整字段（零额外事务）。
            row.update(values)
            timing.call_row = None
            timing.call_details = None
            if row.pop("_flushed", False):
                update = self._backend_method("update_call_record_timing")
                if update is not None:
                    await update(timing.timing_id, **values)
            return
        update = self._backend_method("update_call_record_timing")
        if update is not None:
            await update(timing.timing_id, **values)

    # ------------------------------------------------------------------
    # 读取
    # ------------------------------------------------------------------

    def realtime(
        self,
        *,
        limit: int = 200,
        since_ts: float = 0.0,
        failed_only: bool = False,
        api_key_id: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """内存缓冲中的最新记录（时间倒序），供「实时」视图使用。"""
        rows = [
            row
            for row in reversed(self._buffer)
            if self._matches(row, since_ts=since_ts, failed_only=failed_only, api_key_id=api_key_id)
        ]
        return rows[: min(max(int(limit), 1), 1000)]

    async def recent_snapshot(self) -> List[Dict[str, Any]]:
        read = self._backend_method("recent_monitor_snapshot")
        if read is not None:
            return await read(limit=REALTIME_BUFFER_SIZE)
        return sorted(list(self._buffer)[-REALTIME_BUFFER_SIZE:], key=lambda row: row["created_at"])

    def buffer_counters(self, *, since_ts: float = 0.0) -> Dict[str, int]:
        """基于内存缓冲的角标计数（实时视图口径）。"""
        rows = [row for row in self._buffer if row.get("created_at", 0.0) >= since_ts]
        return self.snapshot_counters(rows)

    @staticmethod
    def snapshot_counters(rows: List[Dict[str, Any]]) -> Dict[str, int]:
        account_rows = [row for row in rows if row.get("credential_name")]
        return {
            "logs": len(rows),
            "failed": sum(1 for row in rows if not row.get("success")),
            "accounts": len({row["credential_name"] for row in account_rows}),
            "keys": len({row.get("api_key_id") for row in rows}),
            "account_logs": len(account_rows),
            "account_failed": sum(1 for row in account_rows if not row.get("success")),
        }

    async def recent_page(
        self, *, page: int, page_size: int, failed_only: bool, api_key_id: Optional[str],
    ) -> Dict[str, Any]:
        cache = getattr(getattr(self.storage, "_backend", None), "recent_cache", None)
        cached = await cache.selection(failed_only, api_key_id) if cache is not None else None
        if cached is None:
            rows = await self.recent_snapshot()
            counters = self.snapshot_counters(rows)
            matches = [row for row in reversed(rows)
                       if self._matches(row, failed_only=failed_only, api_key_id=api_key_id)]
        else:
            matches, counters = cached
        page_size = min(max(int(page_size), 1), 200)
        page = min(max(int(page), 1), max(1, -(-len(matches) // page_size)))
        records = matches[(page - 1) * page_size:page * page_size]
        details = self._backend_method("monitor_page_details")
        if details is not None:
            ids = records if cached is not None else [row["id"] for row in records]
            records = await details(ids)
        return {
            "records": records, "total": len(matches), "page": page, "page_size": page_size,
            "counters": counters, "degraded": details is None,
        }

    async def realtime_page(
        self,
        *,
        page: int = 1,
        page_size: int = 20,
        since_ts: float = 0.0,
        until_ts: Optional[float] = None,
        failed_only: bool = False,
        api_key_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """实时视图服务端分页：优先从 SQLite 按页查询（不受内存缓冲上限限制）。

        返回 {"records", "total", "page", "page_size", "degraded"}；
        total 为同筛选条件下的总条数（分页器用）。
        """
        page = max(int(page), 1)
        page_size = min(max(int(page_size), 1), 200)
        offset = (page - 1) * page_size
        list_fn = self._backend_method("list_call_records")
        count_fn = self._backend_method("count_call_records")
        if list_fn is not None and count_fn is not None:
            records = await list_fn(
                since_ts=since_ts,
                until_ts=until_ts,
                failed_only=failed_only,
                api_key_id=api_key_id,
                limit=page_size,
                offset=offset,
            )
            counters = await count_fn(since_ts=since_ts, until_ts=until_ts)
            total = counters["failed" if failed_only else "logs"]
            if api_key_id:
                filtered = await count_fn(
                    since_ts=since_ts,
                    until_ts=until_ts,
                    failed_only=failed_only,
                    api_key_id=api_key_id,
                )
                total = filtered["logs"]
            return {
                "records": records,
                "total": int(total),
                "counters": counters,
                "page": page,
                "page_size": page_size,
                "degraded": False,
            }
        # 非 SQLite 后端降级：内存缓冲切片
        rows = [
            row
            for row in reversed(self._buffer)
            if self._matches(row, since_ts=since_ts, failed_only=failed_only, api_key_id=api_key_id)
        ]
        return {
            "records": rows[offset : offset + page_size],
            "total": len(rows),
            "counters": self.buffer_counters(since_ts=since_ts),
            "page": page,
            "page_size": page_size,
            "degraded": True,
        }

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------

    async def preload(self) -> None:
        """启动时从 SQLite 预热内存缓冲，保证重启后实时视图有历史。"""
        if self._preloaded:
            return
        self._preloaded = True
        try:
            list_recent = self._backend_method("list_recent_call_records")
            if list_recent is None:
                return
            rows = await list_recent(limit=_buffer_size())
            async with self._lock:
                self._buffer.clear()
                self._buffer.extend(rows)
            if rows:
                log.info(f"[CALL MONITOR] 已预热 {len(rows)} 条历史调用记录")
        except Exception as exc:
            log.warning(f"[CALL MONITOR] 预热调用记录失败: {type(exc).__name__}")

    async def cleanup(self) -> int:
        """按保留期清理过期记录（SQLite + 内存缓冲），返回删除条数。"""
        from config import get_call_records_retention_days

        retention_days = await get_call_records_retention_days()
        cutoff = time.time() - retention_days * 86400
        deleted = 0
        try:
            delete_before = self._backend_method("delete_call_records_before")
            if delete_before is not None:
                deleted = await delete_before(cutoff)
        except Exception as exc:
            log.warning(f"[CALL MONITOR] 清理过期调用记录失败: {type(exc).__name__}")
        async with self._lock:
            kept = deque(
                (row for row in self._buffer if row.get("created_at", 0.0) >= cutoff),
                maxlen=self._buffer.maxlen,
            )
            self._buffer = kept
        self._last_cleanup = time.time()
        if deleted:
            log.info(
                f"[CALL MONITOR] 已清理 {deleted} 条超过 {retention_days} 天保留期的调用记录"
            )
        return deleted

    async def _maybe_cleanup(self) -> None:
        if time.time() - self._last_cleanup >= CLEANUP_INTERVAL_SECONDS:
            self._last_cleanup = time.time()  # 先占位，避免并发重复清理
            await self.cleanup()


_monitors: Dict[int, CallMonitor] = {}


async def get_call_monitor(storage: Any = None) -> CallMonitor:
    if storage is None:
        from src.storage_adapter import get_storage_adapter

        storage = await get_storage_adapter()
    key = id(storage)
    monitor = _monitors.get(key)
    if monitor is None:
        monitor = CallMonitor(storage)
        _monitors[key] = monitor
    return monitor


async def record_gateway_rejection(
    rate_limit: RateLimit, *, api_key_id: str, model: str = "", storage=None,
    request_model: str = "", model_fallback: Optional[dict] = None,
    gateway_seconds: Optional[float] = None,
) -> None:
    """Monitor a local 429 raised before billing has an upstream request ID."""
    from src.request_capture import capture_context

    capture = capture_context.get()
    # Selection may return the model with the earliest cooldown recovery for
    # Retry-After. The monitor must still show the last hop actually examined.
    if model_fallback and model_fallback.get("events"):
        model = model_fallback["events"][-1]["to"]
    try:
        monitor = await get_call_monitor(storage)
        await monitor.record(
            request_id=f"gateway-{capture.request_id if capture else uuid.uuid4().hex}",
            api_key_id=api_key_id,
            model_name=model or (capture.request_model if capture else ""),
            request_model=request_model or (capture.request_model if capture else ""),
            model_fallback=model_fallback,
            gateway_seconds=gateway_seconds,
            success=False,
            status_code=429,
            rate_limit=rate_limit,
        )
    except Exception as exc:
        log.warning(f"[CALL MONITOR] 本地拒绝记录失败: {type(exc).__name__}")
