"""用法：python ops/migrate_stickers.py <旧 MaiBot 的 data 目录> <新 ling_core 数据目录>。"""
import argparse
import json
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path


def migrate(old_data: Path, new_data: Path):
    own = json.loads((old_data / "ling_own_stickers.json").read_text("utf-8"))
    files = {p.stem: p for p in (old_data / "emoji").iterdir() if p.is_file()}
    folder = new_data.resolve() / "stickers"
    folder.mkdir(parents=True, exist_ok=True)
    imported = skipped = missing = 0
    with closing(sqlite3.connect((old_data / "MaiBot.db").resolve().as_uri() + "?mode=ro", uri=True)) as old, \
            closing(sqlite3.connect(new_data / "stickers.sqlite3")) as new:
        new.execute('''CREATE TABLE IF NOT EXISTS stickers (hash TEXT PRIMARY KEY, path TEXT, description TEXT,
                       own INTEGER, banned INTEGER, used INTEGER, last_used REAL, added REAL)''')
        rows = old.execute('''SELECT image_hash,description,query_count,last_used_time FROM images
                              WHERE image_type='EMOJI' AND is_banned=0''')
        for hash, description, used, last_used in rows:
            if new.execute("SELECT 1 FROM stickers WHERE hash=?", (hash,)).fetchone():
                skipped += 1
                continue
            if hash not in files:
                missing += 1
                continue
            src = files[hash]
            dest = folder / src.name
            shutil.copy2(src, dest)
            with new:
                new.execute(
                    "INSERT INTO stickers (hash, path, description, own, banned, used, last_used, added) VALUES (?,?,?,?,0,?,?,?)",
                    (hash, str(dest), description, hash in own, used, last_used, src.stat().st_mtime),
                )
            imported += 1
    return {"imported": imported, "existing": skipped, "missing_file": missing}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old_data", type=Path)
    parser.add_argument("new_data", type=Path)
    args = parser.parse_args()
    print(json.dumps(migrate(args.old_data, args.new_data), ensure_ascii=False))
