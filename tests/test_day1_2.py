"""Day 1-2 底层底座本机无侵入验收脚本（不抢鼠标、不干扰用户当前工作）。"""

from __future__ import annotations

import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.core.dpi import (
    enable_per_monitor_dpi_v2,
    enum_monitors,
    get_virtual_screen,
    physical_to_normalized_virtual,
)
from app.execution.safety_hook_worker import SafetyGuardClient
from app.execution.win32_input import (
    get_cursor_pos,
    get_root_window_at,
    is_window_elevated,
    release_all_modifiers,
)
from app.perception.capture import ScreenCapturer, check_sensitive_windows, enum_visible_windows


def main() -> int:
    print("=== [1] Per-Monitor DPI V2 & 多屏坐标系 ===")
    ok_dpi = enable_per_monitor_dpi_v2()
    vs = get_virtual_screen()
    mons = enum_monitors()
    print(f"DPI V2 enabled: {ok_dpi}")
    print(f"VirtualScreen (physical): left={vs.left}, top={vs.top}, width={vs.width}, height={vs.height}")
    for m in mons:
        print(
            f"  Monitor[{m.index}] {m.device}: ({m.left},{m.top})-({m.right},{m.bottom}) "
            f"{m.width}x{m.height} DPI={m.dpi_x} scale={m.scale} primary={m.is_primary}"
        )
    print(
        f"Normalized corners: TL={physical_to_normalized_virtual(vs.left, vs.top)}, "
        f"BR={physical_to_normalized_virtual(vs.right - 1, vs.bottom - 1)}"
    )

    print("\n=== [2] 抓屏引擎 & 全屏敏感窗口门禁 ===")
    wins = enum_visible_windows()
    print(f"Visible top-level windows: {len(wins)}")
    for w in wins[:5]:
        print(f"  - [{w.process_name}] {w.title[:40]} rect={w.rect}")
    sens = check_sensitive_windows()
    print(f"Sensitive window gate hits: {len(sens)}")
    for h in sens:
        print(f"  ! HIT: {h.reason} -> [{h.window.process_name}] {h.window.title}")

    cap = ScreenCapturer(monitor_index=0)
    try:
        frame, _ = cap.capture(check_sensitive=False)
        assert frame is not None
        print(
            f"Capture OK: backend={frame.backend}, size={frame.width}x{frame.height}, "
            f"origin=({frame.origin_x},{frame.origin_y}), elapsed={frame.elapsed_ms:.1f}ms"
        )
        # 校验抓图物理像素与主屏物理像素 1:1 一致
        if mons:
            assert (frame.width, frame.height) == (mons[0].width, mons[0].height), (
                f"DPI mismatch! frame=({frame.width},{frame.height}) vs mon=({mons[0].width},{mons[0].height})"
            )
            print("DPI 1:1 pixel alignment check: PASS")
    finally:
        cap.close()

    print("\n=== [3] 顶层根窗口遮挡解析 & UIPI 权限预判 ===")
    cx, cy = get_cursor_pos()
    root_hwnd = get_root_window_at(cx, cy)
    elev = is_window_elevated(root_hwnd)
    print(f"Cursor=({cx},{cy}), root_hwnd={root_hwnd}, elevated={elev}")

    print("\n=== [4] 独立纯钩子子进程 & RegisterHotKey 双保险急停 ===")
    t0 = time.perf_counter()
    guard = SafetyGuardClient(yield_px=6.0)
    st = guard.start(timeout=3.0)
    boot_ms = (time.perf_counter() - t0) * 1000.0
    print(
        f"SafetyWorker READY={st.ready} ({boot_ms:.1f}ms): "
        f"mouse_hook={st.mouse_hook}, kb_hook={st.kb_hook}, hotkey={st.hotkey}"
    )
    assert st.ready and st.mouse_hook and st.kb_hook, "Safety hook worker failed to initialize!"
    guard.arm(grace_ms=700)
    time.sleep(0.1)
    guard.disarm()
    guard.stop()
    release_all_modifiers()
    print("SafetyWorker clean shutdown & modifier release: PASS")

    print("\nALL DAY 1-2 BASE CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
