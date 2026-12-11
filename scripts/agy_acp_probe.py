#!/usr/bin/env python3
"""agy ACP 手工探测：握手、授权、模型目录、单轮生成。

示例：
    python scripts/agy_acp_probe.py --credential creds/ag_xxx.json \
        --model gemini-4-hydrogen-high --prompt "Reply with exactly OK"

配置优先级：命令行 > credential["acp"] > AGY_ACP_* 环境变量 > 面板 antigravity_acp_*。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agy_acp_client import AcpClient, AcpError, resolve_acp_config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="agy ACP probe")
    parser.add_argument("--credential", help="凭证 JSON 路径；其 acp 段作为账号级配置")
    parser.add_argument("--prompt", default="Reply with exactly OK")
    parser.add_argument("--model")
    parser.add_argument("--auth-method")
    parser.add_argument("--cwd")
    parser.add_argument("--timeout", type=float)
    parser.add_argument("--json", action="store_true", help="输出完整 JSON")
    args = parser.parse_args()

    credential = {}
    if args.credential:
        credential = json.loads(Path(args.credential).read_text(encoding="utf-8"))

    overrides = {}
    if args.model:
        overrides["model"] = args.model
    if args.auth_method:
        overrides["auth_method"] = args.auth_method
    if args.cwd:
        overrides["cwd"] = args.cwd
    if args.timeout:
        overrides["timeout_seconds"] = args.timeout

    def show_update(update: dict) -> None:
        if update.get("sessionUpdate") == "agent_message_chunk":
            content = update.get("content") or {}
            if content.get("type") == "text":
                print(content.get("text", ""), end="", flush=True)
        elif args.json:
            print(json.dumps(update, ensure_ascii=False), file=sys.stderr)

    config = resolve_acp_config(credential, **overrides)
    try:
        with AcpClient(config) as client:
            init = client.initialize()
            print(f"agent={init.get('agentInfo')}", file=sys.stderr)
            auth = client.authenticate()
            print(f"auth={json.dumps(auth, ensure_ascii=False)}", file=sys.stderr)
            if client.auth_url:
                print(f"auth_url={client.auth_url}", file=sys.stderr)
            session = client.new_session()
            print(
                f"session={session.get('sessionId')} models={len(client.available_models)}",
                file=sys.stderr,
            )
            client.set_model()
            result = client.prompt(args.prompt, on_update=show_update)
            print(file=sys.stderr)
            print(f"stopReason={result.get('stopReason')}", file=sys.stderr)
            if args.json:
                print(json.dumps({"session": session, "result": result}, ensure_ascii=False, indent=2))
            return 0
    except AcpError as exc:
        print(f"ACP 失败: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
