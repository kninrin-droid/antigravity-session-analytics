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
    for key, value in _usage_group_map(magpie_dir).items():
        groups.setdefault(key, value)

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
        magpie_dir / "usage.jsonl",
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
                cache_file.write_text(json.dumps({"key": key, "index": index}, ensure_ascii=False), encoding="utf-8")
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
    current = low
    seen: set[str] = set()
    for _ in range(4):
        if current in seen:
            break
        seen.add(current)
        short = current[len("models/"):] if current.startswith("models/") else current
        target = custom.get(current) or custom.get(short) or groups.get(current) or groups.get(short)
        if not target and current.startswith("custom-"):
            stem = _CUSTOM_HASH_RE.sub("", current[len("custom-"):])
            target = custom.get(stem) or groups.get(stem) or groups.get(f"group/{stem}")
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
                    summary = str(raw_args["toolSummary"])
                elif raw_args.get("focus"):
                    summary = str(raw_args["focus"])
                elif raw_args.get("Role"):
                    summary = f"{raw_args.get('TypeName', '')}: {raw_args['Role']}".strip(": ")
                elif raw_args.get("Path"):
                    summary = pathlib.PureWindowsPath(str(raw_args["Path"]).replace("/", "\\")).name or str(raw_args["Path"])
                elif raw_args.get("ToolName"):
                    srv = raw_args.get("ServerName", "")
                    summary = f"{srv}.{raw_args['ToolName']}".strip(".")
                elif raw_args.get("query"):
                    summary = str(raw_args["query"])
                elif raw_args.get("CommandLine"):
                    summary = _collapse_ws(str(raw_args["CommandLine"]))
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
    if n >= 2:
        c_curr = max(token_steps[-1]["input_tokens"], token_steps[-2]["input_tokens"])
    elif n == 1:
        c_curr = token_steps[0]["input_tokens"]
    else:
        c_curr = peak_ctx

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


