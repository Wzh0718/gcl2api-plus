"""
凭证管理路由模块 - 处理 /creds/* 相关的HTTP请求
"""

import asyncio
import io
import json
import os
import psycopg
import sqlite3
import time
import zipfile
from datetime import datetime
from math import ceil
from typing import Any, List, Literal, Optional

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field, model_validator

from log import log
from src.credential_manager import credential_manager
from src.models import (
    CredFileActionRequest,
    CredFileBatchActionRequest
)
from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token, GEMINICLI_USER_AGENT, get_antigravity_user_agent
from src.api.antigravity import fetch_quota_info, fetch_paid_tier_info
from src.google_oauth_api import Credentials, ProjectEligibilityError, fetch_project_id_and_tier, get_user_projects, select_default_project, enable_required_apis
from src.proxy_groups import proxy_argument_from_network
from config import (
    get_code_assist_endpoint,
    get_antigravity_api_url,
    get_antigravity_account_concurrency,
    get_antigravity_warmup_auto_enroll_new_accounts,
)
from .utils import validate_mode


# 创建路由器
router = APIRouter(prefix="/creds", tags=["credentials"])


# =============================================================================
# 工具函数 (Helper Functions)
# =============================================================================


async def _antigravity_credential_exists(filename: str) -> bool:
    """上传前判断是否覆盖已有账号：只有新号才自动进养号。"""
    storage = await get_storage_adapter()
    try:
        return bool(await storage._backend.get_credential(filename, mode="antigravity"))
    except Exception as exc:  # noqa: BLE001 - 读失败按“已存在”处理，避免把重新导入当新号
        log.warning(f"[WARMUP AUTO ENROLL] 读取 {filename} 失败，按已存在处理: {type(exc).__name__}: {exc}")
        return True


async def _auto_enroll_new_antigravity_account(filename: str) -> None:
    """新导入的 Antigravity 账号直接进养号 L0。

    养号是硬性要求：导入完成就必须进入阶梯（并发 1 / 间隔 5s），不能等人工
    去面板点「批量开启养号」。失败只记日志，不影响导入结果本身。
    """
    try:
        if not await get_antigravity_warmup_auto_enroll_new_accounts():
            return
        storage = await get_storage_adapter()
        if not hasattr(storage._backend, "set_antigravity_warmup"):
            return
        await storage._backend.set_antigravity_warmup([filename], "start", None)
        log.info(f"[WARMUP AUTO ENROLL] 新账号 {filename} 已进入养号 L0")
    except Exception as exc:  # noqa: BLE001 - 养号登记失败不应回滚已导入的凭证
        log.warning(f"[WARMUP AUTO ENROLL] {filename} 进入养号失败: {type(exc).__name__}: {exc}")


async def extract_json_files_from_zip(zip_file: UploadFile) -> List[dict]:
    """从ZIP文件中提取JSON文件"""
    try:
        # 读取ZIP文件内容
        zip_content = await zip_file.read()

        # 不限制ZIP文件大小，只在处理时控制文件数量

        files_data = []

        with zipfile.ZipFile(io.BytesIO(zip_content), "r") as zip_ref:
            # 获取ZIP中的所有文件
            file_list = zip_ref.namelist()
            json_files = [
                f for f in file_list if f.endswith(".json") and not f.startswith("__MACOSX/")
            ]

            if not json_files:
                raise HTTPException(status_code=400, detail="ZIP文件中没有找到JSON文件")

            log.info(f"从ZIP文件 {zip_file.filename} 中找到 {len(json_files)} 个JSON文件")

            for json_filename in json_files:
                try:
                    # 读取JSON文件内容
                    with zip_ref.open(json_filename) as json_file:
                        content = json_file.read()

                        try:
                            content_str = content.decode("utf-8")
                        except UnicodeDecodeError:
                            log.warning(f"跳过编码错误的文件: {json_filename}")
                            continue

                        # 使用原始文件名（去掉路径）
                        filename = os.path.basename(json_filename)
                        files_data.append({"filename": filename, "content": content_str})

                except Exception as e:
                    log.warning(f"处理ZIP中的文件 {json_filename} 时出错: {e}")
                    continue

        log.info(f"成功从ZIP文件中提取 {len(files_data)} 个有效的JSON文件")
        return files_data

    except zipfile.BadZipFile:
        raise HTTPException(status_code=400, detail="无效的ZIP文件格式")
    except Exception as e:
        log.error(f"处理ZIP文件失败: {e}")
        raise HTTPException(status_code=500, detail=f"处理ZIP文件失败: {str(e)}")


async def clear_all_model_cooldowns_for_credential(
    storage_adapter: Any,
    filename: str,
    mode: str,
) -> None:
    """清空指定凭证的所有模型冷却（后端支持时执行）。"""
    try:
        cleared = await storage_adapter._backend.clear_all_model_cooldowns(filename, mode=mode)
        if not cleared:
            log.warning(f"清空模型CD失败或凭证不存在: {filename} (mode={mode})")
    except Exception as e:
        log.warning(f"清空模型CD时出错: {filename} (mode={mode}), error={e}")


async def _recover_credential_after_success(
    filename: str,
    *,
    mode: str,
    model_name: str,
) -> None:
    """Reconcile persisted error/health state after a real successful probe."""
    await credential_manager.record_api_call_result(
        filename,
        True,
        mode=mode,
        model_name=model_name,
    )
    if mode == "antigravity":
        # 面板测试会绕过轮换选择，因此它可以证明一个被误禁用账号已恢复。
        await credential_manager.set_cred_disabled(
            filename, False, mode="antigravity"
        )


