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

    # 验证 v3.5 按 UI 拓扑边界切分的安全微批闸门 sanitize_action_batch
    from app.agent.model_client import ModelDecision
    from app.agent.orchestrator import sanitize_action_batch, validate_action_target
    from app.agent.planner import ThinkingBrainClient, is_multi_step_goal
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

    # (c) 严禁 right_click -> type_text('wt') 与 win+r -> type_text
    kept3, rsn3 = sanitize_action_batch([
        ModelDecision(action="right_click", norm_x=0.5, norm_y=0.5),
        ModelDecision(action="type_text", text="wt"),
    ])
    assert len(kept3) == 1 and "right_click" in rsn3

    kept_wr, rsn_wr = sanitize_action_batch([
        ModelDecision(action="hotkey", keys=["win", "r"]),
        ModelDecision(action="type_text", text="notepad"),
    ])
    assert len(kept_wr) == 1 and "switch_hotkey" in rsn_wr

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

    # 验证 Google 原生 REST 路由与旧 /openai 地址自动迁移 + 1152/1024 配置不再被强改 1280 + 双脑配置解析
    g_cfg = ModelConfig(
        provider="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai",
        model="gemini-3-flash-preview",
        api_key="test-gemini-key",
        planner_enabled=True,
        planner_provider="deepseek",
        planner_model="deepseek-flash",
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
        "https://generativelanguage.googleapis.com/v1beta/models/gemini-3-flash-preview:generateContent"
    )
    sys_i, contents, has_img = g_client._convert_messages_to_gemini_native([
        {"role": "system", "content": "sys"},
        {"role": "user", "content": [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,AAAA"}}]},
    ])
    assert sys_i is not None and has_img is True and contents[0]["parts"][1]["inlineData"]["mimeType"] == "image/jpeg"

    with tempfile.TemporaryDirectory() as cfg_tmp:
        cpath = os.path.join(cfg_tmp, "cfg.json")
        ModelConfig(max_image_edge=1024, timeout_sec=8.5).save(cpath)
        reloaded = ModelConfig.load(cpath)
        assert reloaded.max_image_edge == 1024, f"max_image_edge was overridden to {reloaded.max_image_edge}"
        assert reloaded.timeout_sec <= 9.0

    p_cfg = g_cfg.resolve_planner_config()
    assert p_cfg.provider == "deepseek" and p_cfg.model == "deepseek-flash" and p_cfg.api_key == "test-ds-key"
    brain = ThinkingBrainClient(g_cfg)
    assert brain.enabled and brain.label == "deepseek/deepseek-flash"
    assert is_multi_step_goal("打开Chrome访问今日头条然后复制一篇文章保存到桌面txt") is True
    assert is_multi_step_goal("关闭回收站") is False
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
            model="gemini-3-flash-preview",
            api_key="dummy-g",
            planner_enabled=True,
            planner_provider="deepseek",
            planner_model="deepseek-flash",
            provider_profiles={"deepseek": {"api_key": "dummy-d", "model": "deepseek-flash", "base_url": "https://api.deepseek.com/v1", "proxy_url": ""}},
        )
    )
    collected = dlg._collect_config()
    assert collected.planner_enabled is True and collected.planner_provider == "deepseek" and collected.planner_model == "deepseek-flash"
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

    orb.set_mic_active(True)
    orb.set_audio_level(0.6)
    orb.show_action_status("acting", "🖱 点击「热点」")
    assert orb._status_pill.isVisible()
    orb.show_answer_card("📋 查询结果", "1. 第一条新闻\n2. 第二条新闻")
    assert orb._answer_card.isVisible()
    assert "第一条新闻" in orb._answer_card._body.toPlainText()
    orb.hide_answer_card()
    orb.dodge_point_virtual(10, 10)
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
    assert tts._echo_tail_sec >= 0.55 and tts.time_since_spoke_ms() > 1e6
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

    from app.execution.win32_input import release_all_modifiers

    release_all_modifiers()
    print("[4] Trace logger, SettingsDialog, v3.2 Orb, v3.5.1 Hotkeys, v3.6 SenseVoice/BargeIn/PreCapture: PASS")


def main() -> int:
    test_risk_gate()
    test_state_machine()
    test_json_parser_and_verifier()
    test_trace_and_settings_ui()
    print("\nALL DAY 6-7 AGENT PIPELINE CHECKS PASSED!")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
