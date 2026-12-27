"""v3.9 统一 Lucide 风格矢量 SVG 图标库（零 Emoji、任意 DPI 锐利渲染 + 缓存）。"""

from __future__ import annotations

from typing import Dict, Tuple

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer

# 精简高质量 Lucide 24×24 矢量路径（1.85px 圆角线帽，完美契合 ChatGPT / Apple 极简视觉语言）
_SVG_PATHS: Dict[str, str] = {
    "mic": (
        '<rect x="9" y="2" width="6" height="12" rx="3"/>'
        '<path d="M5 10a7 7 0 0 0 14 0"/>'
        '<line x1="12" y1="17" x2="12" y2="21"/>'
        '<line x1="8" y1="21" x2="16" y2="21"/>'
    ),
    "mic_off": (
        '<line x1="2" y1="2" x2="22" y2="22"/>'
        '<path d="M18.89 13.23A7.12 7.12 0 0 0 19 12v-2"/>'
        '<path d="M5 10v2a7 7 0 0 0 12 5"/>'
        '<path d="M15 9.34V5a3 3 0 0 0-5.68-1.33"/>'
        '<path d="M9 9v3a3 3 0 0 0 5.12 2.12"/>'
        '<line x1="12" y1="19" x2="12" y2="22"/>'
        '<line x1="8" y1="22" x2="16" y2="22"/>'
    ),
    "volume_2": (
        '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/>'
        '<path d="M15.54 8.46a5 5 0 0 1 0 7.07"/>'
        '<path d="M19.07 4.93a10 10 0 0 1 0 14.14"/>'
    ),
    "volume_x": (
        '<polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5"/>'
        '<line x1="22" y1="9" x2="16" y2="15"/>'
        '<line x1="16" y1="9" x2="22" y2="15"/>'
    ),
    "settings": (
        '<circle cx="12" cy="12" r="3"/>'
        '<path d="M19.4 15a1.65 1.65 0 0 0 .33 1.82l.06.06a2 2 0 1 1-2.83 2.83l-.06-.06'
        'a1.65 1.65 0 0 0-1.82-.33 1.65 1.65 0 0 0-1 1.51V21a2 2 0 0 1-4 0v-.09'
        'A1.65 1.65 0 0 0 9 19.4a1.65 1.65 0 0 0-1.82.33l-.06.06a2 2 0 1 1-2.83-2.83l.06-.06'
        'a1.65 1.65 0 0 0 .33-1.82 1.65 1.65 0 0 0-1.51-1H3a2 2 0 0 1 0-4h.09'
        'A1.65 1.65 0 0 0 4.6 9a1.65 1.65 0 0 0-.33-1.82l-.06-.06a2 2 0 1 1 2.83-2.83l.06.06'
        'a1.65 1.65 0 0 0 1.82.33H9a1.65 1.65 0 0 0 1-1.51V3a2 2 0 0 1 4 0v.09'
        'a1.65 1.65 0 0 0 1 1.51 1.65 1.65 0 0 0 1.82-.33l.06-.06a2 2 0 1 1 2.83 2.83l-.06.06'
        'a1.65 1.65 0 0 0-.33 1.82V9a1.65 1.65 0 0 0 1.51 1H21a2 2 0 0 1 0 4h-.09'
        'a1.65 1.65 0 0 0-1.51 1z"/>'
    ),
    "x": (
        '<line x1="18" y1="6" x2="6" y2="18"/>'
        '<line x1="6" y1="6" x2="18" y2="18"/>'
    ),
    "arrow_up": (
        '<line x1="12" y1="19" x2="12" y2="5"/>'
        '<polyline points="5 12 12 5 19 12"/>'
    ),
    "pause": (
        '<rect x="6" y="4" width="4" height="16" rx="1"/>'
        '<rect x="14" y="4" width="4" height="16" rx="1"/>'
    ),
    "play": (
        '<polygon points="6 3 20 12 6 21 6 3"/>'
    ),
    "square": (
        '<rect x="5" y="5" width="14" height="14" rx="2.5"/>'
    ),
    "copy": (
        '<rect x="9" y="9" width="13" height="13" rx="2" ry="2"/>'
        '<path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>'
    ),
    "check": (
        '<polyline points="20 6 9 17 4 12"/>'
    ),
    "eye": (
        '<path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/>'
        '<circle cx="12" cy="12" r="3"/>'
    ),
    "eye_off": (
        '<path d="M17.94 17.94A10.07 10.07 0 0 1 12 20c-7 0-11-8-11-8a18.45 18.45 0 0 1 5.06-5.94"/>'
        '<path d="M9.9 4.24A9.12 9.12 0 0 1 12 4c7 0 11 8 11 8a18.5 18.5 0 0 1-2.16 3.19"/>'
        '<line x1="1" y1="1" x2="23" y2="23"/>'
    ),
    "refresh_cw": (
        '<polyline points="23 4 23 10 17 10"/>'
        '<polyline points="1 20 1 14 7 14"/>'
        '<path d="M3.51 9a9 9 0 0 1 14.85-3.36L23 10M1 14l4.64 4.36A9 9 0 0 0 20.49 15"/>'
    ),
    "sparkles": (
        '<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9L12 3z"/>'
        '<path d="M19 16l.8 2.2L22 19l-2.2.8L19 22l-.8-2.2L16 19l2.2-.8L19 16z"/>'
    ),
    "zap": (
        '<polygon points="13 2 3 14 12 14 11 22 21 10 12 10 13 2"/>'
    ),
    "plug": (
        '<path d="M12 22v-5"/>'
        '<path d="M9 8V2"/>'
        '<path d="M15 8V2"/>'
        '<path d="M18 8v5a4 4 0 0 1-4 4h-4a4 4 0 0 1-4-4V8Z"/>'
    ),
    "shield": (
        '<path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/>'
    ),
    "alert_triangle": (
        '<path d="M10.29 3.86L1.82 18a2 2 0 0 0 1.71 3h16.94a2 2 0 0 0 1.71-3L13.71 3.86a2 2 0 0 0-3.42 0z"/>'
        '<line x1="12" y1="9" x2="12" y2="13"/>'
        '<line x1="12" y1="17" x2="12.01" y2="17"/>'
    ),
    "keyboard": (
        '<rect x="2" y="4" width="20" height="16" rx="2"/>'
        '<path d="M6 8h.01M10 8h.01M14 8h.01M18 8h.01M8 12h.01M12 12h.01M16 12h.01M7 16h10"/>'
    ),
    "file_text": (
        '<path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/>'
        '<polyline points="14 2 14 8 20 8"/>'
        '<line x1="16" y1="13" x2="8" y2="13"/>'
        '<line x1="16" y1="17" x2="8" y2="17"/>'
    ),
    "sliders": (
        '<line x1="4" y1="21" x2="4" y2="14"/>'
        '<line x1="4" y1="10" x2="4" y2="3"/>'
        '<line x1="12" y1="21" x2="12" y2="12"/>'
        '<line x1="12" y1="8" x2="12" y2="3"/>'
        '<line x1="20" y1="21" x2="20" y2="16"/>'
        '<line x1="20" y1="12" x2="20" y2="3"/>'
        '<line x1="1" y1="14" x2="7" y2="14"/>'
        '<line x1="9" y1="8" x2="15" y2="8"/>'
        '<line x1="17" y1="16" x2="23" y2="16"/>'
    ),
    "message_square": (
        '<path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/>'
    ),
    "crosshair": (
        '<circle cx="12" cy="12" r="9"/>'
        '<line x1="22" y1="12" x2="18" y2="12"/>'
        '<line x1="6" y1="12" x2="2" y2="12"/>'
        '<line x1="12" y1="6" x2="12" y2="2"/>'
        '<line x1="12" y1="22" x2="12" y2="18"/>'
    ),
    "cpu": (
        '<rect x="4" y="4" width="16" height="16" rx="2"/>'
        '<rect x="9" y="9" width="6" height="6"/>'
        '<line x1="9" y1="1" x2="9" y2="4"/>'
        '<line x1="15" y1="1" x2="15" y2="4"/>'
        '<line x1="9" y1="20" x2="9" y2="23"/>'
        '<line x1="15" y1="20" x2="15" y2="23"/>'
        '<line x1="20" y1="9" x2="23" y2="9"/>'
        '<line x1="20" y1="14" x2="23" y2="14"/>'
        '<line x1="1" y1="9" x2="4" y2="9"/>'
        '<line x1="1" y1="14" x2="4" y2="14"/>'
    ),
    "loader": (
        '<line x1="12" y1="2" x2="12" y2="6"/>'
        '<line x1="12" y1="18" x2="12" y2="22"/>'
        '<line x1="4.93" y1="4.93" x2="7.76" y2="7.76"/>'
        '<line x1="16.24" y1="16.24" x2="19.07" y2="19.07"/>'
        '<line x1="2" y1="12" x2="6" y2="12"/>'
        '<line x1="18" y1="12" x2="22" y2="12"/>'
        '<line x1="4.93" y1="19.07" x2="7.76" y2="16.24"/>'
        '<line x1="16.24" y1="7.76" x2="19.07" y2="4.93"/>'
    ),
    "mouse_pointer": (
        '<path d="M4 4l7.07 17 2.51-7.39L21 11.07z"/>'
    ),
    "radio": (
        '<circle cx="12" cy="12" r="2"/>'
        '<path d="M16.24 7.76a6 6 0 0 1 0 8.49m-8.48-.01a6 6 0 0 1 0-8.49"/>'
        '<path d="M19.07 4.93a10 10 0 0 1 0 14.14m-14.14 0a10 10 0 0 1 0-14.14"/>'
    ),
    "trash_2": (
        '<polyline points="3 6 5 6 21 6"/>'
        '<path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/>'
        '<path d="M10 11v6M14 11v6"/>'
    ),
    "chevron_down": (
        '<polyline points="6 9 12 15 18 9"/>'
    ),
    "hourglass": (
        '<path d="M7 3h10M7 21h10"/>'
        '<path d="M8 3v3.5c0 2 1.8 3.6 4 5.5-2.2 1.9-4 3.5-4 5.5V21"/>'
        '<path d="M16 3v3.5c0 2-1.8 3.6-4 5.5 2.2 1.9 4 3.5 4 5.5V21"/>'
    ),
    "palette": (
        '<circle cx="13.5" cy="6.5" r=".7"/>'
        '<circle cx="17.5" cy="10.5" r=".7"/>'
        '<circle cx="8.5" cy="7.5" r=".7"/>'
        '<circle cx="6.5" cy="12.5" r=".7"/>'
        '<path d="M12 2C6.5 2 2 6.5 2 12s4.5 10 10 10c.93 0 1.5-.67 1.5-1.5 0-.39-.15-.74-.39-1.01'
        '-.23-.26-.38-.61-.38-.99 0-.83.67-1.5 1.5-1.5H16c2.76 0 5-2.24 5-5 0-4.42-4.03-8-9-8z"/>'
    ),
    "globe": (
        '<circle cx="12" cy="12" r="10"/>'
        '<line x1="2" y1="12" x2="22" y2="12"/>'
        '<path d="M12 2a15.3 15.3 0 0 1 4 10 15.3 15.3 0 0 1-4 10 15.3 15.3 0 0 1-4-10 15.3 15.3 0 0 1 4-10z"/>'
    ),
    "bar_chart_2": (
        '<line x1="18" y1="20" x2="18" y2="10"/>'
        '<line x1="12" y1="20" x2="12" y2="4"/>'
        '<line x1="6" y1="20" x2="6" y2="14"/>'
    ),
    "key": (
        '<circle cx="7.5" cy="15.5" r="4.5"/>'
        '<path d="M21 2l-9.6 9.6"/>'
        '<path d="M15.5 7.5l3 3L22 7l-3-3"/>'
    ),
    "folder_open": (
        '<path d="M2 6a2 2 0 0 1 2-2h5l2 2h9a2 2 0 0 1 2 2v1H2V6z"/>'
        '<path d="M2 9h20l-1.5 9a2 2 0 0 1-2 1.7H5.5a2 2 0 0 1-2-1.7L2 9z"/>'
    ),
    "download": (
        '<path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/>'
        '<polyline points="7 10 12 15 17 10"/>'
        '<line x1="12" y1="15" x2="12" y2="3"/>'
    ),
    "rotate_ccw": (
        '<polyline points="1 4 1 10 7 10"/>'
        '<path d="M3.51 15a9 9 0 1 0 2.13-9.36L1 10"/>'
    ),
    "search": (
        '<circle cx="11" cy="11" r="8"/>'
        '<line x1="21" y1="21" x2="16.65" y2="16.65"/>'
    ),
    "sun": (
        '<circle cx="12" cy="12" r="4"/>'
        '<path d="M12 2v2M12 20v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2 12h2M20 12h2M6.34 17.66l-1.41 1.41M19.07 4.93l-1.41 1.41"/>'
    ),
    "moon": (
        '<path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/>'
    ),
    "monitor": (
        '<rect x="2" y="3" width="20" height="14" rx="2"/>'
        '<line x1="8" y1="21" x2="16" y2="21"/>'
        '<line x1="12" y1="17" x2="12" y2="21"/>'
    ),
    "external_link": (
        '<path d="M18 13v6a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h6"/>'
        '<polyline points="15 3 21 3 21 9"/>'
        '<line x1="10" y1="14" x2="21" y2="3"/>'
    ),
    "activity": (
        '<polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/>'
    ),
    "crop": (
        '<path d="M6 2v14a2 2 0 0 0 2 2h14"/>'
        '<path d="M18 22V8a2 2 0 0 0-2-2H2"/>'
    ),
}

