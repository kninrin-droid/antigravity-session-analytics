#!/usr/bin/env python3
"""Standalone per-session transcript analyzer for the Antigravity side panel.

Reads only the open conversation's transcript.jsonl (stdlib-only, zero DB/port).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
import tempfile
from typing import Any

USER_REQUEST_RE = re.compile(r"<USER_REQUEST>(.*?)</USER_REQUEST>", re.DOTALL | re.IGNORECASE)
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)
_CREATED_SUBAGENT_RE = re.compile(
    r'Created the following subagent:\s*\{[^}]*?"conversationId"\s*:\s*"([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})"',
    re.I | re.DOTALL,
)
_MSG_SENDER_RE = re.compile(
    r"\[Message\][^\n]*?\bsender=([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\b",
    re.I,
)

CTX_WARN = 150_000
CTX_CRIT = 200_000
USD_TO_VND = 25_500

# USD per 1M tokens (input = uncached, output, cached = cache read)
MODEL_PRICING: dict[str, dict[str, float]] = {
    "gemini-4-argon": {"input": 2.00, "output": 12.00, "cached": 0.20},
    "gemini-4-carbon": {"input": 1.25, "output": 10.00, "cached": 0.125},
    "gemini-4-hydrogen": {"input": 1.50, "output": 7.50, "cached": 0.075},
    "gemini-4-neon": {"input": 3.00, "output": 15.00, "cached": 0.15},
    "claude-sonnet": {"input": 3.00, "output": 15.00, "cached": 0.30},
    "claude-opus": {"input": 5.00, "output": 25.00, "cached": 0.50},
    "gpt": {"input": 2.50, "output": 10.00, "cached": 1.25},
    "default": {"input": 0.12, "output": 0.48, "cached": 0.0024},
}


def _collapse_ws(text: str) -> str:
    return " ".join(text.split())


def _truncate(text: str, max_len: int = 120) -> str:
    return text if len(text) <= max_len else text[: max_len - 3].rstrip() + "..."


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _parse_iso(ts: str) -> dt.datetime | None:
    try:
        return dt.datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except Exception:
        return None


MAGPIE_DATA_ENV = "MAGPIE_DATA_DIR"
GEMINI_DIR_ENV = "ANTIGRAVITY_GEMINI_DIR"
_MAGPIE_CACHE_FILE = "agy-session-analytics-magpie-cache.json"
# Official vendors first: their price wins over resellers with the same model name.
_OFFICIAL_PROVIDERS = (
    "google",
    "anthropic",
    "openai",
    "deepseek",
    "google-vertex",
    "xai",
    "mistral",
    "cohere",
    "groq",
    "zhipu",
    "moonshot",
    "alibaba",
)
_EFFORT_SUFFIX_RE = re.compile(r"-(high|medium|low|max|minimal|thinking)$", re.I)
_CUSTOM_HASH_RE = re.compile(r"-[0-9a-f]{8,}$", re.I)
_INDEX_CACHE: dict[str, Any] = {"key": None, "value": None}


def _find_magpie_data_dir() -> pathlib.Path | None:
    """Locate Magpie's portable data dir (models/providers/usage live there)."""
    env = os.environ.get(MAGPIE_DATA_ENV)
    if env:
        p = pathlib.Path(env)
        return p if (p / "cache" / "models.json").exists() else None
    if os.name != "nt":
        return None
    drives = [f"{chr(c)}:" for c in range(ord("E"), ord("Z") + 1)] + ["C:", "D:"]
    for drive in drives:
        p = pathlib.Path(drive) / "AI Local" / "magpie" / "data"
        try:
            if (p / "cache" / "models.json").exists():
                return p
        except OSError:
            continue
    return None


def _get_gemini_dir() -> pathlib.Path:
    env = os.environ.get(GEMINI_DIR_ENV)
    if env:
        return pathlib.Path(env)
    return pathlib.Path.home() / ".gemini"


def _usage_group_map(magpie_dir: pathlib.Path) -> dict[str, str]:
    """group/<id> -> provider/model, harvested from the tail of usage.jsonl."""
    out: dict[str, str] = {}
    path = magpie_dir / "usage.jsonl"
    try:
        size = path.stat().st_size
        with path.open("rb") as f:
            f.seek(max(0, size - 65536))
            chunk = f.read().decode("utf-8", "replace")
    except OSError:
        return out
    for line in chunk.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            entry = json.loads(line)
        except Exception:
            continue
        req = str(entry.get("req") or "").strip().lower()
        prov = str(entry.get("provider") or "").strip()
        model = str(entry.get("model") or "").strip()
        if req and prov and model:
            out[req] = f"{prov}/{model}"
    return out


_USAGE_TAIL_CHUNK = 131072
_USAGE_TAIL_MAX_BYTES = 4 * 1024 * 1024
_PROXY_ROUTE_MARKER = "[antigravity-subagent-route:"


def _load_usage_entries(min_ts: float, max_ts: float) -> list[dict[str, Any]]:
    """Read Magpie usage entries around [min_ts - 30, max_ts + 30] from the tail of usage.jsonl."""
    magpie_dir = _find_magpie_data_dir()
    if magpie_dir is None:
        return []
    path = magpie_dir / "usage.jsonl"
    try:
        size = path.stat().st_size
    except OSError:
        return []
    if size <= 0:
        return []
    lo = min_ts - 30
    hi = max_ts + 30
    chunks: list[bytes] = []
    read_bytes = 0
    pos = size
    try:
        with path.open("rb") as f:
            while pos > 0 and read_bytes < _USAGE_TAIL_MAX_BYTES:
                step = min(_USAGE_TAIL_CHUNK, pos)
                pos -= step
                f.seek(pos)
                chunk = f.read(step)
                chunks.append(chunk)
                read_bytes += step
                oldest = None
                for raw_line in chunk.decode("utf-8", "replace").splitlines():
                    raw_line = raw_line.strip()
                    if not raw_line.startswith("{"):
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except Exception:
                        continue
                    parsed_dt = _parse_iso(str(obj.get("t") or ""))
                    if parsed_dt is not None:
                        ts = parsed_dt.timestamp()
                        if oldest is None or ts < oldest:
                            oldest = ts
                if oldest is not None and oldest < lo:
                    break
    except OSError:
        return []
    data = b"".join(reversed(chunks)).decode("utf-8", "replace")
    entries: list[dict[str, Any]] = []
    for raw_line in data.splitlines():
        raw_line = raw_line.strip()
        if not raw_line.startswith("{"):
            continue
        try:
            obj = json.loads(raw_line)
        except Exception:
            continue
        if not isinstance(obj, dict):
            continue
        parsed_dt = _parse_iso(str(obj.get("t") or ""))
        if parsed_dt is None:
            continue
        ts = parsed_dt.timestamp()
        if ts < lo or ts > hi:
            continue
        entries.append(obj)
    return entries


