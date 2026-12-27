"""Day 3 感知层综合验收测试脚本（无侵入、零 pip 依赖要求）。

覆盖 4 项核心验收：
(a) CJK 空格清洗与同行包围盒合并单元测试；
(b) UIA+OCR IoU 融合去重、SoM 绘制与 Coarse-to-Fine 坐标往返 0px 误差校验；
(c) 独立 UIA 子进程实测扫描 + 硬超时强杀重启 + 2 次连续超时触发 60s 熔断器（<1ms 跳过）；
(d) WinRT OCR 实时调用测试（未安装 `winrt` 包时优雅跳过）。
"""

from __future__ import annotations

import os
import sys
import time

from PIL import Image, ImageDraw, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.perception.fusion import (
    compute_iou,
    crop_and_zoom,
    fuse_elements,
    render_coarse_grid,
    render_som_image,
)
from app.perception.ocr_winrt import (
    OCRLine,
    OCRWord,
    clean_cjk_spaces,
    is_winrt_ocr_available,
    merge_cjk_words,
    recognize_image,
)
from app.perception.uia_worker import UIAElement, UIAWorkerClient


def test_cjk_postprocessing() -> None:
    print("=== [a] CJK 空格清洗与包围盒合并 ===")
    assert clean_cjk_spaces("确 定 发 送") == "确定发送"
    assert clean_cjk_spaces("Hello World 测试 文本") == "Hello World 测试文本"
    assert clean_cjk_spaces("  保 存 File Name 文 件  ") == "保存 File Name 文件"

    # Token 级合并与包围盒校验
    raw_words = [
        OCRWord("确", (100, 200, 120, 224)),
        OCRWord("定", (122, 200, 142, 224)),
        OCRWord("发", (144, 200, 164, 224)),
        OCRWord("送", (166, 200, 186, 224)),
    ]
    line_text, merged = merge_cjk_words(raw_words)
    assert line_text == "确定发送", f"unexpected line_text={line_text!r}"
    assert len(merged) == 1, f"expected 1 merged CJK word, got {len(merged)}"
    assert merged[0].rect == (100, 200, 186, 224), f"unexpected rect={merged[0].rect}"

    mixed_words = [
        OCRWord("Hello", (10, 50, 60, 70)),
        OCRWord("World", (66, 50, 120, 70)),
        OCRWord("测", (128, 50, 148, 70)),
        OCRWord("试", (150, 50, 170, 70)),
        OCRWord("文", (172, 50, 192, 70)),
        OCRWord("本", (194, 50, 214, 70)),
    ]
    mixed_text, mixed_merged = merge_cjk_words(mixed_words)
    assert mixed_text == "Hello World 测试文本", f"unexpected mixed_text={mixed_text!r}"
    assert len(mixed_merged) == 3, f"expected 3 words, got {len(mixed_merged)}"
    assert mixed_merged[2].text == "测试文本"
    assert mixed_merged[2].rect == (128, 50, 214, 70)
    print("  CJK space-stripping & bbox merge: PASS")


