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

    def to_prompt_line(self, screen_rect: Optional[Rect] = None) -> str:
        """极简压缩格式（省 ~75% 文本 Token，可选附带 2 字空间方位角杜绝桌面图标与任务栏图标混淆）。"""
        short_name = self.name.replace("\n", " ").strip()[:28]
        flags: List[str] = []
        if not self.is_enabled:
            flags.append("dis")
        if self.is_password:
            flags.append("pwd")
        if self.has_focus:
            flags.append("foc")
        fstr = f"({','.join(flags)})" if flags else ""

        loc = ""
        if screen_rect is not None:
            sx, sy, sw, sh = screen_rect
            cx, cy = self.center
            rx = max(0, min(1000, int(round(((cx - sx) / float(max(1, sw))) * 1000))))
            ry = max(0, min(1000, int(round(((cy - sy) / float(max(1, sh))) * 1000))))
            loc = f"@{rx},{ry}"

        if self.source == "ocr":
            return f"[{self.id}]{short_name}{loc}{fstr}"
        short_ct = {
            "Button": "Btn",
            "TaskbarButton": "Taskbar",
            "Edit": "Edt",
            "MenuItem": "Menu",
            "TabItem": "Tab",
            "ListItem": "Item",
            "ComboBox": "Cmb",
            "CheckBox": "Chk",
            "Hyperlink": "Lnk",
        }.get(self.control_type, self.control_type[:4])
        return f"[{self.id}]{short_ct}:{short_name}{loc}{fstr}"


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


_INTERACTIVE_UIA_TYPES = {
    "Button",
    "TaskbarButton",
    "Edit",
    "MenuItem",
    "TabItem",
    "ListItem",
    "TreeItem",
    "ComboBox",
    "CheckBox",
    "RadioButton",
    "Hyperlink",
    "SplitButton",
    "Slider",
    "Spinner",
    "DataItem",
    "HeaderItem",
}


