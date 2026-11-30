#!/usr/bin/env python3
"""用真实 Antigravity hub 端点判定「503 + 备选账号未发送」的真正原因。

背景：`project_id` 在 OAuth 授权时写进凭证（`src/auth.py::_prepare_credentials_data`），
运行时不刷新；拿不到项目时授权流程会回落写死的 `DEFAULT_PROJECT_ID`。
本项目过去在请求路径上遇到空 project_id 直接放弃该账号（面板显示「未发送」），
于是同一个 503 到底是「模型容量耗尽」还是「项目不属于该账号」无法区分。

本脚本不改任何状态，只做四件事：
  1. 读出凭证里的 project_id，并标记它是否为空 / 是否为写死的默认项目；
  2. 用该账号 token 调 loadCodeAssist，拿到上游认为属于它自己的 project；
  3. 用凭证里的 project_id 请求目标模型，打印状态码与 error.reason / error_number；
  4. 若两个 project 不一致，再用上游 project 重打一次做对照。

用法：
    python3 scripts/diag_project_id_503.py <凭证.json>
    python3 scripts/diag_project_id_503.py --from-db      # 取 creds/credentials.db 第一条
    python3 scripts/diag_project_id_503.py <凭证.json> --model gemini-3.1-flash-lite

输出：终端摘要 + `reports/probes/project_id_503_<时间戳>.json`（不含 token）。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

REPO = Path(__file__).resolve().parent.parent
API_DEFAULT = "https://daily-cloudcode-pa.googleapis.com"
TOKEN_URL = "https://oauth2.googleapis.com/token"
# 与生产网关一致的 hub 指纹；CLI 指纹用于对照（两者对 project 的校验不同）。
HUB_UA = "antigravity/hub/2.23.1 (aidev_client; os_type=linux; arch=amd64; cl=998881661)"
# src/auth.py 里写死的兜底项目：不属于任何新账号，用它请求必然被上游拒绝。
HARDCODED_DEFAULT_PROJECT = "gemini-pro-1751713012-07fc4dfd"


def load_credential(path: Optional[str]) -> tuple[str, Dict[str, Any]]:
    if path:
        data = json.loads(Path(path).read_text())
        return Path(path).name, data
    db = REPO / "creds" / "credentials.db"
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        row = conn.execute(
            "SELECT filename, credential_data FROM antigravity_credentials LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    if not row:
        raise SystemExit("creds/credentials.db 里没有 antigravity 凭证")
    return row[0], json.loads(row[1])


async def refresh_token(client: httpx.AsyncClient, cred: Dict[str, Any]) -> str:
    response = await client.post(
        TOKEN_URL,
        data={
            "client_id": cred["client_id"],
            "client_secret": cred["client_secret"],
            "refresh_token": cred["refresh_token"],
            "grant_type": "refresh_token",
        },
    )
    response.raise_for_status()
    return response.json()["access_token"]


def _summarize(response: httpx.Response) -> Dict[str, Any]:
    """只保留排障需要的字段，绝不回显 token。"""
    try:
        payload = response.json()
    except Exception:
        return {"status": response.status_code, "body_head": (response.text or "")[:400]}
    error = payload.get("error") if isinstance(payload, dict) else None
    summary: Dict[str, Any] = {"status": response.status_code}
    if isinstance(error, dict):
        summary["code"] = error.get("code")
        summary["status_text"] = error.get("status")
        summary["message"] = (error.get("message") or "")[:400]
        reasons, numbers, retry_delay = [], [], None
        for detail in error.get("details") or []:
            if not isinstance(detail, dict):
                continue
            if detail.get("reason"):
                reasons.append(detail["reason"])
            meta = detail.get("metadata") or {}
            if meta.get("error_number"):
                numbers.append(meta["error_number"])
            if detail.get("retryDelay"):
                retry_delay = detail["retryDelay"]
        summary["reasons"] = reasons
        summary["error_numbers"] = numbers
        summary["retry_delay"] = retry_delay
    else:
        summary["body_head"] = json.dumps(payload, ensure_ascii=False)[:400]
    return summary


def _verdict(result: Dict[str, Any]) -> str:
    reasons = set(result.get("reasons") or [])
    numbers = set(result.get("error_numbers") or [])
    message = (result.get("message") or "").lower()
    # 账号级封禁优先判定：它与 project_id 无关，别把 403 一律算成项目问题。
    if reasons & {"TOS_VIOLATION", "ACCOUNT_DISABLED", "SERVICE_DISABLED"} or "terms of service" in message:
        return "账号被上游停用（TOS_VIOLATION），与 project_id 无关"
    if "MODEL_CAPACITY_EXHAUSTED" in reasons or "2010" in numbers or "no capacity available" in message:
        return "模型级容量耗尽（上游全局窗口，换号无用；等 RetryInfo 或降级）"
    if reasons & {"QUOTA_EXHAUSTED", "RESOURCE_EXHAUSTED", "RATE_LIMIT_EXCEEDED"}:
        return "配额型（该账号/项目对本模型额度耗尽，按重置时间冷却）"
    if result.get("status") == 200:
        return "成功"
    if result.get("status") in (403, 404):
        return "项目/权限问题：project_id 不属于该账号或已被删除"
    if result.get("status") == 429:
        return "限流/配额"
    return "服务级 5xx 或未识别正文（按账号级故障处理）"


async def probe(
    client: httpx.AsyncClient,
    api: str,
    token: str,
    project: str,
    model: str,
    ua: str,
) -> Dict[str, Any]:
    headers = {
        "User-Agent": ua,
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip",
    }
    body = {
        "model": model,
        "project": project,
        "request": {"contents": [{"role": "user", "parts": [{"text": "ping"}]}]},
    }
    response = await client.post(
        f"{api}/v1internal:generateContent", headers=headers, json=body, timeout=60.0
    )
    result = _summarize(response)
    result["model"] = model
    result["project"] = project
    result["verdict"] = _verdict(result)
    return result


async def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("credential", nargs="?", help="凭证 JSON 路径")
    parser.add_argument("--from-db", action="store_true", help="从 creds/credentials.db 取第一条")
    parser.add_argument("--model", default="gemini-3.1-flash-lite")
    parser.add_argument("--api", default=os.getenv("ANTIGRAVITY_API_URL", API_DEFAULT))
    parser.add_argument("--proxy", default=os.getenv("PROBE_PROXY", ""), help="例如 http://127.0.0.1:7890")
    args = parser.parse_args()

    filename, cred = load_credential(None if args.from_db else args.credential)
    stored_project = str(cred.get("project_id") or "").strip()

    report: Dict[str, Any] = {
        "credential": filename,
        "stored_project_id": stored_project or None,
        "stored_project_is_hardcoded_default": stored_project == HARDCODED_DEFAULT_PROJECT,
        "model": args.model,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    }
    print(f"[cred] {filename}")
    print(f"[cred] project_id = {stored_project or '<空>'}"
          + ("  ← 写死的 DEFAULT_PROJECT_ID" if stored_project == HARDCODED_DEFAULT_PROJECT else ""))

    proxy = args.proxy or None
    async with httpx.AsyncClient(trust_env=False, proxy=proxy) as client:
        token = await refresh_token(client, cred)
        ua = HUB_UA
        headers = {
            "User-Agent": ua,
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept-Encoding": "gzip",
        }

        # 1) 上游认为这个账号该用哪个项目
        lca = await client.post(
            f"{args.api}/v1internal:loadCodeAssist",
            headers=headers,
            json={"metadata": {"ideType": "ANTIGRAVITY"}},
            timeout=30.0,
        )
        report["loadCodeAssist"] = _summarize(lca)
        upstream_project = ""
        if lca.status_code == 200:
            payload = lca.json()
            upstream_project = payload.get("cloudaicompanionProject") or payload.get("projectId") or ""
            if isinstance(upstream_project, dict):
                upstream_project = upstream_project.get("id", "")
            report["loadCodeAssist"]["cloudaicompanionProject"] = upstream_project or None
            report["loadCodeAssist"]["currentTier"] = (payload.get("currentTier") or {}).get("id")
        print(f"[hub] loadCodeAssist HTTP {lca.status_code} project={upstream_project or '<无>'} "
              f"tier={report['loadCodeAssist'].get('currentTier')}")
        report["upstream_project_id"] = upstream_project or None

        if not stored_project:
            # 空 project 无法发请求，直接用上游项目替代做一次对照
            report["note"] = "凭证没有 project_id：这是「未发送」的直接来源（旧版本直接放弃该账号）"
        else:
            report["probe_with_stored_project"] = await probe(
                client, args.api, token, stored_project, args.model, ua
            )
            print(f"[probe] project={stored_project} → "
                  f"HTTP {report['probe_with_stored_project']['status']} "
                  f"({report['probe_with_stored_project']['verdict']})")

        report["project_mismatch"] = bool(
            upstream_project and stored_project and upstream_project != stored_project
        )
        if report["project_mismatch"]:
            print(f"[warn] 凭证 project_id 与上游不一致: {stored_project} ≠ {upstream_project}"
                  "（说明 project_id 会脱钩，token 刷新不会同步它）")

        if upstream_project and upstream_project != stored_project:
            report["probe_with_upstream_project"] = await probe(
                client, args.api, token, upstream_project, args.model, ua
            )
            print(f"[probe] project={upstream_project} → "
                  f"HTTP {report['probe_with_upstream_project']['status']} "
                  f"({report['probe_with_upstream_project']['verdict']})")

    out = REPO / "reports" / "probes" / f"project_id_503_{time.strftime('%Y%m%d_%H%M%S')}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(f"[out] {out}")


if __name__ == "__main__":
    asyncio.run(main())
