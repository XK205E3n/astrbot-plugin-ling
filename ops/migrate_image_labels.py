"""用法：python ops/migrate_image_labels.py <旧 MaiBot/data> <新 ling_core 数据目录>。

只读 ling_image_labels.json 和 a-memorix/images 下的图片资产，按内容 SHA-256 对应，不读取旧向量。
"""
import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "plugins"))


def migrate(old_data: Path, new_data: Path):
    from ling_core.memory.images import ImageMemory, base_name

    labels = json.loads((old_data / "ling_image_labels.json").read_text("utf-8"))
    wanted = {item["content_hash"] for item in labels.values()}
    assets = {}
    root = old_data / "a-memorix" / "images"
    for path in root.rglob("*"):
        if path.is_file() and "vectors" not in path.relative_to(root).parts:
            hash = hashlib.sha256(path.read_bytes()).hexdigest()
            if hash in wanted:
                assets[hash] = path
    folder = new_data.resolve() / "image_memory"
    folder.mkdir(parents=True, exist_ok=True)
    store = ImageMemory(new_data / "image_memory.sqlite3")
    imported = existing = missing = 0
    try:
        for item in labels.values():
            label = base_name(item["name"])
            hash = item["content_hash"]
            if store.db.execute("SELECT 1 FROM refs WHERE hash=? AND label=?", (hash, label)).fetchone():
                existing += 1
                continue
            if hash not in assets:
                missing += 1
                continue
            src = assets[hash]
            dest = folder / (hash + src.suffix)
            shutil.copy2(src, dest)
            store.add(str(dest), label, "member", item["requester_id"], added=item["created_at"])
            imported += 1
    finally:
        store.db.close()
    return {"imported": imported, "existing": existing, "missing_file": missing}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("old_data", type=Path)
    parser.add_argument("new_data", type=Path)
    args = parser.parse_args()
    print(json.dumps(migrate(args.old_data, args.new_data), ensure_ascii=False))
