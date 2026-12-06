"""Seed each region's .bundlehashes.json from the s3_sync_hashes_v2 table.

On a fresh host the asset pipeline gates downloads on the local .bundlehashes.json,
which is empty, so it would re-download and re-extract everything even though it is
already on R2. That table is the record of what is actually uploaded, so rebuilding
.bundlehashes.json from it makes the pipeline treat everything on R2 as done and
fetch only the bundles that are genuinely missing (assetinfo entries not yet synced).

Run from the repo root with config.yml present (reaches the same Postgres the app uses):
    python scripts/seed_from_db.py              # every region in the table
    python scripts/seed_from_db.py jp en        # only these
    python scripts/seed_from_db.py --dry-run
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

import asyncpg
import yaml


async def _seed(
    conn: asyncpg.Connection, region: str, data_dir: Path, dry_run: bool
) -> int:
    rows = await conn.fetch(
        "SELECT bundle_name, bundle_hash FROM s3_sync_hashes_v2 WHERE region = $1",
        region,
    )
    hashes = {r["bundle_name"]: r["bundle_hash"] for r in rows}
    out = data_dir / region / ".bundlehashes.json"
    print(f"[{region}] {len(hashes)} bundles -> {out}")
    if not dry_run:
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(hashes, indent=4), encoding="utf8")
    return len(hashes)


async def _main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "regions",
        nargs="*",
        help="regions to seed; default every region present in the table",
    )
    parser.add_argument("--config", default="config.yml")
    parser.add_argument("--data-dir", default="pjsk_api/data")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    cfg = yaml.safe_load(Path(args.config).read_text(encoding="utf8"))["psql"]
    data_dir = Path(args.data_dir)

    conn = await asyncpg.connect(
        host=cfg["host"],
        user=cfg["user"],
        database=cfg["database"],
        password=cfg["password"],
        port=cfg["port"],
    )
    try:
        regions = args.regions
        if not regions:
            rows = await conn.fetch("SELECT DISTINCT region FROM s3_sync_hashes_v2")
            regions = sorted(r["region"] for r in rows)
        if not regions:
            print("no regions found in s3_sync_hashes_v2")
            return
        total = 0
        for region in regions:
            total += await _seed(conn, region, data_dir, args.dry_run)
        verb = "would seed" if args.dry_run else "seeded"
        print(f"{verb} {total} bundle hashes across {len(regions)} region(s)")
    finally:
        await conn.close()


if __name__ == "__main__":
    asyncio.run(_main())
