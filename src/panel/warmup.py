"""Antigravity dynamic warmup control-panel APIs."""

from __future__ import annotations

import time

import os
from typing import Any, Literal

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel, Field

from src.antigravity_dynamic_warmup import (
    DEFAULT_WARMUP_CONFIG,
    normalize_warmup_config,
    warmup_limits,
)
from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token
from fastapi import Depends

router = APIRouter(tags=["Antigravity Dynamic Warmup"])


class WarmupBatchRequest(BaseModel):
    filenames: list[str] = Field(min_length=1, max_length=1000)
    action: Literal["start", "cancel", "resume", "complete", "restart"]
    config: dict[str, int] | None = None


class WarmupAccountRequest(BaseModel):
    action: Literal["start", "cancel", "resume", "complete", "restart"]
    config: dict[str, int] | None = None


def _validated_config(config: dict[str, Any]) -> dict[str, int]:
    unknown = set(config) - set(DEFAULT_WARMUP_CONFIG)
    if unknown:
        raise ValueError(f"未知养号参数: {', '.join(sorted(unknown))}")
    return config


def _safe_credential_name(filename: str) -> str:
    safe_name = os.path.basename(filename)
    if safe_name != filename or not safe_name.endswith(".json"):
        raise HTTPException(status_code=400, detail="无效的凭证文件名")
    return safe_name


@router.get("/antigravity/warmup")
async def get_warmup_overview(_token: str = Depends(verify_panel_token)):
    storage = await get_storage_adapter()
    stored = await storage.get_config("antigravity_warmup_defaults", {})
    defaults = normalize_warmup_config(stored)
    overview = await storage._backend.list_antigravity_warmup()
    from config import (
        get_antigravity_warmup_min_success,
        get_antigravity_warmup_stage_hours,
    )

    stage_hours = await get_antigravity_warmup_stage_hours()
    min_success = await get_antigravity_warmup_min_success()
    for state in overview["accounts"].values():
        config = state["config"]
        state["target_limits"] = warmup_limits(config, config["max_level"])
        # 看板 v2：本档驻留进度与预计满档时间（按旧数据缺失字段时降级为 None）。
        level = int(state.get("level") or 0)
        max_level = int(config["max_level"])
        started = float(state.get("stage_started_at") or 0)
        idx = min(level, max(len(stage_hours) - 1, 0))
        need_hours = float(stage_hours[idx]) if stage_hours else 24.0
        need_success = int(min_success[min(idx, len(min_success) - 1)]) if min_success else 20
        state["stage"] = {
            "need_hours": need_hours,
            "need_success": need_success,
            "dwell_seconds": max(time.time() - started, 0) if started else None,
            "reached": level >= max_level,
            # 预计满档：当前档剩余驻留 + 其后各档时长。
            "eta_full_at": (
                None
                if level >= max_level or not started
                else time.time()
                + max(need_hours * 3600 - (time.time() - started), 0)
                + sum(
                    float(stage_hours[min(i, len(stage_hours) - 1)])
                    for i in range(level + 1, max_level)
                )
                * 3600
            ),
        }
    return {"defaults": defaults, "ladder": {"stage_hours": stage_hours,
                                             "min_success": min_success}, **overview}


@router.put("/antigravity/warmup/defaults")
async def save_warmup_defaults(
    config: dict[str, int] = Body(...),
    _token: str = Depends(verify_panel_token),
):
    storage = await get_storage_adapter()
    try:
        current = await storage.get_config("antigravity_warmup_defaults", {})
        defaults = normalize_warmup_config(_validated_config(config), base=current)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not await storage.set_config("antigravity_warmup_defaults", defaults):
        raise HTTPException(status_code=500, detail="保存养号默认参数失败")
    return {"defaults": defaults}


@router.post("/antigravity/warmup/batch")
async def batch_warmup_action(
    payload: WarmupBatchRequest,
    _token: str = Depends(verify_panel_token),
):
    storage = await get_storage_adapter()
    try:
        config = _validated_config(payload.config or {})
        results = await storage._backend.set_antigravity_warmup(
            [_safe_credential_name(name) for name in payload.filenames],
            payload.action,
            config or None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"results": results}


@router.put("/antigravity/warmup/ip-groups/{ip_key}")
async def save_warmup_ip_group(
    ip_key: str,
    config: dict[str, int] = Body(...),
    _token: str = Depends(verify_panel_token),
):
    storage = await get_storage_adapter()
    try:
        return await storage._backend.set_antigravity_warmup_ip_config(
            ip_key, _validated_config(config)
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/antigravity/warmup/{filename}")
async def account_warmup_action(
    filename: str,
    payload: WarmupAccountRequest,
    _token: str = Depends(verify_panel_token),
):
    safe_name = _safe_credential_name(filename)
    storage = await get_storage_adapter()
    try:
        config = _validated_config(payload.config or {})
        result = (
            await storage._backend.set_antigravity_warmup(
                [safe_name], payload.action, config or None
            )
        )[safe_name]
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if result["status"] == "missing":
        raise HTTPException(status_code=404, detail="Antigravity 凭证不存在")
    return result