def analyze_transcript(transcript_path: pathlib.Path, session_id: str) -> dict[str, Any]:
    lines = transcript_path.read_text(encoding="utf-8", errors="replace").splitlines()

    title = ""
    last_prompt = ""
    user_turn_count = 0
    tool_call_count = 0
    error_count = 0
    first_ts = 0
    last_ts = 0
    last_token_ts = 0
    last_model = ""
    prev_dt: dt.datetime | None = None
    prev_ctx = 0

    total_uncached_in = 0
    total_cached_in = 0
    total_out = 0
    peak_ctx = 0

    total_input_cost = 0.0
    total_cache_cost = 0.0
    total_output_cost = 0.0
    total_cost = 0.0
    total_saved = 0.0

    models_map: dict[str, dict[str, Any]] = {}
    tools_map: dict[str, int] = {}
    turns_map: dict[int, dict[str, Any]] = {}
    steps: list[dict[str, Any]] = []
    token_steps: list[dict[str, Any]] = []
    model_steps: list[dict[str, Any]] = []
    model_steps: list[dict[str, Any]] = []

    cum_cost = 0.0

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
            for tn in tool_names:
                tools_map[tn] = tools_map.get(tn, 0) + 1

        content = step.get("content")
        if step_type == "USER_INPUT":
            user_turn_count += 1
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

        uncached_in = int(step.get("input_tokens") or 0)
        cached_in = int(step.get("cache_read_tokens") or 0)
        out_tok = int(step.get("output_tokens") or 0)
        total_in = uncached_in + cached_in
        total_tok = total_in + out_tok

        delta_ctx = 0
        if total_tok > 0:
            delta_ctx = total_in - prev_ctx if prev_ctx > 0 else total_in
            prev_ctx = total_in
            if total_in > peak_ctx:
                peak_ctx = total_in

        cb = _step_cost_breakdown(model_used, uncached_in, cached_in, out_tok) if total_tok > 0 else {
            "input_cost": 0.0, "cache_cost": 0.0, "output_cost": 0.0, "total_cost": 0.0, "cache_saved": 0.0,
            "is_default_pricing": False,
        }
        cum_cost += cb["total_cost"]

        if total_tok > 0:
            if ts_sec > last_token_ts:
                last_token_ts = ts_sec
            total_uncached_in += uncached_in
            total_cached_in += cached_in
            total_out += out_tok
            total_input_cost += cb["input_cost"]
            total_cache_cost += cb["cache_cost"]
            total_output_cost += cb["output_cost"]
            total_cost += cb["total_cost"]
            total_saved += cb["cache_saved"]

        is_model_step = total_tok > 0 or (step_type == "PLANNER_RESPONSE" and bool(raw_model))
        if is_model_step:
            m = models_map.setdefault(model_used, {
                "model": model_used, "steps": 0, "input_tokens": 0,
                "cached_tokens": 0, "output_tokens": 0, "cost": 0.0,
                "unmetered_steps": 0,
                "resolved_model": _resolve_model_alias(model_used, _magpie_index()),
                "pricing_source": _pricing_info(model_used)[1],
            })
            m["steps"] += 1
            if total_tok > 0:
                m["input_tokens"] += total_in
                m["cached_tokens"] += cached_in
                m["output_tokens"] += out_tok
                m["cost"] += cb["total_cost"]
            else:
                m["unmetered_steps"] += 1

            if user_turn_count in turns_map:
                t = turns_map[user_turn_count]
                t["step_count"] += 1
                t["tool_calls"] += len(tool_names)
                if total_tok > 0:
                    t["input_tokens"] += total_in
                    t["cached_tokens"] += cached_in
                    t["output_tokens"] += out_tok
                    t["cost"] += cb["total_cost"]

        step_obj = {
            "step_index": step_idx,
            "turn_index": user_turn_count,
            "timestamp": ts_sec,
            "type": step_type,
            "status": status_str,
            "model": model_used,
            "has_usage": total_tok > 0,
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
            "cum_cost": cum_cost,
            "tool_details": tool_details,
            "preview": preview,
            "error": _truncate(err_text, 240) if err_text else "",
        }
        steps.append(step_obj)
        if total_tok > 0:
            token_steps.append(step_obj)
        if is_model_step:
            model_steps.append(step_obj)

    total_in_all = total_uncached_in + total_cached_in
    total_all = total_in_all + total_out
    cache_hit_pct = round((total_cached_in / total_in_all) * 100.0, 1) if total_in_all > 0 else 0.0
    models_list = sorted(models_map.values(), key=lambda x: (-x["cost"], -x["steps"]))
    primary_model = models_list[0]["model"] if models_list else (last_model or "unknown")
    tools_list = [{"name": k, "count": v} for k, v in sorted(tools_map.items(), key=lambda kv: (-kv[1], kv[0]))]
    turns_list = [turns_map[k] for k in sorted(turns_map.keys())]

    optimum = _analyze_optimum(token_steps, peak_ctx, cache_hit_pct, user_turn_count)
    cost_trend = _analyze_cost_trend(token_steps)

    return {
        "session_id": session_id,
        "title": title or f"Session {session_id[:8]}",
        "last_prompt": _truncate(last_prompt, 160),
        "primary_model": primary_model,
        "last_model": last_model or primary_model,
        "first_timestamp": first_ts,
        "last_timestamp": last_ts,
        "last_step_timestamp": last_token_ts or last_ts,
        "duration_seconds": max(0, last_ts - first_ts) if first_ts and last_ts else 0,
        "user_turn_count": user_turn_count,
        "token_step_count": len(token_steps),
        "model_step_count": len(model_steps),
        "total_step_count": len(steps),
        "tool_call_count": tool_call_count,
        "error_count": error_count,
        "usd_to_vnd": USD_TO_VND,
        "pricing_source": models_list[0].get("pricing_source", "builtin") if models_list else "builtin",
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
