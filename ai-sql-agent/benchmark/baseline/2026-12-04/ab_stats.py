"""
正式 A/B 汇总（不联网、不调模型、不读设置）：读 ab_run.py 写的 ab-calls*.json 和 batches/*.json。

1. 按套件和组拼出多轮的运行报告（merged/<套件>-<组>.json，格式同 run_benchmark --repeat），
   再用仓库的 benchmark/compare.py 配对（compare/<套件>.json / .txt）。
2. 按五条切换条件逐条算（条件见 docs/evaluation/sql-loop-ab.md）。
3. 写 ab-stats.json 和 ab-stats.md。

口径：
- 每题对话调用：这一题里 `model.call` 事件中组件不是 embedding 的条数（每次尝试都算，失败和重试也算），
  客户问法再减去路由的调用（报告里的 route_cost.model_calls；两组一样，不是模式的成本）。
  包装脚本在 HTTP 层数的对话请求数（含路由）作核对。报告里的 model_calls 含 Embedding，只作参照。
  入库的 ab-calls.json 里逐题的 `calls` 已经压成 `call_counts`（条数一样），两种都认。
- 耗时、进度最大间隔、token：报告里每题的 cost（只量 pipeline.run，不含判分和路由）。
- 百分位用最近秩法（和 benchmark/cost.py 一样，题少时不插值）。
- 门禁八条线：每轮照 benchmark/gate.py 的算法得出的值（ab_run.py 存的 gate_values）取均值，
  留出集召回率只跑 1 轮，直接用那一轮的值；阈值取 benchmark/thresholds.json 的 full。

用法（在 ai-sql-agent/ 下，PYTHONPATH=src:.）：
    python benchmark/baseline/2026-12-04/ab_stats.py IN_DIR [OUT_DIR]
读 IN_DIR，结果（merged/、compare/、ab-stats.json、ab-stats.md）写到 OUT_DIR，不给就写回 IN_DIR。
输出里的文件路径都写成相对 OUT_DIR 的。
"""
from __future__ import annotations

import json
import math
import statistics
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path

MODES = ("pipeline", "loop")
NAME = {"pipeline": "流水线", "loop": "循环"}
SUITE_NAME = {"gate": "门禁子集", "holdout": "留出集", "hard": "难例", "customer": "客户问法"}
SCORED = ("gate", "hard", "customer")  # 有对错的三套（留出集只看召回）
DELIVERING = ("submitted", "forced_submit")