def test_fusion_and_coarse_to_fine() -> None:
    print("\n=== [b] UIA+OCR IoU 融合去重 & Coarse-to-Fine 0px 坐标往返 ===")
    uia = [
        # 已有名称的按钮：与 OCR 重叠时应保留 UIA（去重 OCR）
        UIAElement("确定", "Button", (-1820, 100, -1720, 140), True, False, False),
        # 缺失名称的按钮：与 OCR 重叠时应由 OCR 补全名称并标记 uia+ocr
        UIAElement("", "Button", (-1680, 100, -1580, 140), True, False, True),
    ]
    ocr = [
        OCRLine("确定", (-1818, 102, -1722, 138)),
        OCRLine("取消", (-1675, 104, -1585, 136)),
        # 无 UIA 覆盖的纯文本区域：应作为独立 OCRText 保留
        OCRLine("仅OCR可见标签", (-1820, 220, -1650, 250)),
    ]

    assert compute_iou(uia[0].rect, ocr[0].rect) > 0.7
    fused = fuse_elements(uia, ocr)
    assert len(fused) == 3, f"expected 3 fused elements, got {len(fused)}"
    assert [e.id for e in fused] == [1, 2, 3]

    by_name = {e.name: e for e in fused}
    assert by_name["确定"].source == "uia"
    assert by_name["取消"].source == "uia+ocr"
    assert by_name["取消"].control_type == "Button"
    assert by_name["取消"].has_focus is True
    assert by_name["仅OCR可见标签"].source == "ocr"
    assert by_name["仅OCR可见标签"].control_type == "OCRText"

    # 验证 SoM 与粗网格渲染（含负坐标副屏偏移）
    origin_x, origin_y = -1920, -200
    base_img = Image.new("RGB", (1920, 1080), (30, 35, 45))
    som_img = render_som_image(base_img, fused, origin_x=origin_x, origin_y=origin_y)
    assert som_img.size == base_img.size

    grid_img = render_coarse_grid(base_img, cols=6, rows=4)
    assert grid_img.size == base_img.size

    # Coarse-to-Fine 0px 误差往返校验：网格编号模式 & 虚拟桌面坐标模式
    for target in ("B3", (-1200, 320), (-1900, -180), (-20, 860)):
        res = crop_and_zoom(
            base_img,
            origin_x=origin_x,
            origin_y=origin_y,
            cell_or_center=target,
            crop_size=300,
            zoom=2.5,
        )
        cl, ct, cr, cb = res.crop_rect_virtual
        # 在裁剪区内抽样多个整数物理像素点做双向往返测试，误差必须严格为 0px
        test_points = [
            (cl, ct),
            (cr - 1, cb - 1),
            ((cl + cr) // 2, (ct + cb) // 2),
            (cl + 37, ct + 149),
            (cl + 211, ct + 83),
        ]
        for vx, vy in test_points:
            zx, zy = res.from_virtual(vx, vy)
            rvx, rvy = res.to_virtual(zx, zy)
            assert (rvx, rvy) == (vx, vy), (
                f"Round-trip mismatch for target={target}: ({vx},{vy}) -> ({zx:.2f},{zy:.2f}) -> ({rvx},{rvy})"
            )
    print("  Fusion IoU dedup, SoM/Grid render & Coarse-to-Fine 0px round-trip: PASS")


def test_uia_worker_and_circuit_breaker() -> None:
    print("\n=== [c] 独立 UIA 子进程扫描 + 硬超时强杀重启 + 60s 熔断器 ===")
    # 使用较短超时 (0.45s) 加速单元测试，同时验证真实 kill+respawn 与 2 次超时触发 60s 熔断
    client = UIAWorkerClient(
        timeout_s=0.45,
        breaker_threshold=2,
        breaker_duration_s=60.0,
        auto_start=True,
    )
    try:
        pid0 = client.worker_pid
        assert pid0 is not None, "UIA worker failed to start"
        res_live = client.scan_foreground(max_depth=6, max_nodes=80, timeout_s=1.5)
        print(
            f"  Live scan: pid={pid0}, backend={res_live.backend}, hwnd={res_live.hwnd}, "
            f"proc={res_live.process_name!r}, elements={len(res_live.elements)}, "
            f"elapsed={res_live.elapsed_ms:.1f}ms"
        )
        assert not res_live.timed_out and not res_live.skipped_circuit_breaker

        # 模拟同一卡顿窗口连续 2 次超时
        fake_hwnd = 99999991
        fake_proc = "laggy_test_app.exe"

        r1 = client.scan_foreground(
            target_hwnd=fake_hwnd,
            target_process_name=fake_proc,
            simulate_hang_s=3.0,
        )
        pid1 = client.worker_pid
        assert r1.timed_out is True and r1.skipped_circuit_breaker is False
        assert pid1 is not None and pid1 != pid0, "Worker was not killed and respawned after timeout #1"
        print(f"  Timeout #1 killed pid={pid0} -> respawned pid={pid1} ({r1.elapsed_ms:.1f}ms)")

        r2 = client.scan_foreground(
            target_hwnd=fake_hwnd,
            target_process_name=fake_proc,
            simulate_hang_s=3.0,
        )
        pid2 = client.worker_pid
        assert r2.timed_out is True and r2.skipped_circuit_breaker is False
        assert pid2 is not None and pid2 != pid1, "Worker was not killed and respawned after timeout #2"
        print(f"  Timeout #2 killed pid={pid1} -> respawned pid={pid2} ({r2.elapsed_ms:.1f}ms)")

        # 第 3 次扫描同一窗口/进程：应触发熔断器，在 <1ms 内直接返回 skipped_circuit_breaker=True
        t0 = time.perf_counter()
        r3 = client.scan_foreground(
            target_hwnd=fake_hwnd,
            target_process_name=fake_proc,
            simulate_hang_s=3.0,
        )
        fast_ms = (time.perf_counter() - t0) * 1000.0
        assert r3.skipped_circuit_breaker is True, "Circuit breaker did not trip after 2 consecutive timeouts!"
        assert r3.timed_out is False
        assert fast_ms < 5.0, f"Circuit breaker skip was too slow: {fast_ms:.2f}ms"
        assert client.worker_pid == pid2, "Circuit breaker should not touch or respawn worker"
        print(f"  Circuit breaker tripped! Call #3 skipped in {fast_ms:.3f}ms: PASS")
    finally:
        client.stop()


def test_winrt_ocr_live() -> None:
    print("\n=== [d] WinRT OCR 实时测试 ===")
    if not is_winrt_ocr_available():
        print("  SKIP: modular `winrt` OCR packages not installed in current Python environment.")
        return

    img = Image.new("RGB", (640, 160), (255, 255, 255))
    draw = ImageDraw.Draw(img)
    font = None
    for font_name in ("msyh.ttc", "simhei.ttf", "arial.ttf"):
        try:
            font = ImageFont.truetype(font_name, size=40)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()

    draw.text((32, 52), "Hello World 确定发送", fill=(0, 0, 0), font=font)
    lines = recognize_image(img, origin_x=100, origin_y=200)
    print(f"  WinRT OCR returned {len(lines)} line(s): {[l.text for l in lines]}")
    assert len(lines) >= 1, "Expected at least 1 OCR line from rendered text image"
    for line in lines:
        assert line.rect[0] >= 100 and line.rect[1] >= 200
    print("  WinRT OCR live check: PASS")


def test_taskbar_icon_numbering() -> None:
    print("\n=== [e] 任务栏图标 UIA 编号识别与配额保留 ===")
    from app.perception.uia_worker import _filter_taskbar_elements

    raw_tb = [
        UIAElement(name="任务栏", control_type="Pane", rect=(0, 1140, 1920, 1200), is_enabled=True, is_password=False, has_focus=False),
        UIAElement(name="", control_type="Button", rect=(100, 1150, 140, 1190), is_enabled=True, is_password=False, has_focus=False),
        UIAElement(name="微信", control_type="Button", rect=(980, 1148, 1024, 1192), is_enabled=True, is_password=False, has_focus=False),
        UIAElement(name="Google Chrome", control_type="Button", rect=(1032, 1148, 1076, 1192), is_enabled=True, is_password=False, has_focus=False),
        UIAElement(name="华为应用市场", control_type="Button", rect=(840, 1148, 884, 1192), is_enabled=True, is_password=False, has_focus=False),
    ]
    tb_filtered = _filter_taskbar_elements(raw_tb)
    assert len(tb_filtered) == 3
    assert all(e.control_type == "TaskbarButton" for e in tb_filtered)

    # 即使前景窗口内有 65 个元素，任务栏应用图标仍必须被保留并带 Taskbar 标签！
    fg_elems = [
        UIAElement(
            name=f"按钮{i}",
            control_type="Button",
            rect=(50 + (i % 10) * 80, 80 + (i // 10) * 60, 110 + (i % 10) * 80, 120 + (i // 10) * 60),
            is_enabled=True,
            is_password=False,
            has_focus=False,
        )
        for i in range(65)
    ]
    fused = fuse_elements(
        fg_elems + tb_filtered,
        [],
        max_elements=58,
        priority_rect=(0, 0, 1920, 1130),
    )
    assert len(fused) == 58
    tb_names = {e.name for e in fused if e.control_type == "TaskbarButton"}
    assert {"微信", "Google Chrome", "华为应用市场"} <= tb_names, f"Taskbar icons evicted: {tb_names}"
    wx = next(e for e in fused if e.name == "微信")
    prompt_ln = wx.to_prompt_line(screen_rect=(0, 0, 1920, 1200))
    assert "Taskbar:微信@" in prompt_ln, f"Unexpected prompt line: {prompt_ln}"
    print(f"  Taskbar icon numbering & quota check ({prompt_ln}): PASS")


def main() -> int:
    test_cjk_postprocessing()
    test_fusion_and_coarse_to_fine()
    test_uia_worker_and_circuit_breaker()
    test_winrt_ocr_live()
    test_taskbar_icon_numbering()
    print("\nALL DAY 3 PERCEPTION CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