_PIXMAP_CACHE: Dict[Tuple[str, str, int, float], QPixmap] = {}
_PNG_URL_CACHE: Dict[Tuple[str, str, int, float], str] = {}


def get_qss_icon_url(name: str, color: str = "#111111", size: int = 12, stroke_width: float = 2.2) -> str:
    """将 Lucide SVG 光栅化为 2x 临时 PNG 并返回可直接写入 Qt QSS `url(...)` 的正斜杠路径。"""
    key = (name, color, int(size), round(float(stroke_width), 2))
    cached = _PNG_URL_CACHE.get(key)
    if cached:
        return cached
    import os
    import tempfile

    cache_dir = os.path.join(tempfile.gettempdir(), "skydive_ui_icons_v39")
    os.makedirs(cache_dir, exist_ok=True)
    safe_col = color.replace("#", "").replace(" ", "")
    fname = f"{name}_{safe_col}_{int(size)}_{int(round(stroke_width * 10))}.png"
    fpath = os.path.join(cache_dir, fname)
    if not os.path.exists(fpath):
        pm = get_pixmap(name, color=color, size=size, stroke_width=stroke_width)
        pm.save(fpath, "PNG")
    url = fpath.replace("\\", "/")
    _PNG_URL_CACHE[key] = url
    return url