def percentile(values, fraction):
    ordered = sorted(values)
    if not ordered:
        return None
    rank = max(1, math.ceil(fraction * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def dist(values):
    values = [v for v in values if v is not None]
    if not values:
        return {"n": 0}
    return {"n": len(values), "median": round(statistics.median(values), 3),
            "p95": round(percentile(values, 0.95), 3), "mean": round(statistics.fmean(values), 3),
            "min": round(min(values), 3), "max": round(max(values), 3)}


def pct(v, nd=2):
    return "—" if v is None else f"{v * 100:.{nd}f}%"


def num(v, nd=1):
    if v is None:
        return "—"
    if isinstance(v, int):
        return f"{v:,}"
    return f"{v:,.{nd}f}"


def load(out: Path):
    """读计数（接着跑过的话前后几份合起来）和每批报告。"""
    files = sorted(out.glob("ab-calls.before-*.json")) + [out / "ab-calls.json"]
    items, batches, meta = {}, {}, None
    for f in files:
        if not f.exists():
            continue
        data = json.loads(f.read_text(encoding="utf-8"))
        meta = data if f.name == "ab-calls.json" else (meta or data)
        for b in data.get("batches", []):
            batches[b["index"]] = b
        for e in data.get("items", []):
            items[(e["batch"], e["id"])] = e
    reports = {}
    for f in sorted((out / "batches").glob("*.json")):
        payload = json.loads(f.read_text(encoding="utf-8"))
        b = payload["ab_batch"]
        reports[(b["suite"], b["mode"], b["round"])] = payload
    return meta, batches, items, reports


def joined_items(items, reports):
    """把包装脚本的逐题计数和报告里的逐题结果按（套件、组、轮、题号）对上。"""
    rows = []
    by_key = {}
    for (suite, mode, rnd), payload in reports.items():
        batch = payload["ab_batch"]["index"]
        for it in payload.get("items", []) or []:
            by_key[(batch, str(it["id"]))] = (suite, mode, rnd, it)
    for (batch, item_id), e in sorted(items.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))):
        found = by_key.get((batch, str(item_id)))
        rep = found[3] if found else {}
        suite = e["suite"]
        cost = rep.get("cost") or {}
        route_calls = int(((rep.get("route_cost") or {}).get("model_calls")) or 0)
        counts = e.get("call_counts")
        if counts is None:
            calls = e.get("calls", []) or []
            counts = {"chat": sum(1 for c in calls if c.get("component") != "embedding"),
                      "embedding": sum(1 for c in calls if c.get("component") == "embedding"),
                      "failed": sum(1 for c in calls if c.get("status") not in (None, "ok")),
                      "retried": sum(1 for c in calls if (c.get("attempt") or 0) > 0)}
        finished = (e.get("loop_finished") or [None])[-1]
        if suite == "holdout":
            correct = rep.get("hit") if rep else e.get("correct")
        else:
            correct = rep.get("correct") if rep else e.get("correct")
        rows.append({
            "batch": batch, "suite": suite, "mode": e["mode"], "round": e["round"], "id": str(item_id),
            "category": rep.get("category") or e.get("category"), "case_file": rep.get("case_file"),
            "correct": bool(correct) if correct is not None else None,
            "silent": bool(rep.get("silent_error")) if suite != "holdout" else None,
            "flagged": bool(rep.get("flagged")) if suite != "holdout" else None,
            "flag_reasons": rep.get("flag_reasons"), "answered": rep.get("answered"),
            "degraded": bool(rep.get("degraded")), "error": rep.get("error"),
            "chat_calls": max(0, counts["chat"] - route_calls), "route_calls": route_calls,
            "chat_http": e.get("chat_attempts"), "embedding_http": e.get("embedding_attempts"),
            "embedding_events": counts["embedding"],
            "failed_calls": counts["failed"],
            "retried_calls": counts["retried"],
            "report_model_calls": cost.get("model_calls"),
            "duration_s": cost.get("duration_s"), "gap_s": cost.get("max_progress_gap_s"),
            "gap_after": cost.get("max_progress_gap_after"),
            "prompt_tokens": cost.get("prompt_tokens"), "completion_tokens": cost.get("completion_tokens"),
            "cache_read_tokens": cost.get("cache_read_tokens"), "reasoning_tokens": cost.get("reasoning_tokens"),
            "total_tokens": cost.get("total_tokens"), "wall_s": e.get("wall_s"),
            "stop": (finished or {}).get("stop"), "turns": (finished or {}).get("turns"),
            "sql_runs": (finished or {}).get("sql_runs"), "refusals": (finished or {}).get("refusals") or {},
            "probe_runs": (finished or {}).get("probe_runs"), "loop_flagged": (finished or {}).get("flagged"),
            "loop_finished_count": len(e.get("loop_finished") or []),
            "in_report": bool(found),
        })
    return rows


def merged_report(reports, suite, mode, meta, revision):
    rounds = sorted(r for (s, m, r) in reports if s == suite and m == mode)
    if not rounds:
        return None
    from benchmark.report import REPORT_KIND, REPORT_VERSION

    status = (meta or {}).get("model_status") or {}
    model = {"credentials": bool(status.get("key_configured")), "provider": status.get("provider"),
             "api_mode": status.get("api_mode"), "chat_model": status.get("chat_model"),
             "coder_model": status.get("coder_model"), "source": "console",
             "embedding_backend": (status.get("embedding") or {}).get("backend")}
    payload_rounds = []
    for number, rnd in enumerate(rounds, 1):
        body = {k: v for k, v in reports[(suite, mode, rnd)].items() if k not in ("ab_batch", "gate_values")}
        payload_rounds.append({"round": number, **body})
    return {"kind": REPORT_KIND, "version": REPORT_VERSION, "suite": suite, "mode": mode, "smoke": False,
            "dataset": {"gate": "benchmark/dataset.json（子集，见 ab-calls.json 的 gate_ids）",
                        "hard": "benchmark/hard_cases.json + benchmark/hard_cases_bizdb.json",
                        "customer": "benchmark/customer_cases.json"}[suite],
            "options": {"ab_formal": True}, "revision": revision, "model": model,
            "rounds_planned": len(rounds), "rounds_completed": len(rounds), "rounds": payload_rounds}


def revision_info():
    def git(*args):
        done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
        return done.stdout.strip() if done.returncode == 0 else ""
    commit = git("rev-parse", "HEAD")
    dirty = bool(git("status", "--porcelain", "--untracked-files=no"))
    return {"commit": commit, "dirty": dirty}


