"""账号管理里的运维视图：IP 池、隔离池、账号时间线（全部只读）。

对应 `reports/warmup-quarantine-plan-2026-11-30.md` 的 §5.4 / §5.2 / §5.3。
这些端点只做读与派生，不写库、不改绑定；动作（解绑/复检/回收）仍走既有
账号动作接口，避免看板变成第二个写入入口。
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException

from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token

router = APIRouter(tags=["Antigravity Ops"])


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