def build_svg_bytes(name: str, color: str = "#111111", stroke_width: float = 1.75) -> bytes:
    inner = _SVG_PATHS.get(name) or _SVG_PATHS["cpu"]
    svg = (
        f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
        f'fill="none" stroke="{color}" stroke-width="{stroke_width}" '
        f'stroke-linecap="round" stroke-linejoin="round">{inner}</svg>'
    )
    return svg.encode("utf-8")


def get_pixmap(name: str, color: str = "#111111", size: int = 16, stroke_width: float = 1.75) -> QPixmap:
    key = (name, color, int(size), round(float(stroke_width), 2))
    cached = _PIXMAP_CACHE.get(key)
    if cached is not None:
        return cached
    dpr = 2.0
    px_sz = max(8, int(round(size * dpr)))
    pm = QPixmap(px_sz, px_sz)
    pm.fill(Qt.GlobalColor.transparent)
    renderer = QSvgRenderer(QByteArray(build_svg_bytes(name, color=color, stroke_width=stroke_width)))
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    renderer.render(p, QRectF(0, 0, px_sz, px_sz))
    p.end()
    pm.setDevicePixelRatio(dpr)
    _PIXMAP_CACHE[key] = pm
    return pm


def get_icon(name: str, color: str = "#111111", size: int = 16, stroke_width: float = 1.75) -> QIcon:
    return QIcon(get_pixmap(name, color=color, size=size, stroke_width=stroke_width))