def relative(text: str, out: Path) -> str:
    """输出里的文件路径改成相对 out 的，不把本机的绝对路径写进结果。"""
    for prefix in sorted({str(out.resolve()), str(out)}, key=len, reverse=True):
        text = text.replace(prefix.rstrip("/") + "/", "")
    return text


def run_compare(out: Path, suite: str):
    base, cand = out / "merged" / f"{suite}-pipeline.json", out / "merged" / f"{suite}-loop.json"
    if not (base.exists() and cand.exists()):
        return None
    target = out / "compare" / f"{suite}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    done = subprocess.run([sys.executable, "-m", "benchmark.compare", str(base), str(cand), "--list", "40",
                           "--output", str(target)], capture_output=True, text=True, check=False)
    text = done.stdout + (("\n[stderr]\n" + done.stderr) if done.stderr else "")
    (out / "compare" / f"{suite}.txt").write_text(relative(text, out), encoding="utf-8")
    if not target.exists():
        return None
    target.write_text(relative(target.read_text(encoding="utf-8"), out), encoding="utf-8")
    return json.loads(target.read_text(encoding="utf-8"))


def gate_lines(reports, mode, thresholds):
    from benchmark.gate import _passes

    values = defaultdict(list)
    for (suite, m, rnd), payload in sorted(reports.items()):
        if suite == "gate" and m == mode and payload.get("gate_values"):
            for k, v in payload["gate_values"].items():
                values[k].append(v)
    holdout = reports.get(("holdout", mode, 1))
    if holdout and not holdout.get("incomplete") and holdout.get("holdout_recall") is not None:
        values["holdout_recall"].append(holdout["holdout_recall"])
    checks = {}
    for key, rule in thresholds.items():
        series = values.get(key)
        if not series:
            checks[key] = {"label": rule.get("label"), "rule": rule, "value": None, "series": [], "pass": False}
            continue
        value = statistics.fmean(series)
        checks[key] = {"label": rule.get("label"), "rule": rule, "value": value, "series": series,
                       "pass": _passes(value, rule)}
    return checks


def reweighted_lines(reports, mode, gate_ids):
    """
    子集里跨库占比和完整门禁不一样（跨库整类都跑、单库每类只抽 10 题）。几条把全部题混在一起算的线
    （静默错误率、误报率、字段召回率、召回落差）按完整门禁的组成（单库 125、跨库 25）给每题加权重算，
    作对照。先不加权重算一遍，和 gate_values 对得上才说明口径没理解错。平均字段占比报告里没有逐题数，
    没法重算。
    """
    dataset = json.loads(Path("benchmark/dataset.json").read_text(encoding="utf-8"))
    group_of = {d["id"]: ("cross_db" if d["category"] == "cross_db" else "single_db") for d in dataset}
    full = Counter(group_of.values())
    sub = Counter(group_of[i] for i in gate_ids if i in group_of)
    weight = {g: (full[g] / sub[g]) if sub.get(g) else 0.0 for g in full}
    per_round = []
    for (suite, m, rnd), payload in sorted(reports.items()):
        if suite != "gate" or m != mode or payload.get("incomplete"):
            continue
        items = payload.get("items") or []

        def rates(w):
            tot = sum(w(i) for i in items)
            corr = sum(w(i) for i in items if i.get("correct"))
            scored = [i for i in items if i.get("recall_hit") is not None]
            scored_r = [i for i in items if i.get("retrieval_recall_hit") is not None]
            col = sum(w(i) for i in scored if i.get("recall_hit")) / sum(w(i) for i in scored) if scored else 0.0
            ret = (sum(w(i) for i in scored_r if i.get("retrieval_recall_hit")) / sum(w(i) for i in scored_r)
                   if scored_r else 0.0)
            return {"silent_error_rate": sum(w(i) for i in items if i.get("silent_error")) / tot if tot else 0.0,
                    "false_alarm_rate": (sum(w(i) for i in items if i.get("correct") and i.get("flagged")) / corr
                                         if corr else 0.0),
                    "column_recall": col, "recall_gap": max(0.0, ret - col),
                    "accuracy": corr / tot if tot else 0.0}

        plain = rates(lambda i: 1.0)
        weighted = rates(lambda i: weight.get(group_of.get(str(i["id"])), 0.0))
        check = {k: round(plain[k] - payload["gate_values"][k], 6) for k in
                 ("silent_error_rate", "false_alarm_rate", "column_recall", "recall_gap")
                 if k in (payload.get("gate_values") or {})}
        per_round.append({"round": rnd, "plain": plain, "weighted": weighted, "plain_minus_gate_values": check})
    if not per_round:
        return None
    mean = {k: statistics.fmean(r["weighted"][k] for r in per_round) for k in per_round[0]["weighted"]}
    return {"weights": weight, "subset": dict(sub), "full": dict(full), "rounds": per_round, "weighted_mean": mean}


