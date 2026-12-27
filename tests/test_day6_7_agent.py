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
from app.execution.win32_input import ActionResult, EXTENDED_VKS, VK_MAP, is_popup_or_menu_window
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

    # 4. Gemini / 浏览器里提问点发送 -> 常规安全操作，不弹窗骚扰！
    r4 = evaluate_risk("click", intent_label="点击发送", target_text="发送", fg_process="chrome.exe", fg_title="Gemini - Google Chrome")
    assert r4.level == "GREEN" and not r4.requires_confirm, f"Gemini send falsely blocked! {r4}"

    # 5. 任何软件里的删除/支付/另存为覆盖文本 -> 必须全局拦截
    r5 = evaluate_risk("click", target_text="清空回收站", fg_process="explorer.exe", fg_title="回收站")
    assert r5.level == "RED" and r5.requires_confirm, f"Delete missed! {r5}"

    r6 = evaluate_risk("click", intent_label="点击另存为文本文件", target_text="另存为文本文件", fg_process="Notepad.exe", fg_title="改进方案.txt - Notepad")
    assert r6.level == "RED" and r6.requires_confirm, f"Overwrite plain text missed! {r6}"

    # 6. 右键菜单/级联子菜单窗口类名识别（防止 SetForegroundWindow 误关菜单）
    assert is_popup_or_menu_window(0, "#32768")
    assert is_popup_or_menu_window(0, "Xaml_WindowedPopupClass")
    assert is_popup_or_menu_window(0, "PopupHost")
    assert not is_popup_or_menu_window(0, "Notepad")

    # 7. 导航扩展键（Home/End/PageUp/PageDown/方向键）必须包含在 EXTENDED_VKS 中
    for k in ("home", "end", "pageup", "pagedown", "up", "down", "left", "right", "delete"):
        assert VK_MAP[k] in EXTENDED_VKS, f"Missing extended key flag for {k}"

    # 8. 默认配置应关闭高危确认弹窗与敏感门禁，且超时 <= 20s
    default_cfg = ModelConfig()
    assert default_cfg.enable_high_risk_confirm is False
    assert default_cfg.enable_sensitive_guard is False
    assert default_cfg.timeout_sec <= 20.0
    print("[1] Dual-layer risk gate + popup/extended-key/default-config checks: PASS")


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

    # 步数上限（15 步）拦截与扩充 + 插话后清空雷同计数
    sm2 = TaskStateMachine(task_id="t2", max_action_steps=3)
    for i in range(3):
        fp = ActionFingerprint(fg_hwnd=2000, action_type="click", target_key=f"el:{i}")
        assert sm2.check_before_dispatch(fp, is_high_risk=False).allowed
        sm2.mark_dispatched(fp, is_high_risk=False)
        sm2.mark_outcome("CONFIRMED")
    g_max = sm2.check_before_dispatch(ActionFingerprint(2000, "click", "el:99"), is_high_risk=False)
    assert not g_max.allowed and g_max.code == "MAX_STEPS_REACHED", f"Max step guard failed: {g_max}"
    sm2.extend_step_limit(5)
    sm2.reset_loop_counters()
    assert sm2.check_before_dispatch(ActionFingerprint(2000, "click", "el:99"), is_high_risk=False).allowed

    # 验证单实例锁与多通道插话队列（键盘+语音共用不互相覆盖）+ v3.5 Phase 2 真问答与三分类纠偏
    from app.agent.orchestrator import AgentOrchestrator
    from app.main import acquire_single_instance_lock

    orch = AgentOrchestrator(project_root=ROOT, model_config=ModelConfig())
    assert orch.inject_correction("文件名改午饭菜单", source="keyboard") == "refine"
    assert orch.inject_correction("补上第3条再发微信", source="voice") == "refine"
    merged = orch._consume_correction()
    assert "文件名改午饭菜单" in merged and "补上第3条再发微信" in merged
    # 验证 REPLACE_GOAL / UNDO / 真问答 ANSWER 路由
    assert orch.inject_correction("停止当前总结任务，改为打开 Bilibili", source="voice") == "replace_goal"
    st_rep = orch._consume_corrections()
    assert len(st_rep) == 1 and st_rep[0].steer_type == "REPLACE_GOAL" and "Bilibili" in st_rep[0].effective_text
    assert orch.inject_correction("关闭当前打开的文件夹，继续找工作周报", source="voice") == "undo"
    st_undo = orch._consume_corrections()
    assert len(st_undo) == 1 and st_undo[0].steer_type == "UNDO"
    # 模拟 ask_user 等待回答态 -> 用户回答直接走 ANSWER 唤醒任务
    orch._waiting_answer_evt.set()
    orch._pause_evt.set()
    assert orch.inject_correction("文件在D盘文档里面", source="voice") == "answered"
    assert not orch.is_waiting_for_answer and not orch.is_paused and orch._pending_user_answer == "文件在D盘文档里面"
    # 验证手动暂停恢复标志正确触发
    orch.resume(grace_ms=700)
    assert orch._manual_resumed_evt.is_set()
    assert acquire_single_instance_lock() is True
    assert acquire_single_instance_lock() is False  # 同进程第二次获取应命中 ERROR_ALREADY_EXISTS
    print("[2] State machine, 3-way steer/Q&A router & single-instance mutex: PASS")


