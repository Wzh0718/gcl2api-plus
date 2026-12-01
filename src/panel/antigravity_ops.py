"""账号管理里的运维视图：IP 池、隔离池、账号时间线。

对应 `reports/warmup-quarantine-plan-2026-11-30.md` 的 §5.4 / §5.2 / §5.3。
读取端点只做读与派生；唯一的写端点是把出口保留期提前结束（`release-reservations`），
用于批量把仍卡在删号 7 天保留期里的 IP 放回可分配池。它只缩短保留期，不动账号绑定。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token

router = APIRouter(tags=["Antigravity Ops"])

MAX_RELEASE_IPS = 500


class ReleaseReservationsRequest(BaseModel):
    egress_ips: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    release_all: bool = False


@router.get("/antigravity/ip-pool")
async def get_ip_pool(_token: str = Depends(verify_panel_token)):
    """出口节点五态 + 保留期，供 IP 池页使用。"""
    storage = await get_storage_adapter()
    overview = await storage.proxy_pool_overview()
    try:
        groups = await storage.list_proxy_groups()
    except Exception:  # noqa: BLE001 - 分组读失败不应让整页 500
        groups = []
    return {"groups": groups, **overview}


@router.post("/antigravity/ip-pool/release-reservations")
async def release_ip_pool_reservations(
    request: ReleaseReservationsRequest,
    _token: str = Depends(verify_panel_token),
):
    """批量提前结束出口保留期，把 IP 放回可分配池。

    只缩短保留期（`expires_at = now`），保留审计行，不动任何账号的绑定；
    释放后这些出口立刻可以参与导入分配。不传筛选条件时不做任何事，
    全量释放必须显式 `release_all=true`。
    """
    ips = [str(ip).strip() for ip in request.egress_ips if str(ip).strip()]
    if len(ips) > MAX_RELEASE_IPS:
        raise HTTPException(status_code=400, detail=f"一次最多释放 {MAX_RELEASE_IPS} 个出口")
    if any(len(ip) > 64 for ip in ips):
        raise HTTPException(status_code=400, detail="出口 IP 长度无效")
    reasons = [str(reason).strip() for reason in request.reasons if str(reason).strip()]
    if not request.release_all and not ips and not reasons:
        raise HTTPException(status_code=400, detail="请选择要释放的出口 IP 或保留原因")

    storage = await get_storage_adapter()
    released = await storage.release_antigravity_egress_reservations(
        egress_ips=ips or None, reasons=reasons or None, release_all=request.release_all,
    )
    return {"released": len(released), "items": released}


@router.get("/antigravity/quarantine")
async def get_quarantine(_token: str = Depends(verify_panel_token)):
    """被 403 移出轮转的账号，含出口 IP 与保留期状态。"""
    storage = await get_storage_adapter()
    items = await storage.list_quarantine_accounts()
    counts: dict[str, int] = {}
    for item in items:
        key = item.get("category") or "unknown_403"
        counts[key] = counts.get(key, 0) + 1
    return {"items": items, "count": len(items), "by_category": counts}


@router.get("/antigravity/accounts/{filename}/timeline")
async def get_account_timeline(filename: str, _token: str = Depends(verify_panel_token)):
    """单账号生命周期：导入 → 养号 → 首调 → 403 → 释放出口 → 停用。"""
    if "/" in filename or not filename.endswith(".json"):
        raise HTTPException(status_code=400, detail="无效的凭证文件名")
    storage = await get_storage_adapter()
    events = await storage.account_timeline(filename)
    if not events:
        raise HTTPException(status_code=404, detail="账号不存在或暂无事件")
    return {"credential": filename, "events": events}
