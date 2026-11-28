import json
import os

from services.quarantine import sha256_file


def handoff_file(src, cloud_root, group_slug, month, kind, name, sha):
    rel_dir = os.path.join(group_slug, month, kind)
    dest = os.path.join(cloud_root, rel_dir, name)
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    if os.path.exists(dest):
        if os.path.getsize(dest) == os.path.getsize(src) and sha256_file(dest) == sha:
            pass
        else:
            base, ext = os.path.splitext(name)
            dest = os.path.join(cloud_root, rel_dir, f"{base}.{sha[:8]}{ext}")
    if not os.path.exists(dest):
        import shutil
        shutil.copy2(src, dest)
    if sha256_file(dest) != sha:
        raise RuntimeError("云同步目录校验失败")
    sidecar = dest + ".wcinsight.json"
    with open(sidecar, "w", encoding="utf-8") as f:
        json.dump({"sha256": sha, "source": src, "handed_off_at": __import__("time").time()}, f, ensure_ascii=False)
    with open(dest + ".ok", "w", encoding="utf-8") as f:
        f.write(sha)
    return dest