def test_json_parser_and_verifier() -> None:
    raw = """```json
    {"thought":"点搜索框","intent_label":"点击搜索","action":"click","element_id":7,"is_high_risk":false,"expected_change":"焦点进入搜索框"}
    ```"""
    d = parse_decision_json(raw)
    assert not d.parse_error and d.action == "click" and d.element_id == 7 and len(d.batch_actions) == 1

    # 验证 v3.5 4步安全微批连招解析（click -> ctrl+a -> type_text(clear_first) -> enter）
    batch_raw = json.dumps(
        {
            "thought": "全选覆盖输入并回车",
            "actions": [
                {"action": "click", "element_id": 31, "intent_label": "点输入框"},
                {"action": "hotkey", "keys": ["ctrl", "a"], "intent_label": "全选"},
                {"action": "type_text", "text": "notepad", "clear_first": True, "intent_label": "输入命令"},
                {"action": "hotkey", "keys": ["enter"], "intent_label": "回车执行"},
                {"action": "wait", "wait_ms": 500},
            ],
        },
        ensure_ascii=False,
    )
    db = parse_decision_json(batch_raw)
    assert not db.parse_error and len(db.batch_actions) == 4
    assert db.batch_actions[2].text == "notepad" and db.batch_actions[2].clear_first is True

    # 验证 v3.5 严格单一 0~1000 整数坐标系解析（绝不猜 1..100 百分比，绝不静默钳死到 1.0！）
    d_left = parse_decision_json(json.dumps({"action": "click", "x": 50, "y": 40}))
    assert not d_left.coord_error and abs(d_left.norm_x - 0.05) < 1e-6 and abs(d_left.norm_y - 0.04) < 1e-6
    d_qq = parse_decision_json(json.dumps({"action": "double_click", "x": 24, "y": 548}))
    assert not d_qq.coord_error and abs(d_qq.norm_x - 0.024) < 1e-6 and abs(d_qq.norm_y - 0.548) < 1e-6
    d_bad1 = parse_decision_json(json.dumps({"action": "click", "x": 1500, "y": 600}))
    assert bool(d_bad1.coord_error) and d_bad1.norm_x is None
    d_bad2 = parse_decision_json(json.dumps({"action": "click", "norm_x": 70, "norm_y": 40}))
    assert bool(d_bad2.coord_error) and d_bad2.norm_x is None
    d_ok_norm = parse_decision_json(json.dumps({"action": "click", "norm_x": 0.45, "norm_y": 0.50}))
    assert not d_ok_norm.coord_error and abs(d_ok_norm.norm_x - 0.45) < 1e-6

    # 验证 v3.2 独立问答弹窗标记 is_answer_card 解析
    ans_raw = json.dumps(
        {
            "thought": "已读完三条热点",
            "action": "done",
            "message_to_user": "1. 热点A\n2. 热点B\n3. 热点C",
            "is_answer_card": True,
        },
        ensure_ascii=False,
    )
    da = parse_decision_json(ans_raw)
    assert not da.parse_error and da.action == "done" and da.is_answer_card is True

    # 验证 v3.5 精简感知元素描述 + 统一 0~1000 锚点 + Top-45 同源编号 + 先缩图后标注
    from app.perception.fusion import UnifiedElement, fuse_elements, render_som_image
    from app.perception.ocr_winrt import OCRLine

    ue_btn = UnifiedElement(id=3, name="打开导航", control_type="Button", rect=(10, 10, 80, 40), source="uia")
    ue_ocr = UnifiedElement(id=14, name="热点", control_type="OCRText", rect=(100, 100, 150, 130), source="ocr")
    ue_desk = UnifiedElement(id=13, name="Google Chrome", control_type="ListItem", rect=(20, 260, 76, 330), source="uia")
    ue_bar = UnifiedElement(id=22, name="Google Chrome", control_type="Button", rect=(1040, 1145, 1085, 1190), source="uia")
    line_btn = ue_btn.to_prompt_line()
    line_ocr = ue_ocr.to_prompt_line()
    assert line_btn == "[3]Btn:打开导航", f"unexpected compact btn line: {line_btn!r}"
    assert line_ocr == "[14]热点", f"unexpected compact ocr line: {line_ocr!r}"
    assert "@25,246" in ue_desk.to_prompt_line(screen_rect=(0, 0, 1920, 1200))
    assert "@553,972" in ue_bar.to_prompt_line(screen_rect=(0, 0, 1920, 1200))

    # Top-45 筛选后再统一分配 1..45 编号，确保图上编号与文本表 100% 一致
    many_ocr = [OCRLine(f"项{i}", (10 + (i % 10) * 180, 20 + (i // 10) * 100, 120 + (i % 10) * 180, 60 + (i // 10) * 100)) for i in range(60)]
    top45 = fuse_elements([], many_ocr, max_elements=45)
    assert len(top45) == 45 and [e.id for e in top45] == list(range(1, 46))

    # 先缩图后标注：1920x1200 -> 1152x720 一步到位，绝不二次缩放变糊
    big_img = Image.new("RGB", (1920, 1200), (24, 30, 42))
    som_1152 = render_som_image(big_img, [ue_desk, ue_bar], 0, 0, draw_ruler=True, missed_click_virtual=(960, 732), target_max_edge=1152)
    assert som_1152.size == (1152, 720), f"expected (1152, 720), got {som_1152.size}"

    # 验证 v3.5 / v3.8 按 UI 拓扑边界切分的安全微批闸门 sanitize_action_batch
    from app.agent.model_client import ModelDecision
    from app.agent.orchestrator import sanitize_action_batch, validate_action_target
    from app.perception.capture import CaptureFrame
    from app.perception.settle import is_foreground_page_loading

    # (a) 严禁 click(新建) -> click(文本文档) 盲打二级菜单
    kept1, rsn1 = sanitize_action_batch([
        ModelDecision(action="click", element_id=10, intent_label="点击新建"),
        ModelDecision(action="click", norm_x=0.68, norm_y=0.82, intent_label="点击文本文档"),
    ])
    assert len(kept1) == 1 and "click->click" in rsn1, f"Failed to block click->click: {kept1}, {rsn1}"

    # (b) 严禁 double_click(Chrome) -> type_text(网址) -> enter
    kept2, rsn2 = sanitize_action_batch([
        ModelDecision(action="double_click", element_id=13),
        ModelDecision(action="type_text", text="toutiao.com"),
        ModelDecision(action="hotkey", keys=["enter"]),
    ])
    assert len(kept2) == 1 and "double_click" in rsn2

    # (c) 严禁 right_click -> type_text('wt') 与 alt+tab -> type_text；但放行实证门控 Win+R -> type_text -> enter 与 click -> drag
    kept3, rsn3 = sanitize_action_batch([
        ModelDecision(action="right_click", norm_x=0.5, norm_y=0.5),
        ModelDecision(action="type_text", text="wt"),
    ])
    assert len(kept3) == 1 and "right_click" in rsn3

    kept_at, rsn_at = sanitize_action_batch([
        ModelDecision(action="hotkey", keys=["alt", "tab"]),
        ModelDecision(action="type_text", text="notepad"),
    ])
    assert len(kept_at) == 1 and "switch_hotkey" in rsn_at

    kept_wr, rsn_wr = sanitize_action_batch([
        ModelDecision(action="hotkey", keys=["win", "r"]),
        ModelDecision(action="type_text", text="mspaint"),
        ModelDecision(action="hotkey", keys=["enter"]),
    ])
    assert len(kept_wr) == 3 and rsn_wr == "", f"Win+R verified launch batch cut: {kept_wr}, {rsn_wr}"

    kept_cd, rsn_cd = sanitize_action_batch([
        ModelDecision(action="click", norm_x=0.52, norm_y=0.09),
        ModelDecision(action="drag", norm_x=0.02, norm_y=0.51, end_norm_x=0.02, end_norm_y=0.35),
    ])
    assert len(kept_cd) == 2 and rsn_cd == "", f"click->drag cut: {kept_cd}, {rsn_cd}"

    # (d) 完整放行同弹窗确定性 4 步/3 步/2 步编辑流（彻底终结 [09] 14 次误砍！）
    kept4, rsn4 = sanitize_action_batch([
        ModelDecision(action="click", element_id=31),
        ModelDecision(action="hotkey", keys=["ctrl", "a"]),
        ModelDecision(action="type_text", text="notepad"),
        ModelDecision(action="hotkey", keys=["enter"]),
    ])
    assert len(kept4) == 4 and rsn4 == "", f"4-step edit batch falsely cut: {kept4}, {rsn4}"

    kept5, rsn5 = sanitize_action_batch([
        ModelDecision(action="hotkey", keys=["alt", "n"]),
        ModelDecision(action="type_text", text="111.html", clear_first=True),
        ModelDecision(action="click", element_id=37),
    ])
    assert len(kept5) == 3 and rsn5 == "", f"alt+n->type->click(save) falsely cut: {kept5}, {rsn5}"

    kept6, rsn6 = sanitize_action_batch([
        ModelDecision(action="type_text", text="111.html"),
        ModelDecision(action="click", element_id=37),
    ])
    assert len(kept6) == 2 and rsn6 == ""

    kept7, rsn7 = sanitize_action_batch([
        ModelDecision(action="click", norm_x=0.4, norm_y=0.5),
        ModelDecision(action="hotkey", keys=["ctrl", "a"]),
        ModelDecision(action="hotkey", keys=["ctrl", "c"]),
    ])
    assert len(kept7) == 3 and rsn7 == ""

    # 验证 Google 原生 REST 路由与旧 /openai 地址自动迁移 + 1152/1024 配置不再被强改 1280（已删除思考/看图分开冗余字段）
    g_cfg = ModelConfig(
        provider="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3.6-flash",
        api_key="test-gemini-key",
        provider_profiles={
            "deepseek": {
                "base_url": "https://api.deepseek.com/v1",
                "model": "deepseek-flash",
                "api_key": "test-ds-key",
                "proxy_url": "",
            }
        },
    )
    g_client = MultimodalModelClient(g_cfg)
    assert g_client._is_gemini_native() is True
    assert g_client._resolve_gemini_native_url() == (
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.6-flash:generateContent"
    )
    sys_i, contents, has_img = g_client._convert_messages_to_gemini_native([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]},
    ])
    assert sys_i is not None and has_img is True and contents[0]["parts"][1]["inlineData"]["mimeType"] == "image/jpeg"

    with tempfile.TemporaryDirectory() as cfg_tmp:
        cpath = os.path.join(cfg_tmp, "cfg.json")
        # 兼容旧版含 planner_* 字段的 JSON 配置，加载时平滑忽略不报错
        with open(cpath, "w", encoding="utf-8") as cf:
            json.dump({"provider": "gemini", "model": "gemini-3.6-flash", "max_image_edge": 1024, "timeout_sec": 8.5, "planner_enabled": True, "planner_provider": "deepseek"}, cf)
        reloaded = ModelConfig.load(cpath)
        assert reloaded.max_image_edge == 1024, f"max_image_edge was overridden to {reloaded.max_image_edge}"
        assert reloaded.timeout_sec >= 15.0, f"legacy 8.5s timeout was not migrated to >=15s: {reloaded.timeout_sec}"
        assert not hasattr(reloaded, "planner_enabled")

    assert isinstance(is_foreground_page_loading(), bool)

    # 验证 v3.5 零误杀 validate_action_target + 2步乒乓循环硬熔断 + OCR乱码过滤 + 16kHz 语音原音保真
    from app.perception.ocr_winrt import is_ocr_noise_line
    from app.perception.uia_worker import find_desktop_listview_hwnd
    from app.voice.voice_session import _pcm16_to_wav_bytes

    dummy_frame = CaptureFrame(image=big_img, width=1920, height=1200, origin_x=0, origin_y=0, backend="test", timestamp=0.0, elapsed_ms=0.0)
    el_open = UnifiedElement(id=31, name="打开(O):", control_type="ComboBox", rect=(100, 1000, 400, 1030), source="uia")
    el_ok = UnifiedElement(id=32, name="确定", control_type="Button", rect=(180, 1070, 250, 1100), source="uia")
    el_search = UnifiedElement(id=8, name="在 文档资料 中搜索", control_type="Edit", rect=(1200, 120, 1500, 150), source="uia")
    el_dis = UnifiedElement(id=9, name="保存", control_type="Button", rect=(1000, 600, 1080, 635), source="uia", is_enabled=False)
    els_map = {31: el_open, 32: el_ok, 8: el_search, 9: el_dis}

    # (1) 昔日 20 次误杀场景全部 100% 放行！
    assert validate_action_target(ModelDecision(action="click", element_id=31, intent_label="更正命令并打开记事本"), els_map, dummy_frame) is None
    assert validate_action_target(ModelDecision(action="click", element_id=32, intent_label="点击确定打开记事本"), els_map, dummy_frame) is None
    assert validate_action_target(ModelDecision(action="click", element_id=8, intent_label="在搜索框中搜索“工作周报”"), els_map, dummy_frame) is None
    # (2) 真正的确定性硬错误 100% 拦截：越界编号、非法坐标、禁用控件、右下角 4px 盲区误触
    assert validate_action_target(ModelDecision(action="click", element_id=99, intent_label="点按钮"), els_map, dummy_frame) is not None
    assert validate_action_target(d_bad1, els_map, dummy_frame) is not None
    assert validate_action_target(ModelDecision(action="click", element_id=9, intent_label="点保存"), els_map, dummy_frame) is not None
    assert validate_action_target(ModelDecision(action="right_click", intent_label="右键桌面空白处"), els_map, dummy_frame, resolved_pos=(1919, 1199)) is not None
    assert validate_action_target(ModelDecision(action="click", intent_label="点击显示桌面"), els_map, dummy_frame, resolved_pos=(1919, 1199)) is None

    # (3) 跨 CONFIRMED 2步乒乓循环硬熔断（模拟 095556 开/关媒体播放器循环）
    sm_pp = TaskStateMachine(task_id="pp_test", max_action_steps=20)
    for sig in ("desk:double_click:pt12,15", "mediaplayer:click:pt54,12", "desk:double_click:pt12,15", "mediaplayer:click:pt54,12"):
        assert sm_pp.check_pingpong_cycle(sig).allowed
        sm_pp.record_pingpong_sig(sig)
        sm_pp.mark_outcome("CONFIRMED")
    pp_res = sm_pp.check_pingpong_cycle("desk:double_click:pt12,15")
    assert not pp_res.allowed and pp_res.code == "PINGPONG_CYCLE", f"Ping-pong missed: {pp_res}"

    # (4) OCR 乱码噪声过滤
    assert is_ocr_noise_line("占", (351, 444, 361, 453)) is True
    assert is_ocr_noise_line("0 以 0 座0@迅以髯《 b", (205, 195, 454, 212)) is True
    assert is_ocr_noise_line("0", (1098, 1155, 1128, 1185)) is True
    assert is_ocr_noise_line("QQ", (25, 650, 58, 672)) is False
    assert is_ocr_noise_line("热点", (780, 610, 825, 640)) is False
    assert is_ocr_noise_line("×", (1515, 336, 1529, 350)) is False

    # (5) v3.5 默认保留 16kHz 语音清晰度（彻底杜绝 TXT -> TS 清辅音失真）
    raw_16k = b"\x00\x01" * 16000  # 1 秒 16kHz PCM = 32KB
    wav_16k = _pcm16_to_wav_bytes(raw_16k, 16000)
    assert len(wav_16k) >= 32000, f"Expected 16kHz native WAV >=32KB, got {len(wav_16k)}"
    assert isinstance(find_desktop_listview_hwnd(), int)

    # (6) 验证 v3.5 benchmark_runner 识别右下角假成功与真实墙钟统计
    from eval.benchmark_runner import audit_single_trace

    with tempfile.TemporaryDirectory() as bt_tmp:
        jp = os.path.join(bt_tmp, "trace.jsonl")
        with open(jp, "w", encoding="utf-8") as bf:
            bf.write(json.dumps({"event_type": "task_start", "timestamp": 100.0, "user_goal": "点取消", "model": "gemini-3-flash-preview"}) + "\n")
            bf.write(json.dumps({"event_type": "step", "step_index": 1, "timestamp": 104.0, "state": "CONFIRMED", "action": {"type": "click", "target_pos": [1919, 1199], "intent_label": "点取消"}, "timings_ms": {"model_ms": 2000.0, "perc_parallel_ms": 200.0, "exec_ms": 100.0, "settle_ms": 300.0}}) + "\n")
            bf.write(json.dumps({"event_type": "task_done", "timestamp": 106.0, "message": "done", "model_ms": 1500.0}) + "\n")
            bf.write(json.dumps({"event_type": "task_end", "timestamp": 106.1, "ok": True, "wall_clock_ms": 6100.0}) + "\n")
        ba = audit_single_trace(bt_tmp)
        assert ba is not None and ba.completed is True and ba.reliable_completed is False
        assert any("CORNER_CLICK" in fl for fl in ba.suspicious_flags)
        assert ba.total_model_calls == 2 and ba.wall_clock_ms == 6100.0

    # 验证 UIA 子进程 ASCII 安全 JSON 序列化（彻底根除 Windows GBK '\u200e'/'\u203a' 编码崩溃）
    gbk_evil = {"name": "系统\u200e \u203a 显示", "ok": True}
    ascii_line = json.dumps(gbk_evil, ensure_ascii=True)
    ascii_line.encode("gbk")  # 绝不能抛 UnicodeEncodeError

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

    # Settle diff 计算 + Phase 2 中心内容动态基线 + 双层校验器 + 代码证据门禁 + TaskState + Visual Critic 全链路回归
    img_c = Image.new("RGB", (600, 400), (200, 200, 200))
    assert compute_image_diff(img_a, img_b) == 0.0
    assert compute_image_diff(img_a, img_c) > 0.5
    assert compute_local_patch_diff(img_a, img_c, 0, 0, 300, 200) > 0.5

    from app.agent.evidence_gate import check_pre_action_evidence
    from app.agent.steer_router import classify_mid_task_input
    from app.agent.task_state import TaskState
    from app.agent.verifier import VerificationResult, update_verified_task_state
    from app.agent.visual_critic import parse_critic_verdict
    from app.perception.settle import compute_center_content_diff
    from app.perception.uia_worker import UIAElement

    # (a) 中心内容区帧差忽略四周边框、精准捕获中心播放变化
    assert compute_center_content_diff(img_a, img_b, 0, 0, (0, 0, 600, 400)) == 0.0
    assert compute_center_content_diff(img_a, img_c, 0, 0, (0, 0, 600, 400)) > 0.5

    # (b) ActionVerifier：窗口位移 fg_rect_changed>=8px -> CONFIRMED（修复 [02] 拖 Chrome 5 次全判 UNKNOWN）
    snap_rect1 = SemanticSnapshot(fg_hwnd=55, fg_title="ChatGPT - Chrome", fg_process="chrome.exe", fg_rect=(100, 100, 900, 700))
    snap_rect2 = SemanticSnapshot(fg_hwnd=55, fg_title="ChatGPT - Chrome", fg_process="chrome.exe", fg_rect=(460, 180, 1260, 780))
    v_drag = verify_action(action_type="drag", exec_result=ActionResult(True, "DISPATCHED"), before_snap=snap_rect1, after_snap=snap_rect2)
    assert v_drag.status == "CONFIRMED" and any("fg_rect_changed" in e for e in v_drag.evidence)

    # (c) ActionVerifier：静态自绘弹窗 local_diff>=0.12 -> CONFIRMED（修复 [05] QQ 登录弹窗）
    v_modal = verify_action(
        action_type="click",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap,
        after_snap=snap,
        before_image=img_a,
        after_image=img_c,
        target_pos=(300, 200),
        baseline_motion_ratio=0.0,
        is_dynamic_screen=False,
    )
    assert v_modal.status == "CONFIRMED" and any("self_drawn_ui_changed" in e for e in v_modal.evidence)

    # (d) ActionVerifier：动态播放画面绝不把背景视频帧差误判为点击成功（修复 [16] B 站视频播放中）
    v_dyn = verify_action(
        action_type="click",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap,
        after_snap=snap,
        before_image=img_a,
        after_image=img_c,
        target_pos=(300, 200),
        baseline_motion_ratio=0.045,
        is_dynamic_screen=True,
    )
    assert v_dyn.status == "UNKNOWN" and "动态画面" in v_dyn.summary_for_model

    # (e) TaskState & GoalVerifier：仅写代码实证事实、带 TTL/逃生口的 ruled_out、REPLACE_GOAL 完整重置
    ts = TaskState(goal="打开桌面“工作周报”文档并总结三条要点")
    update_verified_task_state(
        ts,
        action_type="double_click",
        before_snap=SemanticSnapshot(fg_hwnd=1, fg_title="Program Manager", fg_process="explorer.exe"),
        after_snap=SemanticSnapshot(fg_hwnd=2, fg_title="文档资料 - 文件资源管理器", fg_process="explorer.exe"),
        ver=VerificationResult(status="CONFIRMED", evidence=["fg_hwnd_changed"]),
    )
    assert "文档资料" in ts.opened_folders and any("文档资料" in f for f in ts.verified_facts)
    ts.add_ruled_out("文档资料", "已检查内部无工作周报", turn_index=3, ttl_turns=10)
    assert ts.find_ruled_out("文档资料", current_turn=5) is not None
    assert ts.find_ruled_out("文档资料", current_turn=20) is None  # TTL 自动过期
    ts.add_ruled_out("文档资料", "已检查内部无工作周报", turn_index=5, ttl_turns=10)
    # 逃生口：用户主动要求再进文档资料时立刻解封
    assert "文档资料" in ts.unblock_if_mentioned("你再进一下文档资料找找")
    assert ts.find_ruled_out("文档资料", current_turn=6) is None

    # (f) EvidenceGate：拦下 [10] 往 Antigravity 敲贪吃蛇、[14] 重开文档资料、[14] 把 par4听力.docx 当工作周报；零误杀搜索框！
    ts_code = TaskState(goal="重新编写一个贪吃蛇小游戏代码，保存为txt后改html打开")
    eg_ide = check_pre_action_evidence(
        sub_actions=[ModelDecision(action="click", norm_x=0.2), ModelDecision(action="type_text", text="<html>snake</html>")],
        resolved_positions=[(200, 900), None],
        elements_by_id={},
        uia_elements=[],
        fg_process="Antigravity.exe",
        fg_title="OpenAI 方案寻找与评估 - Antigravity",
        task_state=ts_code,
        current_turn=1,
    )
    assert not eg_ide.allowed and eg_ide.code == "WRONG_APP_FOR_TYPING"

    # 允许往真正记事本敲代码
    eg_note = check_pre_action_evidence(
        sub_actions=[ModelDecision(action="type_text", text="<html>snake</html>")],
        resolved_positions=[None],
        elements_by_id={},
        uia_elements=[],
        fg_process="Notepad.exe",
        fg_title="111.txt - Notepad",
        task_state=ts_code,
        current_turn=2,
    )
    assert eg_note.allowed

    # 拦下坐标直击 par4听力.docx 却声称打开“工作周报”（修复 [14] S18 绕过 element_id 的幻觉！）
    el_par4 = UnifiedElement(id=11, name="par4听力.docx", control_type="ListItem", rect=(200, 620, 260, 680), source="uia")
    el_folder = UnifiedElement(id=36, name="文档资料", control_type="ListItem", rect=(110, 740, 175, 815), source="uia")
    ts_doc = TaskState(goal="打开桌面“工作周报”文档并总结三条要点")
    ts_doc.add_ruled_out("文档资料", "已关闭，无工作周报", turn_index=9)
    eg_par4 = check_pre_action_evidence(
        sub_actions=[ModelDecision(action="double_click", intent_label="双击打开桌面上的“工作周报”文档")],
        resolved_positions=[(230, 648)],
        elements_by_id={11: el_par4, 36: el_folder},
        uia_elements=[],
        fg_process="explorer.exe",
        fg_title="Program Manager",
        task_state=ts_doc,
        current_turn=18,
    )
    assert not eg_par4.allowed and eg_par4.code == "WRONG_DOCUMENT_HALLUCINATION"

    # 拦下再次双击已排除的「文档资料」
    eg_ro = check_pre_action_evidence(
        sub_actions=[ModelDecision(action="double_click", element_id=36, intent_label="打开“文档资料”文件夹")],
        resolved_positions=[(142, 780)],
        elements_by_id={11: el_par4, 36: el_folder},
        uia_elements=[],
        fg_process="explorer.exe",
        fg_title="Program Manager",
        task_state=ts_doc,
        current_turn=11,
    )
    assert not eg_ro.allowed and eg_ro.code == "RULED_OUT_TARGET"

    # 拦下无点击纯 type_text 焦点落在不可编辑 Button 上
    eg_foc = check_pre_action_evidence(
        sub_actions=[ModelDecision(action="type_text", text="hello")],
        resolved_positions=[None],
        elements_by_id={},
        uia_elements=[
            UIAElement("确定", "Button", (10, 10, 80, 40), True, False, True),
            UIAElement("取消", "Button", (90, 10, 160, 40), True, False, False),
            UIAElement("a", "Button", (1, 1, 2, 2), True, False, False),
            UIAElement("b", "Button", (1, 1, 2, 2), True, False, False),
            UIAElement("c", "Button", (1, 1, 2, 2), True, False, False),
        ],
        fg_process="Notepad.exe",
        fg_title="Notepad",
        task_state=ts_doc,
        current_turn=3,
    )
    assert not eg_foc.allowed and eg_foc.code == "NON_EDITABLE_FOCUS"

    # (g) target_not_found 动作解析 + Visual Critic 四路裁决解析 + Steer 三分类解析
    d_nf = parse_decision_json(json.dumps({"action": "target_not_found", "stage": "查找文档", "message_to_user": "桌面无工作周报"}, ensure_ascii=False))
    assert not d_nf.parse_error and d_nf.action == "target_not_found" and d_nf.claimed_stage == "查找文档"
    cv_done = parse_critic_verdict(json.dumps({"verdict": "DONE", "message": "视频正在播放中"}, ensure_ascii=False))
    assert cv_done is not None and cv_done.verdict == "DONE"
    cv_zoom = parse_critic_verdict(json.dumps({"verdict": "ZOOM", "zoom_x": 160, "zoom_y": 840}, ensure_ascii=False))
    assert cv_zoom is not None and cv_zoom.verdict == "ZOOM" and cv_zoom.zoom_x == 160
    assert classify_mid_task_input("停止当前总结任务，改为打开 Bilibili").steer_type == "REPLACE_GOAL"
    assert classify_mid_task_input("在D盘里面", waiting_for_answer=True).steer_type == "ANSWER"
    ts_doc.reset_for_new_goal("打开 Bilibili")
    assert ts_doc.goal == "打开 Bilibili" and not ts_doc.ruled_out and not ts_doc.verified_facts
    print("[3] Strict JSON parser, Phase 2 EvidenceGate, 2-Layer Verifier, TaskState & VisualCritic: PASS")


def test_trace_and_settings_ui() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        logger = TraceLogger(base_dir=tmp, task_id="demo_task", save_images=True)
        img = Image.new("RGB", (64, 64), (10, 80, 160))
        p = logger.save_image(img, "s1.png", sync=True)
        assert os.path.exists(p)
        logger.log_step(
            StepTraceRecord(
                task_id="demo_task",
                step_index=1,
                timestamp=1.0,
                state="CONFIRMED",
                user_goal="test",
                action={"type": "click", "target_pos": [32, 32], "intent_label": "测试点击"},
                before_image=p,
            )
        )
        logger.close()
        lines = open(logger.jsonl_path, encoding="utf-8").read().strip().splitlines()
        assert len(lines) == 1 and json.loads(lines[0])["state"] == "CONFIRMED"
        assert os.path.exists(os.path.join(logger.task_dir, "report.html"))
        assert os.path.exists(os.path.join(logger.task_dir, "step_01_marked.jpg"))

    # 验证模型配置加载/保存、设置弹窗、v3.1 草图光体球状态切换与关闭确认窗
    from PySide6.QtWidgets import QApplication
    from app.ui.orb_widget import CloseConfirmDialog, OrbAssistantWindow
    from app.ui.settings_dialog import ModelSettingsDialog
    from app.voice.tts_engine import NaturalTTSEngine
    from app.voice.voice_session import VoiceSessionManager

    app = QApplication.instance() or QApplication(sys.argv)
    dlg = ModelSettingsDialog(
        ModelConfig(
            provider="gemini",
            model="gemini-3.6-flash",
            api_key="dummy-g",
            provider_profiles={"deepseek": {"api_key": "dummy-d", "model": "deepseek-flash", "base_url": "https://api.deepseek.com/v1", "proxy_url": ""}},
        )
    )
    collected = dlg._collect_config()
    assert collected.provider == "gemini" and collected.model == "gemini-3.6-flash" and collected.temperature == 0.1
    assert "deepseek" in collected.provider_profiles
    dlg.close()

    orb = OrbAssistantWindow(speaker_enabled=True)
    assert orb.windowTitle() == "SkydiveDesktopFloatingBar"
    # 收起态：原右上小圆点可见，单击光球触发开关麦
    assert not orb._drawer_open
    assert not orb._btn_mini_mic.isHidden()
    mic_hits = []
    orb.mic_toggled.connect(lambda: mic_hits.append(1))
    orb._on_orb_clicked()
    assert len(mic_hits) == 1

    # 展开态：原小圆点 disappear，单击光球变为收回对话窗（不再触发开关麦）
    orb.set_drawer_open(True)
    assert orb._drawer_open
    assert orb._btn_mini_mic.isHidden()
    assert orb._act_strip.isHidden()  # 空闲时不显示暂停/急停条
    orb.set_state("acting", ai_operating=True)
    assert not orb._act_strip.isHidden()  # AI 操控电脑时自动浮现暂停/急停条
    orb._on_orb_clicked()
    assert not orb._drawer_open and len(mic_hits) == 1  # 收回对话窗且未误触开关麦

    orb.show()
    orb.set_mic_active(True)
    orb.set_audio_level(0.6)
    orb.show_action_status("acting", "🖱 点击「热点」")
    assert orb._status_pill.isVisible()
    orb.show_answer_card("📋 查询结果", "1. 第一条新闻\n2. 第二条新闻")
    assert orb._answer_card.isVisible()
    assert "第一条新闻" in orb._answer_card._body.toPlainText()
    orb.hide_answer_card()
    orb.dodge_point_virtual(10, 10)
    # v3.7.1 防僵尸球：外部 Alt+F4 / close() 拦截并发射 close_requested，只有 shutdown 置 _allow_real_close=True 才允许真正关闭
    close_hits = []
    orb.close_requested.connect(lambda: close_hits.append(1))
    orb.close()
    assert len(close_hits) == 1 and orb.isVisible()
    orb._allow_real_close = True
    orb.close()

    # 验证 v3.2 大号发光 AI 虚拟光标 + 输入徽章接口
    from app.ui.hud_overlay import MultiScreenHudManager
    from app.execution.win32_input import hover, smooth_move_mouse
    import inspect

    assert "on_cursor_frame" in inspect.signature(smooth_move_mouse).parameters
    assert "on_cursor_frame" in inspect.signature(hover).parameters
    hud = MultiScreenHudManager()
    hud.update_ai_cursor(420, 320, label="点击「热点」", kind="move")
    hud.update_ai_cursor(480, 360, label="点击「热点」", kind="click")
    hud.update_ai_cursor(480, 360, label="输入：今日头条", kind="typing")
    hud.hide_ai_cursor()
    hud.close_all()

    cdlg = CloseConfirmDialog()
    assert cdlg.skip_next_time is False
    cdlg.close()

    tts = NaturalTTSEngine()
    assert 0.38 <= tts._echo_tail_sec <= 0.65 and tts.time_since_spoke_ms() > 1e6
    tts.set_muted(True)
    assert tts.is_muted and not tts.is_speaking

    # 验证 v3.5.1 全量快捷键映射、组合键自动拆分、未知键优雅不崩、Ctrl+S 对话框等待、Ctrl+L 搜索连招、空心准星不遮中心、回声语义拦截与 voice.jsonl 落盘
    from app.agent.orchestrator import _is_dialog_trigger_hotkey, sanitize_action_batch
    from app.agent.model_client import ModelDecision
    from app.execution.win32_input import _expand_hotkey_tokens, _resolve_vk, hotkey as send_hotkey
    from app.perception.fusion import render_som_image
    from app.voice.voice_session import is_tts_self_echo

    for sym in ("+", "=", "-", "plus", "minus", "[", "]", ";", ",", ".", "/", "\\", "`", "media_play_pause", "volume_up", "f24", "numpad0", "cmd", "del"):
        assert _resolve_vk(sym) > 0, f"Failed to resolve VK for {sym}"
    assert _expand_hotkey_tokens(["ctrl++"]) == ["ctrl", "+"]
    assert _expand_hotkey_tokens(["Ctrl+Shift+S"]) == ["Ctrl", "Shift", "S"]
    assert _expand_hotkey_tokens(["Win + Up"]) == ["Win", "Up"]
    assert _expand_hotkey_tokens(["ctrl", "+"]) == ["ctrl", "+"]
    bad_hk = send_hotkey(["not_a_real_win32_key_xyz"])
    assert not bad_hk.ok and "INVALID_KEY" in bad_hk.reason

    assert _is_dialog_trigger_hotkey(["ctrl", "s"]) is True
    assert _is_dialog_trigger_hotkey(["ctrl", "shift", "s"]) is True
    kept_url, rsn_url = sanitize_action_batch([
        ModelDecision(action="hotkey", keys=["ctrl", "l"]),
        ModelDecision(action="type_text", text="上海天气"),
        ModelDecision(action="hotkey", keys=["enter"]),
    ])
    assert len(kept_url) == 3 and rsn_url == "", f"ctrl+l->type->enter cut: {kept_url}, {rsn_url}"
    kept_save, rsn_save = sanitize_action_batch([
        ModelDecision(action="type_text", text="hello"),
        ModelDecision(action="hotkey", keys=["ctrl", "s"]),
    ])
    assert len(kept_save) == 2 and rsn_save == "", f"type->ctrl+s cut: {kept_save}, {rsn_save}"

    # 空心准星环：圆心像素必须 100% 未被洋红像素遮挡！
    solid_bg = Image.new("RGB", (600, 400), (24, 30, 42))
    som_ret = render_som_image(solid_bg, [], 0, 0, draw_ruler=False, missed_click_virtual=(300, 200), target_max_edge=600)
    assert som_ret.getpixel((300, 200)) == (24, 30, 42), f"Reticle center obscured! {som_ret.getpixel((300, 200))}"
    assert som_ret.getpixel((316, 200)) != (24, 30, 42), "Reticle outer ring missing!"

    # 回声语义自检：精准拦截 AI 自听自说，绝不误拦急停或新指令
    from app.voice.voice_session import is_rejected_old_goal_loop

    assert is_tts_self_echo("打开浏览器搜索上海天气", "打开浏览器搜索上海天气", "已为您搜索并打开上海天气预报，当前显示气温为 32°C，天气晴朗。", 2800.0) is True
    assert is_tts_self_echo("打开谷歌浏览器", "打开谷歌浏览器", "谷歌浏览器已打开并完成窗口最大化。", 3500.0) is True
    assert is_tts_self_echo("搜索长沙天气", "搜索长沙天气", "已为您搜索并打开上海天气预报，当前显示气温为 32°C，天气晴朗。", 2000.0) is False
    assert is_tts_self_echo("停止", "", "停止当前任务", 1000.0, intent="stop") is False
    assert is_tts_self_echo("打开谷歌浏览器", "打开谷歌浏览器", "谷歌浏览器已打开并完成窗口最大化。", 6500.0) is False

    # 否定防反着干安全网：模拟“市场上的天气不是上海的”被音频模型错填成“查询上海的天气” -> 必须强升级为 stop！
    assert is_rejected_old_goal_loop("市场上的天气不是上海的", "查询上海的天气", "查询上海的天气", task_running=True, intent="steer") is True
    assert is_rejected_old_goal_loop("商场上的天气不是上海的天气，我说错了。", "查询上海的天气", "查询上海的天气", task_running=True, intent="steer") is True
    assert is_rejected_old_goal_loop("是长沙的天气不是上海的", "查询长沙的天气", "查询上海的天气", task_running=True, intent="steer") is False

    with tempfile.TemporaryDirectory() as vtmp:
        vlog = os.path.join(vtmp, "voice.jsonl")
        vs = VoiceSessionManager(
            ModelConfig(),
            on_intent=lambda it, tr, rp, tk, sc, ans: None,
            get_task_context=lambda: (False, False, "", ""),
            voice_log_path=vlog,
        )
        assert vs.is_speaker_enabled and not vs.is_mic_active
        vs._log_voice_event({"engine": "vad_gemini", "transcript": "测试语音日志", "intent": "chat", "status": "dispatched"})
        with open(vlog, encoding="utf-8") as vf:
            rec = json.loads(vf.readline())
        assert rec["transcript"] == "测试语音日志" and rec["status"] == "dispatched"

    # 验证 v3.6 本地 CPU SenseVoice-Small int8 + 50ms 本地急停 + 随时插话 Barge-In + 开口预抓屏缓存命中/失效
    import glob as _glob
    import wave as _wave
    from app.agent.orchestrator import AgentOrchestrator, _PreCaptureSnapshot
    from app.perception.capture import CaptureFrame
    from app.perception.uia_worker import UIAScanResult
    from app.voice.sensevoice_asr import (
        SenseVoiceLocalASR,
        classify_local_fast_intent,
        has_barge_in_cue,
        is_hard_stop_utterance,
        normalize_window_command,
    )

    assert is_hard_stop_utterance("停") and is_hard_stop_utterance("别动！") and is_hard_stop_utterance("先停下")
    assert not is_hard_stop_utterance("帮我打开浏览器")

    # 本地 0ms 快路径：急停 / 是长沙不是上海换目标 / 纯否定叫停 / 窗口最大化归一化 / 纯知识问答交给路由
    f_stop = classify_local_fast_intent("停下", task_running=True, current_goal="查询上海的天气")
    assert f_stop is not None and f_stop.intent == "stop"
    f_rep = classify_local_fast_intent("是长沙的天气，不是上海的", task_running=True, current_goal="查询上海的天气")
    assert f_rep is not None and f_rep.intent == "steer" and f_rep.steer_type == "REPLACE_GOAL" and "长沙" in f_rep.task_text
    f_neg = classify_local_fast_intent("不是上海的，我说错了", task_running=True, current_goal="查询上海的天气")
    assert f_neg is not None and f_neg.intent == "stop"
    f_ans = classify_local_fast_intent("文件在D盘报表里", task_running=True, waiting_for_answer=True)
    assert f_ans is not None and f_ans.steer_type == "ANSWER"
    f_max = classify_local_fast_intent("放大页面", task_running=False)
    assert f_max is not None and f_max.intent == "run_task" and "最大化当前窗口" in f_max.task_text and "F11" in f_max.task_text
    assert "最大化当前窗口" in normalize_window_command("将这个页面全屏")
    assert normalize_window_command("把网页字体缩放放大") == "把网页字体缩放放大"
    assert classify_local_fast_intent("为什么天空是蓝色的", task_running=False) is None

    # 播报中抢话 Barge-In：非回声打断词放行、AI 自身回声不自断、clear_echo_tail 立刻释放麦克风
    assert has_barge_in_cue("不是上海，是长沙", "上海当前天气为晴，气温32度") == "不是"
    assert has_barge_in_cue("上海当前天气为晴", "上海当前天气为晴，气温32度") is None
    tts._last_spoke_at = 1e12
    tts.stop(clear_echo_tail=True)
    assert not tts.is_speaking

    # 本地 CPU SenseVoice-Small int8 真模型端到端转写校验（存在即实测）
    local_asr = SenseVoiceLocalASR(project_root=ROOT)
    if local_asr.is_available:
        zh_wavs = _glob.glob(os.path.join(ROOT, "models", "*", "test_wavs", "zh.wav"))
        if zh_wavs:
            with _wave.open(zh_wavs[0], "rb") as zwf:
                zsr, zpcm = zwf.getframerate(), zwf.readframes(zwf.getnframes())
            ztxt, zms = local_asr.transcribe_pcm16(zpcm, zsr)
            assert "开饭" in ztxt and zms < 1500.0, f"Unexpected SenseVoice output: {ztxt!r} ({zms}ms)"

    # 开口预抓屏缓存校验：同窗静帧 -> HIT；切窗或画面大变 -> MISS（防脏帧）
    orch_pc = AgentOrchestrator(project_root=ROOT, model_config=ModelConfig())
    img_pc1 = Image.new("RGB", (320, 200), (40, 50, 60))
    img_pc2 = Image.new("RGB", (320, 200), (220, 220, 220))
    fr1 = CaptureFrame(image=img_pc1, width=320, height=200, origin_x=0, origin_y=0, backend="test", timestamp=0.0, elapsed_ms=0.0)
    fr2 = CaptureFrame(image=img_pc2, width=320, height=200, origin_x=0, origin_y=0, backend="test", timestamp=0.0, elapsed_ms=0.0)
    snap_pc = SemanticSnapshot(fg_hwnd=888, fg_title="Chrome", fg_process="chrome.exe", fg_rect=(0, 0, 320, 200))
    snap_other = SemanticSnapshot(fg_hwnd=999, fg_title="Notepad", fg_process="notepad.exe", fg_rect=(0, 0, 320, 200))
    import time as _time

    orch_pc._precap_cache = _PreCaptureSnapshot(
        created_at=_time.monotonic(),
        check_sensitive=False,
        fg_hwnd=888,
        fg_title="Chrome",
        fg_rect=(0, 0, 320, 200),
        frame=fr1,
        uia_res=UIAScanResult(elements=[], hwnd=888, process_name="chrome.exe", elapsed_ms=10.0),
        ocr_lines=[],
    )
    assert orch_pc._consume_precapture(snap_pc, fr1, False) is not None
    orch_pc._precap_cache = _PreCaptureSnapshot(
        created_at=_time.monotonic(),
        check_sensitive=False,
        fg_hwnd=888,
        fg_title="Chrome",
        fg_rect=(0, 0, 320, 200),
        frame=fr1,
        uia_res=UIAScanResult(elements=[], hwnd=888, process_name="chrome.exe", elapsed_ms=10.0),
        ocr_lines=[],
    )
    assert orch_pc._consume_precapture(snap_other, fr1, False) is None
    orch_pc._precap_cache = _PreCaptureSnapshot(
        created_at=_time.monotonic(),
        check_sensitive=False,
        fg_hwnd=888,
        fg_title="Chrome",
        fg_rect=(0, 0, 320, 200),
        frame=fr1,
        uia_res=UIAScanResult(elements=[], hwnd=888, process_name="chrome.exe", elapsed_ms=10.0),
        ocr_lines=[],
    )
    assert orch_pc._consume_precapture(snap_pc, fr2, False) is None

    # 验证 v3.6.1：无标题可见窗白名单 + 多主键快捷键拦截 + SenseVoice 去日语杂音 + 真鼠标不动虚拟滑行 + ComputerMemory 回溯
    from app.agent.computer_memory import ComputerMemory
    from app.agent.verifier import capture_semantic_snapshot
    from app.execution.win32_input import animate_ai_cursor_only, get_cursor_pos
    from app.perception.capture import enum_visible_windows
    from app.perception.ocr_winrt import OCRLine
    from app.voice.sensevoice_asr import clean_sensevoice_text

    vis_titled = enum_visible_windows(include_untitled=False)
    vis_all = enum_visible_windows(include_untitled=True)
    assert len(vis_all) >= len(vis_titled)
    live_snap = capture_semantic_snapshot()
    if live_snap.fg_hwnd:
        assert live_snap.fg_hwnd in live_snap.visible_hwnds, "fg_hwnd missing from visible_hwnds!"

    bad_chord = send_hotkey(["alt", "n", "p", "d"])
    assert not bad_chord.ok and "INVALID_HOTKEY_CHORD" in bad_chord.reason

    assert clean_sensevoice_text("ちょっと。") == ""
    assert clean_sensevoice_text("入れティ？") == ""
    assert clean_sensevoice_text("いや.。") == ""
    assert clean_sensevoice_text("打开 PPT 查长沙天气") == "打开 PPT 查长沙天气"

    # Skydive 解耦滑行：仅 AI 虚拟光标回调移动，用户真实系统鼠标位置完全不变！
    real_before = get_cursor_pos()
    frames_seen = []
    gl_res = animate_ai_cursor_only(
        real_before[0] + 180 if real_before[0] < 800 else real_before[0] - 180,
        real_before[1] + 90 if real_before[1] < 500 else real_before[1] - 90,
        on_cursor_frame=lambda cx, cy: frames_seen.append((cx, cy)),
        max_duration_ms=40,
    )
    assert gl_res.ok and len(frames_seen) >= 2 and get_cursor_pos() == real_before

    # ComputerMemory 跨任务信息备忘 + 按需原始 OCR 与旧图回溯
    d_rec = parse_decision_json(
        json.dumps({"action": "recall_memory", "memory_query": "M01", "include_image": True, "memory_note": "长沙周三 45°F"})
    )
    assert not d_rec.parse_error and d_rec.action == "recall_memory" and d_rec.memory_query == "M01"
    assert d_rec.memory_include_image is True and d_rec.memory_note == "长沙周三 45°F"

    with tempfile.TemporaryDirectory() as mtmp:
        img_path = os.path.join(mtmp, "step_01_before.jpg")
        Image.new("RGB", (640, 400), (18, 92, 160)).save(img_path)
        cm = ComputerMemory()
        mid = cm.record_step(
            task_id="t_weather",
            step_index=1,
            fg_process="chrome.exe",
            fg_title="长沙天气 - Google Search",
            goal="查询长沙天气",
            action_summary="done",
            ocr_lines=[OCRLine("长沙天气 周一 45°F 小雨 周二 50°F 多云 周三 55°F 晴", (0, 0, 200, 30))],
            image_path=img_path,
        )
        cm.record_fact("长沙当前38°F(3°C)晴，后续周一45°F小雨、周二50°F多云", source_window="chrome:长沙天气", mem_id=mid)
        idx_block = cm.to_compact_index_block()
        assert mid in idx_block and "长沙" in idx_block
        r_id = cm.recall(mid, include_image=True)
        assert r_id.found and "周一 45°F 小雨" in r_id.text_for_model and r_id.image is not None
        r_kw = cm.recall("长沙 周二 温度", include_image=False)
        assert r_kw.found and "周二 50°F 多云" in r_kw.text_for_model and r_kw.image is None

    # 验证 v3.6.2：修改为/改标题不误切 REPLACE_GOAL + 回声新字抢救 + 改字体 0ms 本地直通 + 上下文语音同音纠错
    from app.agent.steer_router import classify_mid_task_input
    from app.voice.sensevoice_asr import correct_asr_with_context

    st_t1 = classify_mid_task_input("将标题修改为结业报告", source="voice")
    assert st_t1.steer_type == "REFINE" and st_t1.effective_text == "将标题修改为结业报告"
    st_t2 = classify_mid_task_input("把第一页大标题改成结业报告", source="voice")
    assert st_t2.steer_type == "REFINE" and "大标题" in st_t2.effective_text
    st_t3 = classify_mid_task_input("停止总结，改为打开B站", source="voice")
    assert st_t3.steer_type == "REPLACE_GOAL" and "B站" in st_t3.effective_text

    # 回声误杀抢救（20:59:32 实测复现）+ 真回声继续拦截（20:59:01 实测复现）
    assert is_tts_self_echo(
        "一页的标题更改一个字体。",
        "将 PPT 第一页的标题字体更改一个字体",
        "已成功将 PPT 第一页的标题修改为“结验报告”。",
        2656.0,
    ) is False
    assert is_tts_self_echo("PPT第一页。", "PPT第一页", "好的，为您调整PPT的第一页。", 2047.0) is True

    # 改字体/改标题 0ms 本地直通（绝不再绕云端等 12s！）
    f_font = classify_local_fast_intent("把PPT第一页的标题更改一个字体。", task_running=False)
    assert f_font is not None and f_font.intent == "run_task"
    f_edit = classify_local_fast_intent("把标题修改为结业报告", task_running=True, current_goal="在第三页写下结构")
    assert f_edit is not None and f_edit.steer_type == "REFINE" and "标题" in f_edit.task_text

    # 上下文语音同音纠错：高频同音 + PPT 量词补齐 + 动态实体对齐 + 零误改
    c1, n1 = correct_asr_with_context("大标题应该是结验报告，不用另存回去", fg_process="POWERPNT.EXE", fg_title="检页报告.pptx - PowerPoint")
    assert c1 == "大标题应该是结业报告，不用另存为" and len(n1) >= 2
    c2, _ = correct_asr_with_context("一页的标题更改一个字体", fg_process="POWERPNT.EXE")
    assert c2 == "第一页的标题更改一个字体"
    c3, _ = correct_asr_with_context("帮我找一下月度消售报表", memory_hint="打开桌面「月度销售报表.xlsx」")
    assert c3 == "帮我找一下月度销售报表"
    c4, _ = correct_asr_with_context("查看北京天气", current_goal="查询上海天气")
    assert c4 == "查看北京天气"

    # 验证 v3.7 艺术画师引擎：draw_strokes 解析 + Catmull-Rom 样条曲线插值 + click->draw_strokes 连招 + 画布落墨 CONFIRMED + 齐白石同音纠错
    from app.agent.orchestrator import _is_drawing_context
    from app.execution.win32_input import _catmull_rom_resample

    c_qbs, _ = correct_asr_with_context("打开换布画一个棋白石那种水墨画风格的香")
    assert "画图" in c_qbs and "齐白石" in c_qbs and "水墨画风格的虾" in c_qbs
    assert _is_drawing_context("画一个齐白石水墨虾", "mspaint.exe", "无标题 - 画图") is True
    assert _is_drawing_context("打开画板画一个齐白石水墨虾", "explorer.exe", "Program Manager") is False
    assert _is_drawing_context("打开画板画一个小车", "explorer.exe", "运行") is False
    assert _is_drawing_context("打开记事本", "notepad.exe", "无标题 - 记事本") is False

    # Catmull-Rom 样条插值：4 个控制点平滑加密为多点自然曲线，单点点睛保留 1 点
    curve = _catmull_rom_resample([(100, 100), (160, 80), (220, 110), (280, 90)], px_per_step=8.0)
    assert len(curve) >= 15 and curve[0] == (100, 100) and curve[-1] == (280, 90)
    assert _catmull_rom_resample([(500, 500)]) == [(500, 500)]

    # draw_strokes JSON 解析与 click(选颜色)->draw_strokes 安全微批放行
    ds_raw = json.dumps(
        {
            "thought": "水彩绘虾身",
            "intent_label": "绘制虾身节段",
            "action": "draw_strokes",
            "strokes": [[[450, 360], [470, 420], [500, 480]], [[440, 340]]],
        },
        ensure_ascii=False,
    )
    ds_dec = parse_decision_json(ds_raw)
    assert not ds_dec.parse_error and not ds_dec.coord_error and ds_dec.action == "draw_strokes"
    assert ds_dec.strokes is not None and len(ds_dec.strokes) == 2 and len(ds_dec.strokes[0]) == 3
    kept_draw, rsn_draw = sanitize_action_batch([
        ModelDecision(action="click", element_id=12, intent_label="选黑色"),
        ds_dec,
        ModelDecision(action="click", element_id=13, intent_label="多出步"),
    ])
    assert len(kept_draw) == 2 and kept_draw[1].action == "draw_strokes"

    # 画布落墨确认：极细墨迹画布变化 >= 0.00025 必须直接判 CONFIRMED（防 1 笔被误判 UNKNOWN 引发早停/重选画笔循环）
    canvas_before = Image.new("RGB", (600, 400), (255, 255, 255))
    canvas_after = canvas_before.copy()
    for xk in range(220, 340):
        for yk in range(195, 203):
            canvas_after.putpixel((xk, yk), (20, 20, 20))
    paint_snap = SemanticSnapshot(fg_hwnd=777, fg_title="无标题 - 画图", fg_process="mspaint.exe")
    v_ink = verify_action(
        action_type="draw_strokes",
        exec_result=ActionResult(True, "DISPATCHED", "drawn_4_strokes"),
        before_snap=paint_snap,
        after_snap=paint_snap,
        before_image=canvas_before,
        after_image=canvas_after,
        target_pos=(280, 200),
    )
    assert v_ink.status == "CONFIRMED" and any("canvas_ink_drawn" in e for e in v_ink.evidence)

    # 验证 v3.7.1 + v3.7.2：严格只按服务商隔离提示词与温度（绝不按模型名分支）+ 双推荐位（最好/性价比）+ 模型排序与去标 + 50ms 安全自退出
    from app.agent.model_client import (
        ARTISTIC_DRAWING_GUIDE,
        PROVIDER_PRESETS,
        SYSTEM_PROMPT,
        SYSTEM_PROMPT_DEEPSEEK,
        SYSTEM_PROMPT_KIMI,
        SYSTEM_PROMPT_QWEN,
        SYSTEM_PROMPT_TENCENT,
        MultimodalModelClient,
        format_model_display,
        get_provider_runtime_profile,
        select_system_prompt,
        sort_models_for_provider,
        strip_model_display,
    )

    # 严格按服务商路由：即使模型名含其他厂家字样，也绝对只看 provider！
    assert select_system_prompt("gemini", "deepseek-alias") == SYSTEM_PROMPT
    assert select_system_prompt("deepseek", "gemini-alias") == SYSTEM_PROMPT_DEEPSEEK
    assert select_system_prompt("kimi", "anything") == SYSTEM_PROMPT_KIMI
    assert select_system_prompt("qwen", "anything") == SYSTEM_PROMPT_QWEN
    assert select_system_prompt("tencent_hy", "anything") == SYSTEM_PROMPT_TENCENT
    assert "画笔" in ARTISTIC_DRAWING_GUIDE and "水彩画笔" in ARTISTIC_DRAWING_GUIDE

    # 每个服务商都必须定义最好/性价比推荐模型与专属温度
    for pkey in PROVIDER_PRESETS:
        prof = get_provider_runtime_profile(pkey)
        assert prof["best_model"] and prof["value_model"] and prof["best_reason"] and prof["value_reason"]
    assert get_provider_runtime_profile("deepseek")["temperature"] == 0.0
    assert get_provider_runtime_profile("kimi")["temperature"] == 0.6
    assert get_provider_runtime_profile("gemini")["temperature"] == 0.1

    # 双推荐无 Emoji 标签、剥离纯净模型 ID（兼容新旧前缀）、全量保留且推荐置顶排序
    assert format_model_display("gemini", "gemini-3.6-flash").startswith("[最好+性价比] · ")
    assert format_model_display("kimi", "kimi-k3.1-pro-highspeed").startswith("[最好] · ")
    assert format_model_display("kimi", "kimi-k3").startswith("[性价比] · ")
    assert strip_model_display("[最好+性价比] · gemini-3.6-flash") == "gemini-3.6-flash"
    assert strip_model_display("🏆💰 最好+性价比 · gemini-3.6-flash") == "gemini-3.6-flash"
    assert strip_model_display("[性价比] · qwen3-vl-flash") == "qwen3-vl-flash"
    sorted_g = sort_models_for_provider("gemini", ["lyria-4", "gemini-3.8-flash", "gemini-3.6-flash", "gemini-2.5-flash-preview-tts"])
    assert sorted_g[0] == "gemini-3.6-flash" and len(sorted_g) == 4 and sorted_g[-1] in ("lyria-4", "gemini-2.5-flash-preview-tts")

    # 设置弹窗下拉框带角标选中后，保存必须还原为纯净模型 ID 且应用该服务商温度
    dlg_v372 = ModelSettingsDialog(ModelConfig(provider="kimi", model="kimi-k3.1-pro-highspeed", api_key="dummy-k"))
    dlg_v372._on_pick_value_model()
    col_k = dlg_v372._collect_config()
    assert col_k.model == "kimi-k3" and col_k.temperature == 0.6
    dlg_v372._on_pick_best_model()
    assert dlg_v372._collect_config().model == "kimi-k3.1-pro-highspeed"
    dlg_v372.close()

    f_quit = classify_local_fast_intent("把自己关闭。", task_running=False)
    assert f_quit is not None and f_quit.intent == "quit_app"
    # 超 38 字背景视频解说（即使含“打开”二字）绝不走 0ms 本地直通，交给文本路由过滤
    assert classify_local_fast_intent(
        "刚好可以穿过下的时候，有人说把灭以前的蛋蛋，然后队友人叠了起来，我就赶快打开了录屏，这么和谐的场景确实好久没见过了。",
        task_running=False,
    ) is None

    ds_cli = MultimodalModelClient(ModelConfig(provider="deepseek", model="deepseek-flash"))
    km_cli = MultimodalModelClient(ModelConfig(provider="kimi", model="kimi-k3.1-pro-highspeed"))
    assert ds_cli._openai_caps.get("thinking_disabled") is True
    assert ds_cli._openai_caps.get("enable_thinking_false") is True
    assert km_cli._openai_caps.get("forced_temperature") is None

    # 验证 v3.8 第一版发布前大范围后端优化：色板远端翻转 CONFIRMED + 极细尾灯包围盒落墨 CONFIRMED + 语音 5 项修复 + Critic 纠偏注入
    # 1) 远端色板点击：点 (500, 50) 色块导致左侧 (120, 50) 「颜色1」圆圈变红（local_diff=0.0），必须判 CONFIRMED！
    sw_before = Image.new("RGB", (600, 400), (245, 245, 245))
    sw_after = sw_before.copy()
    for xk in range(100, 140):
        for yk in range(30, 70):
            sw_after.putpixel((xk, yk), (220, 30, 30))
    sw_snap = SemanticSnapshot(fg_hwnd=777, fg_title="无标题 - 画图", fg_process="mspaint.exe", fg_rect=(0, 0, 600, 400))
    v_swatch = verify_action(
        action_type="click",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=sw_snap,
        after_snap=sw_snap,
        before_image=sw_before,
        after_image=sw_after,
        target_pos=(500, 50),
    )
    assert v_swatch.status == "CONFIRMED" and any("ui_state_changed" in e for e in v_swatch.evidence), f"Swatch click failed: {v_swatch}"

    # 2) 极细红尾灯 draw_strokes（仅 8x5 像素，全图 diff 远小于 0.00025）通过 stroke_bbox_virtual 必须 100% 判 CONFIRMED！
    tl_before = Image.new("RGB", (1200, 800), (255, 255, 255))
    tl_after = tl_before.copy()
    for xk in range(740, 748):
        for yk in range(420, 425):
            tl_after.putpixel((xk, yk), (220, 20, 20))
    v_tail = verify_action(
        action_type="draw_strokes",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=sw_snap,
        after_snap=sw_snap,
        before_image=tl_before,
        after_image=tl_after,
        target_pos=(744, 422),
        stroke_bbox_virtual=(738, 418, 750, 427),
    )
    assert v_tail.status == "CONFIRMED" and any("canvas_ink_drawn" in e for e in v_tail.evidence), f"Tiny taillight failed: {v_tail}"

    # 3) 语音 5 项实测修复验证（22:15-22:22 日志铁证全部回归锁死！）
    c_shrimp, _ = correct_asr_with_context("打开画板，画一支墨水风格的齐白石的香。")
    assert "水墨风格" in c_shrimp and "齐白石的虾" in c_shrimp
    c_brush, _ = correct_asr_with_context("你滑板类型点错了。在花笔那。")
    assert "画笔类型" in c_brush and "画笔" in c_brush

    f_mistake = classify_local_fast_intent("你画笔类型点错了。", task_running=True, current_goal="画齐白石的虾")
    assert f_mistake is not None and f_mistake.intent == "steer" and f_mistake.steer_type == "UNDO"

    f_brush_sw = classify_local_fast_intent("你要改成毛笔。", task_running=True, current_goal="画齐白石的虾")
    assert f_brush_sw is not None and f_brush_sw.intent == "steer" and f_brush_sw.steer_type == "REFINE" and "毛笔" in f_brush_sw.task_text
    st_brush = classify_mid_task_input("你要改成毛笔。", source="voice")
    assert st_brush.steer_type == "REFINE" and st_brush.effective_text == "你要改成毛笔。"

    assert "最大化当前窗口" in normalize_window_command("全屏先全屏。")
    f_um = classify_local_fast_intent("嗯。", task_running=False)
    assert f_um is not None and f_um.intent == "ignore"
    f_um2 = classify_local_fast_intent("然后吧。", task_running=False)
    assert f_um2 is not None and f_um2.intent == "ignore"

    from app.agent.visual_critic import run_visual_critic
    assert "active_corrections" in inspect.signature(run_visual_critic).parameters

    # 验证 v3.8.2：错误坐标红叉禁点区 + 22px 悬停阴影不误判 CONFIRMED + 思考期 HTTP 秒断 + 语音诊断纠偏绝不误杀/误换目标
    from app.agent.model_client import ModelRequestAborted

    som_ban = render_som_image(solid_bg, [], 0, 0, draw_ruler=False, banned_clicks_virtual=[(300, 200)], target_max_edge=600)
    assert som_ban.getpixel((300, 200)) == (24, 30, 42), "BAN circle center obscured!"
    assert som_ban.getpixel((318, 200)) != (24, 30, 42), "BAN circle red ring missing!"

    # 22px 悬停阴影不误判 CONFIRMED
    hov_before = Image.new("RGB", (600, 400), (245, 245, 245))
    hov_after = hov_before.copy()
    for xk in range(100, 106):
        for yk in range(50, 54):
            hov_after.putpixel((xk, yk), (210, 210, 210))
    v_hov = verify_action(
        action_type="click",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=sw_snap,
        after_snap=sw_snap,
        before_image=hov_before,
        after_image=hov_after,
        target_pos=(500, 50),
    )
    assert v_hov.status == "UNKNOWN", f"Tiny hover shadow falsely confirmed: {v_hov}"

    # 思考期说话立即切断在途 HTTP 请求（<20ms 唤醒重规划）
    abort_cli = MultimodalModelClient(ModelConfig(provider="deepseek", model="deepseek-flash", api_key="dummy"))
    abort_cli.abort_inflight()
    aborted_raised = False
    try:
        abort_cli._send_http_json("https://api.deepseek.com/v1/chat/completions", b"{}", {})
    except ModelRequestAborted:
        aborted_raised = True
    assert aborted_raised, "abort_inflight did not raise ModelRequestAborted!"
    abort_cli.clear_abort()
    orch_ab = AgentOrchestrator(project_root=ROOT, model_config=ModelConfig(api_key="dummy"))
    orch_ab.inject_correction("改用水彩笔", source="voice")
    assert orch_ab.client._abort_evt.is_set() is True

    # 22:43-22:48 实测语音纠偏全部回归锁死：绝不再把诊断纠偏错切为 REPLACE_GOAL("选的一个") 或 STOP！
    f_diag = classify_local_fast_intent("你搞错了，你选的不是画笔，是选的一个。", task_running=True, current_goal="打开画板，画一个小汽车")
    assert f_diag is not None and f_diag.intent == "steer" and f_diag.steer_type == "UNDO"
    f_diag2 = classify_local_fast_intent("五边形的绘制工具，而不是画笔。", task_running=True, current_goal="打开画板，画一个小汽车")
    assert f_diag2 is not None and f_diag2.intent == "steer" and f_diag2.steer_type == "UNDO"
    st_land = classify_mid_task_input("将画图页面改为横向画布", source="voice")
    assert st_land.steer_type == "REFINE"
    c_car, _ = correct_asr_with_context("打开花布冰花一辆小汽车。")
    assert "打开画布并画一辆小汽车" in c_car

    # 验证 v3.9 ChatGPT 极简风 UI：Lucide SVG 图标库 + 单色墨雾球 6 态动效 + 参考图同款圆润黑底白边光标
    from app.ui.icons import get_icon, get_pixmap, strip_ui_emoji
    from app.ui.ink_mist_orb import InkMistOrbEngine

    for ico_key in ("mic", "mic_off", "volume_2", "volume_x", "settings", "x", "arrow_up", "pause", "play", "square", "sparkles", "zap", "refresh_cw", "plug", "alert_triangle"):
        pm = get_pixmap(ico_key, color="#111111", size=16)
        assert not pm.isNull() and pm.width() >= 16, f"SVG icon render failed: {ico_key}"
        assert not get_icon(ico_key).isNull()
    assert strip_ui_emoji("🔍 正在思考…") == "正在思考…"

    eng = InkMistOrbEngine(resolution=64)
    for st_name, lv in (("idle", 0.0), ("listening", 0.7), ("thinking", 0.3), ("speaking", 0.85), ("acting", 0.4), ("paused", 0.0)):
        img_s, sc_s = eng.step(0.033, st_name, lv)
        assert not img_s.isNull() and img_s.width() == 64 and 0.76 <= sc_s <= 1.22

    # 验证 v3.9.2 球体物理动效：用户说话缩小、不说话弹回、AI 播报更躁动且随响度变大变小！
    eng_phys = InkMistOrbEngine(resolution=48)
    for _ in range(30):
        _, sc_listen = eng_phys.step(0.033, "listening", 0.78)
    assert sc_listen < 0.90, f"Expected orb to shrink while user speaking, got {sc_listen}"
    for _ in range(45):
        _, sc_back = eng_phys.step(0.033, "listening", 0.0)
    assert 0.96 <= sc_back <= 1.04, f"Expected orb to return to ~1.0 when silent, got {sc_back}"
    for _ in range(28):
        _, sc_quiet = eng_phys.step(0.033, "speaking", 0.05)
    for _ in range(28):
        _, sc_loud = eng_phys.step(0.033, "speaking", 0.92)
    assert sc_loud > sc_quiet + 0.12 and sc_loud > 1.10, f"Expected orb to pulse visibly with TTS loudness: quiet={sc_quiet}, loud={sc_loud}"
    assert eng_phys.agitation > 0.85, f"Expected agitated internal mist during speaking, got {eng_phys.agitation}"

    # 验证 v3.9.1 语音低延迟 / 防假超时与半开连接探针 / 极简回答框 / 四态小胶囊 / Skydive 尺寸拖尾光标
    import socket as _sock
    import time as _t
    from app.agent.model_client import is_socket_alive, get_provider_runtime_profile
    from app.ui.hud_overlay import ScreenHudOverlay
    from app.ui.orb_widget import AnswerPopupCard, OrbStatusPill
    from PySide6.QtCore import QPoint, QPointF

    assert is_socket_alive(None) is False
    s_a, s_b = _sock.socketpair()
    try:
        assert is_socket_alive(s_a) is True
        s_b.close()
        _t.sleep(0.01)
        assert is_socket_alive(s_a) is False  # 对端已 FIN，探针必须 0.01ms 识别为死连接！
    finally:
        s_a.close()

    assert get_provider_runtime_profile("custom")["step_budget_sec"] >= 30.0
    assert get_provider_runtime_profile("gemini")["first_read_timeout"] >= 12.0

    # 空闲态 0ms 秒过滤“对。”、0ms 秒回“你好。”，杜绝 5.4s 云端白等
    f_ack = classify_local_fast_intent("对。", task_running=False)
    assert f_ack is not None and f_ack.intent == "ignore" and f_ack.reason == "local_idle_ack"
    f_hi = classify_local_fast_intent("你好。", task_running=False)
    assert f_hi is not None and f_hi.intent == "chat" and f_hi.reason == "local_instant_greeting"

    # Skydive 原版精致尺寸光标（<= 20px 主体）+ 极简浅灰白回答框（无多余顶栏，仅右上角 ×）+ 四态状态胶囊
    c_path = ScreenHudOverlay._build_rounded_cursor_path(QPointF(0.0, 0.0))
    c_rect = c_path.boundingRect()
    assert 14.0 <= c_rect.width() <= 21.0 and 14.0 <= c_rect.height() <= 22.0, f"Cursor size unexpected: {c_rect}"

    ans_card = AnswerPopupCard()
    assert not hasattr(ans_card, "_btn_copy") and hasattr(ans_card, "_btn_close") and hasattr(ans_card, "_drag_strip")
    ans_card.show_answer("", "长沙今天多云，气温 12°C ~ 19°C，东南风 2 级，适合外出。", QPoint(400, 400))
    pos0 = ans_card.pos()
    ans_card._on_drag_delta(QPoint(35, -20))
    assert ans_card.pos() == QPoint(pos0.x() + 35, pos0.y() - 20), "AnswerPopupCard should be freely draggable!"
    ans_card.hide()

    # 验证 v3.9.3 三层信息分层口语压缩（比小胶囊丰富、比大文字框精炼）
    from app.voice.voice_session import _summarize_spoken_reply

    long_ans = "长沙今日天气多云转晴，气温12到19度，东南风2级，空气质量优。夜间降温至11度，早晚温差大，建议携带轻薄外套并注意保暖。"
    sp_short = _summarize_spoken_reply(long_ans, max_chars=44)
    assert 15 <= len(sp_short) <= 44 and len(sp_short) < len(long_ans), f"Unexpected spoken summary: {sp_short}"

    pill = OrbStatusPill()
    pill.set_status("thinking", "Thinking...", 500, 500, auto_hide_ms=0)
    w_short = pill._box.width()
    assert pill._icon_widget._timer.isActive(), "Thinking alternating-flash icon timer should be active!"
    pill.set_status("listening", "打开谷歌搜索长沙今天的天气", 500, 500, auto_hide_ms=0)
    w_long = pill._box.width()
    assert w_long > w_short + 30, f"Expected pill width to fit text tightly: short={w_short}, long={w_long}"
    assert abs((pill.x() + pill.width() / 2.0) - 500.0) <= 2.0, "Status pill must stay centered under orb!"
    pill.set_status("acting", "双击打开 Chrome", 500, 500, auto_hide_ms=0)
    pill.set_status("reconnecting", "模型连接中断，正在重连...", 500, 500, auto_hide_ms=0)
    pill.hide()

    # 验证 v3.9.4 仅顶部横条可拖动 + 行高严格贴合 + 翻转漏沙沙漏 + 逐点消散拖尾 + 浅蓝/红全屏光晕 + 全界面无彩色
    from app.ui.hud_overlay import HUD_STATE_COLORS

    assert HUD_STATE_COLORS["idle"] is None and HUD_STATE_COLORS["paused"] is None
    assert HUD_STATE_COLORS["acting"] is not None and HUD_STATE_COLORS["acting"].blue() > HUD_STATE_COLORS["acting"].red()
    assert HUD_STATE_COLORS["stopped"] is not None and HUD_STATE_COLORS["stopped"].red() > 200

    # 大框严格贴合文字行数（1行 vs 4行高度明显差，且无多余空行）+ 仅 _drag_strip 可拖动
    ans_1 = AnswerPopupCard()
    ans_1.show_answer("", "这是一行简短说明文字。", QPoint(400, 400))
    h_1 = ans_1._box.height()
    ans_1.show_answer("", "第一行内容。\n第二行内容。\n第三行内容。\n第四行内容。", QPoint(400, 400))
    h_4 = ans_1._box.height()
    assert h_1 < 64 and h_4 > h_1 + 36, f"AnswerPopupCard height not tightly matching line count: 1-line={h_1}, 4-line={h_4}"
    assert ans_1._drag_strip._hit_rect().width() >= 76.0
    ans_1.hide()

    # 思考态保持交替闪烁；等待/重连态启动翻转漏沙沙漏定时器
    pill.set_status("reconnecting", "正在重连...", 500, 500, auto_hide_ms=0)
    assert pill._icon_widget._timer.isActive()
    pill._icon_widget._tick()
    pill.hide()

    # 验证 v3.10：去除 4 键浅灰底框 + 完整桌面端 5 页控制中心 + 纯自定义主题色（无模板）+ 语言/音色/Token/日志
    from PySide6.QtWidgets import QWidget

    btn_dock = orb._card.findChild(QWidget, "btnSquareDock")
    assert btn_dock is not None and "transparent" in btn_dock.styleSheet(), "btnSquareDock gray square backdrop should be removed!"

    client_win = ModelSettingsDialog(
        ModelConfig(
            provider="gemini",
            model="gemini-3.6-flash",
            theme_bg="#F7F7F8",
            theme_fg="#111111",
            theme_accent="#2563EB",
            ui_language="zh",
            voice_language="auto",
            voice_tts_voice="zh-CN-YunxiNeural",
            voice_tts_rate="+15%",
        )
    )
    assert client_win.width() >= 900 and client_win.height() >= 600, "Client settings should be a full normal desktop window!"
    assert client_win._stack.count() == 5, "Expected 5 full client pages (General/Voice/API/Usage/Logs)!"
    # 切换英文界面 & 自定义主题色实时同步
    idx_en = client_win._combo_ui_lang.findData("en")
    client_win._combo_ui_lang.setCurrentIndex(idx_en)
    client_win._pick_accent.set_hex("#BE123C", emit_signal=True)
    collected_v310 = client_win._collect_config()
    assert collected_v310.ui_language == "en"
    assert collected_v310.theme_accent == "#BE123C"
    assert collected_v310.voice_language == "auto"
    assert collected_v310.voice_tts_voice == "zh-CN-YunxiNeural"
    assert collected_v310.voice_tts_rate == "+15%"
    assert "Control Center" in client_win.windowTitle()

    # Token 统计账本 + 日志管理读写验证（在独立临时目录）
    from app.trace.usage_tracker import aggregate_token_usage, format_log_entry_detail, list_log_entries, record_token_usage

    with tempfile.TemporaryDirectory() as u_tmp:
        record_token_usage(provider="gemini", model="gemini-3.6-flash", prompt_tokens=1200, completion_tokens=80, project_root=u_tmp)
        record_token_usage(provider="deepseek", model="deepseek-flash", prompt_tokens=900, completion_tokens=60, project_root=u_tmp)
        us = aggregate_token_usage(u_tmp)
        assert us.total_tokens == 2240 and us.total_calls == 2 and len(us.providers) == 2
        assert us.providers[0].provider == "gemini"
        # 模拟一条任务日志供日志管理读取
        tl2 = TraceLogger(os.path.join(u_tmp, "trace"), task_id="20261227_demo_01", save_images=False)
        tl2.log_event("task_start", {"user_goal": "测试日志读取", "model": "gemini-3.6-flash"})
        tl2.log_event("task_end", {"ok": True, "message": "完成", "steps": 1, "wall_clock_ms": 1200.0})
        tl2.close()
        logs_found = list_log_entries(u_tmp)
        assert len(logs_found) == 1 and "测试日志读取" in logs_found[0].title
        det_txt = format_log_entry_detail(logs_found[0], raw_mode=False)
        assert "测试日志读取" in det_txt

    # 验证 v3.11：3 屏引导向导（语言选择 -> 连续 4 节 Win11 教学 -> 独立首模型引导）、日志截图缩略图与灯箱、AI 点击圈、macOS 设置动画
    from app.trace.usage_tracker import get_log_entry_images
    from app.ui.hud_overlay import ai_cursor_click_scale
    from app.ui.onboarding import OnboardingWizardWindow
    from app.ui.settings_dialog import _ImageLightboxDialog

    wiz = OnboardingWizardWindow(ModelConfig(provider="gemini", ui_language="zh"))
    assert wiz._stack.current_index == 0
    wiz._pick_language("en")
    assert wiz._lang == "en" and "Welcome" in wiz.windowTitle()
    wiz._pick_language("zh")
    wiz._go_screen_2()
    assert wiz._stack.current_index == 1 and wiz._tut_substep == 0
    # 同一演示界面内点击下一步推进 0->1->2->3 不换页，第 4 次推进才右划进入第 3 屏
    wiz._on_s2_next()
    assert wiz._stack.current_index == 1 and wiz._tut_substep == 1
    wiz._on_s2_next()
    assert wiz._stack.current_index == 1 and wiz._tut_substep == 2
    wiz._on_s2_next()
    assert wiz._stack.current_index == 1 and wiz._tut_substep == 3
    wiz._on_s2_next()
    assert wiz._stack.current_index == 2
    wiz._stage.stop_anim()
    wiz.close()

    # AI 点击微缩曲线检查
    assert ai_cursor_click_scale(0.05) < 0.90 and abs(ai_cursor_click_scale(0.25) - 1.0) < 0.01

    # 日志截图提取与高清灯箱验证
    with tempfile.TemporaryDirectory() as img_tmp:
        tl3 = TraceLogger(os.path.join(img_tmp, "trace"), task_id="20261227_img_01", save_images=True)
        tl3.log_event("task_start", {"user_goal": "测试截图日志", "model": "gemini-3.6-flash"})
        tl3.save_image(Image.new("RGB", (320, 180), (40, 120, 220)), "step_01_marked.jpg", sync=True)
        tl3.save_image(Image.new("RGB", (320, 180), (80, 180, 120)), "step_01_after.jpg", sync=True)
        tl3.log_event("task_end", {"ok": True, "message": "完成", "steps": 1, "wall_clock_ms": 900.0})
        tl3.close()
        entries_img = list_log_entries(img_tmp)
        shots = get_log_entry_images(entries_img[0])
        assert len(shots) == 2 and "落点" in shots[0][0] and "操作后" in shots[1][0]
        lb = _ImageLightboxDialog(shots, start_index=0)
        assert not lb._cur_pm.isNull()
        lb.close()

    # 验证 v3.13：iOS 26 液态玻璃滑动指示器（分段/侧边栏/2D 网格/开关）+ 黑底悬停白图标修复 + 忙碌灰态持续动画 + 专属垃圾桶三段动效
    from app.ui.animated_icons import (
        AnimatedIconButton,
        LiquidGlassGridContainer,
        LiquidGlassNavRail,
        LiquidGlassPillSwitch,
        LiquidGlassSegmentControl,
        LiquidGlassStepIndicator,
    )

    assert isinstance(client_win._seg_mode, LiquidGlassSegmentControl)
    assert isinstance(client_win._nav_rail, LiquidGlassNavRail)
    assert isinstance(client_win._provider_grid_box, LiquidGlassGridContainer)
    assert isinstance(client_win._sw_speaker, LiquidGlassPillSwitch)
    assert isinstance(client_win._btn_log_report, AnimatedIconButton)
    assert isinstance(client_win._btn_log_delete, AnimatedIconButton)
    assert isinstance(client_win._btn_fetch_models, AnimatedIconButton)
    assert isinstance(client_win._btn_test, AnimatedIconButton)

    # 1) 验证图 3 修复：可视化报告 / 导出 / 删除 #chipBtn 悬停时图标颜色自动切为高对比 accent_fg（#FFFFFF），与黑底完全对比可见
    client_win._btn_log_report.set_hover_preview_for_qa(False)
    col_norm = client_win._btn_log_report._active_icon_color().name().upper()
    client_win._btn_log_report.set_hover_preview_for_qa(True)
    col_hov = client_win._btn_log_report._active_icon_color().name().upper()
    assert col_norm != col_hov and col_hov == client_win._palette.accent_fg.upper(), (
        f"Expected #chipBtn icon to flip to accent_fg on hover: norm={col_norm}, hov={col_hov}"
    )

    # 2) 验证耗时操作忙碌态：变灰禁用连点，同时 60 FPS 动画定时器继续推进旋转/脉冲相位！
    client_win._btn_fetch_models.set_busy(True)
    assert client_win._btn_fetch_models.is_busy is True
    assert client_win._btn_fetch_models.isEnabled() is False
    assert client_win._btn_fetch_models._timer.isActive() is True
    ang_before = client_win._btn_fetch_models._spin_angle
    client_win._btn_fetch_models._last_ts -= 0.04
    client_win._btn_fetch_models._tick()
    assert client_win._btn_fetch_models._spin_angle > ang_before, "Busy button icon animation must keep spinning while grayed out!"
    client_win._btn_fetch_models.set_busy(False)
    assert client_win._btn_fetch_models.is_busy is False and client_win._btn_fetch_models.isEnabled() is True

    # 3) 验证专属垃圾桶三段动效：悬停掀盖 -> 移开合盖 -> 点击扔纸团进桶
    trash_btn = client_win._btn_usage_clear
    trash_btn._qa_forced_trash = False
    trash_btn._hovered = True
    for _ in range(16):
        trash_btn._last_ts -= 0.02
        trash_btn._tick()
    lid_open_val = trash_btn._trash_lid_open
    assert lid_open_val > 0.75, f"Trash lid should hinge open on hover, got {lid_open_val}"
    trash_btn._hovered = False
    for _ in range(28):
        trash_btn._last_ts -= 0.02
        trash_btn._tick()
    assert trash_btn._trash_lid_open < 0.08, f"Trash lid should close on leave, got {trash_btn._trash_lid_open}"
    trash_btn.trigger_click_anim()
    assert trash_btn._trash_throw_t == 0.0
    for _ in range(12):
        trash_btn._last_ts -= 0.02
        trash_btn._tick()
    assert 0.1 < trash_btn._trash_throw_t < 0.85 and trash_btn._trash_lid_open > 0.9, (
        f"Trash click throw-in should open lid wide and drop pellet: t={trash_btn._trash_throw_t}, lid={trash_btn._trash_lid_open}"
    )

    # 4) 验证 iOS 26 液态玻璃水平分段与垂直侧边栏弹簧滑行
    seg_test = client_win._seg_mode
    seg_test.resize(seg_test.sizeHint())
    seg_test.layout().activate()
    seg_test._snap_to_current()
    x0 = seg_test._cur_x
    seg_test.set_value("dark" if seg_test.value != "dark" else "system", animate=False)
    seg_test._initialized = True
    seg_test._cur_x = x0
    seg_test._last_ts -= 0.02
    seg_test._tick()
    assert seg_test._cur_x != x0, "LiquidGlassSegmentControl should spring-glide on selection change!"

    # 5) 验证英文版模型推荐全量英文化（无残留中文）+ 教程与真实客户端启动默认小球正上方居中（紧贴摄像头下方）
    en_dlg = ModelSettingsDialog(ModelConfig(provider="qwen", model="qwen3-vl-plus", ui_language="en"))
    assert "Best:" in en_dlg._btn_pick_best.text() and "最好" not in en_dlg._btn_pick_best.text()
    assert "Best Value:" in en_dlg._btn_pick_value.text() and "性价比" not in en_dlg._btn_pick_value.text()
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in en_dlg._hint.text()), f"Chinese leaked in EN hint: {en_dlg._hint.text()}"
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in en_dlg._lbl_prov_profile.text()), f"Chinese leaked in EN profile: {en_dlg._lbl_prov_profile.text()}"
    assert "[Best]" in en_dlg._combo_model.currentText() and strip_model_display(en_dlg._combo_model.currentText()) == "qwen3-vl-plus"
    en_dlg.close()

    en_wiz = OnboardingWizardWindow(ModelConfig(provider="gemini", ui_language="en"))
    assert "Recommended:" in en_wiz._lbl_s3_hint.text()
    assert not any("\u4e00" <= ch <= "\u9fff" for ch in en_wiz._lbl_s3_hint.text()), f"Chinese leaked in EN onboarding hint: {en_wiz._lbl_s3_hint.text()}"
    en_wiz._stage.resize(876, 480)
    tut_oc = en_wiz._stage._orb_center()
    assert abs(tut_oc.x() - 438.0) < 2.0 and tut_oc.y() <= 50.0, f"Tutorial orb should default to top-center under webcam: {tut_oc}"
    en_wiz._stage.stop_anim()
    en_wiz.close()

    # 6) 验证 v3.14：Anthropic Claude 原生 + OpenAI 支持（中英双语）、日志可视化流程图视图与极简启动就绪提示
    from app.agent.model_client import PROVIDER_PRESETS, get_provider_runtime_profile
    from app.trace.usage_tracker import infer_provider_from_model, parse_log_flowchart, provider_display_name

    assert "anthropic" in PROVIDER_PRESETS and "openai" in PROVIDER_PRESETS
    assert len(PROVIDER_PRESETS) == 8
    assert infer_provider_from_model("claude-sonnet-5-6") == "anthropic"
    assert infer_provider_from_model("gpt-6.1-terra") == "openai"
    assert provider_display_name("anthropic", "zh") == "Anthropic Claude"
    assert provider_display_name("openai", "en") == "OpenAI"

    # 验证 Anthropic 原生请求格式转换（顶层 system + base64 image source 块 + 原生 /v1/messages 地址）
    anth_cli = MultimodalModelClient(ModelConfig(provider="anthropic", base_url="https://api.anthropic.com/v1", model="claude-sonnet-5-6", api_key="sk-ant-test"))
    assert anth_cli._is_anthropic_native() is True
    assert anth_cli._resolve_anthropic_native_url() == "https://api.anthropic.com/v1/messages"
    a_sys, a_msgs = anth_cli._convert_messages_to_anthropic_native([
        {"role": "system", "content": "SYS_TEST"},
        {"role": "user", "content": [
            {"type": "text", "text": "hello"},
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}},
        ]},
    ])
    assert a_sys == "SYS_TEST" and len(a_msgs) == 1 and a_msgs[0]["content"][1]["type"] == "image"
    assert a_msgs[0]["content"][1]["source"]["media_type"] == "image/jpeg"

    # 验证 Anthropic 与 OpenAI 英文模式下零残留中文
    for pv in ("anthropic", "openai"):
        pr_en = get_provider_runtime_profile(pv, lang="en")
        for fld in ("label", "best_reason", "value_reason", "prompt_label", "hint"):
            assert not any("\u4e00" <= ch <= "\u9fff" for ch in pr_en[fld]), f"Chinese leaked in {pv}.{fld}: {pr_en[fld]}"

    # 验证日志流程图解析与渲染（开始 -> 步骤含截图 -> 结束）
    with tempfile.TemporaryDirectory() as fl_tmp:
        tl_fl = TraceLogger(os.path.join(fl_tmp, "trace"), task_id="20261227_fl_01", save_images=True)
        tl_fl.log_event("task_start", {"user_goal": "测试流程图日志", "model": "claude-sonnet-5-6"})
        tl_fl.save_image(Image.new("RGB", (200, 120), (40, 90, 180)), "step_01_marked.jpg", sync=True)
        tl_fl.log_event("step", {
            "step_index": 1,
            "state": "ACTING",
            "action": {"type": "click", "intent_label": "点击目标按钮"},
            "model_meta": {"thought": "点一下", "prompt_tokens": 500, "completion_tokens": 40},
            "verifier_result": {"status": "CONFIRMED", "evidence": ["changed"]},
            "timings_ms": {"model_ms": 900, "exec_ms": 80, "settle_ms": 200},
        })
        tl_fl.log_event("task_end", {"ok": True, "steps": 1, "wall_clock_ms": 1180, "message": "完成"})
        tl_fl.close()
        fl_entries = list_log_entries(fl_tmp)
        fl_nodes = parse_log_flowchart(fl_entries[0], lang="zh")
        assert [n.kind for n in fl_nodes] == ["start", "step", "end"]
        assert len(fl_nodes[1].images) == 1
        fl_dlg = ModelSettingsDialog(ModelConfig(provider="anthropic", model="claude-sonnet-5-6"), project_root=fl_tmp)
        fl_dlg._refresh_logs_page(sync=True)
        assert fl_dlg._log_flowchart_view.nodes_count == 3 and fl_dlg._log_detail_stack.currentIndex() == 0
        fl_dlg.close()

    # 7) 验证中止时圆球右下角出现「继续」圆钮，且点击可无缝恢复/续跑、完成后自动隐藏
    assert orb.is_resume_available is False and not orb._btn_mini_resume.isVisibleTo(orb)
    orb.set_drawer_open(False)
    orb.set_resume_available(True)
    assert orb.is_resume_available is True and orb._btn_mini_resume.isVisibleTo(orb)
    assert orb._btn_mini_resume.y() > orb._btn_mini_mic.y() + 40, "Resume badge should sit at bottom-right of orb!"
    # 展开聊天框时自动隐藏角落徽标，收回后若仍处于可续跑态则自动复现
    orb.set_drawer_open(True)
    assert not orb._btn_mini_resume.isVisibleTo(orb)
    orb.set_drawer_open(False)
    assert orb._btn_mini_resume.isVisibleTo(orb)
    orb.set_resume_available(False)
    assert orb.is_resume_available is False and not orb._btn_mini_resume.isVisibleTo(orb)

    # 验证编排器中止任务记忆与一键续跑逻辑
    orch_res = AgentOrchestrator(project_root=ROOT, model_config=ModelConfig(api_key="dummy"))
    orch_res._current_goal = "打开记事本写一段总结"
    orch_res._last_step_narration = "双击打开记事本"
    # 模拟正在运行中被用户急停
    orch_res._stopped_goal = orch_res._current_goal
    orch_res._stopped_note = orch_res._last_step_narration
    assert orch_res.has_stopped_task is True and orch_res.has_resumable_task is True
    orch_res.clear_stopped_task()
    assert orch_res.has_stopped_task is False and orch_res.has_resumable_task is False

    # 8) 验证 v3.15 右键圆球框选聚焦：覆盖层 + 多模态高清局部特写注入 + 语音 0ms 直通聚焦 + 控制器联动
    from PySide6.QtCore import QRect
    from app.ui.region_selector import RegionSelectorOverlay, qt_global_rect_to_virtual_xywh

    assert not get_pixmap("crop", color="#111111", size=14).isNull()
    sel_ov = RegionSelectorOverlay()
    sel_ov.resize(800, 500)
    sel_ov.set_preview_selection_for_qa(QRect(100, 100, 260, 140), lang="zh")
    assert sel_ov._current_rect() == QRect(100, 100, 260, 140)
    vx_r = qt_global_rect_to_virtual_xywh(QRect(100, 100, 200, 120))
    assert vx_r[2] >= 100 and vx_r[3] >= 60

    # 验证 plan_next_action 在传入 focus_crop_image 时必附带第二张高清特写图且升级为 HIGH 分辨率
    captured_focus_call: Dict[str, Any] = {}

    class _DummyFocusClient(MultimodalModelClient):
        def _post_chat(self, messages, max_tokens=None, json_mode=False, media_resolution="MEDIA_RESOLUTION_MEDIUM", **kwargs):
            captured_focus_call["messages"] = messages
            captured_focus_call["media_resolution"] = media_resolution
            return ('{"thought":"精读框选区域","action":"done","is_answer_card":true,"message_to_user":"框选区域是一条报错提示"}', 120, 30, 80.0)

    fc_cli = _DummyFocusClient(ModelConfig(provider="gemini", model="gemini-3.6-flash", api_key="dummy"))
    fc_dec = fc_cli.plan_next_action(
        user_goal="这是什么意思？",
        step_index=1,
        image=Image.new("RGB", (400, 300), (240, 240, 240)),
        elements_summary="(无)",
        window_context="Code.exe",
        focus_region_norm=(100, 200, 500, 450),
        focus_crop_image=Image.new("RGB", (200, 120), (30, 40, 50)),
    )
    assert fc_dec.action == "done" and fc_dec.is_answer_card is True
    assert captured_focus_call["media_resolution"] == "MEDIA_RESOLUTION_HIGH"
    last_u_content = captured_focus_call["messages"][-1]["content"]
    img_blocks = [b for b in last_u_content if isinstance(b, dict) and b.get("type") == "image_url"]
    txt_joined = " ".join(b.get("text", "") for b in last_u_content if isinstance(b, dict) and b.get("type") == "text")
    assert len(img_blocks) == 2 and "[100,200]~[500,450]" in txt_joined and "重点精读" in txt_joined

    # 9. 验证 v3.16 视频暂停防双点（媒体静帧探针 + hotkey 窗口像素变化确认 + thought 内未转义引号恢复）与画图零偏移（50 格细网 + 正圆几何展开 + 坐标锚点记忆）
    from app.agent.orchestrator import _detect_media_toggle_mode, _expand_draw_decision_to_phys_strokes
    from app.perception.capture import CaptureFrame
    from app.perception.fusion import render_som_image

    # 9a) thought 内误夹杂未转义英文双引号（复现真实 091811 Step 5 日志）自动无损修复解析
    raw_bad_quote = (
        '{"thought":"根据纠偏直接发送空格键 `["space"]`。","intent_label":"暂停当前播放的视频","action":"hotkey","keys":["space"]}'
    )
    d_repaired = parse_decision_json(raw_bad_quote)
    assert not d_repaired.parse_error and d_repaired.action == "hotkey" and d_repaired.keys == ["space"]

    # 9b) 媒体播停开关识别（直达目标 + 中途纠偏均准确识别）
    assert _detect_media_toggle_mode("暂停这个视频。", [], d_repaired, "chrome.exe", "哔哩哔哩") == "pause"
    assert _detect_media_toggle_mode("把它放大。", ["[第5步] 暂停当前视频播放"], d_repaired, "chrome.exe", "哔哩哔哩") == "pause"
    assert _detect_media_toggle_mode("继续播放视频", [], d_repaired, "chrome.exe", "哔哩哔哩") == "play"
    assert _detect_media_toggle_mode("打开记事本", [], ModelDecision(action="click", intent_label="点按钮"), "notepad.exe", "记事本") == ""

    # 9c) 视频暂停静帧探针：静止冻结 -> CONFIRMED 禁止二次点击；仍在播放 -> UNKNOWN 引导点击
    snap_v = SemanticSnapshot(fg_hwnd=555, fg_title="bilibili", fg_process="chrome.exe", fg_rect=(0, 0, 1920, 1200))
    img_va = Image.new("RGB", (320, 200), (20, 20, 20))
    img_vb = Image.new("RGB", (320, 200), (20, 20, 20))
    for px_i in range(40, 120):
        for py_i in range(40, 100):
            img_vb.putpixel((px_i, py_i), (240, 240, 240))
    ver_paused = verify_action(
        action_type="hotkey",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap_v,
        after_snap=snap_v,
        before_image=img_va,
        after_image=img_vb,
        baseline_motion_ratio=0.0001,
        post_settle_diff=0.0001,
        is_dynamic_screen=False,
        media_toggle_mode="pause",
    )
    assert ver_paused.status == "CONFIRMED" and "静止冻结" in ver_paused.summary_for_model and "严禁再按空格" in ver_paused.summary_for_model

    ver_still_play = verify_action(
        action_type="hotkey",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap_v,
        after_snap=snap_v,
        before_image=img_va,
        after_image=img_vb,
        baseline_motion_ratio=0.025,
        post_settle_diff=0.025,
        is_dynamic_screen=True,
        media_toggle_mode="pause",
    )
    assert ver_still_play.status == "UNKNOWN" and "仍在持续动态播放" in ver_still_play.summary_for_model

    # 9d) 普通 hotkey（如 Ctrl+Z / Delete 清画布）触发窗口真实像素变化 -> CONFIRMED（不再误报 UNKNOWN diff=0.0000）
    snap_p = SemanticSnapshot(fg_hwnd=777, fg_title="无标题 - 画图", fg_process="mspaint.exe", fg_rect=(0, 0, 320, 200))
    ver_hk = verify_action(
        action_type="hotkey",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap_p,
        after_snap=snap_p,
        before_image=img_va,
        after_image=img_vb,
    )
    assert ver_hk.status == "CONFIRMED" and any("hotkey_ui_changed" in e for e in ver_hk.evidence)

    # 9e) 多笔画 draw_strokes 在「选择」工具下几乎无落墨（bbox_px<40）-> 报错提醒切回画笔，绝不误判已落墨
    img_p_tiny = img_va.copy()
    for px_i in range(80, 83):
        for py_i in range(80, 83):
            img_p_tiny.putpixel((px_i, py_i), (255, 255, 255))
    ver_no_ink = verify_action(
        action_type="draw_strokes",
        exec_result=ActionResult(True, "DISPATCHED"),
        before_snap=snap_p,
        after_snap=snap_p,
        before_image=img_va,
        after_image=img_p_tiny,
        stroke_bbox_virtual=(50, 50, 200, 150),
        stroke_count=7,
    )
    assert ver_no_ink.status == "UNKNOWN" and "选择" in ver_no_ink.summary_for_model

    # 9f) 正圆 circles + rects 解析、1920x1200 1:1 真实物理正圆展开、历史坐标锚点保留、50 格细网线渲染
    d_draw = parse_decision_json(
        json.dumps(
            {
                "thought": "画奔驰标准正圆",
                "intent_label": "画正圆外环与内环",
                "action": "draw_strokes",
                "circles": [[500, 560, 200], [500, 560, 180]],
                "rects": [[200, 300, 300, 400]],
                "strokes": [[[500, 560], [500, 360]]],
            },
            ensure_ascii=False,
        )
    )
    assert not d_draw.parse_error and d_draw.circles and len(d_draw.circles) == 2 and d_draw.rects and len(d_draw.rects) == 1
    fr_1610 = CaptureFrame(
        image=Image.new("RGB", (1920, 1200), (255, 255, 255)),
        origin_x=0,
        origin_y=0,
        width=1920,
        height=1200,
        backend="test",
        timestamp=0.0,
        elapsed_ms=0.0,
    )
    phys_all = _expand_draw_decision_to_phys_strokes(d_draw, fr_1610)
    assert len(phys_all) == 4  # 1 stroke + 2 circles + 1 rect
    ring_outer = phys_all[1]
    rw_px = max(p[0] for p in ring_outer) - min(p[0] for p in ring_outer)
    rh_px = max(p[1] for p in ring_outer) - min(p[1] for p in ring_outer)
    assert abs(rw_px - rh_px) <= 3 and abs(rw_px - 480) <= 6, f"Circle must be 1:1 round on 1920x1200, got {rw_px}x{rh_px}"

    # 历史坐标锚点记忆校验（避免下轮同心轮毂偏移）
    class _DummyDrawClient(MultimodalModelClient):
        def _post_chat(self, messages, max_tokens=None, json_mode=False, media_resolution="MEDIA_RESOLUTION_MEDIUM", **kwargs):
            self._last_msgs = messages
            return (
                json.dumps(
                    {
                        "thought": "画车轮",
                        "intent_label": "画同心正圆车轮",
                        "action": "draw_strokes",
                        "circles": [[380, 620, 48], [640, 620, 48]],
                        "strokes": [[[280, 520], [720, 520]]],
                    },
                    ensure_ascii=False,
                ),
                100,
                40,
                50.0,
            )

    dc_cli = _DummyDrawClient(ModelConfig(provider="gemini", model="gemini-3.6-flash", api_key="dummy"))
    dc_cli.plan_next_action(
        user_goal="画卡通小汽车",
        step_index=1,
        image=Image.new("RGB", (1280, 800), (255, 255, 255)),
        elements_summary="(无)",
        window_context="mspaint.exe",
        drawing_mode=True,
    )
    assert dc_cli._history_turns and '"circles": [[380, 620, 48], [640, 620, 48]]' in dc_cli._history_turns[-1]["assistant_json"]
    assert '"anchors": ["S1@(500,520)[280..720,520..520]"]' in dc_cli._history_turns[-1]["assistant_json"]
    # 50 格细网线渲染校验
    som_draw = render_som_image(fr_1610.image, [], 0, 0, draw_ruler=True, drawing_mode=True, target_max_edge=1280)
    assert som_draw.size == (1280, 800)

    # 10. 验证 v3.17 Kimi K3 reasoning_effort="low" + 空 content 自动抢救 + 缺 action 绝不静默变 fail + 语音持久客户端与兜底
    d_missing_act = parse_decision_json('{"thought":"I need paint","width":1920}')
    assert d_missing_act.parse_error == "missing_action_key", f"Missing action must be parse_error, got: {d_missing_act}"

    kimi_prof = get_provider_runtime_profile("kimi")
    assert kimi_prof["thinking_param"] == "reasoning_effort_low" and kimi_prof["max_tokens_floor"] >= 2048

    # 模拟 Kimi K3 第 1 次思考耗尽 max_tokens 返回空 content -> 自动触发 1 次高预算低思考抢救并成功拿到合法 JSON！
    kimi_sent_payloads: List[Dict[str, Any]] = []

    class _MockKimiK3Client(MultimodalModelClient):
        def _send_http_json(self, url, body, headers, on_retry=None, first_read_timeout=None):
            pl = json.loads(body.decode("utf-8"))
            kimi_sent_payloads.append(pl)
            if len(kimi_sent_payloads) == 1:
                resp = {
                    "choices": [
                        {
                            "finish_reason": "length",
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "reasoning_content": "I need operate GUI paint window with red outline and add details...",
                            },
                        }
                    ],
                    "usage": {"prompt_tokens": 500, "completion_tokens": 2048},
                }
                return 200, json.dumps(resp), 120.0
            resp2 = {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "role": "assistant",
                            "content": '{"thought":"补画车轮","intent_label":"画正圆车轮","action":"draw_strokes","circles":[[380,620,48]]}',
                            "reasoning_content": "short thought",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 520, "completion_tokens": 90},
            }
            return 200, json.dumps(resp2), 80.0

    mk3 = _MockKimiK3Client(
        ModelConfig(provider="kimi", base_url="https://api.moonshot.cn/v1", model="kimi-k3.1-pro-highspeed", api_key="dummy")
    )
    k3_txt, k3_pt, k3_ct, _k3_ms = mk3._post_chat(
        [{"role": "system", "content": "json"}, {"role": "user", "content": "画车轮"}],
        json_mode=True,
    )
    assert len(kimi_sent_payloads) == 2
    assert kimi_sent_payloads[0].get("reasoning_effort") == "low" and "thinking" not in kimi_sent_payloads[0]
    assert kimi_sent_payloads[1].get("max_tokens", 0) >= 2400
    assert [m["role"] for m in kimi_sent_payloads[1]["messages"]] == ["system", "user"]
    k3_dec = parse_decision_json(k3_txt)
    assert not k3_dec.parse_error and k3_dec.action == "draw_strokes" and k3_dec.circles and len(k3_dec.circles) == 1
    assert k3_pt == 1020 and k3_ct == 2138

    # 模拟 Kimi K2 旧接口不支持 reasoning_effort (HTTP 400) -> 自动降级为 thinking.disabled 并缓存
    k2_calls: List[Dict[str, Any]] = []

    class _MockKimiK2Client(MultimodalModelClient):
        def _send_http_json(self, url, body, headers, on_retry=None, first_read_timeout=None):
            pl = json.loads(body.decode("utf-8"))
            k2_calls.append(pl)
            if "reasoning_effort" in pl:
                return 400, '{"error":{"message":"unknown parameter reasoning_effort"}}', 40.0
            return 200, json.dumps({"choices": [{"message": {"content": '{"action":"done","message_to_user":"ok"}'}}]}), 50.0

    mk2 = _MockKimiK2Client(
        ModelConfig(provider="kimi", base_url="https://api.moonshot.cn/v1", model="kimi-k2.6", api_key="dummy")
    )
    k2_txt, _, _, _ = mk2._post_chat([{"role": "user", "content": "hi"}], json_mode=True)
    assert len(k2_calls) == 2 and k2_calls[1].get("thinking") == {"type": "disabled"} and mk2._openai_caps["reasoning_effort_low"] is False
    assert parse_decision_json(k2_txt).action == "done"

    # 真实客户端启动 + 首次引导 + 预热秒开 macOS 动效设置中心 + 默认正上方居中 + 极简就绪胶囊 + 框选联动校验 + 退出端到端冒烟
    from app.main import SkydiveDesktopApp

    real_ctrl = SkydiveDesktopApp(app)
    real_ctrl.launch(skip_first_run_onboarding=True)
    app.processEvents()
    # 验证真实客户端框选回调 -> HUD 聚焦框 & 菜单切换 -> 消费与清除
    demo_crop = Image.new("RGB", (180, 100), (45, 95, 160))
    real_ctrl._on_region_selected((120, 140, 180, 100), demo_crop)
    assert real_ctrl._focus_region is not None and real_ctrl._bar._has_focus_region is True
    assert real_ctrl._voice.has_focus_region is not None and real_ctrl._voice.has_focus_region() is True
    consumed = real_ctrl._consume_focus_region_for_task()
    assert consumed is not None and consumed[0] == (120, 140, 180, 100) and real_ctrl._focus_region is None
    real_ctrl._clear_focus_region()
    assert real_ctrl._bar._has_focus_region is False
    # 恢复验证启动就绪胶囊（重新触发一次 launch 就绪提示检查）
    real_ctrl._bar.show_action_status("ready", f"已就绪（{strip_model_display(real_ctrl._model_config.model)}）", auto_hide_ms=0)
    app.processEvents()
    ready_txt = real_ctrl._bar._status_pill._lbl.text()
    assert ("已就绪（" in ready_txt or "Ready (" in ready_txt) and "单击开麦" not in ready_txt, (
        f"Startup pill should be concise ready(model) only, got: {ready_txt}"
    )
    scr_avail = app.primaryScreen().availableGeometry()
    orb_global_center = real_ctrl._bar._orb.mapToGlobal(real_ctrl._bar._orb.rect().center())
    assert abs(orb_global_center.x() - (scr_avail.left() + scr_avail.width() // 2)) <= 6, (
        f"Real orb should start horizontally centered under webcam: {orb_global_center} vs {scr_avail}"
    )
    assert real_ctrl._bar.y() <= scr_avail.top() + 12, f"Real orb should start at top edge under webcam: y={real_ctrl._bar.y()}"
    real_ctrl.open_onboarding_wizard()
    app.processEvents()
    assert real_ctrl._onboarding_dlg is not None and real_ctrl._onboarding_dlg.isVisible()
    assert isinstance(real_ctrl._onboarding_dlg._lang_grid_box, LiquidGlassGridContainer)
    assert isinstance(real_ctrl._onboarding_dlg._step_indicator, LiquidGlassStepIndicator)
    real_ctrl._onboarding_dlg.close()

    # 验证预热后点击设置中心秒弹（<250ms）且启动 60 FPS macOS 过渡动画层
    import time as _t_bench

    real_ctrl._prewarm_settings_window()
    app.processEvents()
    t_open0 = _t_bench.perf_counter()
    real_ctrl.open_settings_dialog()
    open_ms = (_t_bench.perf_counter() - t_open0) * 1000.0
    app.processEvents()
    assert real_ctrl._settings_dlg is not None
    ov = getattr(real_ctrl._settings_dlg, "_macos_trans_ov", None)
    assert real_ctrl._settings_dlg.isVisible() or (ov is not None and ov.isVisible()), "Settings window or macOS transition overlay should be visible!"
    assert open_ms < 250.0, f"Prewarmed Settings open too slow: {open_ms:.1f}ms"
    if ov is not None:
        ov.hide()
        ov.deleteLater()
        real_ctrl._settings_dlg._macos_trans_ov = None
    real_ctrl._cleanup()

    from app.execution.win32_input import _catmull_rom_resample, release_all_modifiers

    # v3.18 锐角保真校验：正方形/三角形 90°/120° 顶点绝不被 Catmull-Rom 甩成圆角飘逸曲线，而平缓圆弧仍保持丝滑曲线
    sq_pts = _catmull_rom_resample([(100, 100), (300, 100), (300, 300), (100, 300), (100, 100)], px_per_step=10.0)
    assert all(
        (x in (100, 300) and 100 <= y <= 300) or (y in (100, 300) and 100 <= x <= 300)
        for x, y in sq_pts
    ), f"Square edges bowed by spline! Sample: {sq_pts[:12]}"
    tri_pts = _catmull_rom_resample([(200, 400), (300, 200), (400, 400), (200, 400)], px_per_step=10.0)
    assert (200, 400) in tri_pts and (300, 200) in tri_pts and (400, 400) in tri_pts
    # 底边 (400,400)->(200,400) 所有点 y 必须严格为 400，绝不下弯成饭团！
    idx_br = tri_pts.index((400, 400))
    assert all(y == 400 for _, y in tri_pts[idx_br:]), f"Triangle base bowed! {tri_pts[idx_br:]}"
    # 平缓曲线仍保持平滑插值
    arc_pts = _catmull_rom_resample([(100, 200), (160, 175), (220, 170), (280, 175), (340, 200)], px_per_step=10.0)
    assert len(arc_pts) >= 18

    release_all_modifiers()
    print(f"[4] Trace logger, v3.13 LiquidGlass/AnimatedIcons/BusyGray/TrashDrop/PrewarmSettings({open_ms:.1f}ms) + v3.18 SharpCorners: PASS")


def main() -> int:
    test_risk_gate()
    test_state_machine()
    test_json_parser_and_verifier()
    test_trace_and_settings_ui()
    print("\nALL DAY 6-7 AGENT PIPELINE CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
