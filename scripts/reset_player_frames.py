"""Wipe every player_frame bundle so the asset pipeline redownloads and re-extracts
them as full textures (sprites are trimmed and lose the part's position).

Clears per region: the extracted assets/player_frame/ files, the bundles'
.bundlehashes.json entries (forces redownload + reextract) and their
s3_sync_hashes_v2 rows (forces re-upload, the game bundle hash is unchanged).

Run from the backend root:  python -m scripts.reset_player_frames
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parent.parent
os.chdir(BACKEND_ROOT)
sys.path.insert(0, str(BACKEND_ROOT))

from helpers.config_loader import get_config

DATA_ROOT = Path("pjsk_api") / "data"
SUBDIR = "player_frame"
PREFIX = f"{SUBDIR}/"


def reset_filesystem() -> None:
    if not DATA_ROOT.exists():
        print(f"no data dir at {DATA_ROOT.resolve()}")
        return

    for region_dir in sorted(p for p in DATA_ROOT.iterdir() if p.is_dir()):
        region = region_dir.name

        for base in ("assets", ".bundle_tmp"):
            path = region_dir / base / SUBDIR
            if path.exists():
                shutil.rmtree(path, ignore_errors=True)
                print(f"[{region}] removed {base}/{SUBDIR}")

        hashes_path = region_dir / ".bundlehashes.json"
        if hashes_path.exists():
            try:
                hashes = json.loads(hashes_path.read_text("utf8"))
            except (json.JSONDecodeError, OSError):
                hashes = {}
            removed = [k for k in hashes if k.startswith(PREFIX)]
            for k in removed:
                del hashes[k]
            if removed:
                hashes_path.write_text(json.dumps(hashes, indent=4), "utf8")
            print(f"[{region}] dropped {len(removed)} .bundlehashes.json entries")


async def reset_db() -> None:
    import asyncpg

    cfg = get_config().psql
    try:
        conn = await asyncpg.connect(
            host=cfg.host,
            user=cfg.user,
            database=cfg.database,
            password=cfg.password,
            port=cfg.port,
            ssl="disable",
        )
    except (OSError, asyncpg.PostgresError) as e:
        print(f"\nDB: could not connect ({e}); skipped s3_sync_hashes_v2 cleanup.")
        print("    re-uploads to S3/R2 won't trigger until those rows are cleared.")
        return
    try:
        result = await conn.execute(
            "DELETE FROM s3_sync_hashes_v2 WHERE bundle_name LIKE $1", f"{PREFIX}%"
        )
        print(f"\nDB: cleared s3_sync_hashes_v2 rows -> {result}")
    except asyncpg.UndefinedTableError:
        print("\nDB: s3_sync_hashes_v2 doesn't exist yet; nothing to clear.")
    finally:
        await conn.close()


def main() -> None:
    reset_filesystem()
    asyncio.run(reset_db())
    print(
        "\nDone. Restart sbuga-backend: on the next asset cycle the player frame "
        "bundles redownload, re-extract as full textures and re-upload."
    )


if __name__ == "__main__":
    main()
