"""Antigravity dynamic warmup control-panel APIs."""

from __future__ import annotations

import time

import os
from typing import Any, Iterable, Literal, Mapping

from fastapi import APIRouter, Body, HTTPException
from pydantic import BaseModel, Field

from log import log
from src.antigravity_dynamic_warmup import (
    DEFAULT_WARMUP_CONFIG,
    normalize_warmup_config,
    warmup_limits,
)
from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token
from fastapi import Depends

router = APIRouter(tags=["Antigravity Dynamic Warmup"])

_HOUR = 3600.0
_DAY = 24 * _HOUR

# 「养号后多久封号」的分桶。7 / 14 / 30 天必须各占一条边界：养号梯子本身按天
# 记档，只有把 7 天、14 天、30 天单独分出来，才看得出账号是倒在哪一档。
# 区间左闭右开且首尾相接，不留下会被静默丢弃的空隙。
BAN_AGE_BUCKETS: tuple[tuple[str, float, float | None], ...] = (
    ("0–6 小时", 0.0, 6 * _HOUR),
    ("6–24 小时", 6 * _HOUR, _DAY),
    ("1–3 天", _DAY, 3 * _DAY),
    ("3–7 天", 3 * _DAY, 7 * _DAY),
    ("7–14 天", 7 * _DAY, 14 * _DAY),
    ("14–30 天", 14 * _DAY, 30 * _DAY),
    ("30 天以上", 30 * _DAY, None),
)


GROUPS = ("warmed", "never")


def _median(values: list[float]) -> float | None:
    """中位存活时长；偶数个取中间两个的均值，空组返回 None。"""
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[middle]
    return (ordered[middle - 1] + ordered[middle]) / 2


def bucket_ban_ages(samples: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
    """把「导入 → 首次 403」的间隔落进 BAN_AGE_BUCKETS，并按是否养过号分组。

    单看一条分布说明不了养号有没有用，必须和**没养号**的号并排比：同一档位
    里两组各有多少个、中位存活差多少。`warmed` 由存储层按 warmup 记录判定。

    缺导入时间或首次 403 时刻的样本不计入（历史数据没有该字段），由调用方
    另外回报覆盖率。间隔为负（时钟回拨）按 0 处理，归入第一档而不是丢掉。
    """
    counts = [dict.fromkeys(GROUPS, 0) for _ in BAN_AGE_BUCKETS]
    ages: dict[str, list[float]] = {group: [] for group in GROUPS}
    for sample in samples:
        created = float(sample.get("created_at") or 0)
        banned = float(sample.get("first_403_at") or 0)
        if created <= 0 or banned <= 0:
            continue
        group = "warmed" if sample.get("warmed") else "never"
        age = max(banned - created, 0.0)
        ages[group].append(age)
        for index, (_, low, high) in enumerate(BAN_AGE_BUCKETS):
            if age >= low and (high is None or age < high):
                counts[index][group] += 1
                break
    known = sum(sum(bucket.values()) for bucket in counts)
    return {
        "buckets": [
            {
                "label": label,
                "min_seconds": low,
                "max_seconds": high,
                "count": sum(counts[index].values()),
                "warmed": counts[index]["warmed"],
                "never": counts[index]["never"],
                "share": (sum(counts[index].values()) / known) if known else 0.0,
            }
            for index, (label, low, high) in enumerate(BAN_AGE_BUCKETS)
        ],
        "known": known,
        "groups": {
            group: {
                "known": len(ages[group]),
                "median_seconds": _median(ages[group]),
            }
            for group in GROUPS
        },
    }


async def _ban_age_distribution(storage: Any) -> dict[str, Any]:
    """读样本并分桶；后端不支持这项统计时返回空分布而不是让整页 500。"""
    empty = {
        "buckets": [],
        "known": 0,
        "missing": 0,
        "missing_warmed": 0,
        "groups": {group: {"known": 0, "median_seconds": None} for group in GROUPS},
    }
    read = getattr(storage, "antigravity_ban_age_samples", None)
    if read is None:
        return empty
    try:
        data = await read()
    except Exception as exc:  # noqa: BLE001 - 统计失败不应拖垮养号看板
        log.warning(f"[WARMUP] 封号时长分布读取失败: {type(exc).__name__}: {exc}")
        return empty
    result = bucket_ban_ages(data.get("samples") or [])
    result["missing"] = int(data.get("missing") or 0)
    result["missing_warmed"] = int(data.get("missing_warmed") or 0)
    return result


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
                                             "min_success": min_success},
            "ban_age": await _ban_age_distribution(storage), **overview}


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
