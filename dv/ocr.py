"""本地 OCR（Tesseract）——把截图变成可断言的文本。

为什么需要：有些目标**没有可回读的无障碍树**（Qt 的微信、部分 Electron/自绘界面），
`snapshot` 回 0 个元素，动作回执只能给 `effect:"unverifiable"`。这时候唯一能确认
「字到底进没进去」的就是画面本身：截图 + OCR。

本机依赖（见 DEPENDENCIES.md，开源时一并说明）：
- Tesseract 5.x（实测 5.5.0），默认装在 ``C:\\Program Files\\Tesseract-OCR\\tesseract.exe``
- 语言包 ``tessdata/{eng,chi_sim,chi_tra}.traineddata``
- 覆盖顺序：``DV_TESSERACT`` 环境变量 → ``PATH`` → 常见安装路径
- ``TESSDATA_PREFIX`` 没设时用 exe 同级的 ``tessdata``

设计约束：
- **不许装假成功**：找不到 tesseract 就抛 ``provider_unavailable``，不返回空文本。
- 中文小字会掉字，OCR 只适合「包含/差异」这类宽松断言，不要拿它做精确相等。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0

_CANDIDATES: tuple[str, ...] = (
    r"C:\Program Files\Tesseract-OCR\tesseract.exe",
    r"C:\Program Files (x86)\Tesseract-OCR\tesseract.exe",
    "/usr/bin/tesseract",
    "/usr/local/bin/tesseract",
    "/opt/homebrew/bin/tesseract",
)


class OcrUnavailable(RuntimeError):
    """本机没有可用的 OCR 引擎。"""


def find_tesseract() -> str:
    """找 tesseract 可执行文件；找不到抛 OcrUnavailable（不静默降级）。"""
    for cand in (os.environ.get("DV_TESSERACT"), shutil.which("tesseract")):
        if cand and Path(cand).exists():
            return str(cand)
    for cand in _CANDIDATES:
        if Path(cand).exists():
            return cand
    raise OcrUnavailable(
        "本机没有 Tesseract OCR：装一个（Windows 默认 C:\\Program Files\\Tesseract-OCR），"
        "或用环境变量 DV_TESSERACT 指定路径。见 DEPENDENCIES.md。"
    )


def tessdata_dir(exe: str) -> str | None:
    env = os.environ.get("TESSDATA_PREFIX")
    if env and Path(env).is_dir():
        return env
    guess = Path(exe).parent / "tessdata"
    return str(guess) if guess.is_dir() else None


def languages() -> list[str]:
    """本机装了哪些语言包（用于报错时给提示）。"""
    try:
        exe = find_tesseract()
    except OcrUnavailable:
        return []
    base = tessdata_dir(exe)
    if not base:
        return []
    return sorted(p.stem for p in Path(base).glob("*.traineddata"))


def _crop(path: Path, region: list[int], out: Path) -> Path:
    try:
        from PIL import Image  # 可选依赖：只在给了 region 时需要
    except ImportError as exc:  # pragma: no cover - 环境相关
        raise OcrUnavailable("region 裁剪需要 Pillow（pip install pillow），或改用整图 OCR") from exc
    x, y, w, h = (int(v) for v in region)
    with Image.open(path) as im:
        im.crop((x, y, x + w, y + h)).save(out)
    return out


def ocr_image(
    path: str | Path,
    *,
    lang: str = "eng",
    psm: int = 6,
    region: list[int] | None = None,
    keep_crop: bool = False,
) -> dict[str, Any]:
    """对一张图跑 OCR，返回 {text, lang, psm, region, elapsed_ms, engine}。

    `region=[x,y,w,h]` 是**图像坐标**（不是屏幕坐标），先裁再识别。
    """
    src = Path(path)
    if not src.exists():
        raise FileNotFoundError(f"没有这个图：{src}")
    exe = find_tesseract()
    target = src
    if region:
        cropped = src.with_name(f"{src.stem}.crop{src.suffix}")
        target = _crop(src, region, cropped)
    env = dict(os.environ)
    data_dir = tessdata_dir(exe)
    if data_dir:
        env["TESSDATA_PREFIX"] = data_dir
    started = time.perf_counter()
    proc = subprocess.run(
        [exe, str(target), "stdout", "-l", lang, "--psm", str(psm)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        env=env, creationflags=NO_WINDOW,
    )
    elapsed = int((time.perf_counter() - started) * 1000)
    text = (proc.stdout or "").strip()
    if proc.returncode != 0 and not text:
        raise OcrUnavailable(f"tesseract 失败（rc={proc.returncode}）：{(proc.stderr or '')[:200]}")
    if region and not keep_crop:
        target.unlink(missing_ok=True)
    return {
        "text": text,
        "lang": lang,
        "psm": psm,
        "region": list(region) if region else None,
        "elapsed_ms": elapsed,
        "engine": Path(exe).name,
        "tessdata": data_dir,
    }
