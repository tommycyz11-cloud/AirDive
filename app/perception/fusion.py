"""Day 3 UIA + OCR 融合去重、Set-of-Mark (SoM) 标注与 Coarse-to-Fine 局部放大模块。

核心设计：
1. `fuse_elements`: 以 IoU（及强包含关系）合并 UIA 元素与 OCR 行，重叠时优先保留 UIA，
   若 UIA 缺少名称则自动用重叠 OCR 文本补全；统一生成 `[1]..[N]` 编号的 `UnifiedElement` 列表
   （全部使用虚拟桌面物理像素坐标系）。
2. `render_som_image`: 在截屏副本上绘制清晰、高对比度的 Set-of-Mark 编号框与角标，
   用于调试与多模态模型输入。
3. `render_coarse_grid` & `crop_and_zoom`: 面向无文本/纯图标区域的 Coarse-to-Fine 放大兜底，
   返回放大图及精确的零误差虚拟桌面物理坐标双向映射。
"""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Callable, List, Optional, Sequence, Tuple, Union

from PIL import Image, ImageDraw, ImageFont

from app.perception.ocr_winrt import OCRLine
from app.perception.uia_worker import UIAElement

Rect = Tuple[int, int, int, int]  # (left, top, right, bottom) 虚拟桌面物理像素

_CELL_LABEL_RE = re.compile(r"^\s*([A-Za-z]+)\s*(\d+)\s*$")