def fuse_elements(
    uia_elements: Sequence[UIAElement],
    ocr_lines: Sequence[OCRLine],
    iou_threshold: float = 0.35,
    containment_threshold: float = 0.80,
    max_elements: int = 0,
    priority_rect: Optional[Rect] = None,
) -> List[UnifiedElement]:
    """合并 UIA 元素与 OCR 行，基于 IoU 去重（优先保留可交互 UIA 按钮/输入框并补全缺失名称），输出 [1]..[N] 编号列表。

    若设置 max_elements > 0 且超出上限，先按“可交互性 + 位于前景窗口内 + 有名称”精选 Top-N 后再统一排序编号，
    保证图上编号 [1..N] 与发送给模型的元素列表 100% 一一对应，绝不出现“图上有号表里无号”。
    """
    # 1. 过滤掉大容器噪声（Window/Pane/Group/TitleBar/ScrollBar），只保留可点击交互控件（如 ≡ 打开导航、🔍 搜索、□ 最大化、输入框）
    merged_items: List[UnifiedElement] = []
    for u in uia_elements:
        if not _is_valid_rect(u.rect):
            continue
        w = u.rect[2] - u.rect[0]
        h = u.rect[3] - u.rect[1]
        if w > 900 and h > 500:
            continue
        ct = u.control_type or "Unknown"
        if ct not in _INTERACTIVE_UIA_TYPES:
            continue
        if not u.is_enabled:
            continue
        # 剔除过大且无名称的空白占位框
        if not u.name.strip() and (w > 220 or h > 120):
            continue
        merged_items.append(
            UnifiedElement(
                id=0,
                name=u.name.strip(),
                control_type=ct,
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

    # 3. 若超出上限，先精选高价值元素（UIA 交互控件与前景窗口内元素优先，同时为任务栏应用图标预留配额，绝不淘汰任务栏按钮）
    if max_elements > 0 and len(merged_items) > max_elements:
        pr = priority_rect
        has_pr = pr is not None and (pr[2] - pr[0]) > 40 and (pr[3] - pr[1]) > 40

        tb_items = [it for it in merged_items if it.control_type == "TaskbarButton"]
        non_tb_items = [it for it in merged_items if it.control_type != "TaskbarButton"]
        tb_quota = min(len(tb_items), max(8, min(16, max_elements // 3)))
        tb_items.sort(key=lambda e: (e.rect[0], e.rect[1]))
        kept_tb = tb_items[:tb_quota]
        rem_slots = max(0, max_elements - len(kept_tb))

        def _item_priority(item: UnifiedElement) -> Tuple[int, int, int, int, int]:
            in_fg = 0
            if has_pr and pr is not None:
                cx, cy = item.center
                if pr[0] <= cx <= pr[2] and pr[1] <= cy <= pr[3]:
                    in_fg = 1
            is_uia = 1 if item.source in ("uia", "uia+ocr") else 0
            has_name = 1 if item.name else 0
            # 按优先级倒序选 Top-N，同级保持从上到下阅读顺序
            return (-in_fg, -is_uia, -has_name, item.rect[1], item.rect[0])

        non_tb_items.sort(key=_item_priority)
        merged_items = non_tb_items[:rem_slots] + kept_tb

    # 4. 按视觉阅读顺序（从上到下、从左到右）稳定排序并分配 1-based 编号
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
    draw_ruler: bool = True,
    drawing_mode: bool = False,
    missed_click_virtual: Optional[Tuple[int, int]] = None,
    banned_clicks_virtual: Optional[Sequence[Tuple[int, int]]] = None,
    target_max_edge: Optional[int] = None,
) -> Image.Image:
    """先缩放到模型实际接收尺寸，再 1:1 像素锐利绘制 SoM 编号框 + 100~900（画图模式含 50 细格）十字参考网线 + 上步点空洋红 ✕。

    关键改进（v3.5 / v3.16）：先缩图后标注，彻底消除原图画 15px 缩放后糊成 9px 的问题；
    四边刻度与全屏锚点严格统一为 0~1000 整数坐标系（100..900）；画图模式下额外叠加 50/150/.../950 细网格，
    将画布定位格距缩小一半，大幅降低多轮作画坐标漂移。
    """
    src_w, src_h = image.size
    if target_max_edge and target_max_edge > 0 and max(src_w, src_h) > target_max_edge:
        ratio = target_max_edge / float(max(src_w, src_h))
        new_w = max(1, int(round(src_w * ratio)))
        new_h = max(1, int(round(src_h * ratio)))
        resample = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.BICUBIC)
        base = image.resize((new_w, new_h), resample=resample)
    else:
        base = image.copy()

    canvas = base.convert("RGBA")
    img_w, img_h = canvas.size
    sx = img_w / float(max(1, src_w))
    sy = img_h / float(max(1, src_h))

    # 1. 先叠一层超淡全屏 1px 100~900 半透明参考网线（500 中线微亮琥珀色；画图模式叠加 50/150/.../950 细虚线）
    if draw_ruler and img_w >= 400 and img_h >= 300:
        grid_layer = Image.new("RGBA", (img_w, img_h), (0, 0, 0, 0))
        gdraw = ImageDraw.Draw(grid_layer)
        if drawing_mode:
            sub_col = (100, 116, 139, 36)
            for k in range(50, 1000, 100):
                frac = k / 1000.0
                tx = int(round(img_w * frac))
                ty = int(round(img_h * frac))
                # 轻盈虚线：不干扰看清细笔画，同时提供精确 50 格视觉锚点
                for y_seg in range(0, img_h, 12):
                    gdraw.line([(tx, y_seg), (tx, min(img_h, y_seg + 5))], fill=sub_col, width=1)
                for x_seg in range(0, img_w, 12):
                    gdraw.line([(x_seg, ty), (min(img_w, x_seg + 5), ty)], fill=sub_col, width=1)
        for i in range(1, 10):
            frac = i / 10.0
            tx = int(round(img_w * frac))
            ty = int(round(img_h * frac))
            line_col = (245, 158, 11, 82) if i == 5 else (100, 116, 139, 58)
            gdraw.line([(tx, 0), (tx, img_h)], fill=line_col, width=1)
            gdraw.line([(0, ty), (img_w, ty)], fill=line_col, width=1)
        canvas = Image.alpha_composite(canvas, grid_layer)

    canvas_rgb = canvas.convert("RGB")
    draw = ImageDraw.Draw(canvas_rgb)
    # 1:1 最终像素空间直接绘制 14px 粗体白描边角标与 11px 锐利刻度，绝不再二次缩放变糊
    font = _load_label_font(size=14)
    ruler_font = _load_label_font(size=11)
    sub_ruler_font = _load_label_font(size=9)

    palette = {
        "uia": (220, 38, 38),      # 鲜红
        "uia+ocr": (234, 88, 12),  # 亮橙
        "ocr": (37, 99, 235),      # 亮蓝
    }

    for elem in elements:
        x1 = max(0, min(img_w - 1, int(round((elem.rect[0] - origin_x) * sx))))
        y1 = max(0, min(img_h - 1, int(round((elem.rect[1] - origin_y) * sy))))
        x2 = max(0, min(img_w - 1, int(round((elem.rect[2] - origin_x) * sx))))
        y2 = max(0, min(img_h - 1, int(round((elem.rect[3] - origin_y) * sy))))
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

        # 白色微描边让编号在深浅背景上均锐利清晰，杜绝把 [9] 看成 [8]
        draw.rectangle([bx1, by1, bx2, by2], fill=color, outline=(255, 255, 255), width=1)
        draw.text((bx1 + pad_x, by1 + pad_y - bbox[1]), label, fill=(255, 255, 255), font=font)

    # 2. 四边 100~900 高对比刻度胶囊（严格与 0~1000 坐标量纲统一）
    if draw_ruler and img_w >= 400 and img_h >= 300:
        tick_col = (250, 204, 21)
        pill_bg = (15, 23, 42)
        for i in range(1, 10):
            frac = i / 10.0
            tag = str(i * 100)
            tx = int(round(img_w * frac))
            draw.line([(tx, 0), (tx, 9)], fill=tick_col, width=2)
            draw.line([(tx, img_h - 9), (tx, img_h - 1)], fill=tick_col, width=2)
            tb = draw.textbbox((0, 0), tag, font=ruler_font)
            tw, th = tb[2] - tb[0], tb[3] - tb[1]
            rx1 = max(0, min(img_w - tw - 6, tx - (tw // 2) - 3))
            draw.rectangle([rx1, 1, rx1 + tw + 5, th + 5], fill=pill_bg)
            draw.text((rx1 + 3, 2 - tb[1]), tag, fill=tick_col, font=ruler_font)

            ty = int(round(img_h * frac))
            draw.line([(0, ty), (9, ty)], fill=tick_col, width=2)
            draw.line([(img_w - 9, ty), (img_w - 1, ty)], fill=tick_col, width=2)
            ry1 = max(0, min(img_h - th - 5, ty - (th // 2) - 2))
            draw.rectangle([1, ry1, tw + 6, ry1 + th + 4], fill=pill_bg)
            draw.text((3, ry1 + 2 - tb[1]), tag, fill=tick_col, font=ruler_font)

        # 画图模式额外在顶边与左边标注 50/150/.../950 细刻度（柔和青灰底，绝不与 100..900 主刻度混淆）
        if drawing_mode:
            sub_tick_col = (148, 163, 184)
            sub_pill_bg = (30, 41, 59)
            for k in range(50, 1000, 100):
                frac = k / 1000.0
                tag = str(k)
                tx = int(round(img_w * frac))
                draw.line([(tx, 0), (tx, 6)], fill=sub_tick_col, width=1)
                tb = draw.textbbox((0, 0), tag, font=sub_ruler_font)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                rx1 = max(0, min(img_w - tw - 4, tx - (tw // 2) - 2))
                draw.rectangle([rx1, 1, rx1 + tw + 4, th + 4], fill=sub_pill_bg)
                draw.text((rx1 + 2, 2 - tb[1]), tag, fill=(226, 232, 240), font=sub_ruler_font)

                ty = int(round(img_h * frac))
                draw.line([(0, ty), (6, ty)], fill=sub_tick_col, width=1)
                ry1 = max(0, min(img_h - th - 4, ty - (th // 2) - 2))
                draw.rectangle([1, ry1, tw + 5, ry1 + th + 3], fill=sub_pill_bg)
                draw.text((3, ry1 + 1 - tb[1]), tag, fill=(226, 232, 240), font=sub_ruler_font)

    # 3. 视觉闭环自纠：绘制“中心完全留空”的洋红空心准星环（绝不遮盖单选框/复选框/小图标本体像素！）
    if missed_click_virtual is not None:
        mx = int(round((missed_click_virtual[0] - origin_x) * sx))
        my = int(round((missed_click_virtual[1] - origin_y) * sy))
        if 0 <= mx < img_w and 0 <= my < img_h:
            r_out = 16
            r_in = 13
            r_tick = 22
            # 外圈双层白/洋红细环，中心半径 13px 内 100% 透明不遮挡
            draw.ellipse([mx - r_out, my - r_out, mx + r_out, my + r_out], outline=(255, 255, 255), width=3)
            draw.ellipse([mx - r_out, my - r_out, mx + r_out, my + r_out], outline=(236, 72, 153), width=2)
            # 四个外向短准星刻度（只画在环外，不穿越圆心）
            for (x1, y1, x2, y2) in (
                (mx, my - r_tick, mx, my - r_in),
                (mx, my + r_in, mx, my + r_tick),
                (mx - r_tick, my, mx - r_in, my),
                (mx + r_in, my, mx + r_tick, my),
            ):
                draw.line([(x1, y1), (x2, y2)], fill=(236, 72, 153), width=2)

    # 4. v3.8.2 错误禁点区可视化（红圈外叉 + BAN 角标，中心 12px 保持留空方便模型看清刚点错的是什么图标！）
    if banned_clicks_virtual:
        ban_font = _load_label_font(size=10)
        for bx_v, by_v in banned_clicks_virtual:
            bx = int(round((bx_v - origin_x) * sx))
            by = int(round((by_v - origin_y) * sy))
            if 0 <= bx < img_w and 0 <= by < img_h:
                r_ban = 18
                r_hol = 12
                draw.ellipse([bx - r_ban, by - r_ban, bx + r_ban, by + r_ban], outline=(255, 255, 255), width=4)
                draw.ellipse([bx - r_ban, by - r_ban, bx + r_ban, by + r_ban], outline=(239, 68, 68), width=3)
                # 四角外向红叉（不穿圆心）
                for (dx, dy) in ((-1, -1), (1, -1), (-1, 1), (1, 1)):
                    draw.line(
                        [(bx + dx * r_hol, by + dy * r_hol), (bx + dx * (r_ban + 5), by + dy * (r_ban + 5))],
                        fill=(239, 68, 68),
                        width=3,
                    )
                tag = "BAN"
                tb = draw.textbbox((0, 0), tag, font=ban_font)
                tw, th = tb[2] - tb[0], tb[3] - tb[1]
                tx = max(2, min(img_w - tw - 6, bx - tw // 2 - 2))
                ty = max(2, by - r_ban - th - 5)
                draw.rectangle([tx, ty, tx + tw + 4, ty + th + 3], fill=(220, 38, 38))
                draw.text((tx + 2, ty + 1 - tb[1]), tag, fill=(255, 255, 255), font=ban_font)

    return canvas_rgb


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
    """解析网格编号（如 'B3'）为 0-based `(row_idx, col_idx)`；越界或行列写反时自动转置/钳位绝不崩溃。"""
    m = _CELL_LABEL_RE.match(cell or "")
    if not m:
        return rows // 2, cols // 2
    row_idx = _letters_to_row_index(m.group(1))
    col_idx = int(m.group(2)) - 1
    if row_idx >= rows and row_idx < cols and 0 <= col_idx < rows:
        row_idx, col_idx = col_idx, row_idx
    row_idx = max(0, min(rows - 1, row_idx))
    col_idx = max(0, min(cols - 1, col_idx))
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
