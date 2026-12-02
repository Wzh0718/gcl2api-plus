"""Control-panel APIs for downstream key distribution and quotas."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, SecretStr

from src.api_keys import ApiKeyService
from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token


router = APIRouter(prefix="/api-keys", tags=["api-keys"])


class ApiKeyCreateRequest(BaseModel):
    prompt_fusion_mode: Literal["inherit", "on", "off"] = "inherit"
    allowed_model: str = Field(default="", max_length=200)
    thinking_policy: Literal["inherit", "auto", "lowest", "off"] = "inherit"
    claude_credential_name: str | None = Field(default=None, max_length=255)
    name: str = Field(min_length=1, max_length=100)
    quota_amount: Decimal | None = Field(default=None, ge=0, max_digits=20, decimal_places=8)
    reset_mode: Literal["manual", "monthly"] = "manual"
    expires_at: datetime | None = None


RequestLimit = Annotated[int, Field(strict=True, gt=0, le=2**53 - 1)]


class ApiKeyBatchLimitsRequest(BaseModel):
    key_ids: list[str] = Field(min_length=1, max_length=100)
    limit_enabled: bool = Field(strict=True)
    day_rpm: RequestLimit | None
    day_total: RequestLimit | None
    night_rpm: RequestLimit | None
    night_total: RequestLimit | None


class ApiKeyUpdateRequest(BaseModel):
    limit_enabled: bool = Field(default=False, strict=True)
    thinking_policy: Literal["inherit", "auto", "lowest", "off"] = "inherit"
    day_rpm: RequestLimit | None = None
    day_total: RequestLimit | None = None
    night_rpm: RequestLimit | None = None
    night_total: RequestLimit | None = None
    prompt_fusion_mode: Literal["inherit", "on", "off"] = "inherit"
    allowed_model: str = Field(default="", max_length=200)
    claude_credential_name: str | None = Field(default=None, max_length=255)
    name: str | None = Field(default=None, min_length=1, max_length=100)
    status: Literal["active", "disabled"] | None = None
    quota_amount: Decimal | None = Field(default=None, ge=0, max_digits=20, decimal_places=8)
    reset_mode: Literal["manual", "monthly"] | None = None
    expires_at: datetime | None = None


def _error(exc: Exception) -> HTTPException:
    if isinstance(exc, KeyError):
        return HTTPException(status_code=404, detail="密钥不存在")
    message = str(exc)
    if (
        "只读" in message
        or "吊销" in message
        or "已存在" in message
        or "重新创建" in message
    ):
        return HTTPException(status_code=409, detail=message)
    return HTTPException(status_code=400, detail=message)


def _unexpected(exc: Exception) -> HTTPException:
    """面板接口必须始终返回 JSON，避免前端解析到纯文本 500。"""
    return HTTPException(status_code=500, detail=f"服务器内部错误：{type(exc).__name__}")


@router.get("")
async def list_api_keys(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    status: Literal["active", "disabled", "revoked"] | None = None,
    _token: str = Depends(verify_panel_token),
):
    try:
        return await ApiKeyService(await get_storage_adapter()).list_keys(
            page=page, page_size=page_size, status=status
        )
    except (KeyError, ValueError) as exc:
        raise _error(exc) from exc
    except Exception as exc:
        raise _unexpected(exc) from exc


class ApiKeyLookupRequest(BaseModel):
    api_key: SecretStr


@router.post("/lookup")
async def lookup_api_key(
    payload: ApiKeyLookupRequest,
    _token: str = Depends(verify_panel_token),
):
    """Keep the pasted key out of URLs and return only its matching record ID."""
    value = payload.api_key.get_secret_value().strip()
    if len(value) > 512:
        raise HTTPException(status_code=400, detail="密钥长度无效")
    try:
        key_id = await ApiKeyService(await get_storage_adapter()).lookup_key_id(value)
        return JSONResponse({"id": key_id}, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise _unexpected(exc) from exc


@router.get("/accounts")
async def list_binding_accounts(_token: str = Depends(verify_panel_token)):
    """List account choices without exposing credential tokens or proxy settings."""
    try:
        states = await (await get_storage_adapter()).get_all_credential_states(mode="antigravity")
        items = [
            {"filename": filename, "email": state.get("user_email") or "",
             "disabled": bool(state.get("disabled"))}
            for filename, state in sorted(states.items())
        ]
        return JSONResponse({"items": items}, headers={"Cache-Control": "no-store"})
    except Exception as exc:
        raise _unexpected(exc) from exc


@router.get("/models")
async def list_policy_models(_token: str = Depends(verify_panel_token)):
    from src.antigravity_model_catalog import get_model_ids
    return JSONResponse({'items': get_model_ids()}, headers={'Cache-Control': 'no-store'})


@router.get("/{api_key_id}")
async def get_api_key(api_key_id: str, _token: str = Depends(verify_panel_token)):
    try:
        return await ApiKeyService(await get_storage_adapter()).get_key(api_key_id)
    except (KeyError, ValueError) as exc:
        raise _error(exc) from exc
    except Exception as exc:
        raise _unexpected(exc) from exc


@router.get("/{api_key_id}/secret")
async def get_api_key_secret(
    api_key_id: str, _token: str = Depends(verify_panel_token)
):
    try:
        api_key = await ApiKeyService(await get_storage_adapter()).get_secret(
            api_key_id
        )
    except (KeyError, ValueError) as exc:
        raise _error(exc) from exc
    except Exception as exc:
        raise _unexpected(exc) from exc
    return JSONResponse(
        {"api_key": api_key}, headers={"Cache-Control": "no-store"}
    )


@router.post("", status_code=201)
async def create_api_key(
    payload: ApiKeyCreateRequest,
    _token: str = Depends(verify_panel_token),
):
    try:
        result = await ApiKeyService(await get_storage_adapter()).create_key(
            name=payload.name,
            claude_credential_name=payload.claude_credential_name,
            prompt_fusion_mode=payload.prompt_fusion_mode,
            allowed_model=payload.allowed_model,
            thinking_policy=payload.thinking_policy,
            quota_amount=payload.quota_amount,
            reset_mode=payload.reset_mode,
            expires_at=payload.expires_at,
        )
    except ValueError as exc:
        raise _error(exc) from exc
    except Exception as exc:
        raise _unexpected(exc) from exc
    return JSONResponse(
        result,
        status_code=201,
        headers={"Cache-Control": "no-store"},
    )


@router.post("/batch-limits")
async def set_batch_limits(payload: ApiKeyBatchLimitsRequest, _token: str = Depends(verify_panel_token)):
    storage = await get_storage_adapter()
    try:
        count = await storage.set_api_key_batch_limits(payload.key_ids, payload.model_dump(exclude={"key_ids"}))
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"updated": count}


@router.patch("/{api_key_id}")
async def update_api_key(
    api_key_id: str,
    payload: ApiKeyUpdateRequest,
    _token: str = Depends(verify_panel_token),
):
    updates = payload.model_dump(exclude_unset=True)
    try:
        return await ApiKeyService(await get_storage_adapter()).update_key(
            api_key_id, **updates
        )
    except (KeyError, ValueError) as exc:
        raise _error(exc) from exc
    except Exception as exc:
        raise _unexpected(exc) from exc


@router.delete("/{api_key_id}")
async def revoke_api_key(api_key_id: str, _token: str = Depends(verify_panel_token)):
    try:
        found = await ApiKeyService(await get_storage_adapter()).revoke_key(api_key_id)
    except ValueError as exc:
        raise _error(exc) from exc
    except Exception as exc:
        raise _unexpected(exc) from exc
    if not found:
        raise HTTPException(status_code=404, detail="密钥不存在")
    return {"success": True, "api_key_id": api_key_id}


@router.post("/{api_key_id}/quota-resets")
async def reset_api_key_quota(
    api_key_id: str,
    _token: str = Depends(verify_panel_token),
):
    try:
        return await ApiKeyService(await get_storage_adapter()).reset_quota(api_key_id)
    except (KeyError, ValueError) as exc:
        raise _error(exc) from exc
    except Exception as exc:
        raise _unexpected(exc) from exc