async def upload_credentials_common(
    files: List[UploadFile], mode: str = "geminicli"
) -> JSONResponse:
    """批量上传凭证文件的通用函数"""
    mode = validate_mode(mode)

    if not files:
        raise HTTPException(status_code=400, detail="请选择要上传的文件")

    # 检查文件数量限制
    if len(files) > 100:
        raise HTTPException(
            status_code=400, detail=f"文件数量过多，最多支持100个文件，当前：{len(files)}个"
        )

    files_data = []
    for file in files:
        # 检查文件类型：支持JSON和ZIP
        if file.filename.endswith(".zip"):
            zip_files_data = await extract_json_files_from_zip(file)
            files_data.extend(zip_files_data)
            log.info(f"从ZIP文件 {file.filename} 中提取了 {len(zip_files_data)} 个JSON文件")

        elif file.filename.endswith(".json"):
            # 处理单个JSON文件 - 流式读取
            content_chunks = []
            while True:
                chunk = await file.read(8192)
                if not chunk:
                    break
                content_chunks.append(chunk)

            content = b"".join(content_chunks)
            try:
                content_str = content.decode("utf-8")
            except UnicodeDecodeError:
                raise HTTPException(
                    status_code=400, detail=f"文件 {file.filename} 编码格式不支持"
                )

            files_data.append({"filename": file.filename, "content": content_str})
        else:
            raise HTTPException(
                status_code=400, detail=f"文件 {file.filename} 格式不支持，只支持JSON和ZIP文件"
            )



    batch_size = 1000
    all_results = []
    total_success = 0

    for i in range(0, len(files_data), batch_size):
        batch_files = files_data[i : i + batch_size]

        async def process_single_file(file_data):
            try:
                filename = file_data["filename"]
                # 确保文件名只保存basename，避免路径问题
                filename = os.path.basename(filename)
                content_str = file_data["content"]
                credential_data = json.loads(content_str)

                # 根据凭证类型调用不同的添加方法
                if mode == "antigravity":
                    # 先判断是否新号：养号只对首次导入生效，覆盖导入不动已有进度。
                    is_new = not await _antigravity_credential_exists(filename)
                    await credential_manager.add_antigravity_credential(filename, credential_data)
                    if is_new:
                        await _auto_enroll_new_antigravity_account(filename)
                else:
                    await credential_manager.add_credential(filename, credential_data)

                log.debug(f"成功上传 {mode} 凭证文件: {filename}")
                return {"filename": filename, "status": "success", "message": "上传成功"}

            except json.JSONDecodeError as e:
                return {
                    "filename": file_data["filename"],
                    "status": "error",
                    "message": f"JSON格式错误: {str(e)}",
                }
            except Exception as e:
                return {
                    "filename": file_data["filename"],
                    "status": "error",
                    "message": f"处理失败: {str(e)}",
                }

        log.info(f"开始并发处理 {len(batch_files)} 个 {mode} 文件...")
        concurrent_tasks = [process_single_file(file_data) for file_data in batch_files]
        batch_results = await asyncio.gather(*concurrent_tasks, return_exceptions=True)

        processed_results = []
        batch_uploaded_count = 0
        for result in batch_results:
            if isinstance(result, Exception):
                processed_results.append(
                    {
                        "filename": "unknown",
                        "status": "error",
                        "message": f"处理异常: {str(result)}",
                    }
                )
            else:
                processed_results.append(result)
                if result["status"] == "success":
                    batch_uploaded_count += 1

        all_results.extend(processed_results)
        total_success += batch_uploaded_count

        batch_num = (i // batch_size) + 1
        total_batches = (len(files_data) + batch_size - 1) // batch_size
        log.info(
            f"批次 {batch_num}/{total_batches} 完成: 成功 "
            f"{batch_uploaded_count}/{len(batch_files)} 个 {mode} 文件"
        )

    if total_success > 0:
        return JSONResponse(
            content={
                "uploaded_count": total_success,
                "total_count": len(files_data),
                "results": all_results,
                "message": f"批量上传完成: 成功 {total_success}/{len(files_data)} 个 {mode} 文件",
            }
        )
    else:
        raise HTTPException(status_code=400, detail=f"没有 {mode} 文件上传成功")


async def get_creds_status_common(
    offset: int, limit: int, status_filter: str, mode: str = "geminicli",
    error_code_filter: str = None, cooldown_filter: str = None, preview_filter: str = None, tier_filter: str = None
) -> JSONResponse:
    """获取凭证文件状态的通用函数"""
    mode = validate_mode(mode)
    # 验证分页参数
    if offset < 0:
        raise HTTPException(status_code=400, detail="offset 必须大于等于 0")
    if limit not in [20, 50, 100, 200, 500, 1000]:
        raise HTTPException(status_code=400, detail="limit 只能是 20、50、100、200、500 或 1000")
    if status_filter not in ["all", "enabled", "disabled"]:
        raise HTTPException(status_code=400, detail="status_filter 只能是 all、enabled 或 disabled")
    if cooldown_filter and cooldown_filter not in ["all", "in_cooldown", "no_cooldown"]:
        raise HTTPException(status_code=400, detail="cooldown_filter 只能是 all、in_cooldown 或 no_cooldown")
    if preview_filter and preview_filter not in ["all", "preview", "no_preview"]:
        raise HTTPException(status_code=400, detail="preview_filter 只能是 all、preview 或 no_preview")
    if tier_filter and tier_filter not in ["all", "free", "pro", "ultra"]:
        raise HTTPException(status_code=400, detail="tier_filter 只能是 all、free、pro 或 ultra")



    storage_adapter = await get_storage_adapter()
    backend_info = await storage_adapter.get_backend_info()
    backend_type = backend_info.get("backend_type", "unknown")

    # 使用高性能的分页摘要查询
    result = await storage_adapter._backend.get_credentials_summary(
        offset=offset,
        limit=limit,
        status_filter=status_filter,
        mode=mode,
        error_code_filter=error_code_filter if error_code_filter and error_code_filter != "all" else None,
        cooldown_filter=cooldown_filter if cooldown_filter and cooldown_filter != "all" else None,
        preview_filter=preview_filter if preview_filter and preview_filter != "all" else None,
        tier_filter=tier_filter if tier_filter and tier_filter != "all" else None
    )

    usage_snapshots = {}
    if mode == "antigravity":
        from src.antigravity_usage import get_account_usage_snapshots

        usage_snapshots = await get_account_usage_snapshots([summary["filename"] for summary in result["items"]])

    creds_list = []
    for summary in result["items"]:
        cred_info = {
            "filename": os.path.basename(summary["filename"]),
            "user_email": summary["user_email"],
            "disabled": summary["disabled"],
            "error_codes": summary["error_codes"],
            "last_success": summary["last_success"],
            "backend_type": backend_type,
            "model_cooldowns": summary.get("model_cooldowns", {}),
            "tier": summary.get("tier", "pro"),
        }

        if mode == "geminicli":
            cred_info["preview"] = summary.get("preview", True)
        else:
            cred_info["account_usage"] = usage_snapshots[summary["filename"]]
            cred_info.update(get_antigravity_account_concurrency(summary["filename"]))
            cred_info["enable_credit"] = summary.get("enable_credit", False)
            cred_info["proxy_mode"] = summary.get("proxy_mode", "inherit")
            cred_info["proxy_group_id"] = summary.get("proxy_group_id")
            cred_info["bound_proxy_node_id"] = summary.get("bound_proxy_node_id")
            cred_info["bound_proxy_node_name"] = summary.get("bound_proxy_node_name")
            cred_info["proxy_502_warning"] = summary.get("proxy_502_warning")
            cred_info["egress_ip"] = summary.get("egress_ip")
            cred_info["egress_country"] = summary.get("egress_country")
            cred_info["binding_status"] = summary.get("binding_status", "unchecked")
            cred_info["transient_hold_until"] = summary.get("transient_hold_until")
            cred_info["binding_reason"] = summary.get("eligibility_reason")
            cred_info["eligibility_status"] = summary.get(
                "eligibility_status", "unchecked"
            )
            cred_info["eligibility_checked_at"] = summary.get(
                "eligibility_checked_at"
            )
            cred_info["last_403_category"] = summary.get("last_403_category")
            cred_info["tos_banned"] = bool(summary.get("tos_banned"))

        creds_list.append(cred_info)

    return JSONResponse(content={
        "items": creds_list,
        "total": result["total"],
        "offset": offset,
        "limit": limit,
        "has_more": (offset + limit) < result["total"],
        "stats": result.get("stats", {"total": 0, "normal": 0, "disabled": 0}),
    })


async def download_all_creds_common(mode: str = "geminicli") -> Response:
    """打包下载所有凭证文件的通用函数"""
    mode = validate_mode(mode)
    zip_filename = "antigravity_credentials.zip" if mode == "antigravity" else "credentials.zip"

    storage_adapter = await get_storage_adapter()
    credential_filenames = await storage_adapter.list_credentials(mode=mode)

    if not credential_filenames:
        raise HTTPException(status_code=404, detail=f"没有找到 {mode} 凭证文件")

    log.info(f"开始打包 {len(credential_filenames)} 个 {mode} 凭证文件...")

    zip_buffer = io.BytesIO()

    with zipfile.ZipFile(zip_buffer, "w", zipfile.ZIP_DEFLATED) as zip_file:
        success_count = 0
        for idx, filename in enumerate(credential_filenames, 1):
            try:
                credential_data = await storage_adapter.get_credential(filename, mode=mode)
                if credential_data:
                    content = json.dumps(credential_data, ensure_ascii=False, indent=2)
                    zip_file.writestr(os.path.basename(filename), content)
                    success_count += 1

                    if idx % 10 == 0:
                        log.debug(f"打包进度: {idx}/{len(credential_filenames)}")

            except Exception as e:
                log.warning(f"处理 {mode} 凭证文件 {filename} 时出错: {e}")
                continue

    log.info(f"打包完成: 成功 {success_count}/{len(credential_filenames)} 个文件")

    zip_buffer.seek(0)
    return Response(
        content=zip_buffer.getvalue(),
        media_type="application/zip",
        headers={"Content-Disposition": f"attachment; filename={zip_filename}"},
    )


async def fetch_user_email_common(filename: str, mode: str = "geminicli") -> JSONResponse:
    """获取指定凭证文件用户邮箱的通用函数"""
    mode = validate_mode(mode)

    filename_only = os.path.basename(filename)
    if not filename_only.endswith(".json"):
        raise HTTPException(status_code=404, detail="无效的文件名")

    storage_adapter = await get_storage_adapter()
    credential_data = await storage_adapter.get_credential(filename_only, mode=mode)
    if not credential_data:
        raise HTTPException(status_code=404, detail="凭证文件不存在")

    email = await credential_manager.get_or_fetch_user_email(filename_only, mode=mode)

    if email:
        return JSONResponse(
            content={
                "filename": filename_only,
                "user_email": email,
                "message": "成功获取用户邮箱",
            }
        )
    else:
        return JSONResponse(
            content={
                "filename": filename_only,
                "user_email": None,
                "message": "无法获取用户邮箱，可能凭证已过期或权限不足",
            },
            status_code=400,
        )


async def refresh_all_user_emails_common(mode: str = "geminicli") -> JSONResponse:
    """刷新所有凭证文件用户邮箱的通用函数 - 只为没有邮箱的凭证获取

    利用 get_all_credential_states 批量获取状态
    """
    mode = validate_mode(mode)

    storage_adapter = await get_storage_adapter()

    # 一次性批量获取所有凭证的状态
    all_states = await storage_adapter.get_all_credential_states(mode=mode)

    results = []
    success_count = 0
    skipped_count = 0

    # 在内存中筛选出需要获取邮箱的凭证
    for filename, state in all_states.items():
        try:
            cached_email = state.get("user_email")

            if cached_email:
                # 已有邮箱，跳过获取
                skipped_count += 1
                results.append({
                    "filename": os.path.basename(filename),
                    "user_email": cached_email,
                    "success": True,
                    "skipped": True,
                })
                continue

            # 没有邮箱，尝试获取
            email = await credential_manager.get_or_fetch_user_email(filename, mode=mode)
            if email:
                success_count += 1
                results.append({
                    "filename": os.path.basename(filename),
                    "user_email": email,
                    "success": True,
                })
            else:
                results.append({
                    "filename": os.path.basename(filename),
                    "user_email": None,
                    "success": False,
                    "error": "无法获取邮箱",
                })
        except Exception as e:
            results.append({
                "filename": os.path.basename(filename),
                "user_email": None,
                "success": False,
                "error": str(e),
            })

    total_count = len(all_states)
    return JSONResponse(
        content={
            "success_count": success_count,
            "total_count": total_count,
            "skipped_count": skipped_count,
            "results": results,
            "message": f"成功获取 {success_count}/{total_count} 个邮箱地址，跳过 {skipped_count} 个已有邮箱的凭证",
        }
    )


async def deduplicate_credentials_by_email_common(mode: str = "geminicli") -> JSONResponse:
    """批量去重凭证文件的通用函数 - 删除邮箱相同的凭证（只保留一个）"""
    mode = validate_mode(mode)
    storage_adapter = await get_storage_adapter()

    try:
        duplicate_info = await storage_adapter._backend.get_duplicate_credentials_by_email(
            mode=mode
        )

        duplicate_groups = duplicate_info.get("duplicate_groups", [])
        no_email_files = duplicate_info.get("no_email_files", [])
        total_count = duplicate_info.get("total_count", 0)

        if not duplicate_groups:
            return JSONResponse(
                content={
                    "deleted_count": 0,
                    "kept_count": total_count,
                    "total_count": total_count,
                    "unique_emails_count": duplicate_info.get("unique_email_count", 0),
                    "no_email_count": len(no_email_files),
                    "duplicate_groups": [],
                    "delete_errors": [],
                    "message": "没有发现重复的凭证（相同邮箱）",
                }
            )

        # 执行删除操作
        deleted_count = 0
        delete_errors = []
        result_duplicate_groups = []

        for group in duplicate_groups:
            email = group["email"]
            kept_file = group["kept_file"]
            duplicate_files = group["duplicate_files"]

            deleted_files_in_group = []
            for filename in duplicate_files:
                try:
                    success = await credential_manager.remove_credential(filename, mode=mode)
                    if success:
                        deleted_count += 1
                        deleted_files_in_group.append(os.path.basename(filename))
                        log.info(f"去重删除凭证: {filename} (邮箱: {email}) (mode={mode})")
                    else:
                        delete_errors.append(f"{os.path.basename(filename)}: 删除失败")
                except Exception as e:
                    delete_errors.append(f"{os.path.basename(filename)}: {str(e)}")
                    log.error(f"去重删除凭证 {filename} 时出错: {e}")

            result_duplicate_groups.append({
                "email": email,
                "kept_file": os.path.basename(kept_file),
                "deleted_files": deleted_files_in_group,
                "duplicate_count": len(deleted_files_in_group),
            })

        kept_count = total_count - deleted_count

        return JSONResponse(
            content={
                "deleted_count": deleted_count,
                "kept_count": kept_count,
                "total_count": total_count,
                "unique_emails_count": duplicate_info.get("unique_email_count", 0),
                "no_email_count": len(no_email_files),
                "duplicate_groups": result_duplicate_groups,
                "delete_errors": delete_errors,
                "message": f"去重完成：删除 {deleted_count} 个重复凭证，保留 {kept_count} 个凭证（{duplicate_info.get('unique_email_count', 0)} 个唯一邮箱）",
            }
        )

    except Exception as e:
        log.error(f"批量去重凭证时出错: {e}")
        return JSONResponse(
            status_code=500,
            content={
                "deleted_count": 0,
                "kept_count": 0,
                "total_count": 0,
                "message": f"去重操作失败: {str(e)}",
            }
        )


async def verify_credential_project_common(filename: str, mode: str = "geminicli") -> JSONResponse:
    """验证并重新获取凭证的project id的通用函数"""
    mode = validate_mode(mode)

    # 验证文件名
    if not filename.endswith(".json"):
        raise HTTPException(status_code=400, detail="无效的文件名")


    storage_adapter = await get_storage_adapter()

    # 获取凭证数据
    credential_data = await storage_adapter.get_credential(filename, mode=mode)
    if not credential_data:
        raise HTTPException(status_code=404, detail="凭证不存在")

    credential_data, credentials = await credential_manager.get_account_credentials(filename, mode)

    # 重新获取project id（仅 antigravity 模式请求积分）
    if mode == "antigravity":
        api_base_url = await get_antigravity_api_url()
        user_agent = get_antigravity_user_agent()
        try:
            project_id, subscription_tier, credit_amount = await fetch_project_id_and_tier(
                access_token=credentials.access_token,
                user_agent=user_agent,
                api_base_url=api_base_url,
                include_credits=True,
                proxy_url=credentials.proxy_url,
            )
        except ProjectEligibilityError as e:
            return JSONResponse(status_code=400, content={
                "success": False,
                "filename": filename,
                "message": str(e),
                "reason_codes": e.reason_codes,
            })
    else:
        # geminicli 模式：通过项目列表获取 project_id
        credit_amount = None
        subscription_tier = None
        user_projects = await get_user_projects(credentials)
        if user_projects:
            if len(user_projects) == 1:
                project_id = user_projects[0].get("projectId")
            else:
                project_id = await select_default_project(user_projects)
        else:
            project_id = None

        if project_id:
            log.info(f"正在为项目 {project_id} 启用必需的API服务...")
            try:
                await enable_required_apis(credentials, project_id)
            except Exception as e:
                log.warning(f"启用API服务失败: {e}")

    if project_id:
        updated_data = dict(credential_data, project_id=project_id)

        # 检验成功后自动解除禁用状态并清除错误码
        state_update = {
            "disabled": False,
            "error_codes": [],
            "error_messages": {}
        }

        # 同步更新状态表中的 tier 字段
        state_update["tier"] = subscription_tier

        # 如果是 geminicli 模式，直接设置 preview=True
        if mode == "geminicli":
            state_update["preview"] = True

        saved = await storage_adapter.compare_and_swap_credential(
            filename, credential_data, updated_data, mode=mode, state_updates=state_update
        )
        if not saved:
            return JSONResponse(status_code=409, content={
                "success": False, "message": "验证期间授权已变更或删除，请重新检查"
            })

        log.info(f"检验 {mode} 凭证成功: {filename} - Project ID: {project_id}, Tier: {subscription_tier} - 已解除禁用并清除错误码")

        response_data = {
            "success": True,
            "filename": filename,
            "project_id": project_id,
            "subscription_tier": subscription_tier,
            "message": "检验成功！Project ID已更新，已解除禁用状态并清除错误码，403错误应该已恢复"
        }

        if mode == "antigravity" and credit_amount is not None:
            response_data["credit_amount"] = credit_amount

        return JSONResponse(content=response_data)
    else:
        return JSONResponse(
            status_code=400,
            content={
                "success": False,
                "filename": filename,
                "message": "检验失败：无法获取Project ID，请检查凭证是否有效"
            }
        )


# =============================================================================
# 路由处理函数 (Route Handlers)
# =============================================================================


@router.post("/upload")
async def upload_credentials(
    files: List[UploadFile] = File(...),
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """批量上传凭证文件"""
    try:
        mode = validate_mode(mode)
        return await upload_credentials_common(files, mode=mode)
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"批量上传失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/status")
async def get_creds_status(
    token: str = Depends(verify_panel_token),
    offset: int = 0,
    limit: int = 50,
    status_filter: str = "all",
    error_code_filter: str = "all",
    cooldown_filter: str = "all",
    preview_filter: str = "all",
    tier_filter: str = "all",
    mode: str = "geminicli"
):
    """
    获取凭证文件的状态（轻量级摘要，不包含完整凭证数据，支持分页和状态筛选）

    Args:
        offset: 跳过的记录数（默认0）
        limit: 每页返回的记录数（默认50，可选：20, 50, 100, 200, 500, 1000）
        status_filter: 状态筛选（all=全部, enabled=仅启用, disabled=仅禁用）
        error_code_filter: 错误码筛选（all=全部, 或具体错误码如"400", "403"）
        cooldown_filter: 冷却状态筛选（all=全部, in_cooldown=冷却中, no_cooldown=未冷却）
        preview_filter: Preview筛选（all=全部, preview=支持preview, no_preview=不支持preview，仅geminicli模式有效）
        tier_filter: tier筛选（all=全部, free/pro/ultra）
        mode: 凭证模式（geminicli 或 antigravity）

    Returns:
        包含凭证列表、总数、分页信息的响应
    """
    try:
        mode = validate_mode(mode)
        return await get_creds_status_common(
            offset, limit, status_filter, mode=mode,
            error_code_filter=error_code_filter,
            cooldown_filter=cooldown_filter,
            preview_filter=preview_filter,
            tier_filter=tier_filter
        )
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取凭证状态失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/model-stats")
async def get_model_call_stats(
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli",
    date: Optional[str] = None,
):
    """
    获取「凭证 × 模型」调用统计，并聚合出按账号和按模型的成功率。

    统计来自 record_api_call_result 的累计计数（credential_model_stats 表），
    口径为每次上游调用尝试（含重试中的单账号失败）。
    date 传入 YYYY-MM-DD 时返回该日（北京时间）的按日统计，缺省返回全量累计。

    Returns:
        stats: 原始「凭证 × 模型」行（含上游/网关耗时累计）
        by_credential: 按账号聚合（含 success_rate 百分比）
        by_model: 按模型聚合（含 success_rate 百分比）
        by_task_type: 按任务类型聚合（image=生图 / chat=普通，按模型名分类）
        date: 实际生效的日期（全量时为 None）
    """
    try:
        mode = validate_mode(mode)
        if date is not None:
            try:
                datetime.strptime(date, "%Y-%m-%d")
            except ValueError:
                raise HTTPException(status_code=400, detail="date 必须是 YYYY-MM-DD 格式")
        storage_adapter = await get_storage_adapter()
        get_stats = getattr(storage_adapter._backend, "get_model_stats", None)
        rows = await get_stats(mode=mode, date=date) if get_stats else []

        # 耗时字段：老后端/老数据可能没有，缺省按 0 处理
        def _latency_fields(row: dict) -> dict:
            return {
                "upstream_total_seconds": row.get("upstream_total_seconds") or 0.0,
                "upstream_timed_count": row.get("upstream_timed_count") or 0,
                "gateway_total_seconds": row.get("gateway_total_seconds") or 0.0,
                "gateway_timed_count": row.get("gateway_timed_count") or 0,
            }

        def aggregate(source_rows: List[dict], key: str) -> List[dict]:
            grouped: dict = {}
            for row in source_rows:
                entry = grouped.setdefault(
                    row[key],
                    {
                        "success_count": 0, "failed_count": 0,
                        "user_email": None, "tier": None,
                        "upstream_total_seconds": 0.0, "upstream_timed_count": 0,
                        "gateway_total_seconds": 0.0, "gateway_timed_count": 0,
                    },
                )
                entry["success_count"] += row["success_count"]
                entry["failed_count"] += row["failed_count"]
                latency = _latency_fields(row)
                for field, value in latency.items():
                    entry[field] += value
                if not entry["user_email"] and row.get("user_email"):
                    entry["user_email"] = row["user_email"]
                if not entry["tier"] and row.get("tier"):
                    entry["tier"] = row["tier"]
            result = []
            for name, counts in grouped.items():
                total = counts["success_count"] + counts["failed_count"]
                item = {
                    key: name,
                    "success_count": counts["success_count"],
                    "failed_count": counts["failed_count"],
                    "total": total,
                    "success_rate": round(100.0 * counts["success_count"] / total, 1) if total else None,
                    "upstream_total_seconds": counts["upstream_total_seconds"],
                    "upstream_timed_count": counts["upstream_timed_count"],
                    "gateway_total_seconds": counts["gateway_total_seconds"],
                    "gateway_timed_count": counts["gateway_timed_count"],
                }
                # 邮箱和套餐级别只对账号维度有意义
                if key == "credential_name":
                    item["user_email"] = counts["user_email"]
                    item["tier"] = counts["tier"]
                result.append(item)
            result.sort(key=lambda item: -item["total"])
            return result

        # 任务类型聚合：模型名含 image 判为生图任务，其余为普通请求（不改动原始行）
        task_rows = [
            {
                **row,
                "task_type": "image" if "image" in (row.get("model_name") or "").lower() else "chat",
            }
            for row in rows
        ]

        return {
            "stats": rows,
            "by_credential": aggregate(rows, "credential_name"),
            "by_model": aggregate(rows, "model_name"),
            "by_task_type": aggregate(task_rows, "task_type"),
            "date": date,
        }
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取模型调用统计失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/detail/{filename}")
async def get_cred_detail(
    filename: str,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """
    按需获取单个凭证的详细数据（包含完整凭证内容）
    用于用户查看/编辑凭证详情
    """
    try:
        mode = validate_mode(mode)
        # 验证文件名
        if not filename.endswith(".json"):
            raise HTTPException(status_code=400, detail="无效的文件名")



        storage_adapter = await get_storage_adapter()
        backend_info = await storage_adapter.get_backend_info()
        backend_type = backend_info.get("backend_type", "unknown")

        # 获取凭证数据
        credential_data = await storage_adapter.get_credential(filename, mode=mode)
        if not credential_data:
            raise HTTPException(status_code=404, detail="凭证不存在")

        # 获取状态信息
        file_status = await storage_adapter.get_credential_state(filename, mode=mode)
        if not file_status:
            file_status = {
                "error_codes": [],
                "disabled": False,
                "last_success": time.time(),
                "user_email": None,
            }

        result = {
            "status": file_status,
            "content": credential_data,
            "filename": os.path.basename(filename),
            "backend_type": backend_type,
            "user_email": file_status.get("user_email"),
            "model_cooldowns": file_status.get("model_cooldowns", {}),
        }

        if mode == "geminicli":
            result["preview"] = file_status.get("preview", True)
        else:
            result["enable_credit"] = file_status.get("enable_credit", False)

        if backend_type == "file" and os.path.exists(filename):
            result.update({
                "size": os.path.getsize(filename),
                "modified_time": os.path.getmtime(filename),
            })

        return JSONResponse(content=result)

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取凭证详情失败 {filename}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


class AccountTelemetryRequest(BaseModel):
    mode: Literal["off", "preview", "send"]


@router.get("/{filename}/telemetry")
async def get_account_telemetry(filename: str, token: str = Depends(verify_panel_token), mode: str = "antigravity"):
    return await _account_telemetry(filename, mode)


@router.patch("/{filename}/telemetry")
async def set_account_telemetry(filename: str, request: AccountTelemetryRequest,
                                token: str = Depends(verify_panel_token), mode: str = "antigravity"):
    return await _account_telemetry(filename, mode, request.mode)


async def _account_telemetry(filename, mode, setting=None):
    from src.antigravity_telemetry import telemetry_service
    if validate_mode(mode) != "antigravity":
        raise HTTPException(status_code=400, detail="遥测仅支持 Antigravity 账号")
    if not filename.endswith(".json") or os.path.basename(filename) != filename:
        raise HTTPException(status_code=400, detail="无效的文件名")
    try:
        return await (telemetry_service.status(filename) if setting is None else
                      telemetry_service.configure(filename, setting))
    except LookupError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from None
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from None


class AccountConcurrencyRequest(BaseModel):
    request_concurrency: Optional[int] = Field(default=None, ge=1, le=64, strict=True)
    image_task_concurrency: int = Field(ge=1, le=64, strict=True)


class AccountUsagePolicyRequest(BaseModel):
    mode: Literal["inherit", "off", "custom"]
    limits: dict[str, Any] | None = None

    @model_validator(mode="after")
    def validate_limits(self):
        from src.antigravity_usage import validate_account_usage_limits

        if self.mode == "custom":
            if not self.limits:
                raise ValueError("至少填写一项账号上限")
            validate_account_usage_limits(self.limits)
        elif self.limits:
            raise ValueError("仅账号自定义模式可填写上限")
        return self


def _validate_usage_policy_filename(filename: str):
    if not filename.endswith(".json") or os.path.basename(filename) != filename:
        raise HTTPException(status_code=400, detail="无效的文件名")


async def _account_usage_policy_snapshot(filename: str):
    from src.antigravity_usage import get_account_usage_snapshots

    snapshot = (await get_account_usage_snapshots([filename], policy_details=True)).get(filename)
    if snapshot is None:
        raise HTTPException(status_code=404, detail="Antigravity 凭证文件不存在")
    return snapshot


@router.get("/{filename}/usage-policy")
async def get_account_usage_policy(filename: str, token: str = Depends(verify_panel_token)):
    _validate_usage_policy_filename(filename)
    snapshot = await _account_usage_policy_snapshot(filename)
    if snapshot["state"] == "unavailable":
        raise HTTPException(status_code=503, detail="账号用量策略暂时无法读取")
    return {"account_usage": snapshot}


@router.patch("/{filename}/usage-policy")
async def update_account_usage_policy(
    filename: str,
    request: AccountUsagePolicyRequest,
    token: str = Depends(verify_panel_token),
):
    from src.antigravity_usage import set_account_usage_policy

    _validate_usage_policy_filename(filename)
    try:
        saved = await set_account_usage_policy(filename, mode=request.mode, limits=request.limits)
    except (sqlite3.Error, psycopg.Error, OSError) as exc:
        log.error(f"[ACCOUNT USAGE] Policy save failed: {type(exc).__name__}")
        raise HTTPException(status_code=503, detail="账号用量策略暂时无法保存") from exc
    if not saved:
        raise HTTPException(status_code=404, detail="Antigravity 凭证文件不存在")
    snapshot = await _account_usage_policy_snapshot(filename)
    snapshot.setdefault("mode", request.mode)
    return {"account_usage": snapshot}


@router.patch("/{filename}/concurrency")
async def set_account_concurrency(
    filename: str,
    request: AccountConcurrencyRequest,
    token: str = Depends(verify_panel_token),
    mode: str = "antigravity",
):
    """Persist both account limits through the shared configuration backend."""
    import config
    from src.antigravity_pacing import apply_account_concurrency

    if validate_mode(mode) != "antigravity":
        raise HTTPException(status_code=400, detail="并发设置仅支持 Antigravity 账号")
    if not filename.endswith(".json") or os.path.basename(filename) != filename:
        raise HTTPException(status_code=400, detail="无效的文件名")
    adapter = await get_storage_adapter()
    if not await adapter.get_credential(filename, mode=mode):
        raise HTTPException(status_code=404, detail="凭证文件不存在")
    payload = request.model_dump()
    key = f"antigravity_account_concurrency:{filename}"
    if not await adapter.set_config(key, payload):
        raise HTTPException(status_code=500, detail="并发设置保存失败")
    await config.reload_config()
    apply_account_concurrency(filename)
    await credential_manager.notify_image_concurrency_changed()
    return {"message": "账号并发设置已保存", **config.get_antigravity_account_concurrency(filename)}


@router.post("/action")
async def creds_action(
    request: CredFileActionRequest,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """对凭证文件执行操作（启用/禁用/删除/enable_credit开关）"""
    try:
        mode = validate_mode(mode)

        log.info(f"Received request: {request}")

        filename = request.filename
        action = request.action

        log.info(f"Performing action '{action}' on file: {filename} (mode={mode})")

        # 验证文件名
        if not filename.endswith(".json"):
            log.error(f"无效的文件名: {filename}（不是.json文件）")
            raise HTTPException(status_code=400, detail=f"无效的文件名: {filename}")

        # 获取存储适配器
        storage_adapter = await get_storage_adapter()

        # 对于删除操作，不需要检查凭证数据是否完整，只需检查条目是否存在
        # 对于其他操作，需要确保凭证数据存在且完整
        if action != "delete":
            # 检查凭证数据是否存在
            credential_data = await storage_adapter.get_credential(filename, mode=mode)
            if not credential_data:
                log.error(f"凭证未找到: {filename} (mode={mode})")
                raise HTTPException(status_code=404, detail="凭证文件不存在")

        if action == "enable":
            log.info(f"Web请求: 启用文件 {filename} (mode={mode})")
            result = await credential_manager.set_cred_disabled(filename, False, mode=mode)
            log.info(f"[WebRoute] set_cred_disabled 返回结果: {result}")
            if result:
                log.info(f"Web请求: 文件 {filename} 已成功启用 (mode={mode})")
                return JSONResponse(content={"message": f"已启用凭证文件 {os.path.basename(filename)}"})
            else:
                log.error(f"Web请求: 文件 {filename} 启用失败 (mode={mode})")
                raise HTTPException(status_code=500, detail="启用凭证失败，可能凭证不存在")

        elif action == "disable":
            log.info(f"Web请求: 禁用文件 {filename} (mode={mode})")
            result = await credential_manager.set_cred_disabled(filename, True, mode=mode)
            log.info(f"[WebRoute] set_cred_disabled 返回结果: {result}")
            if result:
                log.info(f"Web请求: 文件 {filename} 已成功禁用 (mode={mode})")
                return JSONResponse(content={"message": f"已禁用凭证文件 {os.path.basename(filename)}"})
            else:
                log.error(f"Web请求: 文件 {filename} 禁用失败 (mode={mode})")
                raise HTTPException(status_code=500, detail="禁用凭证失败，可能凭证不存在")

        elif action == "delete":
            try:
                # 使用 CredentialManager 删除凭证（包含队列/状态同步）
                success = await credential_manager.remove_credential(filename, mode=mode)
                if success:
                    log.info(f"通过管理器成功删除凭证: {filename} (mode={mode})")
                    return JSONResponse(
                        content={"message": f"已删除凭证文件 {os.path.basename(filename)}"}
                    )
                else:
                    raise HTTPException(status_code=500, detail="删除凭证失败")
            except Exception as e:
                log.error(f"删除凭证 {filename} 时出错: {e}")
                raise HTTPException(status_code=500, detail=f"删除文件失败: {str(e)}")

        elif action == "enable_credit":
            if mode != "antigravity":
                raise HTTPException(status_code=400, detail="enable_credit 仅支持 antigravity 模式")
            updated = await storage_adapter.update_credential_state(
                filename, {"enable_credit": True}, mode=mode
            )
            if updated:
                await clear_all_model_cooldowns_for_credential(storage_adapter, filename, mode)
                return JSONResponse(content={"message": f"已开启凭证信用额度模式 {os.path.basename(filename)}"})
            raise HTTPException(status_code=500, detail="开启信用额度模式失败，可能凭证不存在")

        elif action == "disable_credit":
            if mode != "antigravity":
                raise HTTPException(status_code=400, detail="disable_credit 仅支持 antigravity 模式")
            updated = await storage_adapter.update_credential_state(
                filename, {"enable_credit": False}, mode=mode
            )
            if updated:
                await clear_all_model_cooldowns_for_credential(storage_adapter, filename, mode)
                return JSONResponse(content={"message": f"已关闭凭证信用额度模式 {os.path.basename(filename)}"})
            raise HTTPException(status_code=500, detail="关闭信用额度模式失败，可能凭证不存在")

        else:
            raise HTTPException(status_code=400, detail="无效的操作类型")

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"凭证文件操作失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/batch-action")
async def creds_batch_action(
    request: CredFileBatchActionRequest,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """批量对凭证文件执行操作（启用/禁用/删除/enable_credit开关）"""
    try:
        mode = validate_mode(mode)

        action = request.action
        filenames = request.filenames

        if not filenames:
            raise HTTPException(status_code=400, detail="文件名列表不能为空")

        log.info(f"对 {len(filenames)} 个文件执行批量操作 '{action}'")

        success_count = 0
        errors = []

        storage_adapter = await get_storage_adapter()

        for filename in filenames:
            try:
                # 验证文件名安全性
                if not filename.endswith(".json"):
                    errors.append(f"{filename}: 无效的文件类型")
                    continue

                # 对于删除操作，不需要检查凭证数据完整性
                # 对于其他操作，需要确保凭证数据存在
                if action != "delete":
                    credential_data = await storage_adapter.get_credential(filename, mode=mode)
                    if not credential_data:
                        errors.append(f"{filename}: 凭证不存在")
                        continue

                # 执行相应操作
                if action == "enable":
                    await credential_manager.set_cred_disabled(filename, False, mode=mode)
                    success_count += 1

                elif action == "disable":
                    await credential_manager.set_cred_disabled(filename, True, mode=mode)
                    success_count += 1

                elif action == "delete":
                    try:
                        delete_success = await credential_manager.remove_credential(filename, mode=mode)
                        if delete_success:
                            success_count += 1
                            log.info(f"成功删除批量中的凭证: {filename}")
                        else:
                            errors.append(f"{filename}: 删除失败")
                            continue
                    except Exception as e:
                        errors.append(f"{filename}: 删除文件失败 - {str(e)}")
                        continue
                elif action == "enable_credit":
                    if mode != "antigravity":
                        errors.append(f"{filename}: enable_credit 仅支持 antigravity 模式")
                        continue
                    updated = await storage_adapter.update_credential_state(
                        filename, {"enable_credit": True}, mode=mode
                    )
                    if updated:
                        await clear_all_model_cooldowns_for_credential(storage_adapter, filename, mode)
                        success_count += 1
                    else:
                        errors.append(f"{filename}: 开启信用额度模式失败")
                        continue
                elif action == "disable_credit":
                    if mode != "antigravity":
                        errors.append(f"{filename}: disable_credit 仅支持 antigravity 模式")
                        continue
                    updated = await storage_adapter.update_credential_state(
                        filename, {"enable_credit": False}, mode=mode
                    )
                    if updated:
                        await clear_all_model_cooldowns_for_credential(storage_adapter, filename, mode)
                        success_count += 1
                    else:
                        errors.append(f"{filename}: 关闭信用额度模式失败")
                        continue
                else:
                    errors.append(f"{filename}: 无效的操作类型")
                    continue

            except Exception as e:
                log.error(f"处理 {filename} 时出错: {e}")
                errors.append(f"{filename}: 处理失败 - {str(e)}")
                continue

        # 构建返回消息
        result_message = f"批量操作完成：成功处理 {success_count}/{len(filenames)} 个文件"
        if errors:
            result_message += "\n错误详情:\n" + "\n".join(errors)

        response_data = {
            "success_count": success_count,
            "total_count": len(filenames),
            "errors": errors,
            "message": result_message,
        }

        return JSONResponse(content=response_data)

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"批量凭证文件操作失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/download/{filename}")
async def download_cred_file(
    filename: str,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """下载单个凭证文件"""
    try:
        mode = validate_mode(mode)
        # 验证文件名安全性
        if not filename.endswith(".json"):
            raise HTTPException(status_code=404, detail="无效的文件名")

        # 获取存储适配器
        storage_adapter = await get_storage_adapter()

        # 从存储系统获取凭证数据
        credential_data = await storage_adapter.get_credential(filename, mode=mode)
        if not credential_data:
            raise HTTPException(status_code=404, detail="文件不存在")

        # 转换为JSON字符串
        content = json.dumps(credential_data, ensure_ascii=False, indent=2)

        from fastapi.responses import Response

        return Response(
            content=content,
            media_type="application/json",
            headers={"Content-Disposition": f"attachment; filename={filename}"},
        )

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"下载凭证文件失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/fetch-email/{filename}")
async def fetch_user_email(
    filename: str,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """获取指定凭证文件的用户邮箱地址"""
    try:
        mode = validate_mode(mode)
        return await fetch_user_email_common(filename, mode=mode)
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取用户邮箱失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/refresh-all-emails")
async def refresh_all_user_emails(
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """刷新所有凭证文件的用户邮箱地址"""
    try:
        mode = validate_mode(mode)
        return await refresh_all_user_emails_common(mode=mode)
    except Exception as e:
        log.error(f"批量获取用户邮箱失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/deduplicate-by-email")
async def deduplicate_credentials_by_email(
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """批量去重凭证文件 - 删除邮箱相同的凭证（只保留一个）"""
    try:
        mode = validate_mode(mode)
        return await deduplicate_credentials_by_email_common(mode=mode)
    except Exception as e:
        log.error(f"批量去重凭证失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/download-all")
async def download_all_creds(
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """
    打包下载所有凭证文件（流式处理，按需加载每个凭证数据）
    只在实际下载时才加载完整凭证内容，最大化性能
    """
    try:
        mode = validate_mode(mode)
        return await download_all_creds_common(mode=mode)
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"打包下载失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/verify-project/{filename}")
async def verify_credential_project(
    filename: str,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """
    检验凭证的project id，重新获取project id
    检验成功可以使403错误恢复
    """
    try:
        mode = validate_mode(mode)
        return await verify_credential_project_common(filename, mode=mode)
    except HTTPException:
        raise
    except Exception as e:
        log.error(f"检验凭证Project ID失败 {filename}: {e}")
        raise HTTPException(status_code=500, detail=f"检验失败: {str(e)}")


@router.get("/errors/{filename}")
async def get_credential_errors(
    filename: str,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """
    获取指定凭证的错误信息（包含 error_codes 和 error_messages）

    Args:
        filename: 凭证文件名
        mode: 凭证模式（geminicli 或 antigravity）

    Returns:
        包含 error_codes 和 error_messages 的 JSON 响应
    """
    try:
        mode = validate_mode(mode)

        # 验证文件名
        if not filename.endswith(".json"):
            raise HTTPException(status_code=400, detail="无效的文件名")

        storage_adapter = await get_storage_adapter()

        # 检查后端是否支持 get_credential_errors 方法
        if not hasattr(storage_adapter._backend, 'get_credential_errors'):
            raise HTTPException(
                status_code=501,
                detail="当前存储后端不支持获取错误信息"
            )

        # 获取错误信息
        error_info = await storage_adapter._backend.get_credential_errors(filename, mode=mode)

        return JSONResponse(content=error_info)

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"获取凭证错误信息失败 {filename}: {e}")
        raise HTTPException(status_code=500, detail=str(e))


async def _collect_quota_for_filename(filename: str, mode: str) -> dict:
    """
    获取单个凭证的额度信息（供单个/批量额度接口复用）。

    失败时不抛异常，统一返回 {"success": False, "filename": ..., "error": ...}，
    便于批量查询时单个凭证的失败不影响其它凭证。
    """
    try:
        if not filename.endswith(".json"):
            return {"success": False, "filename": filename, "error": "无效的文件名"}

        storage_adapter = await get_storage_adapter()

        # 获取凭证数据
        credential_data = await storage_adapter.get_credential(filename, mode=mode)
        if not credential_data:
            return {"success": False, "filename": filename, "error": "凭证不存在"}

        credential_data, creds = await credential_manager.get_account_credentials(filename, mode)

        # 获取访问令牌
        access_token = credential_data.get("access_token") or credential_data.get("token")
        if not access_token:
            return {"success": False, "filename": filename, "error": "凭证中没有访问令牌"}

        # 获取额度信息
        quota_info = await fetch_quota_info(
            access_token,
            project_id=credential_data.get("project_id"),
            proxy_url=creds.proxy_url,
            credential_data=credential_data,
            credential_name=filename,
        )

        if quota_info.get("success"):
            # 额度是权威实时数据：顺手清掉与额度矛盾的残留模型冷却。
            # 否则会出现「面板显示 100% 剩余，但请求一直被自家冷却挡住」。
            try:
                state = await storage_adapter.get_credential_state(filename, mode=mode)
                cooldowns = (state or {}).get("model_cooldowns") or {}
                if cooldowns:
                    from src.api.antigravity import reconcile_model_cooldowns_with_quota

                    cleared = await reconcile_model_cooldowns_with_quota(
                        storage_adapter._backend,
                        filename,
                        cooldowns,
                        quota_info.get("models") or {},
                        quota_info.get("groups"),
                        mode=mode,
                    )
                    if cleared:
                        log.info(
                            f"[ANTIGRAVITY QUOTA] 额度已恢复，清理 {cleared} 条残留模型冷却: {filename}"
                        )
            except Exception as exc:  # noqa: BLE001 - 对账失败不影响额度返回
                log.warning(f"[ANTIGRAVITY QUOTA] 冷却对账失败 {filename}: {exc}")

            # 顺带用 loadCodeAssist 的 paidTier 校准实时档位：凭证库里的 tier 是
            # 导入时快照（存储层对未判定的 tier 还会默认落 "pro"），只有把快照
            # 一起交给上游判定，才能区分「付费权益失效」和「本来就是免费档」。
            # best-effort，失败时为 None，不影响额度返回。
            stored_tier = None
            try:
                state = await storage_adapter.get_credential_state(filename, mode=mode)
                if isinstance(state, dict):
                    stored_tier = state.get("tier")
            except Exception as exc:  # noqa: BLE001 - 快照读取失败只影响降档判定
                log.debug(f"读取凭证档位快照失败 {filename}: {type(exc).__name__}: {exc}")
            paid_tier = await fetch_paid_tier_info(
                access_token,
                proxy_url=creds.proxy_url,
                credential_data=credential_data,
                credential_name=filename,
                stored_tier=stored_tier,
            )
            return {
                "success": True,
                "filename": filename,
                "models": quota_info.get("models", {}),
                "groups": quota_info.get("groups"),
                "paid_tier": paid_tier,
            }
        return {
            "success": False,
            "filename": filename,
            "error": quota_info.get("error", "未知错误"),
        }

    except Exception as e:
        log.error(f"获取凭证额度失败 {filename}: {e}")
        return {"success": False, "filename": filename, "error": str(e)}


class QuotaBatchRequest(BaseModel):
    filenames: List[str]
    mode: str = "antigravity"
    # 为 True 时跳过进程内缓存、强制重新采集（前端"刷新额度"按钮），
    # 新鲜结果仍会写回缓存供后续非强制查询复用。
    force: bool = False


# 批量额度查询的进程内缓存与并发控制：
# 每个凭证的额度查询包含 2 次上游调用（fetchAvailableModels + retrieveUserQuotaSummary），
# 必须限制并发避免打爆上游；额度数据短时间不会变化，缓存避免翻页/切模型时重复请求。
QUOTA_BATCH_CACHE_TTL_SECONDS = 60.0
QUOTA_BATCH_MAX_FILES = 1000
QUOTA_BATCH_CONCURRENCY = 8

_quota_batch_cache: dict = {}
_quota_batch_semaphore = asyncio.Semaphore(QUOTA_BATCH_CONCURRENCY)


def _quota_batch_cache_get(filename: str) -> Optional[dict]:
    cached = _quota_batch_cache.get(filename)
    if not cached:
        return None
    timestamp, result = cached
    if time.monotonic() - timestamp > QUOTA_BATCH_CACHE_TTL_SECONDS:
        _quota_batch_cache.pop(filename, None)
        return None
    return result


def _quota_batch_cache_set(filename: str, result: dict) -> None:
    # 防止缓存无限增长：达到上限时先清理过期项
    if len(_quota_batch_cache) >= QUOTA_BATCH_MAX_FILES:
        now = time.monotonic()
        for key in list(_quota_batch_cache.keys()):
            if now - _quota_batch_cache[key][0] > QUOTA_BATCH_CACHE_TTL_SECONDS:
                _quota_batch_cache.pop(key, None)
    _quota_batch_cache[filename] = (time.monotonic(), result)


@router.post("/quota/batch")
async def batch_get_credential_quota(
    request: QuotaBatchRequest,
    token: str = Depends(verify_panel_token),
):
    """
    批量获取多个凭证的额度信息（凭证页"额度模型"选择器专用，仅支持 antigravity 模式）

    - 每个凭证独立返回结果，单个失败不影响其它凭证；
    - 信号量限制对上游的并发；
    - 结果带 TTL 进程内缓存，翻页或切换模型时不重复请求上游。
    """
    try:
        mode = validate_mode(request.mode)
        filenames = [f for f in request.filenames if f]
        if not filenames:
            raise HTTPException(status_code=400, detail="filenames 不能为空")
        if len(filenames) > QUOTA_BATCH_MAX_FILES:
            raise HTTPException(
                status_code=400,
                detail=f"单次最多查询 {QUOTA_BATCH_MAX_FILES} 个凭证",
            )

        results: dict = {}
        misses: List[str] = []
        for filename in filenames:
            cached = None if request.force else _quota_batch_cache_get(filename)
            if cached is not None:
                results[filename] = cached
            else:
                misses.append(filename)

        if misses:
            async def _fetch_one(fn: str):
                async with _quota_batch_semaphore:
                    return fn, await _collect_quota_for_filename(fn, mode)

            fetched = await asyncio.gather(*(_fetch_one(fn) for fn in misses))
            for filename, result in fetched:
                results[filename] = result
                _quota_batch_cache_set(filename, result)

        return JSONResponse(content={"success": True, "results": results})

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"批量获取凭证额度失败: {e}")
        raise HTTPException(status_code=500, detail=f"批量获取额度失败: {str(e)}")


@router.get("/quota/{filename}")
async def get_credential_quota(
    filename: str,
    token: str = Depends(verify_panel_token),
    mode: str = "antigravity"
):
    """
    获取指定凭证的额度信息（仅支持 antigravity 模式）
    """
    mode = validate_mode(mode)
    result = await _collect_quota_for_filename(filename, mode)
    if not result.get("success"):
        return JSONResponse(status_code=400, content=result)
    # 详情接口永远打上游、拿到的是实时数据；回写批量缓存，
    # 让凭证行的内联额度条与顶部汇总条（走 /quota/batch 缓存）与详情保持一致。
    if mode == "antigravity":
        _quota_batch_cache_set(filename, result)
    return JSONResponse(content=result)


@router.post("/configure-preview/{filename}")
async def configure_preview_channel(
    filename: str,
    token: str = Depends(verify_panel_token),
    mode: str = "geminicli"
):
    """
    为 geminicli 凭证配置 preview 通道

    通过调用 Google Cloud API 设置 release_channel 为 EXPERIMENTAL

    Args:
        filename: 凭证文件名
        mode: 凭证模式（仅支持 geminicli）

    Returns:
        配置结果信息
    """
    try:
        mode = validate_mode(mode)

        # 只支持 geminicli 模式
        if mode != "geminicli":
            raise HTTPException(
                status_code=400,
                detail="配置 preview 通道仅支持 geminicli 模式"
            )

        # 验证文件名
        if not filename.endswith(".json"):
            raise HTTPException(status_code=400, detail="无效的文件名")

        storage_adapter = await get_storage_adapter()

        # 获取凭证数据
        credential_data = await storage_adapter.get_credential(filename, mode=mode)
        if not credential_data:
            raise HTTPException(status_code=404, detail="凭证不存在")

        credential_data, credentials = await credential_manager.get_account_credentials(filename, mode)

        # 获取 access_token 和 project_id
        access_token = credential_data.get("access_token") or credential_data.get("token")
        project_id = credential_data.get("project_id", "")

        if not access_token:
            raise HTTPException(status_code=400, detail="凭证中没有访问令牌")
        if not project_id:
            raise HTTPException(status_code=400, detail="凭证中没有项目ID")

        # 调用 Google Cloud API 配置 preview 通道
        # 根据文档，需要两个步骤：
        # 1. 创建 Release Channel Setting (EXPERIMENTAL)
        # 2. 创建 Setting Binding (绑定到目标项目)
        from src.httpx_client import post_async
        import uuid

        # 生成唯一的 ID
        setting_id = f"preview-setting-{uuid.uuid4().hex[:8]}"
        binding_id = f"preview-binding-{uuid.uuid4().hex[:8]}"

        base_url = f"https://cloudaicompanion.googleapis.com/v1/projects/{project_id}/locations/global"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }

        log.info(f"开始配置 preview 通道: {filename} (project_id={project_id})")

        # 步骤 1: 创建 Release Channel Setting
        setting_url = f"{base_url}/releaseChannelSettings"
        setting_response = await post_async(
            url=setting_url,
            json={"release_channel": "EXPERIMENTAL"},
            headers=headers,
            params={"release_channel_setting_id": setting_id},
            timeout=30.0
        )

        setting_status = setting_response.status_code

        # 调用 Google Cloud API 配置 preview 通道
        # 根据文档，需要两个步骤：
        # 1. 创建 Release Channel Setting (EXPERIMENTAL)
        # 2. 创建 Setting Binding (绑定到目标项目)
        from src.httpx_client import post_async, get_async
        import uuid

        # 生成唯一的 ID
        setting_id = f"preview-setting-{uuid.uuid4().hex[:8]}"
        binding_id = f"preview-binding-{uuid.uuid4().hex[:8]}"

        base_url = f"https://cloudaicompanion.googleapis.com/v1/projects/{project_id}/locations/global"
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json"
        }

        log.info(f"开始配置 preview 通道: {filename} (project_id={project_id})")

        # 步骤 1: 创建 Release Channel Setting
        setting_url = f"{base_url}/releaseChannelSettings"
        setting_response = await post_async(
            url=setting_url,
            json={"release_channel": "EXPERIMENTAL"},
            headers=headers,
            params={"release_channel_setting_id": setting_id},
            timeout=30.0
        )

        setting_status = setting_response.status_code

        if setting_status == 200 or setting_status == 201:
            log.info(f"步骤 1/2: Release Channel Setting 创建成功 (setting_id={setting_id})")
        elif setting_status == 409:
            # Setting 已存在，需要 LIST 获取真实的 setting_id，否则 Step 2 的 URL 会用错误的 ID
            log.info(f"步骤 1/2: Release Channel Setting 已存在，正在获取已有 setting_id...")
            list_response = await get_async(
                url=setting_url,
                headers=headers,
                timeout=30.0
            )
            if list_response.status_code == 200:
                try:
                    list_data = list_response.json()
                    settings = list_data.get("releaseChannelSettings", [])
                    if settings:
                        existing_name = settings[0].get("name", "")
                        setting_id = existing_name.split("/")[-1]
                        log.info(f"步骤 1/2: 获取到已有 setting_id={setting_id}")
                    else:
                        log.warning(f"步骤 1/2: LIST 返回空列表，保持随机 setting_id")
                except Exception as e:
                    log.warning(f"步骤 1/2: 解析 LIST 响应失败: {e}，保持随机 setting_id")
            else:
                log.warning(f"步骤 1/2: LIST 请求失败 (status={list_response.status_code})，保持随机 setting_id")
        else:
            # 步骤 1 失败
            error_text = setting_response.text if hasattr(setting_response, 'text') else ""
            log.error(f"步骤 1/2 失败: {filename} - Status: {setting_status}, Error: {error_text}")

            return JSONResponse(
                status_code=setting_status,
                content={
                    "success": False,
                    "filename": filename,
                    "preview": False,
                    "message": f"创建 Release Channel Setting 失败: HTTP {setting_status}",
                    "error": error_text,
                    "step": "create_setting"
                }
            )

        # 步骤 2: 创建 Setting Binding (绑定到当前项目)
        binding_url = f"{base_url}/releaseChannelSettings/{setting_id}/settingBindings"
        binding_response = await post_async(
            url=binding_url,
            json={
                "target": f"projects/{project_id}",
                "product": "GEMINI_CODE_ASSIST"
            },
            headers=headers,
            params={"setting_binding_id": binding_id},
            timeout=30.0
        )

        binding_status = binding_response.status_code

        if binding_status == 200 or binding_status == 201:
            await storage_adapter.update_credential_state(filename, {
                "preview": True
            }, mode=mode)

            log.info(f"步骤 2/2: Setting Binding 创建成功 - Preview 通道配置完成: {filename}")

            return JSONResponse(content={
                "success": True,
                "filename": filename,
                "preview": True,
                "message": "Preview 通道配置成功，已将 preview 属性设置为 true",
                "setting_id": setting_id,
                "binding_id": binding_id
            })
        elif binding_status == 409:
            # Binding 已存在，说明已经配置过了
            await storage_adapter.update_credential_state(filename, {
                "preview": True
            }, mode=mode)

            log.info(f"步骤 2/2: Setting Binding 已存在 - Preview 通道已配置: {filename}")

            return JSONResponse(content={
                "success": True,
                "filename": filename,
                "preview": True,
                "message": "Preview 通道配置已存在，已将 preview 属性设置为 true"
            })
        else:
            # 步骤 2 失败
            error_text = binding_response.text if hasattr(binding_response, 'text') else ""
            log.error(f"步骤 2/2 失败: {filename} - Status: {binding_status}, Error: {error_text}")

            return JSONResponse(
                status_code=binding_status,
                content={
                    "success": False,
                    "filename": filename,
                    "preview": False,
                    "message": f"创建 Setting Binding 失败: HTTP {binding_status}",
                    "error": error_text,
                    "step": "create_binding"
                }
            )

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"配置 preview 通道失败 {filename}: {e}")
        raise HTTPException(status_code=500, detail=f"配置失败: {str(e)}")


@router.post("/test/{filename}")
async def test_credential(
    filename: str,
    mode: str = "geminicli",
    _token: str = Depends(verify_panel_token)
):
    """
    测试指定凭证是否可用

    Args:
        filename: 凭证文件名
        mode: 凭证模式（geminicli 或 antigravity）

    Returns:
        返回状态码：
        - 200: 凭证可用
        - 429: 凭证被限流但有效
        - 其他: 凭证失败（返回实际错误码）
    """
    try:
        mode = validate_mode(mode)

        # 验证文件名
        if not filename.endswith(".json"):
            raise HTTPException(status_code=400, detail="无效的文件名")

        storage_adapter = await get_storage_adapter()

        # 获取凭证数据
        credential_data = await storage_adapter.get_credential(filename, mode=mode)
        if not credential_data:
            raise HTTPException(status_code=404, detail="凭证不存在")

        credential_data, credentials = await credential_manager.get_account_credentials(filename, mode)

        # 获取访问令牌
        access_token = credential_data.get("access_token") or credential_data.get("token")
        if not access_token:
            raise HTTPException(status_code=400, detail="凭证中没有访问令牌")

        # 根据模式构造测试请求
        from src.httpx_client import post_async

        # 获取 project_id
        project_id = credential_data.get("project_id", "")
        if not project_id:
            raise HTTPException(status_code=400, detail="凭证中没有项目ID")

        # 根据模式选择 API 端点和请求头
        # 对于 geminicli 模式，使用两次测试：gemini-2.5-flash 和 gemini-3-flash-preview
        # 对于 antigravity 模式，只使用 gemini-2.5-flash
        test_model = "gemini-2.5-flash"

        if mode == "antigravity":
            api_base_url = await get_antigravity_api_url()
            from src.api.antigravity import build_antigravity_headers
            headers = build_antigravity_headers(access_token)
        else:
            api_base_url = await get_code_assist_endpoint()
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "User-Agent": GEMINICLI_USER_AGENT,
            }

        # 第一次测试：使用 gemini-2.5-flash
        async def send_probe():
            return await post_async(
                url=f"{api_base_url}/v1internal:generateContent",
                json={
                    "model": test_model,
                    "project": project_id,
                    "request": {
                        "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                        "generationConfig": {"maxOutputTokens": 1}
                    }
                },
                headers=headers,
                timeout=30.0,
                proxy_url=credentials.proxy_url if mode == "antigravity" else ...,
                transport="antigravity" if mode == "antigravity" else None,
            )

        retry_headers = {}
        response = await send_probe()
        if mode == "antigravity" and response.status_code == 503:
            from src.api.utils import get_retry_config
            from src.antigravity_failure_policy import decide

            # 验活不产生账号级副作用：面板探测绕过轮换，一次 503 只能说明上游
            # 此刻没有容量，不构成把账号冷藏半天的证据。处置留给真实业务请求
            # 经 failure policy 归因；这里只把分类写进日志，必要时回一个
            # Retry-After 让调用方等待。
            disposition = decide(503, response.text or "")
            log.info(
                f"[AGY PROBE] {filename} 消息测试命中 503，分类={disposition.describe()}，"
                "不做账号级处置"
            )

            from src.api.antigravity import _resolve_error_cooldown

            retry = await get_retry_config()
            if retry["retry_enabled"]:
                for _ in range(retry["max_retries"]):
                    deadline = await _resolve_error_cooldown(
                        503, response.text, filename, headers=response.headers
                    )
                    # Keep a long upstream cooldown visible to the operator.
                    delay = max(retry["retry_interval"], (deadline or 0) - time.time())
                    if delay > max(30, retry["retry_interval"]):
                        retry_headers["Retry-After"] = str(ceil(delay))
                        break
                    await asyncio.sleep(delay)
                    response = await send_probe()
                    if response.status_code != 503:
                        break

        # 返回实际的状态码和详细信息
        status_code = response.status_code

        if status_code == 200 or status_code == 429:
            log.info(f"凭证测试成功: {filename} (mode={mode}, model={test_model}, status={status_code})")
            # 测试成功时清除错误状态
            if status_code == 200:
                await _recover_credential_after_success(
                    filename,
                    mode=mode,
                    model_name=test_model,
                )

                # 如果是 geminicli 模式且第一次测试成功，继续测试 gemini-3-flash-preview
                if mode == "geminicli":
                    preview_model = "gemini-3-flash-preview"
                    log.info(f"开始测试 preview 模型: {filename} (model={preview_model})")

                    try:
                        preview_response = await post_async(
                            url=f"{api_base_url}/v1internal:generateContent",
                            json={
                                "model": preview_model,
                                "project": project_id,
                                "request": {
                                    "contents": [{"role": "user", "parts": [{"text": "hi"}]}],
                                    "generationConfig": {"maxOutputTokens": 1}
                                }
                            },
                            headers=headers,
                            timeout=30.0,
                            proxy_url=credentials.proxy_url if mode == "antigravity" else ...,
                            transport="antigravity" if mode == "antigravity" else None,
                        )

                        preview_status = preview_response.status_code

                        if preview_status == 200 or preview_status == 429:
                            # preview 模型测试成功，设置 preview=True
                            log.info(f"Preview 模型测试成功: {filename} (status={preview_status})")
                            await storage_adapter.update_credential_state(filename, {
                                "preview": True
                            }, mode=mode)
                        elif preview_status == 404:
                            # preview 模型返回 404，说明不支持，设置 preview=False
                            log.warning(f"Preview 模型不支持: {filename} (status=404)")
                            await storage_adapter.update_credential_state(filename, {
                                "preview": False
                            }, mode=mode)
                        else:
                            # 其他错误，保持默认 preview 状态
                            log.warning(f"Preview 模型测试失败: {filename} (status={preview_status})")
                    except Exception as e:
                        log.error(f"Preview 模型测试异常: {filename} - {e}")

            # 返回成功响应
            return JSONResponse(
                status_code=status_code,
                content={
                    "success": True,
                    "status_code": status_code,
                    "message": "测试成功",
                    "filename": filename
                }
            )
        else:
            log.warning(f"凭证测试失败: {filename} (mode={mode}, status={status_code})")
            # 测试失败时保存错误码和错误消息（覆盖模式，只保存最新的一个错误）
            try:
                error_text = response.text if hasattr(response, 'text') else ""

                # 打印详细错误内容到日志
                log.error(f"凭证测试错误详情 - 文件: {filename}, 模式: {mode}, 状态码: {status_code}, 错误内容: {error_text}")

                if mode == "antigravity" and status_code == 403:
                    from src.api.antigravity import _handle_antigravity_403
                    from src.antigravity_failure_policy import apply_action, decide

                    handling = await _handle_antigravity_403(
                        credential_name=filename, credential_data=credential_data,
                        model_name=test_model, error_text=error_text,
                    )
                    # 停用与冷藏统一由动作表执行；处理器只判定分类与停用意图。
                    forbidden = decide(
                        403, error_text,
                        forbidden_category=handling.decision.category,
                    )
                    await apply_action(
                        credential_manager, filename, forbidden,
                        disable_account=handling.disable_account,
                    )
                    await credential_manager.record_api_call_result(
                        filename, False, error_code=403, error_message=error_text,
                        mode=mode, model_name=test_model, cooldown_until=handling.cooldown_until,
                    )
                else:
                    # 使用覆盖模式保存错误（与 credential_manager 保持一致）
                    error_codes = [status_code]
                    error_messages = {str(status_code): error_text if error_text else f"HTTP {status_code}"}

                    # 更新状态
                    await storage_adapter.update_credential_state(filename, {
                        "error_codes": error_codes,
                        "error_messages": error_messages
                    }, mode=mode)

                log.info(f"已保存测试错误信息: {filename} - 错误码 {status_code}")
            except Exception as e:
                log.error(f"保存测试错误信息失败: {e}")

        # 返回错误响应，包含完整的错误信息
        error_text = response.text if hasattr(response, 'text') else ""

        return JSONResponse(
            status_code=status_code,
            headers=retry_headers,
            content={
                "success": False,
                "status_code": status_code,
                "message": f"测试失败: HTTP {status_code}",
                "error": error_text,
                "filename": filename
            }
        )

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"测试凭证失败 {filename}: {e}")
        raise HTTPException(status_code=500, detail=f"测试失败: {str(e)}")
