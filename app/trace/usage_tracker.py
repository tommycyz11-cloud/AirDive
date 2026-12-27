"""v3.10 全量 Token 消耗追踪器（按服务商/模型统计 + 历史 trace 自动回填）与日志管理器。"""

from __future__ import annotations

import csv
from dataclasses import dataclass, field
import datetime
import json
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any, Dict, List, Optional, Tuple


_LEDGER_LOCK = threading.Lock()
import sys

_DEFAULT_PROJECT_ROOT = (
    Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parents[2]
)


def infer_provider_from_model(model_name: str, fallback: str = "custom") -> str:
    m = (model_name or "").strip().lower()
    if not m:
        return fallback
    if "gemini" in m:
        return "gemini"
    if "claude" in m or "anthropic" in m:
        return "anthropic"
    if m.startswith(("gpt-", "o1", "o3", "o4", "chatgpt-")) or any(k in m for k in ("terra", "luna", "astra", "openai")):
        return "openai"
    if "deepseek" in m:
        return "deepseek"
    if "kimi" in m or "moonshot" in m:
        return "kimi"
    if "qwen" in m or "qvq" in m or "dashscope" in m:
        return "qwen"
    if m.startswith("hy") or "hunyuan" in m:
        return "tencent_hy"
    return fallback


def provider_display_name(provider: str, lang: str = "zh") -> str:
    p = (provider or "custom").strip().lower()
    names = {
        "zh": {
            "gemini": "Google Gemini",
            "anthropic": "Anthropic Claude",
            "openai": "OpenAI",
            "tencent_hy": "腾讯混元",
            "qwen": "通义千问 Qwen",
            "kimi": "Kimi (月之暗面)",
            "deepseek": "DeepSeek",
            "custom": "自定义 / OpenAI 兼容",
        },
        "en": {
            "gemini": "Google Gemini",
            "anthropic": "Anthropic Claude",
            "openai": "OpenAI",
            "tencent_hy": "Tencent Hunyuan",
            "qwen": "Alibaba Qwen",
            "kimi": "Kimi (Moonshot)",
            "deepseek": "DeepSeek",
            "custom": "Custom API",
        },
    }
    return names.get(lang if lang in names else "zh", names["zh"]).get(p, provider or "Custom")


def get_usage_ledger_path(project_root: Optional[str] = None) -> Path:
    root = Path(project_root) if project_root else _DEFAULT_PROJECT_ROOT
    return root / "trace" / "token_usage.jsonl"


def record_token_usage(
    *,
    provider: str,
    model: str,
    prompt_tokens: int,
    completion_tokens: int,
    source: str = "agent",
    project_root: Optional[str] = None,
    ts: Optional[float] = None,
) -> None:
    """线程安全追加单次模型调用 Token 消耗至 `trace/token_usage.jsonl`（耗时 <0.2ms，绝不抛异常影响主链路）。"""
    pt = max(0, int(prompt_tokens or 0))
    ct = max(0, int(completion_tokens or 0))
    if pt == 0 and ct == 0:
        return
    try:
        ledger_path = get_usage_ledger_path(project_root)
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        prov = (provider or "").strip().lower() or infer_provider_from_model(model)
        rec = {
            "ts": float(ts if ts is not None else time.time()),
            "provider": prov,
            "model": (model or "").strip(),
            "prompt_tokens": pt,
            "completion_tokens": ct,
            "total_tokens": pt + ct,
            "source": (source or "agent").strip(),
        }
        line = json.dumps(rec, ensure_ascii=False) + "\n"
        with _LEDGER_LOCK:
            with open(ledger_path, "a", encoding="utf-8") as f:
                f.write(line)
    except Exception:
        pass


@dataclass
class ModelUsageStat:
    model: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0
    last_ts: float = 0.0


@dataclass
class ProviderUsageStat:
    provider: str
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    calls: int = 0
    last_ts: float = 0.0
    models: Dict[str, ModelUsageStat] = field(default_factory=dict)


@dataclass
class UsageSummary:
    total_prompt: int = 0
    total_completion: int = 0
    total_tokens: int = 0
    total_calls: int = 0
    providers: List[ProviderUsageStat] = field(default_factory=list)