def by_round(rows, suite, mode):
    out = defaultdict(dict)
    for r in rows:
        if r["suite"] == suite and r["mode"] == mode:
            out[r["round"]][r["id"]] = r
    return dict(out)


def main() -> int:
    src = Path(sys.argv[1])
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else src
    out.mkdir(parents=True, exist_ok=True)
    meta, batches, items, reports = load(src)
    rows = joined_items(items, reports)
    thresholds = json.loads(Path("benchmark/thresholds.json").read_text(encoding="utf-8"))["full"]
    revision = (meta or {}).get("revision") or revision_info()  # 跑的那个提交；没记下来才看当前的
    stats = {"revision": revision, "options": (meta or {}).get("options"), "gate_ids": (meta or {}).get("gate_ids"),
             "model_status": (meta or {}).get("model_status"), "totals": (meta or {}).get("totals"),
             "exit": (meta or {}).get("exit"), "abort": (meta or {}).get("abort")}

    # 0. 完整性：每批是不是都跑完了、每题是不是都对上了报告
    plan = (meta or {}).get("plan") or []
    stats["completeness"] = {
        "planned_batches": len(plan),
        "finished_batches": sum(1 for b in batches.values() if b.get("finished_at") and not b.get("incomplete")),
        "incomplete_batches": [b["index"] for b in batches.values() if b.get("incomplete")],
        "items_without_report": [(r["batch"], r["id"]) for r in rows if not r["in_report"]],
        "loop_items_without_finish": [(r["batch"], r["id"]) for r in rows
                                      if r["mode"] == "loop" and r["loop_finished_count"] != 1],
        "degraded_items": [(r["batch"], r["id"]) for r in rows if r["degraded"]],
    }

    # 1. 拼多轮报告 + compare.py
    (out / "merged").mkdir(exist_ok=True)
    for suite in SCORED:
        for mode in MODES:
            payload = merged_report(reports, suite, mode, meta, revision)
            if payload:
                (out / "merged" / f"{suite}-{mode}.json").write_text(
                    json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    compares = {suite: run_compare(out, suite) for suite in SCORED}
    stats["compare"] = {s: (c or {}).get("discordant") if c else None for s, c in compares.items()}
    stats["compare_full"] = compares

    # 2. 门禁八条线
    lines = {mode: gate_lines(reports, mode, thresholds) for mode in MODES}
    stats["gate_lines"] = lines
    stats["gate_reweighted"] = {mode: reweighted_lines(reports, mode, (meta or {}).get("gate_ids") or [])
                                for mode in MODES}

    # 3. 准确率、pass^k、静默错误、误报
    acc = {}
    for suite in SCORED:
        for mode in MODES:
            rounds = by_round(rows, suite, mode)
            if not rounds:
                continue
            per_round = {rnd: (sum(1 for r in d.values() if r["correct"]), len(d)) for rnd, d in sorted(rounds.items())}
            ids = set.intersection(*(set(d) for d in rounds.values()))
            all_ok = sum(1 for i in ids if all(rounds[rnd][i]["correct"] for rnd in rounds))
            flat = [r for d in rounds.values() for r in d.values()]
            cats = defaultdict(lambda: [0, 0])
            for r in flat:
                key = r["category"] if suite != "gate" else ("cross_db" if r["category"] == "cross_db" else r["category"])
                cats[key][0] += int(bool(r["correct"]))
                cats[key][1] += 1
            acc[(suite, mode)] = {
                "per_round": per_round,
                "mean_correct": statistics.fmean(c for c, _ in per_round.values()),
                "mean_accuracy": statistics.fmean(c / n for c, n in per_round.values() if n),
                "k": len(rounds), "pass_k_items": all_ok, "pass_k_total": len(ids),
                "pass_k": all_ok / len(ids) if ids else None,
                "silent": sum(1 for r in flat if r["silent"]), "flagged": sum(1 for r in flat if r["flagged"]),
                "flagged_correct": sum(1 for r in flat if r["flagged"] and r["correct"]),
                "item_runs": len(flat),
                "silent_rate": sum(1 for r in flat if r["silent"]) / len(flat) if flat else None,
                "categories": {k: {"correct": v[0], "runs": v[1]} for k, v in sorted(cats.items())},
                "wrong": sorted({(r["round"], r["id"]) for r in flat if not r["correct"]}),
            }
    stats["accuracy"] = {f"{s}/{m}": v for (s, m), v in acc.items()}

    # 留出集逐题配对
    ho = {mode: {r["id"]: r["correct"] for r in rows if r["suite"] == "holdout" and r["mode"] == mode} for mode in MODES}
    common = sorted(set(ho["pipeline"]) & set(ho["loop"]))
    stats["holdout_pairs"] = {
        "both_hit": sum(1 for i in common if ho["pipeline"][i] and ho["loop"][i]),
        "both_miss": [i for i in common if not ho["pipeline"][i] and not ho["loop"][i]],
        "pipeline_only": [i for i in common if ho["pipeline"][i] and not ho["loop"][i]],
        "loop_only": [i for i in common if ho["loop"][i] and not ho["pipeline"][i]],
    }

    # 4. 成本：每套、合计（三套有对错的）、含留出集
    def cost_block(selected):
        return {"items": len(selected),
                "chat_calls": dist([r["chat_calls"] for r in selected]),
                "chat_http": dist([r["chat_http"] for r in selected]),
                "embedding_http": sum(r["embedding_http"] or 0 for r in selected),
                "duration_s": dist([r["duration_s"] for r in selected]),
                "gap_s": dist([r["gap_s"] for r in selected]),
                "prompt_tokens": dist([r["prompt_tokens"] for r in selected]),
                "completion_tokens": dist([r["completion_tokens"] for r in selected]),
                "cache_read_tokens": dist([r["cache_read_tokens"] for r in selected]),
                "tokens_sum": {k: sum(r[k] or 0 for r in selected) for k in
                               ("prompt_tokens", "completion_tokens", "cache_read_tokens", "reasoning_tokens",
                                "total_tokens")},
                "failed_calls": sum(r["failed_calls"] for r in selected),
                "retried_calls": sum(r["retried_calls"] for r in selected)}

    cost = {}
    for mode in MODES:
        mine = [r for r in rows if r["mode"] == mode]
        for suite in ("gate", "holdout", "hard", "customer"):
            cost[f"{suite}/{mode}"] = cost_block([r for r in mine if r["suite"] == suite])
        cost[f"scored/{mode}"] = cost_block([r for r in mine if r["suite"] in SCORED])
        cost[f"all/{mode}"] = cost_block(mine)
    stats["cost"] = cost

    # 5. 循环组：收尾方式、轮数、SQL 次数、检查退回和退回之后改对的比例
    loop_rows = [r for r in rows if r["mode"] == "loop"]
    stops = Counter(r["stop"] for r in loop_rows)
    refusal = defaultdict(lambda: {"item_runs": 0, "correct_after": 0, "times": 0})
    for r in loop_rows:
        for check, times in (r["refusals"] or {}).items():
            if not times:
                continue
            refusal[check]["item_runs"] += 1
            refusal[check]["times"] += times
            if r["suite"] in SCORED and r["correct"]:
                refusal[check]["correct_after"] += 1
    stats["loop"] = {
        "item_runs": len(loop_rows), "stops": dict(stops),
        "forced_or_no_answer": sum(stops.get(k, 0) for k in ("forced_submit", "no_answer")),
        "forced_or_no_answer_rate": (sum(stops.get(k, 0) for k in ("forced_submit", "no_answer")) / len(loop_rows)
                                     if loop_rows else None),
        "turns": dist([r["turns"] for r in loop_rows]), "sql_runs": dist([r["sql_runs"] for r in loop_rows]),
        "probe_runs": sum(r["probe_runs"] or 0 for r in loop_rows),
        "refusals": dict(refusal),
        "by_suite_stops": {s: dict(Counter(r["stop"] for r in loop_rows if r["suite"] == s)) for s in
                           ("gate", "holdout", "hard", "customer")},
        "no_answer_items": [(r["suite"], r["round"], r["id"]) for r in loop_rows if r["stop"] in ("forced_submit", "no_answer")],
    }

    # 6. 每批：中转站速度（对话调用耗时中位数）和墙钟
    stats["batches"] = [{k: b.get(k) for k in ("index", "suite", "mode", "round", "items", "correct", "wall_s",
                                               "chat_attempts", "embedding_attempts", "chat_call_ms_median",
                                               "started_at", "finished_at", "incomplete", "cache_reset")}
                        for _, b in sorted(batches.items())]

    # 7. 切换条件（§7.4）
    cond = []
    g = {m: acc.get(("gate", m)) for m in MODES}
    h = {m: acc.get(("hard", m)) for m in MODES}
    c = {m: acc.get(("customer", m)) for m in MODES}
    if g["pipeline"] and g["loop"]:
        all_pass = all(v["pass"] for v in lines["loop"].values())
        diff_pp = (g["loop"]["mean_accuracy"] - g["pipeline"]["mean_accuracy"]) * 100
        passk_ok = (g["loop"]["pass_k"] or 0) >= (g["pipeline"]["pass_k"] or 0)
        cond.append({"no": 1, "name": "门禁", "ok": all_pass and diff_pp >= -1.0 and passk_ok,
                     "parts": {"loop_8_lines_pass": all_pass,
                               "failed_lines_loop": [k for k, v in lines["loop"].items() if not v["pass"]],
                               "failed_lines_pipeline": [k for k, v in lines["pipeline"].items() if not v["pass"]],
                               "accuracy_diff_pp": round(diff_pp, 2), "pass_k_loop": g["loop"]["pass_k"],
                               "pass_k_pipeline": g["pipeline"]["pass_k"], "pass_k_ok": passk_ok}})
    if h["pipeline"] and h["loop"]:
        extra = h["loop"]["mean_correct"] - h["pipeline"]["mean_correct"]
        cond.append({"no": 2, "name": "难例", "ok": extra >= 5,
                     "parts": {"mean_correct_pipeline": h["pipeline"]["mean_correct"],
                               "mean_correct_loop": h["loop"]["mean_correct"], "extra_per_round": round(extra, 2),
                               "pass_k_items_pipeline": h["pipeline"]["pass_k_items"],
                               "pass_k_items_loop": h["loop"]["pass_k_items"]}})
    if c["pipeline"] and c["loop"]:
        cond.append({"no": 3, "name": "客户问法", "ok": c["loop"]["mean_accuracy"] >= c["pipeline"]["mean_accuracy"],
                     "parts": {"pipeline": c["pipeline"]["per_round"], "loop": c["loop"]["per_round"]}})
    silent_parts, silent_ok = {}, True
    for suite, src in (("gate", None), ("hard", h), ("customer", c)):
        if suite == "gate":
            p = lines["pipeline"].get("silent_error_rate", {}).get("value")
            l = lines["loop"].get("silent_error_rate", {}).get("value")
        else:
            p = (src["pipeline"] or {}).get("silent_rate") if src["pipeline"] else None
            l = (src["loop"] or {}).get("silent_rate") if src["loop"] else None
        silent_parts[suite] = {"pipeline": p, "loop": l}
        if p is None or l is None or l > p + 1e-12:
            silent_ok = False
    cond.append({"no": 4, "name": "静默错误率", "ok": silent_ok, "parts": silent_parts})
    sp, sl = cost["scored/pipeline"], cost["scored/loop"]
    if sp["items"] and sl["items"]:
        med_ok = sl["chat_calls"]["median"] <= sp["chat_calls"]["median"] + 1
        p95_ok = (sl["duration_s"].get("p95") or 0) <= 40.0
        stop_rate = stats["loop"]["forced_or_no_answer_rate"]
        stop_ok = stop_rate is not None and stop_rate <= 0.05
        cond.append({"no": 5, "name": "成本", "ok": med_ok and p95_ok and stop_ok,
                     "parts": {"chat_median_pipeline": sp["chat_calls"]["median"],
                               "chat_median_loop": sl["chat_calls"]["median"], "median_ok": med_ok,
                               "duration_p95_loop": sl["duration_s"].get("p95"),
                               "duration_p95_pipeline": sp["duration_s"].get("p95"), "p95_ok": p95_ok,
                               "forced_or_no_answer_rate": stop_rate, "stop_ok": stop_ok}})
    stats["conditions"] = cond

    (out / "ab-stats.json").write_text(relative(json.dumps(stats, ensure_ascii=False, indent=1, default=str), out),
                                       encoding="utf-8")
    md = render(stats, rows)
    (out / "ab-stats.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


def render(stats, rows) -> str:
    L = []
    comp = stats["completeness"]
    L.append(f"批：跑完 {comp['finished_batches']}/{comp['planned_batches']}；没跑完的批 {comp['incomplete_batches'] or '无'}；"
             f"对不上报告的题 {len(comp['items_without_report'])}；循环组收尾事件不是恰好一条的题 "
             f"{len(comp['loop_items_without_finish'])}；降级的题 {len(comp['degraded_items'])}")
    L.append("")
    L.append("**切换条件（设计稿 §7.4）**")
    L.append("")
    L.append("| 条件 | 结果 | 数 |")
    L.append("| --- | --- | --- |")
    for cnd in stats["conditions"]:
        L.append(f"| {cnd['no']}. {cnd['name']} | {'满足' if cnd['ok'] else '不满足'} | "
                 f"`{json.dumps(cnd['parts'], ensure_ascii=False, default=str)}` |")
    L.append("")
    L.append("**门禁八条线（门禁子集 3 轮均值；留出集 1 轮）**")
    L.append("")
    L.append("| 线 | 阈值 | 流水线 | 循环 |")
    L.append("| --- | --- | --- | --- |")
    for key, rule in stats["gate_lines"]["pipeline"].items():
        r = rule["rule"]
        th = f"≥ {pct(r['min'])}" if "min" in r else f"≤ {pct(r['max'])}"
        cells = []
        for mode in MODES:
            v = stats["gate_lines"][mode][key]
            series = "、".join(pct(x) for x in v["series"]) if len(v["series"]) > 1 else ""
            cells.append(f"{pct(v['value'])} {'✅' if v['pass'] else '❌'}" + (f"（{series}）" if series else ""))
        L.append(f"| {rule['label']} | {th} | {cells[0]} | {cells[1]} |")
    L.append("")
    rw = stats.get("gate_reweighted") or {}
    if rw.get("pipeline") and rw.get("loop"):
        L.append(f"按完整门禁的组成（单库 {rw['pipeline']['full'].get('single_db')}、跨库 {rw['pipeline']['full'].get('cross_db')}）"
                 f"加权的对照（子集是单库 {rw['pipeline']['subset'].get('single_db')}、跨库 {rw['pipeline']['subset'].get('cross_db')}）：")
        L.append("")
        L.append("| 线 | 流水线 | 循环 | 不加权重算和 gate_values 的差（应为 0） |")
        L.append("| --- | --- | --- | --- |")
        for key in ("silent_error_rate", "false_alarm_rate", "column_recall", "recall_gap", "accuracy"):
            diffs = [abs(r["plain_minus_gate_values"][key]) for m in MODES for r in rw[m]["rounds"]
                     if key in r["plain_minus_gate_values"]]
            L.append(f"| {key} | {pct(rw['pipeline']['weighted_mean'][key])} | {pct(rw['loop']['weighted_mean'][key])} | "
                     f"{max(diffs) if diffs else '—'} |")
        L.append("")
    L.append("**准确率**")
    L.append("")
    L.append("| 套件 | 组 | 逐轮答对 | 平均准确率 | pass^k | 静默错误 | 带标记（其中答对） |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for key, v in stats["accuracy"].items():
        suite, mode = key.split("/")
        rounds = "、".join(f"{a}/{b}" for a, b in v["per_round"].values())
        L.append(f"| {SUITE_NAME[suite]} | {NAME[mode]} | {rounds} | {pct(v['mean_accuracy'])} | "
                 f"{v['pass_k_items']}/{v['pass_k_total']}（k={v['k']}） | {v['silent']}/{v['item_runs']} | "
                 f"{v['flagged']}（{v['flagged_correct']}） |")
    L.append("")
    L.append("**分类（所有轮合计 答对/题次）**")
    L.append("")
    for suite in SCORED:
        p, l = stats["accuracy"].get(f"{suite}/pipeline"), stats["accuracy"].get(f"{suite}/loop")
        if not (p and l):
            continue
        L.append(f"- {SUITE_NAME[suite]}：" + "；".join(
            f"{cat} {p['categories'].get(cat, {}).get('correct', 0)}/{p['categories'].get(cat, {}).get('runs', 0)} → "
            f"{l['categories'].get(cat, {}).get('correct', 0)}/{l['categories'].get(cat, {}).get('runs', 0)}"
            for cat in sorted(set(p["categories"]) | set(l["categories"]))))
    L.append("")
    L.append("**答错的题（轮次, 题号）**")
    L.append("")
    for key, v in stats["accuracy"].items():
        suite, mode = key.split("/")
        L.append(f"- {SUITE_NAME[suite]} {NAME[mode]}：{', '.join(f'r{a} {b}' for a, b in v['wrong']) or '无'}")
    hp = stats["holdout_pairs"]
    L.append("")
    L.append(f"**留出集逐题**：两边都全召回 {hp['both_hit']}；都没全召回 {hp['both_miss'] or '无'}；"
             f"只有流水线全召回 {hp['pipeline_only'] or '无'}；只有循环全召回 {hp['loop_only'] or '无'}")
    L.append("")
    L.append("**不一致的配对（compare.py）**")
    L.append("")
    for suite, full in stats["compare_full"].items():
        if not full:
            L.append(f"- {SUITE_NAME[suite]}：没有配对结果")
            continue
        d = full.get("discordant") or {}
        L.append(f"- {SUITE_NAME[suite]}：{d.get('pairs')} 对，循环变好 {d.get('improved')}、变差 {d.get('regressed')}，"
                 f"两边都对 {d.get('both_correct')}、都错 {d.get('both_wrong')}，每轮净多答对 {d.get('net_per_round')}；"
                 f"变好 {d.get('improved_pairs') or '无'}；变差 {d.get('regressed_pairs') or '无'}"
                 + (f"；提醒 {full.get('warnings')}" if full.get("warnings") else ""))
    L.append("")
    L.append("**成本（每题；对话调用不含路由和 Embedding；耗时只量 pipeline.run）**")
    L.append("")
    L.append("| 范围 | 组 | 题次 | 对话调用 中位 / p95 / 均值 | 耗时 p50 / p95 / 均值（秒） | 进度最大间隔 p95（秒） | 输入 / 输出 / 缓存命中 token（均值） | 失败 / 重试 |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for scope in ("gate", "holdout", "hard", "customer", "scored", "all"):
        for mode in MODES:
            b = stats["cost"].get(f"{scope}/{mode}")
            if not b or not b["items"]:
                continue
            cc, du, gp = b["chat_calls"], b["duration_s"], b["gap_s"]
            label = {"scored": "三套合计", "all": "全部（含留出集）"}.get(scope, SUITE_NAME.get(scope, scope))
            L.append(f"| {label} | {NAME[mode]} | {b['items']} | {num(cc.get('median'))} / {num(cc.get('p95'))} / "
                     f"{num(cc.get('mean'), 2)} | {num(du.get('median'))} / {num(du.get('p95'))} / {num(du.get('mean'))} | "
                     f"{num(gp.get('p95'))} | {num(b['prompt_tokens'].get('mean'), 0)} / "
                     f"{num(b['completion_tokens'].get('mean'), 0)} / {num(b['cache_read_tokens'].get('mean'), 0)} | "
                     f"{b['failed_calls']} / {b['retried_calls']} |")
    L.append("")
    lp = stats["loop"]
    L.append(f"**循环组**：{lp['item_runs']} 题次；收尾方式 {lp['stops']}；收尾+没答出 {lp['forced_or_no_answer']}"
             f"（{pct(lp['forced_or_no_answer_rate'])}）；轮数 {lp['turns']}；SQL 次数 {lp['sql_runs']}；探查 {lp['probe_runs']} 次；"
             f"检查退回 {lp['refusals'] or '无'}；收尾/没答出的题 {lp['no_answer_items'] or '无'}")
    L.append("")
    L.append("**每批（中转站速度看对话调用耗时中位数）**")
    L.append("")
    L.append("| 批 | 套件 | 组 | 轮 | 答对 | 用时（分） | 对话请求 | Embedding | 对话调用耗时中位数（ms） |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for b in stats["batches"]:
        L.append(f"| {b['index'] + 1} | {SUITE_NAME.get(b['suite'], b['suite'])} | {NAME.get(b['mode'], b['mode'])} | {b['round']} | "
                 f"{b.get('correct')}/{b.get('items')} | {num((b.get('wall_s') or 0) / 60)} | {b.get('chat_attempts')} | "
                 f"{b.get('embedding_attempts')} | {b.get('chat_call_ms_median')} |")
    t = stats.get("totals") or {}
    L.append("")
    L.append(f"合计：对话请求 {t.get('chat_attempts')}（成功 {t.get('chat_ok')}，HTTP 错误 {t.get('chat_http_errors')}，"
             f"无响应 {t.get('chat_no_response')}）；Embedding {t.get('embedding_attempts')}（成功 {t.get('embedding_ok')}）；"
             f"其他 {t.get('other_attempts')}；退出码 {stats.get('exit')}；{stats.get('abort') or ''}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.exit(main())
