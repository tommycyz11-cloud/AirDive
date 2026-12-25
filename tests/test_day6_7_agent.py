"""Day 6-7 端到端闭环自检（覆盖双层高危闸门、高危单次锁、15步与3次熔断、JSON解析、Settle、语义校验与Trace）。"""

from __future__ import annotations

import json
import os
import sys
import tempfile

from PIL import Image

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.agent.model_client import ModelConfig, MultimodalModelClient, parse_decision_json
from app.agent.risk_gate import evaluate_risk
from app.agent.state_machine import ActionFingerprint, TaskStateMachine
from app.agent.verifier import SemanticSnapshot, verify_action
from app.execution.win32_input import ActionResult
from app.perception.settle import compute_image_diff, compute_local_patch_diff
from app.trace.logger import StepTraceRecord, TraceLogger


def test_risk_gate() -> None:
    # 1. 模型忘记标高危，但前台是微信且按 Enter -> 必须由本地硬规则拦截！
    r1 = evaluate_risk("hotkey", model_high_risk=False, keys=["enter"], fg_process="WeChat.exe", fg_title="微信")
    assert r1.level == "RED" and r1.requires_confirm, f"WeChat Enter missed! {r1}"

    # 2. 微信内点击无文本纯图标（如纸飞机发送按钮）-> 必须由本地硬规则拦截！
    r2 = evaluate_risk("click", model_high_risk=False, target_text="", fg_process="WeChat.exe", fg_title="微信")
    assert r2.level == "RED" and r2.requires_confirm, f"WeChat textless icon missed! {r2}"

    # 3. 密码框 -> 绝对禁止自动打字
    r3 = evaluate_risk("type_text", target_is_password=True, text_to_type="secret")
    assert r3.level == "BLOCKED_PASSWORD" and r3.requires_confirm, f"Password block missed! {r3}"

    # 4. 普通安全动作 -> 放行
    r4 = evaluate_risk("click", target_text="新建标签页", fg_process="chrome.exe", fg_title="Chrome")
    assert r4.level == "GREEN" and not r4.requires_confirm, f"Safe click falsely blocked! {r4}"
    print("[1] Dual-layer risk gate (WeChat Enter / textless icon / password / green): PASS")


def test_state_machine() -> None:
    sm = TaskStateMachine(task_id="t1", max_action_steps=15, max_identical_streak=3)
    fp_send = ActionFingerprint(fg_hwnd=1001, action_type="click", target_key="el:14")

    # 第一次高危动作放行并上锁
    assert sm.check_before_dispatch(fp_send, is_high_risk=True).allowed
    sm.mark_dispatched(fp_send, is_high_risk=True)
    sm.mark_outcome("UNKNOWN")

    # 即使结果 UNKNOWN，第二次同高危动作必须被单次锁死拦截！（红线 ④）
    g2 = sm.check_before_dispatch(fp_send, is_high_risk=True)
    assert not g2.allowed and g2.code == "LOCKED_HIGH_RISK", f"High risk lock failed: {g2}"

    # 连续 3 次雷同普通动作熔断
    fp_btn = ActionFingerprint(fg_hwnd=1001, action_type="click", target_key="el:5")
    for _ in range(3):
        assert sm.check_before_dispatch(fp_btn, is_high_risk=False).allowed
        sm.mark_dispatched(fp_btn, is_high_risk=False)
        sm.mark_outcome("UNKNOWN")
    g_loop = sm.check_before_dispatch(fp_btn, is_high_risk=False)
    assert not g_loop.allowed and g_loop.code == "REPEATED_LOOP", f"Loop breaker failed: {g_loop}"

    # 步数上限（15 步）拦截与扩充
    sm2 = TaskStateMachine(task_id="t2", max_action_steps=3)
    for i in range(3):
        fp = ActionFingerprint(fg_hwnd=2000, action_type="click", target_key=f"el:{i}")
        assert sm2.check_before_dispatch(fp, is_high_risk=False).allowed
        sm2.mark_dispatched(fp, is_high_risk=False)
        sm2.mark_outcome("CONFIRMED")
    g_max = sm2.check_before_dispatch(ActionFingerprint(2000, "click", "el:99"), is_high_risk=False)
    assert not g_max.allowed and g_max.code == "MAX_STEPS_REACHED", f"Max step guard failed: {g_max}"
    sm2.extend_step_limit(5)
    assert sm2.check_before_dispatch(ActionFingerprint(2000, "click", "el:99"), is_high_risk=False).allowed
    print("[2] State machine (one-shot high-risk lock / 3x loop breaker / max steps): PASS")


