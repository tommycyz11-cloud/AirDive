"""Day 3 WinRT 本地 OCR 引擎 + 强制 CJK 空格清洗与包围盒合并模块。

核心设计：
1. 使用官方模块化 `winrt.windows.media.ocr` + `winrt.windows.graphics.imaging` +
   `winrt.windows.storage.streams`（严禁使用已归档的 `winsdk`），通过安全 asyncio 辅助器
   兼容同步上下文与已有事件循环上下文。
2. 输入 `PIL.Image.Image` 与虚拟桌面物理坐标偏移 `(origin_x, origin_y)`，输出全链路统一的
   **虚拟桌面物理像素坐标系** `OCRWord` / `OCRLine` 对象。
3. 强制 CJK 后处理：WinRT OCR 会在连续中文字符之间插入空格（例如 `确 定 发 送`）。
   本模块自动合并同行相邻 CJK Token、剔除 CJK 之间的多余空格（保留英文/ASCII 词间正常空格），
   并精准合并对应的物理像素包围盒。
"""

from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
import re
from typing import Any, Coroutine, List, Optional, Sequence, Tuple, TypeVar

from PIL import Image

T = TypeVar("T")

# 覆盖常用汉字、扩展 A、兼容汉字、CJK 标点、假名与全角符号
_CJK_CHAR_CLASS = r"\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef"
_CJK_SINGLE_RE = re.compile(f"[{_CJK_CHAR_CLASS}]")
_CJK_SPACE_BETWEEN_RE = re.compile(f"(?<=[{_CJK_CHAR_CLASS}])[ \\t]+(?=[{_CJK_CHAR_CLASS}])")


@dataclass
class OCRWord:
    text: str
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom) 虚拟桌面物理像素


@dataclass
class OCRLine:
    text: str
    rect: Tuple[int, int, int, int]  # (left, top, right, bottom) 虚拟桌面物理像素
    words: List[OCRWord] = field(default_factory=list)


def is_cjk_char(ch: str) -> bool:
    """判断单个字符是否属于 CJK（中文/日文/全角标点）字符集。"""
    return bool(ch) and bool(_CJK_SINGLE_RE.match(ch))


_OCR_GARBAGE_CHARS = set("@《》“”．、\\äåéïöüîôû％亻弋")
_KEEP_SINGLE_CHARS = set("×+-><?=★✓✔✕✖")


def is_ocr_noise_line(text: str, rect: Tuple[int, int, int, int]) -> bool:
    """过滤壁纸/视频缩略图上识别出的单字乱码或高噪声伪文本（防止生成误导模型的假编号框）。"""
    t = (text or "").strip()
    if not t:
        return True
    w = rect[2] - rect[0]
    h = rect[3] - rect[1]
    if len(t) == 1:
        if t in _KEEP_SINGLE_CHARS:
            return False
        # 孤立的 '0' 或极小 1 字（如缩略图噪点 '占' 10x9px）极易误导模型点错
        if t in ("0", "o", "O", ".", ",", "'", '"', "`", "|", "_", "~") or (w <= 14 and h <= 14):
            return True
    if len(t) >= 4:
        bad = sum(1 for ch in t if ch in _OCR_GARBAGE_CHARS)
        if bad >= 2 and (bad / float(len(t))) >= 0.10:
            return True
        parts = t.split()
        if len(parts) >= 4 and sum(1 for p in parts if len(p) == 1) >= 3:
            return True
    return False


def clean_cjk_spaces(text: str) -> str:
    """清除连续 CJK 字符之间的多余空白，同时完整保留 ASCII/英文词间正常空格。

    示例：
    - '确 定 发 送' -> '确定发送'
    - 'Hello World 测试 文本' -> 'Hello World 测试文本'
    """
    if not text:
        return ""
    # 规范化多余连续空白为单空格，再精准剔除 CJK-CJK 之间的空格
    normalized = re.sub(r"[ \t]+", " ", text.strip())
    return _CJK_SPACE_BETWEEN_RE.sub("", normalized)


def _merge_rects(a: Tuple[int, int, int, int], b: Tuple[int, int, int, int]) -> Tuple[int, int, int, int]:
    return (
        min(a[0], b[0]),
        min(a[1], b[1]),
        max(a[2], b[2]),
        max(a[3], b[3]),
    )


def merge_cjk_words(words: Sequence[OCRWord]) -> Tuple[str, List[OCRWord]]:
    """合并同一行内相邻的 CJK OCRWord 并剔除多余空格，保留英文词间空格。

    返回 `(merged_line_text, merged_words)`。
    """
    cleaned_inputs: List[OCRWord] = []
    for w in words:
        t = clean_cjk_spaces(w.text)
        if t:
            cleaned_inputs.append(OCRWord(text=t, rect=w.rect))

    if not cleaned_inputs:
        return "", []

    merged: List[OCRWord] = [cleaned_inputs[0]]
    for cur in cleaned_inputs[1:]:
        prev = merged[-1]
        if is_cjk_char(prev.text[-1]) and is_cjk_char(cur.text[0]):
            merged[-1] = OCRWord(
                text=prev.text + cur.text,
                rect=_merge_rects(prev.rect, cur.rect),
            )
        else:
            merged.append(cur)

    line_text = " ".join(w.text for w in merged)
    line_text = clean_cjk_spaces(line_text)
    return line_text, merged


