"""Day 1 级原始可观测性：JSONL Trace 与前后关键帧归档器。

每步完整落盘：时间戳、任务 ID、步骤序号、前后截图路径、UIA/OCR 元素统计、
模型输入/输出、动作参数、风险门禁判定、校验状态、各阶段耗时（ms）与 Token/费用估算。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import html
import json
import os
import time
import uuid
from dataclasses import asdict, dataclass, field
from typing import Any, Dict, Optional

from PIL import Image, ImageDraw


@dataclass
class StepTraceRecord:
    task_id: str
    step_index: int
    timestamp: float
    state: str
    user_goal: str
    action: Dict[str, Any] = field(default_factory=dict)
    risk: Dict[str, Any] = field(default_factory=dict)
    perception_meta: Dict[str, Any] = field(default_factory=dict)
    model_meta: Dict[str, Any] = field(default_factory=dict)
    execution_result: Dict[str, Any] = field(default_factory=dict)
    verifier_result: Dict[str, Any] = field(default_factory=dict)
    timings_ms: Dict[str, float] = field(default_factory=dict)
    before_image: str = ""
    som_image: str = ""
    after_image: str = ""
    note: str = ""


class TraceLogger:
    """每个任务独立建目录 `trace/<YYYYMMDD_HHMMSS>_<short_id>/`，异步快速保存 JPEG 截图与 JSONL。"""

    def __init__(self, base_dir: str, task_id: Optional[str] = None, save_images: bool = True) -> None:
        self.task_id = task_id or f"{time.strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:6]}"
        self.save_images = save_images
        self.task_dir = os.path.join(base_dir, self.task_id)
        os.makedirs(self.task_dir, exist_ok=True)
        self.jsonl_path = os.path.join(self.task_dir, "trace.jsonl")
        self._io_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="trace_io")

    def save_image(self, image: Optional[Image.Image], filename: str, sync: bool = False) -> str:
        """异步保存 JPEG 截图（主循环耗时 ~0ms，彻底消除原先同步 PNG 压缩卡顿 1 秒的问题）。"""
        if image is None or not self.save_images:
            return ""
        if filename.lower().endswith(".png"):
            filename = filename[:-4] + ".jpg"
        path = os.path.join(self.task_dir, filename)
        img_copy = image.convert("RGB")

        def _write() -> None:
            try:
                img_copy.save(path, format="JPEG", quality=75)
            except Exception:
                pass

        if sync:
            _write()
        else:
            self._io_pool.submit(_write)
        return path

    def close(self) -> None:
        self._io_pool.shutdown(wait=True)
        try:
            self.export_html_report()
        except Exception:
            pass

    def export_html_report(self) -> str:
        """生成带红色落点十字星的可视化诊断页 `report.html`，双击 2 秒看懂每一步为什么对/错。"""
        if not os.path.exists(self.jsonl_path):
            return ""
        goal = ""
        model = ""
        end_msg = ""
        cards: list[str] = []
        with open(self.jsonl_path, encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                et = obj.get("event_type")
                if et == "task_start":
                    goal = str(obj.get("user_goal", ""))
                    model = str(obj.get("model", ""))
                elif et in ("task_done", "task_end") and obj.get("message"):
                    end_msg = str(obj.get("message", ""))
                elif et == "step":
                    step_idx = obj.get("step_index")
                    state = str(obj.get("state", ""))
                    act = obj.get("action") or {}
                    mm = obj.get("model_meta") or {}
                    vr = obj.get("verifier_result") or {}
                    tm = obj.get("timings_ms") or {}
                    before_p = str(obj.get("before_image", ""))
                    marked_name = ""
                    pos = act.get("target_pos")
                    if before_p and os.path.exists(before_p):
                        if isinstance(pos, list) and len(pos) == 2:
                            try:
                                im = Image.open(before_p).convert("RGB")
                                draw = ImageDraw.Draw(im)
                                x, y = int(pos[0]), int(pos[1])
                                draw.ellipse((x - 18, y - 18, x + 18, y + 18), outline=(239, 68, 68), width=4)
                                draw.line((x - 28, y, x + 28, y), fill=(239, 68, 68), width=3)
                                draw.line((x, y - 28, x, y + 28), fill=(239, 68, 68), width=3)
                                marked_name = f"step_{int(step_idx):02d}_marked.jpg"
                                im.save(os.path.join(self.task_dir, marked_name), format="JPEG", quality=78)
                            except Exception:
                                marked_name = os.path.basename(before_p)
                        else:
                            marked_name = os.path.basename(before_p)
                    img_html = (
                        f'<img src="{html.escape(marked_name)}" style="max-width:100%;border-radius:8px;border:1px solid #334155;" />'
                        if marked_name
                        else "<div style='color:#94a3b8'>无截图</div>"
                    )
                    cards.append(
                        f"<div style='background:#1e293b;padding:14px;border-radius:12px;margin-bottom:16px;'>"
                        f"<div style='font-weight:700;color:#f8fafc;margin-bottom:6px;'>"
                        f"第 {step_idx} 步 [{html.escape(state)}] — {html.escape(str(act.get('intent_label') or act.get('type') or ''))}</div>"
                        f"<div style='color:#93c5fd;font-size:13px;margin-bottom:4px;'>思考：{html.escape(str(mm.get('thought') or mm.get('parse_error') or ''))}</div>"
                        f"<div style='color:#cbd5e1;font-size:12px;margin-bottom:4px;'>动作：{html.escape(json.dumps(act, ensure_ascii=False))}</div>"
                        f"<div style='color:#a7f3d0;font-size:12px;margin-bottom:8px;'>校验：{html.escape(str(vr.get('status','')))} {html.escape(str(vr.get('evidence','')))} | 耗时(ms)：{html.escape(json.dumps(tm, ensure_ascii=False))}</div>"
                        f"{img_html}</div>"
                    )

        page = (
            "<!doctype html><html><head><meta charset='utf-8'>"
            f"<title>Trace 诊断 - {html.escape(self.task_id)}</title></head>"
            "<body style='background:#0f172a;color:#e2e8f0;font-family:Microsoft YaHei UI,sans-serif;max-width:1100px;margin:20px auto;padding:0 16px;'>"
            f"<h2>任务诊断回放：{html.escape(goal)}</h2>"
            f"<p style='color:#94a3b8;'>Trace: {html.escape(self.task_id)} | 模型: {html.escape(model)} | 结果: {html.escape(end_msg)}</p>"
            "<p style='color:#fca5a5;font-size:13px;'>红色十字准星 = AI 实际点击落点位置，一眼看清点准还是点偏。</p>"
            + "\n".join(cards)
            + "</body></html>"
        )
        out_path = os.path.join(self.task_dir, "report.html")
        with open(out_path, "w", encoding="utf-8") as f:
            f.write(page)
        return out_path

    def log_event(self, event_type: str, payload: Dict[str, Any]) -> None:
        entry = {
            "event_type": event_type,
            "task_id": self.task_id,
            "timestamp": time.time(),
            **payload,
        }
        with open(self.jsonl_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    def log_step(self, record: StepTraceRecord) -> None:
        entry = {"event_type": "step", **asdict(record)}
        with open(self.jsonl_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