def _iter_all_usage_events(project_root: Optional[str] = None) -> List[Dict[str, Any]]:
    """合并 `trace/token_usage.jsonl` 与历史 `trace/*/trace.jsonl`（按 1 秒窗口+模型+token 去重，首次打开立即可见全部历史消耗）。"""
    root = Path(project_root) if project_root else _DEFAULT_PROJECT_ROOT
    trace_dir = root / "trace"
    ledger_path = trace_dir / "token_usage.jsonl"

    events: List[Dict[str, Any]] = []
    seen_keys = set()

    if ledger_path.is_file():
        try:
            with open(ledger_path, "r", encoding="utf-8") as f:
                for raw in f:
                    line = raw.strip()
                    if not line:
                        continue
                    try:
                        obj = json.loads(line)
                    except Exception:
                        continue
                    pt = max(0, int(obj.get("prompt_tokens", 0) or 0))
                    ct = max(0, int(obj.get("completion_tokens", 0) or 0))
                    if pt == 0 and ct == 0:
                        continue
                    ts = float(obj.get("ts", 0.0) or 0.0)
                    model = str(obj.get("model", "") or "").strip()
                    prov = str(obj.get("provider", "") or "").strip().lower() or infer_provider_from_model(model)
                    sig = (int(ts // 2), prov, model, pt, ct)
                    seen_keys.add(sig)
                    events.append(
                        {
                            "ts": ts,
                            "provider": prov,
                            "model": model or "unknown",
                            "prompt_tokens": pt,
                            "completion_tokens": ct,
                            "total_tokens": pt + ct,
                            "source": str(obj.get("source", "agent") or "agent"),
                        }
                    )
        except Exception:
            pass

    # 若用户之前已跑过很多 trace 任务（还没启用 token_usage.jsonl 之前的历史记录），自动回填进来！
    # 注意：如果存在清空标记 `_usage_reset_ts`，则只统计清空时刻之后的记录。
    reset_ts = 0.0
    marker_path = trace_dir / ".usage_reset_ts"
    if marker_path.is_file():
        try:
            reset_ts = float(marker_path.read_text(encoding="utf-8").strip() or "0")
        except Exception:
            reset_ts = 0.0

    if trace_dir.is_dir():
        for tfile in trace_dir.glob("*/trace.jsonl"):
            try:
                cur_model = ""
                with open(tfile, "r", encoding="utf-8") as f:
                    for raw in f:
                        line = raw.strip()
                        if not line:
                            continue
                        try:
                            obj = json.loads(line)
                        except Exception:
                            continue
                        et = obj.get("event_type")
                        ts = float(obj.get("timestamp", 0.0) or 0.0)
                        if et == "task_start":
                            cur_model = str(obj.get("model", "") or "").strip()
                            continue
                        if ts < reset_ts:
                            continue
                        pt = 0
                        ct = 0
                        model = cur_model
                        if et == "step":
                            mm = obj.get("model_meta") or {}
                            pt = max(0, int(mm.get("prompt_tokens", 0) or 0))
                            ct = max(0, int(mm.get("completion_tokens", 0) or 0))
                            model = str(mm.get("model", "") or cur_model).strip()
                        elif et == "task_done":
                            pt = max(0, int(obj.get("prompt_tokens", 0) or 0))
                            ct = max(0, int(obj.get("completion_tokens", 0) or 0))
                        else:
                            continue
                        if pt == 0 and ct == 0:
                            continue
                        prov = infer_provider_from_model(model)
                        # 与 ledger 2 秒容差去重（防止同一调用同时计两次）
                        dup = False
                        for off in (-1, 0, 1):
                            if (int(ts // 2) + off, prov, model, pt, ct) in seen_keys:
                                dup = True
                                break
                        if dup:
                            continue
                        seen_keys.add((int(ts // 2), prov, model, pt, ct))
                        events.append(
                            {
                                "ts": ts,
                                "provider": prov,
                                "model": model or "unknown",
                                "prompt_tokens": pt,
                                "completion_tokens": ct,
                                "total_tokens": pt + ct,
                                "source": "agent",
                            }
                        )
            except Exception:
                continue

    return events


def aggregate_token_usage(
    project_root: Optional[str] = None,
    *,
    range_days: Optional[int] = None,
) -> UsageSummary:
    """按服务商与模型聚合指定时间窗口内的 Token 消耗（range_days=None 全部，1=今日，7=近7天，30=近30天）。"""
    events = _iter_all_usage_events(project_root)
    cutoff = 0.0
    if range_days is not None and range_days > 0:
        if range_days == 1:
            now_dt = datetime.datetime.now()
            start_day = datetime.datetime(now_dt.year, now_dt.month, now_dt.day)
            cutoff = start_day.timestamp()
        else:
            cutoff = time.time() - range_days * 86400.0

    by_prov: Dict[str, ProviderUsageStat] = {}
    summary = UsageSummary()

    for ev in events:
        ts = float(ev.get("ts", 0.0) or 0.0)
        if cutoff > 0.0 and ts < cutoff:
            continue
        prov = str(ev.get("provider", "custom"))
        model = str(ev.get("model", "unknown"))
        pt = int(ev.get("prompt_tokens", 0))
        ct = int(ev.get("completion_tokens", 0))
        tot = pt + ct

        summary.total_prompt += pt
        summary.total_completion += ct
        summary.total_tokens += tot
        summary.total_calls += 1

        ps = by_prov.get(prov)
        if ps is None:
            ps = ProviderUsageStat(provider=prov)
            by_prov[prov] = ps
        ps.prompt_tokens += pt
        ps.completion_tokens += ct
        ps.total_tokens += tot
        ps.calls += 1
        if ts > ps.last_ts:
            ps.last_ts = ts

        ms = ps.models.get(model)
        if ms is None:
            ms = ModelUsageStat(model=model)
            ps.models[model] = ms
        ms.prompt_tokens += pt
        ms.completion_tokens += ct
        ms.total_tokens += tot
        ms.calls += 1
        if ts > ms.last_ts:
            ms.last_ts = ts

    summary.providers = sorted(by_prov.values(), key=lambda x: x.total_tokens, reverse=True)
    return summary


def reset_token_usage(project_root: Optional[str] = None) -> None:
    """清空持久化 Token 账本并写入重置水位线（不删除用户的 trace 任务日志本身）。"""
    root = Path(project_root) if project_root else _DEFAULT_PROJECT_ROOT
    trace_dir = root / "trace"
    trace_dir.mkdir(parents=True, exist_ok=True)
    ledger_path = trace_dir / "token_usage.jsonl"
    marker_path = trace_dir / ".usage_reset_ts"
    with _LEDGER_LOCK:
        if ledger_path.exists():
            try:
                ledger_path.unlink()
            except Exception:
                ledger_path.write_text("", encoding="utf-8")
        marker_path.write_text(f"{time.time():.6f}", encoding="utf-8")


def export_usage_csv(out_path: str, project_root: Optional[str] = None, *, range_days: Optional[int] = None) -> int:
    summary = aggregate_token_usage(project_root, range_days=range_days)
    rows = 0
    with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["Provider", "Model", "Prompt Tokens", "Completion Tokens", "Total Tokens", "Calls", "Last Used"])
        for ps in summary.providers:
            for ms in sorted(ps.models.values(), key=lambda x: x.total_tokens, reverse=True):
                ts_s = (
                    datetime.datetime.fromtimestamp(ms.last_ts).strftime("%Y-%m-%d %H:%M:%S")
                    if ms.last_ts > 0
                    else ""
                )
                w.writerow([ps.provider, ms.model, ms.prompt_tokens, ms.completion_tokens, ms.total_tokens, ms.calls, ts_s])
                rows += 1
    return rows


# ── 日志浏览与管理后端 ──────────────────────────────────────────────────────


@dataclass
class LogEntrySummary:
    entry_id: str
    kind: str  # "task" | "voice" | "error"
    title: str
    subtitle: str
    timestamp: float
    path: str  # file or task directory
    jsonl_path: str
    report_path: str = ""
    model: str = ""
    status: str = ""
    steps: int = 0
    tokens: int = 0
    size_bytes: int = 0


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        if path.is_file():
            return path.stat().st_size
        for p in path.rglob("*"):
            if p.is_file():
                try:
                    total += p.stat().st_size
                except Exception:
                    pass
    except Exception:
        pass
    return total


def format_bytes(n: int) -> str:
    if n < 1024:
        return f"{n} B"
    if n < 1024 * 1024:
        return f"{n / 1024.0:.1f} KB"
    return f"{n / (1024.0 * 1024.0):.2f} MB"


def format_compact_int(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000.0:.2f}M"
    if n >= 10_000:
        return f"{n / 1_000.0:.1f}K"
    return f"{n:,}"


def list_log_entries(project_root: Optional[str] = None, *, limit: int = 180) -> List[LogEntrySummary]:
    """扫描 `trace/` 与根目录 `startup_error.log`，返回按时间倒序排列的全部日志条目。"""
    root = Path(project_root) if project_root else _DEFAULT_PROJECT_ROOT
    trace_dir = root / "trace"
    entries: List[LogEntrySummary] = []

    # 1. 语音总日志 trace/voice.jsonl
    vpath = trace_dir / "voice.jsonl"
    if vpath.is_file():
        try:
            st = vpath.stat()
            lines_cnt = 0
            with open(vpath, "r", encoding="utf-8", errors="replace") as f:
                for ln in f:
                    if ln.strip():
                        lines_cnt += 1
            entries.append(
                LogEntrySummary(
                    entry_id="voice.jsonl",
                    kind="voice",
                    title="实时语音与意图路由日志 (voice.jsonl)",
                    subtitle=f"{lines_cnt} 条记录 · {format_bytes(st.st_size)}",
                    timestamp=st.st_mtime,
                    path=str(vpath),
                    jsonl_path=str(vpath),
                    status="voice",
                    steps=lines_cnt,
                    size_bytes=st.st_size,
                )
            )
        except Exception:
            pass

    # 2. 启动异常日志 startup_error.log
    epath = root / "startup_error.log"
    if epath.is_file():
        try:
            st = epath.stat()
            entries.append(
                LogEntrySummary(
                    entry_id="startup_error.log",
                    kind="error",
                    title="客户端启动错误日志 (startup_error.log)",
                    subtitle=format_bytes(st.st_size),
                    timestamp=st.st_mtime,
                    path=str(epath),
                    jsonl_path=str(epath),
                    status="error",
                    size_bytes=st.st_size,
                )
            )
        except Exception:
            pass

    # 3. 各个桌面任务 Trace 目录
    if trace_dir.is_dir():
        dirs = sorted(
            (p for p in trace_dir.iterdir() if p.is_dir() and (p / "trace.jsonl").is_file()),
            key=lambda p: p.stat().st_mtime,
            reverse=True,
        )[:limit]
        for d in dirs:
            jpath = d / "trace.jsonl"
            rpath = d / "report.html"
            goal = d.name
            model = ""
            status = "running"
            steps = 0
            tokens = 0
            ts = d.stat().st_mtime
            try:
                with open(jpath, "r", encoding="utf-8", errors="replace") as f:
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
                            goal = str(obj.get("user_goal", "") or d.name).strip()
                            model = str(obj.get("model", "") or "").strip()
                            if obj.get("timestamp"):
                                ts = float(obj["timestamp"])
                        elif et == "step":
                            steps += 1
                            mm = obj.get("model_meta") or {}
                            tokens += int(mm.get("prompt_tokens", 0) or 0) + int(mm.get("completion_tokens", 0) or 0)
                        elif et == "task_done":
                            tokens += int(obj.get("prompt_tokens", 0) or 0) + int(obj.get("completion_tokens", 0) or 0)
                            status = "done"
                        elif et == "task_end":
                            status = "done" if obj.get("ok") else "failed"
                        elif et in ("emergency_stop", "stopped"):
                            status = "stopped"
            except Exception:
                pass
            sz = _dir_size_bytes(d)
            entries.append(
                LogEntrySummary(
                    entry_id=d.name,
                    kind="task",
                    title=goal,
                    subtitle=f"{model or 'unknown'} · {steps} 步 · {format_compact_int(tokens)} tok · {format_bytes(sz)}",
                    timestamp=ts,
                    path=str(d),
                    jsonl_path=str(jpath),
                    report_path=str(rpath) if rpath.is_file() else "",
                    model=model,
                    status=status,
                    steps=steps,
                    tokens=tokens,
                    size_bytes=sz,
                )
            )

    entries.sort(key=lambda x: x.timestamp, reverse=True)
    return entries


def format_log_entry_detail(entry: LogEntrySummary, *, raw_mode: bool = False) -> str:
    """将选中的日志渲染为清晰易读的结构化文本或原始日志文本。"""
    p = Path(entry.jsonl_path)
    if not p.is_file():
        return "(日志文件不存在或已被删除)"
    try:
        raw_text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return f"读取日志失败：{e}"

    if raw_mode or entry.kind == "error":
        # 原始视图防止超大文件卡 UI，保留最新 250KB
        if len(raw_text) > 250_000:
            return "... (仅展示末尾 250KB) ...\n\n" + raw_text[-250_000:]
        return raw_text

    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    out: List[str] = []

    if entry.kind == "voice":
        # 倒序显示最近 150 条语音记录，最新在最上方
        for raw in reversed(lines[-150:]):
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            t_s = str(obj.get("iso_time") or "")
            if not t_s and obj.get("timestamp"):
                t_s = datetime.datetime.fromtimestamp(float(obj["timestamp"])).strftime("%Y-%m-%d %H:%M:%S")
            eng = str(obj.get("engine", ""))
            intent = str(obj.get("intent", ""))
            st = str(obj.get("status", ""))
            tr_txt = str(obj.get("transcript", ""))
            rp_txt = str(obj.get("reply", ""))
            tk_txt = str(obj.get("task_text", ""))
            asr_ms = obj.get("asr_ms")
            rt_ms = obj.get("router_ms")
            ms_bits = []
            if asr_ms is not None:
                ms_bits.append(f"ASR {float(asr_ms):.0f}ms")
            if rt_ms is not None:
                ms_bits.append(f"Router {float(rt_ms):.0f}ms")
            timing = (" · " + " / ".join(ms_bits)) if ms_bits else ""
            out.append(f"[{t_s}] {eng} | {intent or '-'} | {st}{timing}")
            if tr_txt:
                out.append(f"  用户说：{tr_txt}")
            if tk_txt and tk_txt != tr_txt:
                out.append(f"  指令：{tk_txt}")
            if rp_txt:
                out.append(f"  回复：{rp_txt}")
            out.append("")
        return "\n".join(out) if out else "(暂无语音记录)"

    # Task trace 结构化时间线
    for raw in lines:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        et = str(obj.get("event_type", ""))
        ts_val = float(obj.get("timestamp", 0.0) or 0.0)
        t_s = datetime.datetime.fromtimestamp(ts_val).strftime("%H:%M:%S") if ts_val > 0 else ""
        if et == "task_start":
            out.append(f"=== 任务开始 [{t_s}] ===")
            out.append(f"目标：{obj.get('user_goal', '')}")
            out.append(f"模型：{obj.get('model', '')}  |  Task ID：{obj.get('task_id', '')}")
            out.append("")
        elif et == "step":
            idx = obj.get("step_index", "?")
            st = obj.get("state", "")
            act = obj.get("action") or {}
            mm = obj.get("model_meta") or {}
            vr = obj.get("verifier_result") or {}
            tm = obj.get("timings_ms") or {}
            pt = int(mm.get("prompt_tokens", 0) or 0)
            ct = int(mm.get("completion_tokens", 0) or 0)
            lbl = act.get("intent_label") or act.get("type") or ""
            out.append(f"[Step {idx}] {t_s}  ·  {st}  ·  {lbl}")
            if mm.get("thought"):
                out.append(f"  思考：{mm.get('thought')}")
            if act.get("batch_summary"):
                out.append(f"  动作：{' -> '.join(str(x) for x in act['batch_summary'])}")
            elif act.get("type"):
                out.append(f"  动作：{act.get('type')} pos={act.get('target_pos')} text={act.get('text')} keys={act.get('keys')}")
            if vr.get("status"):
                ev_str = ", ".join(str(x) for x in (vr.get("evidence") or [])[:3])
                out.append(f"  校验：{vr.get('status')} ({ev_str})")
            out.append(
                f"  耗时：model={float(tm.get('model_ms', 0)):.0f}ms | exec={float(tm.get('exec_ms', 0)):.0f}ms | settle={float(tm.get('settle_ms', 0)):.0f}ms  ·  Tokens: {pt} in / {ct} out"
            )
            if obj.get("note"):
                out.append(f"  备注：{obj.get('note')}")
            out.append("")
        elif et == "task_done":
            pt = int(obj.get("prompt_tokens", 0) or 0)
            ct = int(obj.get("completion_tokens", 0) or 0)
            out.append(f"[完成决策] {t_s}  ·  model={float(obj.get('model_ms', 0)):.0f}ms  ·  Tokens: {pt} in / {ct} out")
            if obj.get("message"):
                out.append(f"  结论：{obj.get('message')}")
            out.append("")
        elif et == "task_end":
            wall_s = float(obj.get("wall_clock_ms", 0.0) or 0.0) / 1000.0
            out.append(f"=== 任务结束 [{t_s}]  ·  {'成功' if obj.get('ok') else '未完成'}  ·  总耗时 {wall_s:.2f}s  ·  共 {obj.get('steps', 0)} 步 ===")
            if obj.get("message"):
                out.append(f"结果：{obj.get('message')}")
        else:
            out.append(f"[{et}] {t_s}  {json.dumps(obj, ensure_ascii=False)[:240]}")

    return "\n".join(out) if out else raw_text


def get_log_entry_images(entry: LogEntrySummary) -> List[Tuple[str, str]]:
    """收集任务日志目录中的各步骤截图（优先展示带红标落点的 marked.jpg，其次 before/after），供日志页缩略图与灯箱放大预览。"""
    if entry.kind != "task":
        return []
    task_dir = Path(entry.path)
    if not task_dir.is_dir():
        return []
    images: List[Tuple[str, str]] = []
    seen = set()
    # 按步骤号自然排序
    jpgs = sorted(task_dir.glob("step_*.jpg"))
    by_step: Dict[str, Dict[str, Path]] = {}
    for p in jpgs:
        parts = p.stem.split("_", 2)  # step, 01, before|marked|after|model_in
        if len(parts) < 3:
            continue
        step_no, role = parts[1], parts[2]
        by_step.setdefault(step_no, {})[role] = p

    for step_no in sorted(by_step.keys()):
        roles = by_step[step_no]
        # 优先放带红标落点图（无则放操作前原图）+ 操作后结果图
        if "marked" in roles:
            p = roles["marked"]
            if str(p) not in seen:
                seen.add(str(p))
                images.append((f"Step {int(step_no)} · 落点", str(p)))
        elif "before" in roles:
            p = roles["before"]
            if str(p) not in seen:
                seen.add(str(p))
                images.append((f"Step {int(step_no)} · 操作前", str(p)))
        if "after" in roles:
            p = roles["after"]
            if str(p) not in seen:
                seen.add(str(p))
                images.append((f"Step {int(step_no)} · 操作后", str(p)))
    return images


@dataclass
class FlowchartNode:
    """可视化日志流程图节点（供控制中心日志管理页绘制节点卡片、箭头连线与步骤内嵌截图）。"""

    kind: str  # "start" | "step" | "event" | "end" | "voice" | "error"
    badge: str
    title: str
    time_str: str = ""
    status: str = "info"  # "ok" | "warn" | "fail" | "info"
    chips: List[str] = field(default_factory=list)
    thought: str = ""
    detail_lines: List[str] = field(default_factory=list)
    images: List[Tuple[str, str]] = field(default_factory=list)


def _step_images_by_index(entry: LogEntrySummary, lang: str = "zh") -> Dict[int, List[Tuple[str, str]]]:
    """按步骤号索引截图文件，便于在每个流程图步骤节点内部直接挂载该步落点/结果缩略图。"""
    if entry.kind != "task":
        return {}
    task_dir = Path(entry.path)
    if not task_dir.is_dir():
        return {}
    en = lang == "en"
    by_step_paths: Dict[int, Dict[str, Path]] = {}
    for p in sorted(task_dir.glob("step_*.jpg")):
        parts = p.stem.split("_", 2)
        if len(parts) < 3:
            continue
        try:
            sno = int(parts[1])
        except ValueError:
            continue
        by_step_paths.setdefault(sno, {})[parts[2]] = p
    out: Dict[int, List[Tuple[str, str]]] = {}
    for sno, roles in by_step_paths.items():
        lst: List[Tuple[str, str]] = []
        if "marked" in roles:
            lst.append((f"Step {sno} · {'Target' if en else '落点'}", str(roles["marked"])))
        elif "before" in roles:
            lst.append((f"Step {sno} · {'Before' if en else '操作前'}", str(roles["before"])))
        if "after" in roles:
            lst.append((f"Step {sno} · {'After' if en else '操作后'}", str(roles["after"])))
        if lst:
            out[sno] = lst
    return out


def parse_log_flowchart(entry: LogEntrySummary, *, lang: str = "zh") -> List[FlowchartNode]:
    """将任务日志 / 语音日志 / 启动错误解析为有序可视化流程图节点序列。"""
    en = lang == "en"
    p = Path(entry.jsonl_path)
    if not p.is_file():
        return [
            FlowchartNode(
                kind="error",
                badge="MISSING",
                title="Log file not found" if en else "日志文件不存在或已被删除",
                status="warn",
            )
        ]
    try:
        raw_text = p.read_text(encoding="utf-8", errors="replace")
    except Exception as e:
        return [FlowchartNode(kind="error", badge="ERROR", title=str(e), status="fail")]

    if entry.kind == "error":
        lines = [ln for ln in raw_text.splitlines() if ln.strip()]
        tail = lines[-24:] if len(lines) > 24 else lines
        return [
            FlowchartNode(
                kind="error",
                badge="CRASH",
                title="Client Startup Error" if en else "客户端启动异常堆栈",
                status="fail",
                chips=[format_bytes(entry.size_bytes), f"{len(lines)} lines"],
                detail_lines=tail,
            )
        ]

    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    nodes: List[FlowchartNode] = []

    if entry.kind == "voice":
        # 最近 40 条语音事件按时间倒序形成清晰语音流节点
        for idx, raw in enumerate(reversed(lines[-40:]), start=1):
            try:
                obj = json.loads(raw)
            except Exception:
                continue
            t_s = str(obj.get("iso_time") or "")
            if not t_s and obj.get("timestamp"):
                t_s = datetime.datetime.fromtimestamp(float(obj["timestamp"])).strftime("%H:%M:%S")
            elif len(t_s) >= 19:
                t_s = t_s[11:19]
            intent = str(obj.get("intent") or "voice").upper()
            st_raw = str(obj.get("status") or "")
            tr_txt = str(obj.get("transcript") or "").strip()
            rp_txt = str(obj.get("reply") or "").strip()
            tk_txt = str(obj.get("task_text") or "").strip()
            chips: List[str] = []
            if obj.get("engine"):
                chips.append(str(obj["engine"]))
            if obj.get("asr_ms") is not None:
                chips.append(f"ASR {float(obj['asr_ms']):.0f}ms")
            if obj.get("router_ms") is not None:
                chips.append(f"Router {float(obj['router_ms']):.0f}ms")
            if st_raw:
                chips.append(st_raw)
            details: List[str] = []
            if tk_txt and tk_txt != tr_txt:
                details.append(("Task: " if en else "执行指令：") + tk_txt)
            if rp_txt:
                details.append(("Reply: " if en else "语音回复：") + rp_txt)
            status = "fail" if "err" in st_raw.lower() else ("ok" if intent in ("RUN_TASK", "STEER", "CHAT") else "info")
            nodes.append(
                FlowchartNode(
                    kind="voice",
                    badge=intent[:12],
                    title=tr_txt or (st_raw or ("Voice Event" if en else "语音事件")),
                    time_str=t_s,
                    status=status,
                    chips=chips[:4],
                    detail_lines=details,
                )
            )
        return nodes or [
            FlowchartNode(
                kind="voice",
                badge="VOICE",
                title="No voice records yet" if en else "暂无语音记录",
                status="info",
            )
        ]

    # Task Trace 完整执行流程图
    step_imgs = _step_images_by_index(entry, lang=lang)
    used_img_steps = set()

    for raw in lines:
        try:
            obj = json.loads(raw)
        except Exception:
            continue
        et = str(obj.get("event_type", ""))
        ts_val = float(obj.get("timestamp", 0.0) or 0.0)
        t_s = datetime.datetime.fromtimestamp(ts_val).strftime("%H:%M:%S") if ts_val > 0 else ""

        if et == "task_start":
            goal = str(obj.get("user_goal") or entry.title).strip()
            model = str(obj.get("model") or entry.model).strip()
            tid = str(obj.get("task_id") or entry.entry_id).strip()
            chips = [c for c in (model, tid) if c]
            nodes.append(
                FlowchartNode(
                    kind="start",
                    badge="START" if en else "任务开始",
                    title=goal,
                    time_str=t_s,
                    status="info",
                    chips=chips,
                )
            )
        elif et == "step":
            idx_raw = obj.get("step_index", 0)
            try:
                sno = int(idx_raw)
            except Exception:
                sno = 0
            act = obj.get("action") or {}
            mm = obj.get("model_meta") or {}
            vr = obj.get("verifier_result") or {}
            tm = obj.get("timings_ms") or {}
            pt = int(mm.get("prompt_tokens", 0) or 0)
            ct = int(mm.get("completion_tokens", 0) or 0)
            act_type = str(act.get("type") or obj.get("state") or "step")
            lbl = str(act.get("intent_label") or act_type).strip()
            vr_st = str(vr.get("status") or "").upper()
            model_ms = float(tm.get("model_ms", 0) or 0)
            exec_ms = float(tm.get("exec_ms", 0) or 0)
            total_s = (model_ms + exec_ms + float(tm.get("settle_ms", 0) or 0)) / 1000.0

            chips = [act_type]
            if vr_st:
                chips.append(vr_st)
            if total_s > 0.01:
                chips.append(f"{total_s:.2f}s")
            elif model_ms > 0:
                chips.append(f"{model_ms:.0f}ms")
            if pt + ct > 0:
                chips.append(f"{format_compact_int(pt + ct)} tok")

            details: List[str] = []
            if act.get("batch_summary"):
                details.append(" → ".join(str(x) for x in act["batch_summary"]))
            else:
                parts_d = []
                if act.get("target_pos"):
                    parts_d.append(f"pos={act['target_pos']}")
                if act.get("text"):
                    parts_d.append(f"text=\"{str(act['text'])[:48]}\"")
                if act.get("keys"):
                    parts_d.append("keys=" + "+".join(str(k) for k in act["keys"]))
                if parts_d:
                    details.append("  ·  ".join(parts_d))
            if vr.get("evidence"):
                ev_s = ", ".join(str(x) for x in (vr.get("evidence") or [])[:3])
                details.append(("Evidence: " if en else "校验依据：") + ev_s)
            if obj.get("note"):
                details.append(str(obj["note"]))

            st_flag = "ok" if vr_st in ("CONFIRMED", "OK", "VERIFIED") else (
                "fail" if vr_st in ("FAILED", "ERROR", "BLOCKED") else ("warn" if vr_st else "info")
            )
            imgs = step_imgs.get(sno, [])
            if imgs:
                used_img_steps.add(sno)
            nodes.append(
                FlowchartNode(
                    kind="step",
                    badge=f"STEP {sno:02d}" if sno > 0 else "STEP",
                    title=lbl,
                    time_str=t_s,
                    status=st_flag,
                    chips=chips,
                    thought=str(mm.get("thought") or "").strip(),
                    detail_lines=details,
                    images=imgs,
                )
            )
        elif et == "task_done":
            pt = int(obj.get("prompt_tokens", 0) or 0)
            ct = int(obj.get("completion_tokens", 0) or 0)
            ms = float(obj.get("model_ms", 0) or 0)
            chips = []
            if ms > 0:
                chips.append(f"{ms / 1000.0:.2f}s")
            if pt + ct > 0:
                chips.append(f"{format_compact_int(pt + ct)} tok")
            nodes.append(
                FlowchartNode(
                    kind="event",
                    badge="DONE" if en else "完成判定",
                    title=str(obj.get("message") or ("Goal reached" if en else "模型判定任务完成")).strip(),
                    time_str=t_s,
                    status="ok",
                    chips=chips,
                )
            )
        elif et == "task_end":
            ok = bool(obj.get("ok"))
            wall_s = float(obj.get("wall_clock_ms", 0.0) or 0.0) / 1000.0
            steps_n = int(obj.get("steps", 0) or 0)
            chips = [
                ("Succeeded" if ok else "Incomplete") if en else ("成功" if ok else "未完成"),
                f"{steps_n} {'steps' if en else '步'}",
            ]
            if wall_s > 0.01:
                chips.append(f"{wall_s:.2f}s")
            nodes.append(
                FlowchartNode(
                    kind="end",
                    badge="END" if en else "任务结束",
                    title=str(obj.get("message") or (("Completed" if ok else "Stopped") if en else ("任务已完成" if ok else "任务未完成"))).strip(),
                    time_str=t_s,
                    status="ok" if ok else "fail",
                    chips=chips,
                )
            )
        elif et in ("correction", "user_steer", "steer", "visual_critic", "risk_confirm", "emergency_stop", "stopped"):
            badge_map = {
                "correction": "STEER" if en else "中途纠偏",
                "user_steer": "STEER" if en else "语音插话",
                "steer": "STEER" if en else "中途纠偏",
                "visual_critic": "CRITIC" if en else "视觉裁判",
                "risk_confirm": "GUARD" if en else "高危确认",
                "emergency_stop": "STOP" if en else "紧急急停",
                "stopped": "STOP" if en else "已中止",
            }
            msg_d = str(obj.get("text") or obj.get("advice") or obj.get("message") or obj.get("reason") or "").strip()
            nodes.append(
                FlowchartNode(
                    kind="event",
                    badge=badge_map.get(et, et.upper()),
                    title=msg_d or badge_map.get(et, et),
                    time_str=t_s,
                    status="fail" if et in ("emergency_stop", "stopped") else "warn",
                )
            )

    # 若存在未关联到 step 事件的残余步骤截图，补附在末尾节点上确保一张不丢
    orphan_imgs: List[Tuple[str, str]] = []
    for sno in sorted(step_imgs.keys()):
        if sno not in used_img_steps:
            orphan_imgs.extend(step_imgs[sno])
    if orphan_imgs:
        if nodes:
            nodes[-1].images.extend(orphan_imgs)
        else:
            nodes.append(
                FlowchartNode(
                    kind="step",
                    badge="SHOTS",
                    title="Captured Screenshots" if en else "步骤截图",
                    images=orphan_imgs,
                )
            )

    return nodes


def delete_log_entry(entry: LogEntrySummary) -> bool:
    """安全删除单个任务目录或日志文件。"""
    p = Path(entry.path)
    if not p.exists():
        return True
    try:
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=False)
        else:
            p.unlink()
        return True
    except Exception:
        return False


def cleanup_old_task_logs(project_root: Optional[str] = None, *, older_than_days: int = 7) -> Tuple[int, int]:
    """清理指定天数前的任务 trace 目录，返回 (已删数量, 释放字节数)。"""
    root = Path(project_root) if project_root else _DEFAULT_PROJECT_ROOT
    trace_dir = root / "trace"
    if not trace_dir.is_dir():
        return 0, 0
    cutoff = time.time() - max(1, int(older_than_days)) * 86400.0
    removed = 0
    freed = 0
    for d in list(trace_dir.iterdir()):
        if not d.is_dir() or not (d / "trace.jsonl").is_file():
            continue
        try:
            if d.stat().st_mtime < cutoff:
                sz = _dir_size_bytes(d)
                shutil.rmtree(d)
                removed += 1
                freed += sz
        except Exception:
            continue
    return removed, freed