@dataclass
class UnifiedElement:
    id: int  # 1-based Set-of-Mark 编号
    name: str
    control_type: str
    rect: Rect  # (left, top, right, bottom) 虚拟桌面物理像素
    source: str  # "uia" | "uia+ocr" | "ocr"
    is_enabled: bool = True
    is_password: bool = False
    has_focus: bool = False

    @property
    def center(self) -> Tuple[int, int]:
        return ((self.rect[0] + self.rect[2]) // 2, (self.rect[1] + self.rect[3]) // 2)

    @property
    def width(self) -> int:
        return max(0, self.rect[2] - self.rect[0])

    @property
    def height(self) -> int:
        return max(0, self.rect[3] - self.rect[1])

    def to_prompt_line(self) -> str:
        flags: List[str] = []
        if not self.is_enabled:
            flags.append("disabled")
        if self.is_password:
            flags.append("password")
        if self.has_focus:
            flags.append("focused")
        flag_str = f" ({','.join(flags)})" if flags else ""
        return (
            f"[{self.id}] {self.control_type} {self.name!r} "
            f"rect={self.rect} center={self.center} src={self.source}{flag_str}"
        )


@dataclass
class ZoomCropResult:
    image: Image.Image
    crop_rect_virtual: Rect  # (left, top, right, bottom) 裁剪区在虚拟桌面的物理像素范围
    zoom: float
    scale_x: float
    scale_y: float
    to_virtual: Callable[[float, float], Tuple[int, int]]
    from_virtual: Callable[[float, float], Tuple[float, float]]


def compute_iou(a: Rect, b: Rect) -> float:
    """计算两个 (left, top, right, bottom) 矩形的 IoU。"""
    ix1 = max(a[0], b[0])
    iy1 = max(a[1], b[1])
    ix2 = min(a[2], b[2])
    iy2 = min(a[3], b[3])
    iw = max(0, ix2 - ix1)
    ih = max(0, iy2 - iy1)
    inter = iw * ih
    if inter <= 0:
        return 0.0
    area_a = max(0, a[2] - a[0]) * max(0, a[3] - a[1])
    area_b = max(0, b[2] - b[0]) * max(0, b[3] - b[1])
    union = area_a + area_b - inter
    if union <= 0:
        return 0.0
    return inter / float(union)


def _containment_ratio(inner: Rect, outer: Rect) -> float:
    """计算 inner 矩形落在 outer 矩形内部的比例（用于 OCR 小文本落在 UIA 按钮框内的匹配）。"""
    area_inner = max(0, inner[2] - inner[0]) * max(0, inner[3] - inner[1])
    if area_inner <= 0:
        return 0.0
    ix1 = max(inner[0], outer[0])
    iy1 = max(inner[1], outer[1])
    ix2 = min(inner[2], outer[2])
    iy2 = min(inner[3], outer[3])
    inter = max(0, ix2 - ix1) * max(0, iy2 - iy1)
    return inter / float(area_inner)


def _is_valid_rect(r: Rect) -> bool:
    return (r[2] - r[0]) > 1 and (r[3] - r[1]) > 1


def fuse_elements(
    uia_elements: Sequence[UIAElement],
    ocr_lines: Sequence[OCRLine],
    iou_threshold: float = 0.35,
    containment_threshold: float = 0.80,
) -> List[UnifiedElement]:
    """合并 UIA 元素与 OCR 行，基于 IoU 去重（UIA 优先并补全缺失名称），输出 [1]..[N] 编号列表。"""
    # 1. 过滤有效 UIA 元素，并对其自身做轻微同位置去重
    merged_items: List[UnifiedElement] = []
    for u in uia_elements:
        if not _is_valid_rect(u.rect):
            continue
        merged_items.append(
            UnifiedElement(
                id=0,
                name=u.name.strip(),
                control_type=u.control_type or "Unknown",
                rect=u.rect,
                source="uia",
                is_enabled=u.is_enabled,
                is_password=u.is_password,
                has_focus=u.has_focus,
            )
        )

    # 2. 将 OCR 行与已有 UIA 元素比对：
    #    - 命中 IoU >= iou_threshold 或 OCR 高度被某个非大容器 UIA 框包含时，视为同一元素（UIA 优先）
    #    - 若命中的 UIA 元素 name 为空，用 OCR 文本补全其 name，并标记 source="uia+ocr"
    for line in ocr_lines:
        if not _is_valid_rect(line.rect) or not line.text.strip():
            continue

        best_idx: Optional[int] = None
        best_score = 0.0

        ocr_area = (line.rect[2] - line.rect[0]) * (line.rect[3] - line.rect[1])

        for idx, item in enumerate(merged_items):
            if item.source not in ("uia", "uia+ocr"):
                continue
            iou = compute_iou(line.rect, item.rect)
            if iou >= iou_threshold:
                if iou > best_score:
                    best_score = iou
                    best_idx = idx
                continue

            # 若 OCR 框高度被 UIA 元素包含且 UIA 元素不是巨大顶层窗口容器（面积不超过 OCR 的 12 倍）
            item_area = item.width * item.height
            if item_area <= max(ocr_area * 12, 1):
                contain = _containment_ratio(line.rect, item.rect)
                if contain >= containment_threshold:
                    score = contain * 0.5  # 略低于直接 IoU 命中，优先选紧凑控件
                    if score > best_score:
                        best_score = score
                        best_idx = idx

        if best_idx is not None:
            target = merged_items[best_idx]
            if not target.name:
                target.name = line.text.strip()
                target.source = "uia+ocr"
        else:
            merged_items.append(
                UnifiedElement(
                    id=0,
                    name=line.text.strip(),
                    control_type="OCRText",
                    rect=line.rect,
                    source="ocr",
                    is_enabled=True,
                    is_password=False,
                    has_focus=False,
                )
            )

    # 3. 按视觉阅读顺序（从上到下、从左到右）稳定排序并分配 1-based 编号
    merged_items.sort(key=lambda e: (e.rect[1], e.rect[0], e.rect[3], e.rect[2]))
    for idx, item in enumerate(merged_items, start=1):
        item.id = idx

    return merged_items


def _load_label_font(size: int = 14) -> ImageFont.ImageFont:
    for font_name in ("arialbd.ttf", "arial.ttf", "segoeui.ttf", "msyh.ttc"):
        try:
            return ImageFont.truetype(font_name, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_som_image(
    image: Image.Image,
    elements: Sequence[UnifiedElement],
    origin_x: int = 0,
    origin_y: int = 0,
) -> Image.Image:
    """在截屏副本上绘制 Set-of-Mark (SoM) 编号框，坐标自动从虚拟桌面像素换算至图像局部坐标。"""
    canvas = image.copy().convert("RGB")
    draw = ImageDraw.Draw(canvas)
    font = _load_label_font(size=13)
    img_w, img_h = canvas.size

    palette = {
        "uia": (220, 38, 38),      # 鲜红
        "uia+ocr": (234, 88, 12),  # 亮橙
        "ocr": (37, 99, 235),      # 亮蓝
    }

    for elem in elements:
        x1 = max(0, min(img_w - 1, elem.rect[0] - origin_x))
        y1 = max(0, min(img_h - 1, elem.rect[1] - origin_y))
        x2 = max(0, min(img_w - 1, elem.rect[2] - origin_x))
        y2 = max(0, min(img_h - 1, elem.rect[3] - origin_y))
        if x2 <= x1 or y2 <= y1:
            continue

        color = palette.get(elem.source, (220, 38, 38))
        draw.rectangle([x1, y1, x2, y2], outline=color, width=2)

        label = str(elem.id)
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad_x, pad_y = 4, 2
        badge_w = tw + pad_x * 2
        badge_h = th + pad_y * 2

        bx1 = max(0, min(img_w - badge_w, x1))
        by1 = max(0, y1 - badge_h) if y1 >= badge_h else y1
        bx2 = min(img_w - 1, bx1 + badge_w)
        by2 = min(img_h - 1, by1 + badge_h)

        draw.rectangle([bx1, by1, bx2, by2], fill=color)
        draw.text((bx1 + pad_x, by1 + pad_y - bbox[1]), label, fill=(255, 255, 255), font=font)

    return canvas


def _row_index_to_letters(row_idx: int) -> str:
    """0 -> 'A', 1 -> 'B', ..., 25 -> 'Z', 26 -> 'AA'。"""
    letters = []
    n = row_idx
    while True:
        letters.append(chr(ord("A") + (n % 26)))
        n = n // 26 - 1
        if n < 0:
            break
    return "".join(reversed(letters))


def _letters_to_row_index(letters: str) -> int:
    idx = 0
    for ch in letters.upper():
        idx = idx * 26 + (ord(ch) - ord("A") + 1)
    return idx - 1


def parse_grid_cell(cell: str, cols: int = 6, rows: int = 4) -> Tuple[int, int]:
    """解析网格编号（如 'B3'）为 0-based `(row_idx, col_idx)`。"""
    m = _CELL_LABEL_RE.match(cell)
    if not m:
        raise ValueError(f"Invalid grid cell label: {cell!r}")
    row_idx = _letters_to_row_index(m.group(1))
    col_idx = int(m.group(2)) - 1
    if not (0 <= row_idx < rows and 0 <= col_idx < cols):
        raise ValueError(
            f"Grid cell {cell!r} out of bounds for {cols}x{rows} grid "
            f"(row={row_idx}, col={col_idx})"
        )
    return row_idx, col_idx


def render_coarse_grid(
    image: Image.Image,
    cols: int = 6,
    rows: int = 4,
) -> Image.Image:
    """在截屏副本上绘制 cols x rows 粗网格（A1..F4），用于无文本/纯图标区域的粗定位。"""
    if cols <= 0 or rows <= 0:
        raise ValueError("cols and rows must be positive integers")

    canvas = image.copy().convert("RGBA")
    overlay = Image.new("RGBA", canvas.size, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    font = _load_label_font(size=18)

    w, h = canvas.size
    cell_w = w / float(cols)
    cell_h = h / float(rows)

    line_color = (0, 210, 255, 190)
    badge_bg = (15, 23, 42, 185)
    text_color = (255, 255, 255, 240)

    for c in range(1, cols):
        x = int(round(c * cell_w))
        draw.line([(x, 0), (x, h)], fill=line_color, width=2)
    for r in range(1, rows):
        y = int(round(r * cell_h))
        draw.line([(0, y), (w, y)], fill=line_color, width=2)

    for r in range(rows):
        row_label = _row_index_to_letters(r)
        for c in range(cols):
            label = f"{row_label}{c + 1}"
            cx = int(round((c + 0.5) * cell_w))
            cy = int(round((r + 0.5) * cell_h))
            bbox = draw.textbbox((0, 0), label, font=font)
            tw = bbox[2] - bbox[0]
            th = bbox[3] - bbox[1]
            pad_x, pad_y = 6, 4
            bx1 = max(0, cx - (tw // 2) - pad_x)
            by1 = max(0, cy - (th // 2) - pad_y)
            bx2 = min(w - 1, bx1 + tw + pad_x * 2)
            by2 = min(h - 1, by1 + th + pad_y * 2)
            draw.rectangle([bx1, by1, bx2, by2], fill=badge_bg)
            draw.text((bx1 + pad_x, by1 + pad_y - bbox[1]), label, fill=text_color, font=font)

    return Image.alpha_composite(canvas, overlay).convert("RGB")


def crop_and_zoom(
    image: Image.Image,
    origin_x: int,
    origin_y: int,
    cell_or_center: Union[str, Tuple[int, int]],
    crop_size: int = 300,
    zoom: float = 2.5,
    cols: int = 6,
    rows: int = 4,
) -> ZoomCropResult:
    """Coarse-to-Fine 局部裁剪放大，并返回零误差虚拟桌面物理坐标映射函数。

    参数：
    - `cell_or_center`: 网格编号（如 `'B3'`）或虚拟桌面物理像素坐标 `(vx, vy)`。
    - `crop_size`: 裁剪正方形边长（物理像素），自动钳位在图像边界内。
    - `zoom`: 放大倍率（默认 2.5）。
    """
    if crop_size <= 0 or zoom <= 0:
        raise ValueError("crop_size and zoom must be positive")

    img_w, img_h = image.size
    if img_w <= 0 or img_h <= 0:
        raise ValueError("image must have non-zero dimensions")

    if isinstance(cell_or_center, str):
        row_idx, col_idx = parse_grid_cell(cell_or_center, cols=cols, rows=rows)
        local_cx = int(round((col_idx + 0.5) * (img_w / float(cols))))
        local_cy = int(round((row_idx + 0.5) * (img_h / float(rows))))
    else:
        vx, vy = cell_or_center
        local_cx = int(round(vx - origin_x))
        local_cy = int(round(vy - origin_y))

    eff_w = min(int(crop_size), img_w)
    eff_h = min(int(crop_size), img_h)

    half_w = eff_w // 2
    half_h = eff_h // 2

    local_left = max(0, min(img_w - eff_w, local_cx - half_w))
    local_top = max(0, min(img_h - eff_h, local_cy - half_h))
    local_right = local_left + eff_w
    local_bottom = local_top + eff_h

    cropped = image.crop((local_left, local_top, local_right, local_bottom))
    zoomed_w = max(1, int(round(eff_w * zoom)))
    zoomed_h = max(1, int(round(eff_h * zoom)))

    resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
    zoomed = cropped.resize((zoomed_w, zoomed_h), resample=resample)

    crop_left_v = origin_x + local_left
    crop_top_v = origin_y + local_top
    crop_right_v = origin_x + local_right
    crop_bottom_v = origin_y + local_bottom

    scale_x = zoomed_w / float(eff_w)
    scale_y = zoomed_h / float(eff_h)

    def to_virtual(zoomed_x: float, zoomed_y: float) -> Tuple[int, int]:
        vx = int(round(crop_left_v + (zoomed_x / scale_x)))
        vy = int(round(crop_top_v + (zoomed_y / scale_y)))
        return vx, vy

    def from_virtual(virtual_x: float, virtual_y: float) -> Tuple[float, float]:
        zx = (virtual_x - crop_left_v) * scale_x
        zy = (virtual_y - crop_top_v) * scale_y
        return zx, zy

    return ZoomCropResult(
        image=zoomed,
        crop_rect_virtual=(crop_left_v, crop_top_v, crop_right_v, crop_bottom_v),
        zoom=zoom,
        scale_x=scale_x,
        scale_y=scale_y,
        to_virtual=to_virtual,
        from_virtual=from_virtual,
    )