def test_json_parser_and_verifier() -> None:
    raw = """```json
    {"thought":"点搜索框","intent_label":"点击搜索","action":"click","element_id":7,"is_high_risk":false,"expected_change":"焦点进入搜索框"}
    ```"""
    d = parse_decision_json(raw)
    assert not d.parse_error and d.action == "click" and d.element_id == 7

    bad = parse_decision_json("not json at all")
    assert bad.action == "fail" and bad.parse_error

    # Verifier: 送达但无语义变化 -> 必须判 UNKNOWN（绝不判失败引发盲重点击）
    img_a = Image.new("RGB", (600, 400), (30, 30, 30))
    img_b = Image.new("RGB", (600, 400), (30, 30, 30))
    snap = SemanticSnapshot(fg_hwnd=10, fg_title="记事本", fg_process="notepad.exe", visible_hwnds=frozenset({10}))
    v_unk = verify_action(
        action_type="click",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap,
        after_snap=snap,
        before_image=img_a,
        after_image=img_b,
        target_pos=(300, 200),
    )
    assert v_unk.status == "UNKNOWN" and v_unk.local_frame_diff == 0.0

    # Verifier: 窗口标题变化 -> CONFIRMED
    snap2 = SemanticSnapshot(fg_hwnd=10, fg_title="*无标题 - 记事本", fg_process="notepad.exe", visible_hwnds=frozenset({10}))
    v_ok = verify_action(
        action_type="type_text",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap,
        after_snap=snap2,
    )
    assert v_ok.status == "CONFIRMED"

    # Settle diff 计算
    img_c = Image.new("RGB", (600, 400), (200, 200, 200))
    assert compute_image_diff(img_a, img_b) == 0.0
    assert compute_image_diff(img_a, img_c) > 0.5
    assert compute_local_patch_diff(img_a, img_c, 0, 0, 300, 200) > 0.5
    print("[3] Strict JSON parser, Semantic Verifier & Settle frame diff: PASS")


def test_trace_and_settings_ui() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        logger = TraceLogger(base_dir=tmp, task_id="demo_task", save_images=True)
        img = Image.new("RGB", (64, 64), (10, 80, 160))
        p = logger.save_image(img, "s1.png")
        assert os.path.exists(p)
        logger.log_step(StepTraceRecord(task_id="demo_task", step_index=1, timestamp=1.0, state="CONFIRMED", user_goal="test", before_image=p))
        lines = open(logger.jsonl_path, encoding="utf-8").read().strip().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["state"] == "CONFIRMED"

    # 验证模型配置加载/保存与设置弹窗构造
    from PySide6.QtWidgets import QApplication
    from app.ui.settings_dialog import ModelSettingsDialog

    app = QApplication.instance() or QApplication(sys.argv)
    dlg = ModelSettingsDialog(ModelConfig(provider="kimi", model="kimi-k2.5"))
    dlg.close()
    print("[4] JSONL Trace logger & PySide6 ModelSettingsDialog smoke test: PASS")


def main() -> int:
    test_risk_gate()
    test_state_machine()
    test_json_parser_and_verifier()
    test_trace_and_settings_ui()
    print("\nALL DAY 6-7 AGENT PIPELINE CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