def _build_magpie_index(magpie_dir: pathlib.Path, gemini_dir: pathlib.Path) -> dict[str, Any] | None:
    try:
        catalog = json.loads((magpie_dir / "cache" / "models.json").read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(catalog, dict):
        return None

    by_full: dict[str, dict[str, float]] = {}
    by_name: dict[str, dict[str, float]] = {}
    order = [p for p in _OFFICIAL_PROVIDERS if p in catalog] + [p for p in catalog if p not in _OFFICIAL_PROVIDERS]
    for prov_id in order:
        prov = catalog.get(prov_id)
        if not isinstance(prov, dict):
            continue
        models = prov.get("models")
        if not isinstance(models, dict):
            continue
        for mid, info in models.items():
            if not isinstance(info, dict):
                continue
            cost = info.get("cost")
            if not isinstance(cost, dict):
                continue
            try:
                pricing = {
                    "input": float(cost["input"]),
                    "output": float(cost["output"]),
                    "cached": float(cost.get("cache_read") or 0.0),
                }
            except (KeyError, TypeError, ValueError):
                continue
            by_full.setdefault(f"{prov_id}/{mid}".lower(), pricing)
            names = {str(mid).lower(), str(mid).split("/", 1)[-1].lower()}
            canon = info.get("canonical_model_id")
            if isinstance(canon, str) and canon:
                names.add(canon.lower())
                names.add(canon.split("/", 1)[-1].lower())
            for name in names:
                if name:
                    by_name.setdefault(name, pricing)

    groups: dict[str, str] = {}
    try:
        providers = json.loads((magpie_dir / "providers.json").read_text(encoding="utf-8"))
    except Exception:
        providers = None
    raw_groups = providers.get("groups") if isinstance(providers, dict) else None
    for group in raw_groups if isinstance(raw_groups, list) else []:
        if not isinstance(group, dict):
            continue
        gid = str(group.get("id") or "").strip()
        if not gid:
            continue
        target = group.get("pick")
        if not target:
            members = group.get("members")
            if isinstance(members, list) and members:
                target = members[0]
        if isinstance(target, str) and target.strip():
            groups[f"group/{gid}".lower()] = target.strip()

    custom: dict[str, str] = {}
    try:
        cdata = json.loads((gemini_dir / "antigravity" / "custom_models.json").read_text(encoding="utf-8"))
    except Exception:
        cdata = None
    entries = cdata.get("models") if isinstance(cdata, dict) else cdata
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip().lower()
        ext = str(entry.get("externalModelName") or "").strip()
        if not name or not ext:
            continue
        custom[name] = ext
        if name.startswith("models/"):
            custom[name[len("models/"):]] = ext

    return {"by_full": by_full, "by_name": by_name, "groups": groups, "custom": custom}


def _magpie_index() -> dict[str, Any] | None:
    """Magpie pricing index, rebuilt only when one of its source files changes."""
    magpie_dir = _find_magpie_data_dir()
    if magpie_dir is None:
        return None
    gemini_dir = _get_gemini_dir()
    stamps = []
    for path in (
        magpie_dir / "cache" / "models.json",
        magpie_dir / "providers.json",
        gemini_dir / "antigravity" / "custom_models.json",
    ):
        try:
            st = path.stat()
            stamps.append([str(path), st.st_mtime_ns, st.st_size])
        except OSError:
            stamps.append([str(path), 0, 0])
    key = json.dumps(stamps)
    if _INDEX_CACHE.get("key") == key:
        return _INDEX_CACHE.get("value")

    cache_file = pathlib.Path(tempfile.gettempdir()) / _MAGPIE_CACHE_FILE
    index = None
    try:
        disk = json.loads(cache_file.read_text(encoding="utf-8"))
        if disk.get("key") == key and isinstance(disk.get("index"), dict):
            index = disk["index"]
    except Exception:
        index = None
    if index is None:
        index = _build_magpie_index(magpie_dir, gemini_dir)
        if index is not None:
            try:
                tmp = cache_file.parent / f"{_MAGPIE_CACHE_FILE}.{os.getpid()}.tmp"
                tmp.write_text(json.dumps({"key": key, "index": index}, ensure_ascii=False), encoding="utf-8")
                os.replace(tmp, cache_file)
            except OSError:
                pass
    _INDEX_CACHE["key"] = key
    _INDEX_CACHE["value"] = index
    return index


def _resolve_model_alias(model_name: str, index: dict[str, Any] | None) -> str:
    """Resolve custom-*/group/* names to the real model Magpie routes to."""
    if index is None:
        return ""
    low = (model_name or "").strip().lower()
    if not low:
        return ""
    groups = index.get("groups") or {}
    custom = index.get("custom") or {}
    usage_groups: dict[str, str] | None = None

    def _group_target(*keys: str) -> str | None:
        nonlocal usage_groups
        for key in keys:
            if groups.get(key):
                return groups[key]
        if usage_groups is None:
            magpie_dir = _find_magpie_data_dir()
            usage_groups = _usage_group_map(magpie_dir) if magpie_dir is not None else {}
        for key in keys:
            if usage_groups.get(key):
                return usage_groups[key]
        return None

    current = low
    seen: set[str] = set()
    for _ in range(4):
        if current in seen:
            break
        seen.add(current)
        short = current[len("models/"):] if current.startswith("models/") else current
        target = custom.get(current) or custom.get(short) or _group_target(current, short)
        if not target and current.startswith("custom-"):
            stem = _CUSTOM_HASH_RE.sub("", current[len("custom-"):])
            target = custom.get(stem) or _group_target(stem, f"group/{stem}")
        if not target:
            break
        current = str(target).strip().lower()
    return "" if current == low else current


def _magpie_pricing(model_name: str, index: dict[str, Any] | None) -> dict[str, float] | None:
    if index is None or not model_name:
        return None
    by_full = index.get("by_full") or {}
    by_name = index.get("by_name") or {}
    low = model_name.strip().lower()
    candidates = [low]
    stripped = _EFFORT_SUFFIX_RE.sub("", low)
    if stripped != low:
        candidates.append(stripped)
    for candidate in list(candidates):
        parts = candidate.split("/")
        for i in range(1, len(parts)):
            candidates.append("/".join(parts[i:]))
    for candidate in candidates:
        if candidate in by_full:
            return by_full[candidate]
        if candidate in by_name:
            return by_name[candidate]
    return None


def _builtin_pricing(low: str) -> dict[str, float]:
    if not low:
        return MODEL_PRICING["default"]
    if low in MODEL_PRICING:
        return MODEL_PRICING[low]
    # Match longest prefix/substring
    for key in sorted(MODEL_PRICING.keys(), key=len, reverse=True):
        if key != "default" and key in low:
            return MODEL_PRICING[key]
    if "opus" in low:
        return MODEL_PRICING["claude-opus"]
    if "sonnet" in low:
        return MODEL_PRICING["claude-sonnet"]
    return MODEL_PRICING["default"]


def _pricing_info(model_name: str) -> tuple[dict[str, float], str, str]:
    """Return (pricing, source, resolved_model). Magpie data wins over the builtin table."""
    low = (model_name or "").strip().lower()
    index = _magpie_index()
    resolved = _resolve_model_alias(low, index)
    found = _magpie_pricing(resolved or low, index)
    if found is None and resolved:
        found = _magpie_pricing(low, index)
    if found is not None:
        return found, "magpie", resolved
    return _builtin_pricing(low), "builtin", resolved


def _get_pricing(model_name: str) -> dict[str, float]:
    return _pricing_info(model_name)[0]


def _step_cost_breakdown(model: str, uncached_in: int, cached_in: int, out_tok: int) -> dict[str, float]:
    p, source, _ = _pricing_info(model)
    # Fallback "default" price: real cost is unknown, so callers may treat it as 0.
    is_default = source == "builtin" and p is MODEL_PRICING["default"]
    c_in = (uncached_in / 1_000_000.0) * p["input"]
    c_cache = (cached_in / 1_000_000.0) * p["cached"]
    c_out = (out_tok / 1_000_000.0) * p["output"]
    c_total = c_in + c_cache + c_out
    c_saved = (cached_in / 1_000_000.0) * max(0.0, p["input"] - p["cached"])
    return {
        "input_cost": c_in,
        "cache_cost": c_cache,
        "output_cost": c_out,
        "total_cost": c_total,
        "cache_saved": c_saved,
        "is_default_pricing": is_default,
    }


def _extract_user_request(content: Any) -> str:
    if content is None:
        return ""
    raw = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    m = USER_REQUEST_RE.search(raw)
    return _collapse_ws(m.group(1)) if m else _collapse_ws(raw)


def _unquote_arg(val: Any) -> str:
    s = str(val).strip()
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        try:
            u = json.loads(s)
            if isinstance(u, str):
                return u.strip()
        except Exception:
            pass
    return s


def _extract_tool_details(tool_calls: Any) -> list[dict[str, str]]:
    if not isinstance(tool_calls, list):
        return []
    out: list[dict[str, str]] = []
    for tc in tool_calls:
        if isinstance(tc, dict):
            name = tc.get("name") or tc.get("tool_name") or tc.get("function", {}).get("name")
            if not name:
                continue
            raw_args = tc.get("args") or tc.get("arguments") or tc.get("function", {}).get("arguments")
            if isinstance(raw_args, str):
                try:
                    raw_args = json.loads(raw_args)
                except Exception:
                    raw_args = None
            summary = ""
            if isinstance(raw_args, dict):
                if raw_args.get("toolSummary"):
                    summary = _unquote_arg(raw_args["toolSummary"])
                elif raw_args.get("focus"):
                    summary = _unquote_arg(raw_args["focus"])
                elif raw_args.get("Role"):
                    tn = _unquote_arg(raw_args.get("TypeName", ""))
                    summary = f"{tn}: {_unquote_arg(raw_args['Role'])}".strip(": ")
                elif raw_args.get("Path"):
                    p_str = _unquote_arg(raw_args["Path"])
                    summary = pathlib.PureWindowsPath(p_str.replace("/", "\\")).name or p_str
                elif raw_args.get("ToolName"):
                    srv = _unquote_arg(raw_args.get("ServerName", ""))
                    summary = f"{srv}.{_unquote_arg(raw_args['ToolName'])}".strip(".")
                elif raw_args.get("query"):
                    summary = _unquote_arg(raw_args["query"])
                elif raw_args.get("CommandLine"):
                    summary = _collapse_ws(_unquote_arg(raw_args["CommandLine"]))
            out.append({"name": str(name), "summary": _truncate(_collapse_ws(summary), 80)})
        elif isinstance(tc, str) and tc:
            out.append({"name": tc, "summary": ""})
    return out


def _fmt_num(n: float) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.2f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(int(round(n)))


def _fmt_usd(v: float) -> str:
    if v >= 1:
        return f"${v:.2f}"
    if v >= 0.01:
        return f"${v:.3f}"
    return f"${v:.4f}"


def _analyze_optimum(
    token_steps: list[dict[str, Any]],
    peak_ctx: int,
    overall_cache_pct: float,
    user_turns: int,
) -> dict[str, Any]:
    n = len(token_steps)
    costs = [s["cost"] for s in token_steps] or [0.0]
    c_curr = next((s["input_tokens"] for s in reversed(token_steps) if s["input_tokens"] > 0), peak_ctx)

    w = max(3, round(n / 4)) if n else 1
    total_cost = sum(costs)
    mean_cost = total_cost / n if n > 0 else 0.0
    recent_costs = costs[-w:]
    marginal = sum(recent_costs) / max(1, len(recent_costs))
    ctx_pct = (c_curr or peak_ctx or 0) / CTX_CRIT

    if n < 4 or (n < 6 and c_curr < 50_000):
        turn_txt = f" ({user_turns} lượt hỏi)" if user_turns > 0 else ""
        return {
            "state": "wait",
            "label": "Mới bắt đầu",
            "score": 100,
            "current_context": c_curr,
            "ctx_pct": round(ctx_pct * 100, 1),
            "marginal_cost": marginal,
            "mean_cost": mean_cost,
            "recent_cache_pct": round(overall_cache_pct, 1),
            "delta_uncached": 0,
            "reason": f"Mới {n} bước{turn_txt}, ngữ cảnh {_fmt_num(c_curr)} — cứ tiếp tục thoải mái.",
        }

    w_ser = min(n, max(3, round(n / 4)))
    start_idx = max(1 if n > 1 else 0, n - w_ser)
    recent = token_steps[start_idx:]
    sum_in = sum(s["input_tokens"] for s in recent)
    sum_cached = sum(s["cached_tokens"] for s in recent)
    sum_uncached = sum(s["uncached_input_tokens"] for s in recent)
    r_cache = _clamp(sum_cached / sum_in, 0.0, 1.0) if sum_in > 0 else _clamp(overall_cache_pct / 100.0, 0.0, 1.0)
    delta_u = sum_uncached / max(1, len(recent))
    recent_cache_pct = r_cache * 100.0

    u = _clamp((c_curr - 20_000) / (CTX_CRIT - 20_000), 0.0, 1.2)
    p_ctx = _clamp(u ** 1.7, 0.0, 1.0)
    p_miss = _clamp((0.92 - r_cache) / 0.52, 0.0, 1.0)
    p_creep = _clamp((delta_u - 4_000) / 36_000, 0.0, 1.0)
    s_ctx = 0.0 if c_curr <= 25_000 else _clamp(c_curr / 50_000, 0.2, 1.0)
    p_econ = s_ctx * (0.55 * p_miss + 0.45 * p_creep)
    p_depth = _clamp((n - 30.0) / 120.0, 0.0, 1.0)

    ratio = marginal / mean_cost if mean_cost > 0 else 1.0
    p_cost = s_ctx * _clamp((ratio - 1.3) / 1.2, 0.0, 1.0)

    reset_step = 0
    p_reset = 0.0
    for age, s in enumerate(reversed(token_steps[-3:])):
        if s["input_tokens"] > 30_000 and s["cached_tokens"] < 0.2 * s["input_tokens"]:
            p_reset = (1.0, 0.7, 0.4)[age]
            reset_step = s.get("step_index", 0)
            break
    p_reset *= s_ctx

    w_total = 0.38 * p_ctx + 0.22 * p_econ + 0.15 * p_cost + 0.12 * p_reset + 0.13 * p_depth
    p_total = max(w_total, p_ctx ** 1.15)
    score = max(0, round(100 * (1.0 - _clamp(p_total, 0.0, 1.0))))

    if score >= 55:
        state, label = "ok", "Tiếp tục"
    elif score >= 25:
        state, label = "near", "Sắp tới hạn"
    else:
        state, label = "new", "Nên tạo mới"

    why: list[str] = []
    if c_curr >= CTX_CRIT:
        why.append(f"Ngữ cảnh {_fmt_num(c_curr)} đã vượt ngưỡng {_fmt_num(CTX_CRIT)}")
    elif c_curr >= CTX_WARN:
        why.append(f"Ngữ cảnh {_fmt_num(c_curr)} ({round(ctx_pct * 100)}% ngưỡng {_fmt_num(CTX_CRIT)}), sắp chạm trần")
    else:
        why.append(f"Ngữ cảnh {_fmt_num(c_curr)} ({round(ctx_pct * 100)}% ngưỡng {_fmt_num(CTX_CRIT)})")

    if delta_u >= 25_000 or (c_curr > 40_000 and recent_cache_pct < 65):
        why.append(f"cache gần đây thấp ({recent_cache_pct:.0f}%, nạp mới ~{_fmt_num(delta_u)} tok/bước)")
    elif recent_cache_pct >= 90 and delta_u <= 6_000:
        why.append(f"cache rất tốt ({recent_cache_pct:.0f}%, chỉ +{_fmt_num(delta_u)} tok mới/bước)")
    else:
        why.append(f"cache gần đây {recent_cache_pct:.0f}% (+{_fmt_num(delta_u)} tok mới/bước)")

    if p_reset > 0:
        why.append(f"vừa mất cache ở bước #{reset_step}")
    why.append(f"biên {_fmt_usd(marginal)}/bước vs TB {_fmt_usd(mean_cost)}/bước (x{ratio:.1f})")

    return {
        "state": state,
        "label": label,
        "score": score,
        "current_context": c_curr,
        "ctx_pct": round(ctx_pct * 100, 1),
        "marginal_cost": marginal,
        "mean_cost": mean_cost,
        "recent_cache_pct": round(recent_cache_pct, 1),
        "delta_uncached": round(delta_u),
        "reason": "; ".join(why) + ".",
    }


def _analyze_cost_trend(token_steps: list[dict[str, Any]]) -> dict[str, Any]:
    costs = [float(s["cost"]) for s in token_steps]
    n = len(costs)
    if n == 0:
        return {
            "min_cost": 0.0, "max_cost": 0.0, "range_cost": 0.0,
            "mean_cost": 0.0, "std_cost": 0.0, "cv_pct": 0.0,
            "volatility_label": "Chưa có dữ liệu",
            "slope_per_step": 0.0, "slope_per_10": 0.0,
            "first_half_avg": 0.0, "second_half_avg": 0.0, "half_change_pct": 0.0,
            "trend_state": "flat", "trend_label": "Chưa đủ bước",
            "summary": "Chưa có bước gọi model nào.",
        }

    min_c = min(costs)
    max_c = max(costs)
    range_c = max_c - min_c
    mean_c = sum(costs) / n
    var_c = sum((c - mean_c) ** 2 for c in costs) / n
    std_c = var_c ** 0.5
    cv_pct = round((std_c / mean_c) * 100.0, 1) if mean_c > 1e-12 else 0.0

    if n < 3:
        vol_label = "Chưa đủ bước"
    elif cv_pct < 35.0:
        vol_label = "Ổn định"
    elif cv_pct < 75.0:
        vol_label = "Dao động vừa"
    else:
        vol_label = "Dao động mạnh"

    # Linear regression slope (USD per step)
    if n >= 2:
        x_mean = (n - 1) / 2.0
        num = sum((i - x_mean) * (c - mean_c) for i, c in enumerate(costs))
        den = sum((i - x_mean) ** 2 for i in range(n))
        slope = num / den if den > 0 else 0.0
    else:
        slope = 0.0

    mid = max(1, n // 2)
    first_avg = sum(costs[:mid]) / mid
    second_slice = costs[mid:] or costs
    second_avg = sum(second_slice) / len(second_slice)
    half_change_pct = round(((second_avg - first_avg) / first_avg) * 100.0, 1) if first_avg > 1e-12 else 0.0

    if n < 4:
        t_state, t_label = "flat", "Chưa đủ bước"
    elif half_change_pct >= 25.0 and slope > 0:
        t_state, t_label = "up_fast", "Tăng nhanh"
    elif half_change_pct >= 10.0 and slope > 0:
        t_state, t_label = "up", "Tăng nhẹ"
    elif half_change_pct <= -15.0 and slope < 0:
        t_state, t_label = "down", "Đang giảm"
    else:
        t_state, t_label = "flat", "Đi ngang"

    sign = "+" if slope >= 0 else "-"
    pct_sign = "+" if half_change_pct >= 0 else ""
    summary = (
        f"Nửa sau so với nửa đầu {pct_sign}{half_change_pct:.0f}% "
        f"(tốc độ {sign}{_fmt_usd(abs(slope))}/bước); "
        f"{vol_label.lower()} ({_fmt_usd(min_c)}–{_fmt_usd(max_c)})."
    )

    return {
        "min_cost": min_c,
        "max_cost": max_c,
        "range_cost": range_c,
        "mean_cost": mean_c,
        "std_cost": std_c,
        "cv_pct": cv_pct,
        "volatility_label": vol_label,
        "slope_per_step": slope,
        "slope_per_10": slope * 10.0,
        "first_half_avg": first_avg,
        "second_half_avg": second_avg,
        "half_change_pct": half_change_pct,
        "trend_state": t_state,
        "trend_label": t_label,
        "summary": summary,
    }


def _brain_roots(transcript_path: pathlib.Path) -> list[pathlib.Path]:
    roots: list[pathlib.Path] = []
    # Standard layout: <brain>/<session_id>/.system_generated/logs/transcript.jsonl
    if len(transcript_path.parents) >= 4:
        roots.append(transcript_path.parents[3])
    gdir = _get_gemini_dir()
    roots.extend([gdir / "antigravity" / "brain", gdir / "antigravity-cli" / "brain"])
    out: list[pathlib.Path] = []
    seen: set[str] = set()
    for r in roots:
        key = str(r).lower()
        if key not in seen:
            seen.add(key)
            out.append(r)
    return out


def _find_subagent_transcript(sub_id: str, brain_roots: list[pathlib.Path]) -> pathlib.Path | None:
    for root in brain_roots:
        candidate = root / sub_id / ".system_generated" / "logs" / "transcript.jsonl"
        try:
            if candidate.exists():
                return candidate
        except OSError:
            continue
    return None


def _extract_subagent_roles(tool_calls: Any) -> list[str]:
    if not isinstance(tool_calls, list):
        return []
    roles: list[str] = []
    for tc in tool_calls:
        if not isinstance(tc, dict):
            continue
        name = tc.get("name") or tc.get("tool_name") or tc.get("function", {}).get("name")
        if name != "invoke_subagent":
            continue
        raw_args = tc.get("args") or tc.get("arguments") or tc.get("function", {}).get("arguments")
        if isinstance(raw_args, str):
            try:
                raw_args = json.loads(raw_args)
            except Exception:
                raw_args = None
        role = ""
        if isinstance(raw_args, dict):
            raw_role = raw_args.get("Role") or raw_args.get("TypeName") or ""
            role = _unquote_arg(raw_role) if raw_role else ""
        roles.append(_truncate(_collapse_ws(role), 48) if role else "")
    return roles


def _apply_proxy_routed_models(steps: list[dict[str, Any]]) -> None:
    """Override models/costs of proxy-routed subagent steps using Magpie usage.jsonl."""
    token_steps = [s for s in steps if s.get("has_usage") and int(s.get("timestamp") or 0) > 0]
    if not token_steps:
        return
    min_ts = min(int(s["timestamp"]) for s in token_steps)
    max_ts = max(int(s["timestamp"]) for s in token_steps)
    entries = _load_usage_entries(min_ts, max_ts)
    if not entries:
        return

    candidates: list[tuple[int, float, tuple[int, int, int], str, str]] = []
    for idx, entry in enumerate(entries):
        agent = entry.get("agent")
        if agent and str(agent).strip().lower() != "antigravity":
            continue
        parsed_dt = _parse_iso(str(entry.get("t") or ""))
        if parsed_dt is None:
            continue
        try:
            tok = (
                int(entry.get("in") or 0),
                int(entry.get("cache_read") or 0),
                int(entry.get("out") or 0),
            )
        except (TypeError, ValueError):
            continue
        prov = str(entry.get("provider") or "").strip()
        model = str(entry.get("model") or "").strip()
        if not prov or not model:
            continue
        candidates.append((idx, parsed_dt.timestamp(), tok, prov, model))
    if not candidates:
        return

    used: set[int] = set()
    for step in token_steps:
        target_tok = (
            int(step["uncached_input_tokens"]),
            int(step["cached_tokens"]),
            int(step["output_tokens"]),
        )
        step_ts = int(step["timestamp"])
        best: tuple[float, float, int, str, str] | None = None
        for idx, entry_ts, tok, prov, model in candidates:
            if idx in used or tok != target_tok:
                continue
            diff = abs(entry_ts - step_ts)
            if diff > 30:
                continue
            if best is None or (diff, entry_ts) < (best[0], best[1]):
                best = (diff, entry_ts, idx, prov, model)
        if best is None:
            continue
        _, _, idx, prov, model = best
        used.add(idx)
        real_model = f"{prov}/{model}"
        step["model"] = real_model
        cb = _step_cost_breakdown(real_model, step["uncached_input_tokens"], step["cached_tokens"], step["output_tokens"])
        step["cost"] = cb["total_cost"]
        step["input_cost"] = cb["input_cost"]
        step["cache_cost"] = cb["cache_cost"]
        step["output_cost"] = cb["output_cost"]
        step["cache_saved"] = cb["cache_saved"]
        step["is_default_pricing"] = bool(cb.get("is_default_pricing"))


def _parse_transcript_file(
    transcript_path: pathlib.Path,
    *,
    is_subagent: bool = False,
    subagent_id: str = "",
    subagent_label: str = "",
    fixed_turn_index: int | None = None,
) -> dict[str, Any]:
    text = transcript_path.read_text(encoding="utf-8", errors="replace")
    has_proxy_route = is_subagent and _PROXY_ROUTE_MARKER in text
    lines = text.splitlines()

    title = ""
    last_prompt = ""
    user_turn_count = 0
    tool_call_count = 0
    error_count = 0
    first_ts = 0
    last_ts = 0
    last_token_ts = 0
    last_token_model = ""
    last_model = ""
    prev_dt: dt.datetime | None = None
    prev_ctx = 0
    peak_ctx = 0

    turns_map: dict[int, dict[str, Any]] = {}
    steps: list[dict[str, Any]] = []
    pending_roles: list[str] = []
    subagent_refs: list[dict[str, Any]] = []

    for line_no, raw_line in enumerate(lines):
        raw_line = raw_line.strip()
        if not raw_line:
            continue
        try:
            step = json.loads(raw_line)
        except Exception:
            continue

        step_idx = step.get("step_index")
        if not isinstance(step_idx, int):
            step_idx = line_no

        step_type = str(step.get("type") or "")
        status_str = str(step.get("status") or "DONE").upper()
        err_raw = step.get("error")
        err_text = err_raw if isinstance(err_raw, str) else (json.dumps(err_raw, ensure_ascii=False) if err_raw is not None else "")
        if status_str == "ERROR" or err_text:
            error_count += 1

        raw_model = str(step.get("model") or "").strip()
        if raw_model:
            last_model = raw_model
        model_used = raw_model or last_model or "unknown"

        step_dt = _parse_iso(str(step.get("created_at") or ""))
        ts_sec = int(step_dt.timestamp()) if step_dt is not None else 0
        if ts_sec > 0:
            if first_ts == 0 or ts_sec < first_ts:
                first_ts = ts_sec
            if ts_sec > last_ts:
                last_ts = ts_sec

        duration_ms = 0
        if step_dt is not None and prev_dt is not None:
            diff = int((step_dt - prev_dt).total_seconds() * 1000)
            if 0 < diff <= 600_000:
                duration_ms = diff
        if step_dt is not None:
            prev_dt = step_dt

        tool_details = _extract_tool_details(step.get("tool_calls"))
        tool_names = [td["name"] for td in tool_details]
        if tool_names:
            tool_call_count += len(tool_names)
        pending_roles.extend(_extract_subagent_roles(step.get("tool_calls")))

        content = step.get("content")
        active_turn = fixed_turn_index if fixed_turn_index is not None else user_turn_count
        if step_type == "USER_INPUT" and not is_subagent:
            user_turn_count += 1
            active_turn = user_turn_count
            prompt_text = _extract_user_request(content)
            if prompt_text:
                if not title:
                    title = _truncate(prompt_text, 120)
                last_prompt = prompt_text
            turns_map[user_turn_count] = {
                "turn_index": user_turn_count,
                "step_index": step_idx,
                "timestamp": ts_sec,
                "text": _truncate(prompt_text, 200),
                "step_count": 0,
                "subagent_steps": 0,
                "input_tokens": 0,
                "cached_tokens": 0,
                "output_tokens": 0,
                "cost": 0.0,
                "tool_calls": 0,
            }
            preview = _truncate(prompt_text, 160)
        else:
            raw_preview = content if isinstance(content, str) else (json.dumps(content, ensure_ascii=False) if content is not None else "")
            preview = _truncate(_collapse_ws(raw_preview), 160)
            if isinstance(content, str):
                for m in _CREATED_SUBAGENT_RE.finditer(content):
                    role = pending_roles.pop(0) if pending_roles else ""
                    subagent_refs.append({
                        "conversation_id": m.group(1).lower(),
                        "role": role,
                        "turn_index": active_turn,
                    })
                if step_type == "SYSTEM_MESSAGE":
                    for m in _MSG_SENDER_RE.finditer(content):
                        subagent_refs.append({
                            "conversation_id": m.group(1).lower(),
                            "role": "",
                            "turn_index": active_turn,
                        })

        uncached_in = int(step.get("input_tokens") or 0)
        cached_in = int(step.get("cache_read_tokens") or 0)
        out_tok = int(step.get("output_tokens") or 0)
        total_in = uncached_in + cached_in
        total_tok = total_in + out_tok

        delta_ctx = 0
        if total_tok > 0:
            if ts_sec > last_token_ts:
                last_token_ts = ts_sec
            if model_used and model_used != "unknown":
                last_token_model = model_used
            delta_ctx = total_in - prev_ctx if prev_ctx > 0 else total_in
            prev_ctx = total_in
            if total_in > peak_ctx:
                peak_ctx = total_in

        cb = _step_cost_breakdown(model_used, uncached_in, cached_in, out_tok) if total_tok > 0 else {
            "input_cost": 0.0, "cache_cost": 0.0, "output_cost": 0.0, "total_cost": 0.0, "cache_saved": 0.0,
            "is_default_pricing": False,
        }

        is_model_step = total_tok > 0 or (step_type == "PLANNER_RESPONSE" and bool(raw_model))
        step_key = f"sa:{subagent_id[:8]}:{step_idx}" if is_subagent else f"main:{step_idx}"
        step_obj = {
            "step_key": step_key,
            "step_index": step_idx,
            "turn_index": active_turn,
            "timestamp": ts_sec,
            "type": step_type,
            "status": status_str,
            "model": model_used,
            "has_usage": total_tok > 0,
            "is_model_step": is_model_step,
            "is_subagent": is_subagent,
            "subagent_id": subagent_id,
            "subagent_label": subagent_label,
            "input_tokens": total_in,
            "uncached_input_tokens": uncached_in,
            "cached_tokens": cached_in,
            "output_tokens": out_tok,
            "total_tokens": total_tok,
            "delta_context": delta_ctx,
            "cache_hit_rate": round((cached_in / total_in) * 100.0, 1) if total_in > 0 else 0.0,
            "duration_ms": duration_ms,
            "cost": cb["total_cost"],
            "input_cost": cb["input_cost"],
            "cache_cost": cb["cache_cost"],
            "output_cost": cb["output_cost"],
            "cache_saved": cb["cache_saved"],
            "is_default_pricing": bool(cb.get("is_default_pricing")),
            "cum_cost": 0.0,
            "tool_details": tool_details,
            "preview": preview,
            "error": _truncate(err_text, 240) if err_text else "",
        }
        steps.append(step_obj)

    if has_proxy_route:
        _apply_proxy_routed_models(steps)
        last_model = next((s["model"] for s in reversed(steps) if s["model"] and s["model"] != "unknown"), "")
        token_models = [s["model"] for s in steps if s["has_usage"] and s["model"] and s["model"] != "unknown"]
        last_token_model = token_models[-1] if token_models else ""

    return {
        "title": title,
        "last_prompt": last_prompt,
        "user_turn_count": user_turn_count,
        "tool_call_count": tool_call_count,
        "error_count": error_count,
        "first_ts": first_ts,
        "last_ts": last_ts,
        "last_token_ts": last_token_ts,
        "last_token_model": last_token_model,
        "last_model": last_model,
        "peak_ctx": peak_ctx,
        "turns_map": turns_map,
        "steps": steps,
        "subagent_refs": subagent_refs,
    }


def analyze_transcript(transcript_path: pathlib.Path, session_id: str) -> dict[str, Any]:
    main_parsed = _parse_transcript_file(transcript_path, is_subagent=False)
    turns_map: dict[int, dict[str, Any]] = main_parsed["turns_map"]
    brain_roots = _brain_roots(transcript_path)

    # Discover direct and nested subagents without revisiting the same conversation.
    seen_ids: set[str] = {session_id.lower()}
    queue: list[dict[str, Any]] = list(main_parsed["subagent_refs"])
    subagent_items: list[dict[str, Any]] = []
    subagent_paths: list[str] = []
    sub_steps_all: list[dict[str, Any]] = []
    sub_tool_call_count = 0
    sub_error_count = 0

    while queue:
        ref = queue.pop(0)
        cid = ref["conversation_id"]
        if not cid or cid in seen_ids or not UUID_RE.match(cid):
            continue
        seen_ids.add(cid)
        sub_tp = _find_subagent_transcript(cid, brain_roots)
        if sub_tp is None:
            continue

        order = len(subagent_items) + 1
        label = ref.get("role") or f"Subagent {cid[:8]}"
        sub_parsed = _parse_transcript_file(
            sub_tp,
            is_subagent=True,
            subagent_id=cid,
            subagent_label=label,
            fixed_turn_index=int(ref.get("turn_index") or 0),
        )
        subagent_paths.append(str(sub_tp))
        sub_tool_call_count += sub_parsed["tool_call_count"]
        sub_error_count += sub_parsed["error_count"]

        sub_cost = 0.0
        sub_model_steps = 0
        sub_token_steps = 0
        for s in sub_parsed["steps"]:
            s["_order"] = order
            if s["has_usage"]:
                sub_token_steps += 1
                sub_cost += s["cost"]
            if s["is_model_step"]:
                sub_model_steps += 1
        sub_steps_all.extend(sub_parsed["steps"])

        subagent_items.append({
            "conversation_id": cid,
            "label": label,
            "turn_index": int(ref.get("turn_index") or 0),
            "model": sub_parsed["last_model"] or "unknown",
            "steps": sub_model_steps,
            "token_steps": sub_token_steps,
            "tool_calls": sub_parsed["tool_call_count"],
            "cost": sub_cost,
        })
        for child_ref in sub_parsed["subagent_refs"]:
            if not child_ref.get("turn_index"):
                child_ref["turn_index"] = int(ref.get("turn_index") or 0)
            queue.append(child_ref)

    for s in main_parsed["steps"]:
        s["_order"] = 0

    all_steps = main_parsed["steps"] + sub_steps_all
    if sub_steps_all:
        all_steps.sort(key=lambda s: (s["timestamp"] or 0, 1 if s["is_subagent"] else 0, s.get("_order", 0), s["step_index"]))

    first_ts = main_parsed["first_ts"]
    last_ts = main_parsed["last_ts"]
    total_uncached_in = 0
    total_cached_in = 0
    total_out = 0
    total_input_cost = 0.0
    total_cache_cost = 0.0
    total_output_cost = 0.0
    total_cost = 0.0
    total_saved = 0.0
    main_cost = 0.0
    sub_cost_total = 0.0

    models_map: dict[str, dict[str, Any]] = {}
    tools_map: dict[str, int] = {}
    tools_cost_map: dict[str, float] = {}
    main_token_steps: list[dict[str, Any]] = []
    main_model_steps: list[dict[str, Any]] = []
    token_steps: list[dict[str, Any]] = []
    model_steps: list[dict[str, Any]] = []
    cum_cost = 0.0

    for s in all_steps:
        s.pop("_order", None)
        ts_sec = s["timestamp"]
        if ts_sec > 0:
            if first_ts == 0 or ts_sec < first_ts:
                first_ts = ts_sec
            if ts_sec > last_ts:
                last_ts = ts_sec

        tool_names = [td["name"] for td in s["tool_details"]]
        for tn in tool_names:
            tools_map[tn] = tools_map.get(tn, 0) + 1
        if tool_names and s["cost"] > 0:
            share = s["cost"] / len(tool_names)
            for tn in tool_names:
                tools_cost_map[tn] = tools_cost_map.get(tn, 0.0) + share

        cum_cost += s["cost"]
        s["cum_cost"] = cum_cost

        if s["has_usage"]:
            total_uncached_in += s["uncached_input_tokens"]
            total_cached_in += s["cached_tokens"]
            total_out += s["output_tokens"]
            total_input_cost += s["input_cost"]
            total_cache_cost += s["cache_cost"]
            total_output_cost += s["output_cost"]
            total_cost += s["cost"]
            total_saved += s["cache_saved"]
            if s["is_subagent"]:
                sub_cost_total += s["cost"]
            else:
                main_cost += s["cost"]
            token_steps.append(s)
            if not s["is_subagent"]:
                main_token_steps.append(s)

        if s.pop("is_model_step", False):
            model_used = s["model"]
            m = models_map.setdefault(model_used, {
                "model": model_used, "steps": 0, "input_tokens": 0,
                "cached_tokens": 0, "output_tokens": 0, "cost": 0.0,
                "unmetered_steps": 0,
                "resolved_model": _resolve_model_alias(model_used, _magpie_index()),
                "pricing_source": _pricing_info(model_used)[1],
            })
            m["steps"] += 1
            if s["has_usage"]:
                m["input_tokens"] += s["input_tokens"]
                m["cached_tokens"] += s["cached_tokens"]
                m["output_tokens"] += s["output_tokens"]
                m["cost"] += s["cost"]
            else:
                m["unmetered_steps"] += 1

            t_idx = s["turn_index"]
            if t_idx in turns_map:
                t = turns_map[t_idx]
                t["step_count"] += 1
                t["tool_calls"] += len(tool_names)
                if s["is_subagent"]:
                    t["subagent_steps"] += 1
                if s["has_usage"]:
                    t["input_tokens"] += s["input_tokens"]
                    t["cached_tokens"] += s["cached_tokens"]
                    t["output_tokens"] += s["output_tokens"]
                    t["cost"] += s["cost"]

            model_steps.append(s)
            if not s["is_subagent"]:
                main_model_steps.append(s)

    total_in_all = total_uncached_in + total_cached_in
    total_all = total_in_all + total_out
    cache_hit_pct = round((total_cached_in / total_in_all) * 100.0, 1) if total_in_all > 0 else 0.0
    models_list = sorted(models_map.values(), key=lambda x: (-x["cost"], -x["steps"]))
    if main_model_steps:
        main_costs: dict[str, float] = {}
        main_counts: dict[str, int] = {}
        for s in main_model_steps:
            mname = s["model"]
            main_costs[mname] = main_costs.get(mname, 0.0) + (s["cost"] if s["has_usage"] else 0.0)
            main_counts[mname] = main_counts.get(mname, 0) + 1
        primary_model = max(main_costs, key=lambda k: (main_costs[k], main_counts[k]))
    else:
        primary_model = models_list[0]["model"] if models_list else (main_parsed["last_model"] or "unknown")
    tools_list = [
        {"name": k, "count": v, "cost": tools_cost_map.get(k, 0.0)}
        for k, v in sorted(tools_map.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    turns_list = [turns_map[k] for k in sorted(turns_map.keys())]

    user_turn_count = main_parsed["user_turn_count"]
    peak_ctx = main_parsed["peak_ctx"]
    # Keep context health and optimum recommendation scoped to the main session's context window.
    main_in_all = sum(s["input_tokens"] for s in main_token_steps)
    main_cached_all = sum(s["cached_tokens"] for s in main_token_steps)
    main_cache_pct = round((main_cached_all / main_in_all) * 100.0, 1) if main_in_all > 0 else 0.0
    optimum = _analyze_optimum(main_token_steps, peak_ctx, main_cache_pct, user_turn_count)
    known_main = [s for s in main_token_steps if not s.get("is_default_pricing")]
    cost_trend = _analyze_cost_trend(known_main or main_token_steps or token_steps)

    return {
        "session_id": session_id,
        "title": main_parsed["title"] or f"Session {session_id[:8]}",
        "last_prompt": _truncate(main_parsed["last_prompt"], 160),
        "primary_model": primary_model,
        "last_model": main_parsed["last_model"] or primary_model,
        "last_token_model": main_parsed["last_token_model"] or main_parsed["last_model"] or primary_model,
        "first_timestamp": first_ts,
        "last_timestamp": last_ts,
        "last_step_timestamp": main_parsed["last_token_ts"] or main_parsed["last_ts"] or last_ts,
        "duration_seconds": max(0, last_ts - first_ts) if first_ts and last_ts else 0,
        "user_turn_count": user_turn_count,
        "token_step_count": len(token_steps),
        "model_step_count": len(model_steps),
        "total_step_count": len(all_steps),
        "tool_call_count": main_parsed["tool_call_count"] + sub_tool_call_count,
        "error_count": main_parsed["error_count"] + sub_error_count,
        "usd_to_vnd": USD_TO_VND,
        "pricing_source": models_list[0].get("pricing_source", "builtin") if models_list else "builtin",
        "subagents": {
            "count": len(subagent_items),
            "step_count": len(model_steps) - len(main_model_steps),
            "token_step_count": len(token_steps) - len(main_token_steps),
            "tool_call_count": sub_tool_call_count,
            "main_step_count": len(main_model_steps),
            "main_tool_call_count": main_parsed["tool_call_count"],
            "main_cost": main_cost,
            "total_cost": sub_cost_total,
            "items": subagent_items,
            "transcript_paths": subagent_paths,
        },
        "totals": {
            "input_tokens": total_in_all,
            "uncached_input_tokens": total_uncached_in,
            "cached_tokens": total_cached_in,
            "output_tokens": total_out,
            "total_tokens": total_all,
            "cache_hit_pct": cache_hit_pct,
            "peak_context": peak_ctx,
            "current_context": optimum["current_context"],
            "ctx_crit": CTX_CRIT,
            "total_cost": total_cost,
            "input_cost": total_input_cost,
            "cache_cost": total_cache_cost,
            "output_cost": total_output_cost,
            "cache_saved": total_saved,
            "cost_per_turn": total_cost / user_turn_count if user_turn_count > 0 else total_cost,
        },
        "optimum": optimum,
        "cost_trend": cost_trend,
        "models": models_list,
        "tools": tools_list,
        "turns": turns_list,
        "steps": model_steps,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze a single Antigravity transcript session")
    parser.add_argument("--transcript", required=True, help="Path to transcript.jsonl")
    parser.add_argument("--session-id", required=True, help="Conversation UUID")
    args = parser.parse_args()

    tp = pathlib.Path(args.transcript)
    if not tp.exists():
        print(json.dumps({"error": "no-transcript"}))
        return 0
    result = analyze_transcript(tp, args.session_id)
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