def is_winrt_ocr_available() -> bool:
    """检测模块化 WinRT OCR 依赖是否已在当前 Python 环境中安装。"""
    try:
        import winrt.windows.graphics.imaging  # type: ignore  # noqa: F401
        import winrt.windows.media.ocr  # type: ignore  # noqa: F401
        import winrt.windows.storage.streams  # type: ignore  # noqa: F401

        return True
    except Exception:
        return False


def _run_coro_sync(coro: Coroutine[Any, Any, T]) -> T:
    """安全运行 asyncio 协程：无事件循环时直接 asyncio.run，已有事件循环时自动切独立线程。"""
    try:
        asyncio.get_running_loop()
        has_running_loop = True
    except RuntimeError:
        has_running_loop = False

    if not has_running_loop:
        return asyncio.run(coro)

    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


async def _recognize_pil_async(
    image: Image.Image,
    origin_x: int = 0,
    origin_y: int = 0,
    language_tag: Optional[str] = None,
) -> List[OCRLine]:
    from winrt.windows.graphics.imaging import (  # type: ignore
        BitmapAlphaMode,
        BitmapPixelFormat,
        SoftwareBitmap,
    )
    from winrt.windows.media.ocr import OcrEngine  # type: ignore
    from winrt.windows.storage.streams import DataWriter  # type: ignore

    engine: Any = None
    if language_tag:
        try:
            from winrt.windows.globalization import Language  # type: ignore

            lang = Language(language_tag)
            if OcrEngine.is_language_supported(lang):
                engine = OcrEngine.try_create_from_language(lang)
        except Exception:
            engine = None

    if engine is None:
        engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        raise RuntimeError(
            "WinRT OcrEngine initialization failed: no OCR language pack available in user profile."
        )

    rgba_img = image.convert("RGBA")
    orig_w, orig_h = rgba_img.size
    if orig_w <= 0 or orig_h <= 0:
        return []

    # 保持 1.0x 原生清晰分辨率跑 WinRT OCR（仅对超 2560px 的 4K 屏做轻度缩放），
    # 确保 1080p/1200p 屏上的小号菜单项（如“文本文档”、“反馈.txt”）全部稳定出框不漏字
    scale = 1.0
    if orig_w > 2560:
        scale = 2560.0 / float(orig_w)
        rgba_img = rgba_img.resize(
            (max(1, int(round(orig_w * scale))), max(1, int(round(orig_h * scale)))),
            Image.Resampling.BILINEAR,
        )
    width, height = rgba_img.size

    raw_bytes = rgba_img.tobytes()
    writer = DataWriter()
    writer.write_bytes(raw_bytes)
    ibuffer = writer.detach_buffer()

    software_bitmap = SoftwareBitmap.create_copy_from_buffer(
        ibuffer,
        BitmapPixelFormat.RGBA8,
        width,
        height,
        BitmapAlphaMode.IGNORE,
    )

    ocr_result = await engine.recognize_async(software_bitmap)
    lines: List[OCRLine] = []
    inv = 1.0 / scale

    for raw_line in ocr_result.lines:
        raw_words: List[OCRWord] = []
        for raw_word in raw_line.words:
            br = raw_word.bounding_rect
            left = int(round(origin_x + float(br.x) * inv))
            top = int(round(origin_y + float(br.y) * inv))
            right = int(round(origin_x + (float(br.x) + float(br.width)) * inv))
            bottom = int(round(origin_y + (float(br.y) + float(br.height)) * inv))
            if right <= left or bottom <= top:
                continue
            raw_words.append(OCRWord(text=str(raw_word.text), rect=(left, top, right, bottom)))

        if not raw_words:
            continue

        line_text, merged_words = merge_cjk_words(raw_words)
        if not line_text:
            continue

        line_rect = merged_words[0].rect
        for w in merged_words[1:]:
            line_rect = _merge_rects(line_rect, w.rect)

        if is_ocr_noise_line(line_text, line_rect):
            continue

        lines.append(OCRLine(text=line_text, rect=line_rect, words=merged_words))

    return lines


class WinRTOCREngine:
    """WinRT OCR 同步封装类，返回虚拟桌面物理像素坐标下的 OCRLine 列表。"""

    def __init__(self, language_tag: Optional[str] = None) -> None:
        self.language_tag = language_tag

    def recognize(
        self,
        image: Image.Image,
        origin_x: int = 0,
        origin_y: int = 0,
    ) -> List[OCRLine]:
        """对 PIL 图像执行本地 WinRT OCR，返回已做 CJK 空格清洗的 OCRLine 列表。"""
        if not is_winrt_ocr_available():
            raise RuntimeError(
                "Modular WinRT OCR packages are not installed "
                "(requires winrt-Windows.Media.Ocr, winrt-Windows.Graphics.Imaging, "
                "winrt-Windows.Storage.Streams)."
            )
        return _run_coro_sync(
            _recognize_pil_async(
                image=image,
                origin_x=origin_x,
                origin_y=origin_y,
                language_tag=self.language_tag,
            )
        )


def recognize_image(
    image: Image.Image,
    origin_x: int = 0,
    origin_y: int = 0,
    language_tag: Optional[str] = None,
) -> List[OCRLine]:
    """便捷函数：直接对 PIL 图像执行 WinRT OCR 并返回虚拟桌面物理坐标结果。"""
    return WinRTOCREngine(language_tag=language_tag).recognize(
        image=image,
        origin_x=origin_x,
        origin_y=origin_y,
    )
