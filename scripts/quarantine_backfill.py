#!/usr/bin/env python3
"""一次性隔离回填：把已停用的 TOS 号解绑出口并释放 IP。

2026-11-28 那批号在功能上线前就已经停了几天，再压 7 天保留期只会白占容量，
所以默认 ``--direct-release``（expires_at=now，IP 立即可复用，记录仍留档）。

用法（在容器内执行，读写同一套库与配置）：
    python scripts/quarantine_backfill.py --dry-run
    python scripts/quarantine_backfill.py --direct-release
    python scripts/quarantine_backfill.py --retention 604800   # 走保留期
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


async def _list(limit: int):
    from src.storage_adapter import get_storage_adapter

    storage = await get_storage_adapter()
    return storage, await storage.list_disabled_tos_credentials(limit)


async def main() -> int:
    ap = argparse.ArgumentParser(description="TOS 停用号的隔离回填")
    ap.add_argument("--dry-run", action="store_true", default=False)
    ap.add_argument("--direct-release", action="store_true", default=True)
    ap.add_argument("--retention", type=int, default=None, help="保留秒数；给了就按保留期")
    ap.add_argument("--limit", type=int, default=1000)
    args = ap.parse_args()

    storage, rows = await _list(args.limit)
    print(f"待处理 {len(rows)} 个 TOS 停用号")
    for item in rows:
        print(
            f"  {item['filename']:<52} egress={item.get('egress_ip') or '-':<16} "
            f"category={item.get('category') or '-'}"
        )

    if args.dry_run:
        print("\n[dry-run] 未做任何修改")
        return 0

    if args.retention is not None:
        mode = f"保留 {args.retention}s"
        from src.antigravity_quarantine import release_egress

        results = []
        for item in rows:
            results.append(
                await release_egress(
                    item["filename"],
                    reason="quarantine_tos",
                    retention_seconds=args.retention,
                    storage=storage,
                )
            )
    else:
        mode = "直接释放（不留保留期）"
        from src.antigravity_quarantine import quarantine_disabled_tos_accounts

        summary = await quarantine_disabled_tos_accounts(direct_release=True)
        results = summary["items"]

    print(f"\n完成：{mode}")
    print(json.dumps({"count": len(results)}, ensure_ascii=False))
    close = getattr(storage, "close", None)
    if close is not None:
        await close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
