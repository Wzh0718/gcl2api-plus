"""把已启用账号的遥测 profile 设为 send（批量）。

背景：遥测 profile 的默认 mode 是 off；2026-12-01 按 agy CLI 1.5.20 实抓
开启对外发送后，需要一次性把存量账号切到 send，否则 begin() 会跳过。

用法：
    python scripts/enable_telemetry.py --dry-run
    python scripts/enable_telemetry.py
    python scripts/enable_telemetry.py --mode preview   # 只做本地预览
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

# 直接以 `python scripts/enable_telemetry.py` 运行时，sys.path[0] 是 scripts/，
# 需要把仓库根放进去才能 import src。
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def main(mode: str, dry_run: bool) -> int:
    from src.storage_adapter import get_storage_adapter
    from src.antigravity_telemetry import telemetry_service, send_enabled

    if mode == "send" and not send_enabled():
        print("发送开关关闭（ANTIGRAVITY_TELEMETRY_ALLOW_SEND=0），先取消该变量", file=sys.stderr)
        return 2

    adapter = await get_storage_adapter()
    names = await adapter.list_credentials(mode="antigravity")
    states = await adapter.get_all_credential_states(mode="antigravity")
    names = [n for n in names if not (states.get(n) or {}).get("disabled")]
    print(f"enabled accounts: {len(names)} | target mode: {mode} | dry_run: {dry_run}")

    done = failed = skipped = 0
    for name in names:
        if dry_run:
            print(f"  would set {name} -> {mode}")
            skipped += 1
            continue
        try:
            await telemetry_service.configure(name, mode)
            done += 1
            print(f"  ok   {name} -> {mode}")
        except Exception as exc:  # noqa: BLE001
            failed += 1
            print(f"  fail {name}: {type(exc).__name__}: {exc}")
    print(f"done={done} failed={failed} dry_run={skipped}")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mode", choices=("send", "preview"), default="send")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    raise SystemExit(asyncio.run(main(args.mode, args.dry_run)))
