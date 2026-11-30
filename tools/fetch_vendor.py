#!/usr/bin/env python3
"""拉取并校验 vendor 里的 provider 二进制。

manifest 里写的版本与 SHA256 是基线；这个脚本只做三件事：下载、解包、校验。
校验不通过一律失败（不覆盖、不“尽量跑”）。

用法:
    python tools/fetch_vendor.py            # 缺什么拉什么，全部校验
    python tools/fetch_vendor.py --verify   # 只校验本地已有的文件
    python tools/fetch_vendor.py --manifest # 从本地已有文件重新生成 manifest（维护用）
"""
from __future__ import annotations

import hashlib
import json
import sys
import tarfile
import tempfile
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "vendor"
BIN = VENDOR / "bin"
MANIFEST = VENDOR / "manifest.json"


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_manifest() -> dict:
    with MANIFEST.open(encoding="utf-8") as fh:
        return json.load(fh)


def download(url: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    print(f"  ↓ {url}")
    req = urllib.request.Request(url, headers={"User-Agent": "desktop-verbs/0.0.1"})
    with urllib.request.urlopen(req, timeout=300) as resp, dest.open("wb") as fh:
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            fh.write(chunk)


def extract(archive: Path, member: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if archive.suffix == ".zip":
        with zipfile.ZipFile(archive) as zf:
            with zf.open(member) as src, dest.open("wb") as out:
                out.write(src.read())
    else:
        with tarfile.open(archive) as tf:
            src = tf.extractfile(member)
            if src is None:
                raise FileNotFoundError(f"{member} 不在 {archive.name} 里")
            with dest.open("wb") as out:
                out.write(src.read())


def ensure(provider: str, spec: dict, verify_only: bool) -> list[str]:
    problems: list[str] = []
    n_files = len(spec["files"])
    missing = [f for f in spec["files"] if not (BIN / provider / f["name"]).exists()]

    if missing and verify_only:
        for f in missing:
            problems.append(f"缺文件 {provider}/{f['name']}")
        return problems

    if missing:
        print(f"[{provider}] 缺 {len(missing)}/{n_files} 个文件，从 {spec['source']['kind']} 拉取")
        with tempfile.TemporaryDirectory() as tmp:
            archive = Path(tmp) / ("pkg.zip" if spec["source"]["kind"] == "zip" else "pkg.tgz")
            download(spec["source"]["url"], archive)
            for f in missing:
                extract(archive, f["member"], BIN / provider / f["name"])
                print(f"  ✓ {f['name']}")

    for f in spec["files"]:
        got = sha256(BIN / provider / f["name"])
        if got != f["sha256"]:
            problems.append(f"校验失败 {provider}/{f['name']}: 期望 {f['sha256'][:12]}… 实际 {got[:12]}…")
        else:
            print(f"  ✓ {provider}/{f['name']} sha256 匹配")
    return problems


def rebuild_manifest() -> int:
    data = load_manifest()
    for provider, spec in data["providers"].items():
        for f in spec["files"]:
            path = BIN / provider / f["name"]
            if not path.exists():
                print(f"跳过（不存在）{path}")
                continue
            f["sha256"] = sha256(path)
            f["size"] = path.stat().st_size
    MANIFEST.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    print(f"manifest 已更新：{MANIFEST}")
    return 0


def main() -> int:
    if "--manifest" in sys.argv:
        return rebuild_manifest()

    verify_only = "--verify" in sys.argv
    data = load_manifest()
    problems: list[str] = []
    for provider, spec in data["providers"].items():
        problems += ensure(provider, spec, verify_only)

    if problems:
        print("\n失败：", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        return 1
    print("\n全部 provider 校验通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