def paint_svg_icon(
    painter: QPainter,
    name: str,
    rect: QRectF,
    color: str = "#111111",
    stroke_width: float = 1.75,
) -> None:
    renderer = QSvgRenderer(QByteArray(build_svg_bytes(name, color=color, stroke_width=stroke_width)))
    renderer.render(painter, rect)


# 全量 Emoji 清洗器（确保旧文案或底层回传文本中即使夹带 Emoji / 符号也不会泄漏到 ChatGPT 极简 UI）
_KEEP_HIGH_CHARS = set("—–·…•×÷±≤≥≠→←↑↓✓✕℃°™©®§¶")


def strip_ui_emoji(text: str) -> str:
    s = (text or "").replace("⚙️", "设置").replace("⚙", "设置")
    out_chars = []
    for ch in s:
        cp = ord(ch)
        # 跳过变体选择符与零宽连接符
        if cp in (0xFE0E, 0xFE0F, 0x200D):
            continue
        # 保留 ASCII、拉丁补充、全角/标点、CJK 统一汉字与常见排版符号
        if (
            cp < 0x2600
            or (0x3000 <= cp <= 0x303F)
            or (0x4E00 <= cp <= 0x9FFF)
            or (0x3400 <= cp <= 0x4DBF)
            or (0xFF00 <= cp <= 0xFFEF)
            or ch in _KEEP_HIGH_CHARS
        ):
            out_chars.append(ch)
    cleaned = "".join(out_chars)
    while "  " in cleaned:
        cleaned = cleaned.replace("  ", " ")
    return cleaned.strip()
