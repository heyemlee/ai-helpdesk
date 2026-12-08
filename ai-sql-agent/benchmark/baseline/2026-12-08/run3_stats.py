"""
A/B 第三轮（确认跑）汇总（不联网、不调模型、不读设置）。

第三轮两组在同一提交上按批交替，跑完整门禁（benchmark/dataset.json 全部 150 题）2 轮；难例、客户问法、留出集
都没跑。八条线里留出集那一条，沿用第一轮（benchmark/baseline/2026-12-04）两组那两批：留出集只量检索，
两组共用同一套检索，检索也没改。

判据开跑前定好，原样写在 CRITERIA 里，跑完不改：
- a. 完整门禁按 §7.4 条件 1：循环组八条线全过；准确率比流水线低不超过 1 个百分点；pass^2 不低于流水线。
- b. 循环的静默错误率不高于流水线。
- c. 那 75 道不在第一轮 `gate_ids` 里的单库题上，循环的准确率比流水线低不超过 1 个百分点。
另按 §7.4 条件 5 核对成本，一并报告，不算判据。
比较的取等：「低不超过 1 个百分点」是 循环 − 流水线 ≥ −1.00 个百分点；「不低于」是 ≥；「不高于」是 ≤。
没跑完（有批没跑完、退出码不是 0）就不判。

口径和第一轮的 ab_stats.py 一样（读文件、八条线、配对、分布都直接用它的函数）：
- 八条线：每轮照 benchmark/gate.py 算的值（ab_run.py 存的 gate_values）取两轮均值，阈值取 thresholds.json 的 full。
- 准确率：两轮各自的准确率取均值；pass^2 是两轮都答对的题数。静默错误率（判据 b）用八条线里那条的值。
- 判据 c 的 75 题：单库题（类别不是 cross_db）里不在第一轮 gate_ids 的，两轮共 150 个题次。

用法（在 ai-sql-agent/ 下，PYTHONPATH=src:.）：
    python benchmark/baseline/2026-12-08/run3_stats.py RUN1_DIR RUN3_DIR [OUT_DIR]
RUN1_DIR 是第一轮入库的结果（benchmark/baseline/2026-12-04，取留出集两批和 gate_ids），RUN3_DIR 是这一轮
ab_run.py 的输出（原始的或入库精简过的都行），OUT_DIR 不给就写回 RUN3_DIR。
写 OUT/run3-stats.json、OUT/run3-stats.md 和配对结果 OUT/compare/gate.txt；compare/gate.json 和 merged/
也会写出来，可以重新生成，不入库。输出里的文件路径都写成相对 OUT_DIR 的。
"""
from __future__ import annotations

import hashlib
import json
import statistics
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "2026-12-04"))

import ab_stats  # noqa: E402  第一轮那份，原样用

MODES = ab_stats.MODES
NAME = ab_stats.NAME
pct, num, dist = ab_stats.pct, ab_stats.num, ab_stats.dist

CASE_FILES = ("dataset.json", "holdout.json", "thresholds.json")
RUN1_CASE_SHA8 = {"dataset.json": "52b8041f", "holdout.json": "4623583f", "thresholds.json": "05198cb9"}
"""第一轮 README 记的题集 sha256 前八位。"""
WATCH = ("q049", "q108", "q117")
EPS = 1e-9
CRITERIA = {
    "a": "完整门禁按 §7.4 条件 1：循环组八条线全过；准确率比流水线低不超过 1 个百分点；pass^2 不低于流水线。",
    "b": "循环的静默错误率不高于流水线。",
    "c": "那 75 道不在第一轮 `gate_ids` 里的单库题上，循环的准确率比流水线低不超过 1 个百分点。",
}
GROUP_NAME = {"all": "全部 150 题", "single_db": "单库 125 题", "cross_db": "跨库 25 题",
              "fresh_single": "没在第一轮子集里的单库 75 题（判据 c）", "seen": "第一轮子集里的 75 题"}


def case_hashes() -> dict:
    return {name: hashlib.sha256(Path("benchmark", name).read_bytes()).hexdigest()[:8] for name in CASE_FILES}


def id_groups(run1_gate_ids) -> dict:
    data = json.loads(Path("benchmark/dataset.json").read_text(encoding="utf-8"))
    single = {str(d["id"]) for d in data if d["category"] != "cross_db"}
    cross = {str(d["id"]) for d in data if d["category"] == "cross_db"}
    seen = {str(i) for i in run1_gate_ids}
    return {"all": single | cross, "single_db": single, "cross_db": cross,
            "fresh_single": single - seen, "seen": (single | cross) & seen}


def gate_rounds(rows, mode, ids=None) -> dict:
    out = defaultdict(dict)
    for r in rows:
        if r["suite"] == "gate" and r["mode"] == mode and (ids is None or r["id"] in ids):
            out[r["round"]][r["id"]] = r
    return dict(sorted(out.items()))


def accuracy(rows, mode, ids=None):
    rounds = gate_rounds(rows, mode, ids)
    if not rounds:
        return None
    per_round = {rnd: [sum(1 for r in d.values() if r["correct"]), len(d)] for rnd, d in rounds.items()}
    common = set.intersection(*(set(d) for d in rounds.values()))
    pass_k = sum(1 for i in common if all(rounds[k][i]["correct"] for k in rounds))
    flat = [r for d in rounds.values() for r in d.values()]
    return {"per_round": per_round,
            "mean_accuracy": statistics.fmean(c / n for c, n in per_round.values() if n),
            "k": len(rounds), "pass_k_items": pass_k, "pass_k_total": len(common),
            "pass_k": pass_k / len(common) if common else None,
            "item_runs": len(flat), "correct": sum(1 for r in flat if r["correct"]),
            "silent": sum(1 for r in flat if r["silent"]), "flagged": sum(1 for r in flat if r["flagged"]),
            "flagged_correct": sum(1 for r in flat if r["flagged"] and r["correct"]),
            "wrong": sorted([rnd, i] for rnd, d in rounds.items() for i, r in d.items() if not r["correct"])}


def categories(rows, mode) -> dict:
    out = defaultdict(lambda: [0, 0])
    for r in rows:
        if r["suite"] == "gate" and r["mode"] == mode:
            out[r["category"]][0] += int(bool(r["correct"]))
            out[r["category"]][1] += 1
    return dict(sorted(out.items()))


def pairs(rows, ids=None) -> dict:
    p, lp = gate_rounds(rows, "pipeline", ids), gate_rounds(rows, "loop", ids)
    out = {"both_right": [], "loop_better": [], "loop_worse": [], "both_wrong": []}
    for rnd in sorted(set(p) & set(lp)):
        for i in sorted(set(p[rnd]) & set(lp[rnd])):
            a, b = p[rnd][i]["correct"], lp[rnd][i]["correct"]
            key = "both_right" if a and b else ("loop_better" if b else ("loop_worse" if a else "both_wrong"))
            out[key].append([rnd, i])
    return out


def report_items(reports) -> dict:
    out = {}
    for (suite, mode, rnd), payload in reports.items():
        if suite == "gate":
            for it in payload.get("items") or []:
                out[(mode, rnd, str(it["id"]))] = it
    return out


def sql_of(item) -> str:
    steps = (item or {}).get("steps") or []
    if steps:
        return " ‖ ".join(f"{s.get('database')}: {' '.join(str(s.get('sql') or '').split())}" for s in steps)
    return " ".join(str((item or {}).get("predicted_sql") or "").split())


def outcome(item) -> dict:
    item = item or {}
    return {"correct": bool(item.get("correct")), "silent": bool(item.get("silent_error")),
            "flagged": bool(item.get("flagged")), "flag_reasons": item.get("flag_reasons") or [],
            "mismatch": item.get("mismatch") or "", "sql": sql_of(item)}


def cost_block(selected) -> dict:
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


def loop_behaviour(rows) -> dict:
    loop_rows = [r for r in rows if r["mode"] == "loop" and r["suite"] == "gate"]
    stops = Counter(r["stop"] for r in loop_rows)
    refusal = defaultdict(lambda: {"item_runs": 0, "correct_after": 0, "times": 0})
    for r in loop_rows:
        for check, times in (r["refusals"] or {}).items():
            if times:
                refusal[check]["item_runs"] += 1
                refusal[check]["times"] += times
                refusal[check]["correct_after"] += int(bool(r["correct"]))
    stopped = sum(stops.get(k, 0) for k in ("forced_submit", "no_answer"))
    return {"item_runs": len(loop_rows), "stops": dict(stops), "forced_or_no_answer": stopped,
            "forced_or_no_answer_rate": stopped / len(loop_rows) if loop_rows else None,
            "turns": dist([r["turns"] for r in loop_rows]), "sql_runs": dist([r["sql_runs"] for r in loop_rows]),
            "probe_runs": sum(r["probe_runs"] or 0 for r in loop_rows), "refusals": dict(refusal)}


def embedding_used(meta) -> list:
    seen = {(e.get("backend"), e.get("model"), e.get("dimensions"), e.get("fallback") or "")
            for e in ((r.get("embedding") or {}) for r in (meta or {}).get("runners") or [])}
    return sorted(seen, key=str)


def main() -> int:
    run1, run3 = Path(sys.argv[1]), Path(sys.argv[2])
    out = Path(sys.argv[3]) if len(sys.argv) > 3 else run3
    out.mkdir(parents=True, exist_ok=True)
    meta1, _, _, reports1 = ab_stats.load(run1)
    meta3, batches3, items3, reports3 = ab_stats.load(run3)
    rows = ab_stats.joined_items(items3, reports3)
    thresholds = json.loads(Path("benchmark/thresholds.json").read_text(encoding="utf-8"))["full"]
    revision = (meta3 or {}).get("revision") or ab_stats.revision_info()
    groups = id_groups((meta1 or {}).get("gate_ids") or [])
    gate_ids = [str(i) for i in (meta3 or {}).get("gate_ids") or []]

    # 0. 比得上吗、跑完没有
    plan = (meta3 or {}).get("plan") or []
    complete = {
        "planned_batches": len(plan),
        "finished_batches": sum(1 for b in batches3.values() if b.get("finished_at") and not b.get("incomplete")),
        "incomplete_batches": [b["index"] for b in batches3.values() if b.get("incomplete")],
        "items_without_report": [[r["batch"], r["id"]] for r in rows if not r["in_report"]],
        "loop_items_without_finish": [[r["batch"], r["id"]] for r in rows
                                      if r["mode"] == "loop" and r["loop_finished_count"] != 1],
        "degraded_items": [[r["batch"], r["id"]] for r in rows if r["degraded"]],
    }
    finished = (bool(plan) and complete["finished_batches"] == len(plan) and not complete["incomplete_batches"]
                and (meta3 or {}).get("exit") == 0)
    hashes = case_hashes()
    status = (meta3 or {}).get("model_status") or {}
    stats = {
        "revision": revision, "options": (meta3 or {}).get("options"), "complete": complete, "finished": finished,
        "comparable": {
            "case_files_same_as_run1": {k: hashes[k] == RUN1_CASE_SHA8[k] for k in CASE_FILES},
            "gate_ids_are_all_150": sorted(gate_ids) == sorted(groups["all"]),
            "gate_ids": len(gate_ids),
            "model": {k: status.get(k) for k in ("provider", "api_mode", "chat_model", "coder_model")},
            "embedding_used": embedding_used(meta3),
            "holdout_from_run1": {m: (reports1.get(("holdout", m, 1)) or {}).get("ab_batch", {}).get("file")
                                  for m in MODES},
        },
        "groups": {k: len(v) for k, v in groups.items()},
        "started_at": (meta3 or {}).get("started_at"), "finished_at": (meta3 or {}).get("finished_at"),
        "exit": (meta3 or {}).get("exit"), "abort": (meta3 or {}).get("abort"),
        "caps": (meta3 or {}).get("caps"), "totals": (meta3 or {}).get("totals"),
        "criteria_text": CRITERIA,
    }

    # 1. 八条线：这一轮的门禁两批 + 第一轮的留出集两批
    reports_lines = dict(reports3)
    for m in MODES:
        if ("holdout", m, 1) in reports1:
            reports_lines[("holdout", m, 1)] = reports1[("holdout", m, 1)]
    lines = {m: ab_stats.gate_lines(reports_lines, m, thresholds) for m in MODES}
    stats["gate_lines"] = lines

    # 2. 准确率：全部、分组、分类
    acc = {m: accuracy(rows, m) for m in MODES}
    stats["accuracy"] = acc
    stats["groups_accuracy"] = {g: {m: accuracy(rows, m, ids) for m in MODES} for g, ids in groups.items()}
    stats["categories"] = {m: categories(rows, m) for m in MODES}

    # 3. 配对：compare.py（含成本差的区间）+ 分组的四格
    (out / "merged").mkdir(exist_ok=True)
    for m in MODES:
        payload = ab_stats.merged_report(reports3, "gate", m, meta3, revision)
        if payload:
            (out / "merged" / f"gate-{m}.json").write_text(
                json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    compare = ab_stats.run_compare(out, "gate")
    stats["compare"] = (compare or {}).get("discordant")
    stats["pairs"] = {g: pairs(rows, ids) for g, ids in groups.items()}

    # 4. 判据
    items = report_items(reports3)
    verdict = {}
    if acc["pipeline"] and acc["loop"]:
        all_pass = all(v["pass"] for v in lines["loop"].values())
        diff_pp = (acc["loop"]["mean_accuracy"] - acc["pipeline"]["mean_accuracy"]) * 100
        passk_ok = (acc["loop"]["pass_k"] or 0) >= (acc["pipeline"]["pass_k"] or 0) - EPS
        verdict["a"] = {"ok": all_pass and diff_pp >= -1.0 - EPS and passk_ok,
                        "loop_8_lines_pass": all_pass,
                        "failed_lines_loop": [k for k, v in lines["loop"].items() if not v["pass"]],
                        "failed_lines_pipeline": [k for k, v in lines["pipeline"].items() if not v["pass"]],
                        "accuracy_pipeline": acc["pipeline"]["mean_accuracy"],
                        "accuracy_loop": acc["loop"]["mean_accuracy"], "accuracy_diff_pp": round(diff_pp, 3),
                        "pass_k": {m: [acc[m]["pass_k_items"], acc[m]["pass_k_total"]] for m in MODES},
                        "pass_k_ok": passk_ok}
        sp = lines["pipeline"].get("silent_error_rate", {}).get("value")
        sl = lines["loop"].get("silent_error_rate", {}).get("value")
        verdict["b"] = {"ok": sp is not None and sl is not None and sl <= sp + EPS,
                        "silent_rate_pipeline": sp, "silent_rate_loop": sl,
                        "silent_runs": {m: [acc[m]["silent"], acc[m]["item_runs"]] for m in MODES}}
        fp, fl = stats["groups_accuracy"]["fresh_single"]["pipeline"], stats["groups_accuracy"]["fresh_single"]["loop"]
        if fp and fl:
            diff_c = (fl["mean_accuracy"] - fp["mean_accuracy"]) * 100
            verdict["c"] = {"ok": diff_c >= -1.0 - EPS, "items": len(groups["fresh_single"]),
                            "accuracy_pipeline": fp["mean_accuracy"], "accuracy_loop": fl["mean_accuracy"],
                            "correct": {m: [g["correct"], g["item_runs"]] for m, g in (("pipeline", fp), ("loop", fl))},
                            "accuracy_diff_pp": round(diff_c, 3)}
    for key in CRITERIA:
        verdict.setdefault(key, {"ok": None})
        if not finished:
            verdict[key]["ok"] = None  # 没跑完就判不了
    stats["criteria"] = verdict
    stats["all_criteria_met"] = (all(v["ok"] for v in verdict.values())
                                 if all(v["ok"] is not None for v in verdict.values()) else None)

    # 判据 c 那 75 题上的配对：循环新输的附两组的 SQL
    fresh_pairs = stats["pairs"]["fresh_single"]
    stats["fresh_single_detail"] = {
        key: [{"round": rnd, "id": i, "pipeline": outcome(items.get(("pipeline", rnd, i))),
               "loop": outcome(items.get(("loop", rnd, i)))} for rnd, i in fresh_pairs[key]]
        for key in ("loop_worse", "loop_better", "both_wrong")}

    # 点名要看的题
    stats["watch"] = {qid: {m: {rnd: outcome(items.get((m, rnd, qid))) for rnd in sorted(gate_rounds(rows, m))
                                if (m, rnd, qid) in items} for m in MODES} for qid in WATCH}

    # 5. 成本（§7.4 条件 5，一并报告）、循环行为、每批
    cost = {m: cost_block([r for r in rows if r["mode"] == m and r["suite"] == "gate"]) for m in MODES}
    stats["cost"] = cost
    stats["loop"] = loop_behaviour(rows)
    if cost["pipeline"]["items"] and cost["loop"]["items"]:
        med_ok = cost["loop"]["chat_calls"]["median"] <= cost["pipeline"]["chat_calls"]["median"] + 1
        p95_ok = (cost["loop"]["duration_s"].get("p95") or 0) <= 40.0
        stop_rate = stats["loop"]["forced_or_no_answer_rate"]
        stop_ok = stop_rate is not None and stop_rate <= 0.05
        stats["condition5"] = {"ok": med_ok and p95_ok and stop_ok,
                               "chat_median_pipeline": cost["pipeline"]["chat_calls"]["median"],
                               "chat_median_loop": cost["loop"]["chat_calls"]["median"], "median_ok": med_ok,
                               "duration_p95_pipeline": cost["pipeline"]["duration_s"].get("p95"),
                               "duration_p95_loop": cost["loop"]["duration_s"].get("p95"), "p95_ok": p95_ok,
                               "forced_or_no_answer_rate": stop_rate, "stop_ok": stop_ok}
    stats["batches"] = [{k: b.get(k) for k in ("index", "suite", "mode", "round", "items", "correct", "wall_s",
                                               "chat_attempts", "embedding_attempts", "chat_call_ms_median",
                                               "started_at", "finished_at", "incomplete")}
                        for _, b in sorted(batches3.items())]

    text = json.dumps(stats, ensure_ascii=False, indent=1, default=str)
    (out / "run3-stats.json").write_text(ab_stats.relative(text, out), encoding="utf-8")
    md = render(stats)
    (out / "run3-stats.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


def yes(ok) -> str:
    return "判不了" if ok is None else ("过" if ok else "不过")


def render(s) -> str:
    L = []
    c = s["comparable"]
    comp = s["complete"]
    L.append("**跑完没有、比不比得上**")
    L.append("")
    L.append(f"- 批：跑完 {comp['finished_batches']}/{comp['planned_batches']}；"
             f"没跑完的批 {comp['incomplete_batches'] or '无'}；"
             f"对不上报告的题 {len(comp['items_without_report'])}；"
             f"循环组收尾事件不是恰好一条的题 {len(comp['loop_items_without_finish'])}；"
             f"降级的题 {len(comp['degraded_items'])}；退出码 {s['exit']}"
             + (f"；{s['abort']}" if s.get("abort") else ""))
    rev = s["revision"] or {}
    L.append(f"- 提交：{rev.get('commit', '')[:7]}（跟踪的文件有改动：{rev.get('dirty')}），两组同一进程、同一提交")
    L.append(f"- 题集和第一轮相同：{c['case_files_same_as_run1']}；"
             f"门禁题是 dataset.json 全部 150 题：{c['gate_ids_are_all_150']}（{c['gate_ids']} 题）")
    L.append(f"- 模型：{c['model']}；每个评测器实际用的向量：{c['embedding_used']}")
    L.append(f"- 留出集沿用第一轮：{c['holdout_from_run1']}")
    L.append(f"- 时间（UTC）：{s['started_at']} – {s['finished_at']}")
    L.append("")
    L.append("**判据（开跑前定好）**")
    L.append("")
    L.append("| 判据 | 结果 | 数 |")
    L.append("| --- | --- | --- |")
    for key, text in s["criteria_text"].items():
        v = s["criteria"].get(key) or {}
        parts = {k: x for k, x in v.items() if k != "ok"}
        L.append(f"| {key}. {text} | {yes(v.get('ok'))} | `{json.dumps(parts, ensure_ascii=False, default=str)}` |")
    L.append("")
    met = s["all_criteria_met"]
    failed = "、".join(k for k, v in s["criteria"].items() if v.get("ok") is False)
    if met is None:
        L.append("结论：没跑完，判不了。")
    else:
        L.append("结论：三条判据全过。" if met else f"结论：有判据没过：{failed}。")
    c5 = s.get("condition5")
    if c5:
        L.append("")
        L.append(f"§7.4 条件 5（成本，一并报告）：{yes(c5['ok'])}。"
                 f"每题对话调用中位数 流水线 {c5['chat_median_pipeline']}、循环 {c5['chat_median_loop']}；"
                 f"耗时 p95 流水线 {num(c5['duration_p95_pipeline'])} 秒、"
                 f"循环 {num(c5['duration_p95_loop'])} 秒（线 40 秒）；"
                 f"循环收尾和没答出 {pct(c5['forced_or_no_answer_rate'])}（线 5%）")
    L.append("")
    L.append("**门禁八条线（完整门禁两轮均值；留出集沿用第一轮那一批）**")
    L.append("")
    L.append("| 线 | 阈值 | 流水线 | 循环 |")
    L.append("| --- | --- | --- | --- |")
    for key, rule in s["gate_lines"]["pipeline"].items():
        r = rule["rule"]
        th = f"≥ {pct(r['min'])}" if "min" in r else f"≤ {pct(r['max'])}"
        cells = []
        for mode in MODES:
            v = s["gate_lines"][mode][key]
            series = "、".join(pct(x) for x in v["series"]) if len(v["series"]) > 1 else ""
            cells.append(f"{pct(v['value'])} {'✅' if v['pass'] else '❌'}" + (f"（{series}）" if series else ""))
        L.append(f"| {rule['label']} | {th} | {cells[0]} | {cells[1]} |")
    L.append("")
    L.append("**准确率（分组；两轮合计）**")
    L.append("")
    L.append("| 范围 | 组 | 逐轮答对 | 平均准确率 | pass^k | 静默错误 | 带标记（其中答对） |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for g, by_mode in s["groups_accuracy"].items():
        for mode in MODES:
            v = by_mode.get(mode)
            if not v:
                continue
            rounds = "、".join(f"{a}/{b}" for a, b in v["per_round"].values())
            L.append(f"| {GROUP_NAME[g]} | {NAME[mode]} | {rounds} | {pct(v['mean_accuracy'])} | "
                     f"{v['pass_k_items']}/{v['pass_k_total']}（k={v['k']}） | {v['silent']}/{v['item_runs']} | "
                     f"{v['flagged']}（{v['flagged_correct']}） |")
    L.append("")
    cats = s["categories"]
    L.append("**分类（两轮合计 答对/题次，流水线 → 循环）**：" + "；".join(
        f"{k} {cats['pipeline'].get(k, [0, 0])[0]}/{cats['pipeline'].get(k, [0, 0])[1]} → "
        f"{cats['loop'].get(k, [0, 0])[0]}/{cats['loop'].get(k, [0, 0])[1]}"
        for k in sorted(set(cats["pipeline"]) | set(cats["loop"]))))
    L.append("")
    L.append("**答错的题（轮次, 题号）**")
    L.append("")
    for mode in MODES:
        v = s["accuracy"].get(mode)
        listed = ", ".join(f"r{a} {b}" for a, b in v["wrong"]) if v else "—"
        L.append(f"- {NAME[mode]}：{listed or '无'}")
    L.append("")
    L.append("**配对（同一轮次比；循环变好 / 变差 / 都对 / 都错）**")
    L.append("")
    for g, p in s["pairs"].items():
        worse_ids = ", ".join(f"r{a} {b}" for a, b in p["loop_worse"]) or "无"
        better_ids = ", ".join(f"r{a} {b}" for a, b in p["loop_better"]) or "无"
        L.append(f"- {GROUP_NAME[g]}：变好 {len(p['loop_better'])}、变差 {len(p['loop_worse'])}、"
                 f"都对 {len(p['both_right'])}、都错 {len(p['both_wrong'])}；变差 {worse_ids}；变好 {better_ids}")
    d = s.get("compare") or {}
    if d:
        L.append(f"- compare.py：{d.get('pairs')} 对，每轮净多答对 {d.get('net_per_round')}"
                 "（成本差的区间见 compare/gate.txt）")
    L.append("")
    L.append("**判据 c 那 75 题上循环输给流水线的题次（附两组的 SQL）**")
    L.append("")
    worse = s["fresh_single_detail"]["loop_worse"]
    if not worse:
        L.append("- 无")
    for e in worse:
        lp, pp = e["loop"], e["pipeline"]
        L.append(f"- r{e['round']} {e['id']}：循环 静默={lp['silent']} 标记={lp['flagged']} "
                 f"不符={lp['mismatch'] or '—'}")
        L.append(f"  - 循环：`{lp['sql']}`")
        L.append(f"  - 流水线：`{pp['sql']}`")
    for key, label in (("loop_better", "循环赢了流水线的"), ("both_wrong", "两组都错的")):
        listed = ", ".join("r{} {}".format(e["round"], e["id"]) for e in s["fresh_single_detail"][key])
        L.append(f"- {label}：{listed or '无'}")
    L.append("")
    L.append("**q049、q108、q117**")
    L.append("")
    L.append("| 题 | 组 | 轮 | 答对 | 静默 | 标记 | SQL |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for qid, by_mode in s["watch"].items():
        for mode in MODES:
            for rnd, o in (by_mode.get(mode) or {}).items():
                L.append(f"| {qid} | {NAME[mode]} | {rnd} | {o['correct']} | {o['silent']} | {o['flagged']} | "
                         f"`{o['sql']}` |")
    L.append("")
    L.append("**成本（每题；对话调用不含 Embedding；耗时只量 pipeline.run）**")
    L.append("")
    L.append("| 组 | 题次 | 对话调用 中位 / p95 / 均值 | 耗时 p50 / p95 / 均值（秒） | 进度最大间隔 p95（秒） | "
             "输入 / 输出 / 缓存命中 token（均值） | 失败 / 重试 |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for mode in MODES:
        b = s["cost"][mode]
        if not b["items"]:
            continue
        cc, du, gp = b["chat_calls"], b["duration_s"], b["gap_s"]
        L.append(f"| {NAME[mode]} | {b['items']} | "
                 f"{num(cc.get('median'))} / {num(cc.get('p95'))} / {num(cc.get('mean'), 2)} | "
                 f"{num(du.get('median'))} / {num(du.get('p95'))} / {num(du.get('mean'))} | {num(gp.get('p95'))} | "
                 f"{num(b['prompt_tokens'].get('mean'), 0)} / {num(b['completion_tokens'].get('mean'), 0)} / "
                 f"{num(b['cache_read_tokens'].get('mean'), 0)} | {b['failed_calls']} / {b['retried_calls']} |")
    L.append("")
    for mode in MODES:
        L.append(f"- token 合计（{NAME[mode]}）：{s['cost'][mode]['tokens_sum']}")
    lb = s["loop"]
    L.append("")
    L.append(f"**循环组**：{lb['item_runs']} 题次；收尾方式 {lb['stops']}；"
             f"收尾+没答出 {lb['forced_or_no_answer']}（{pct(lb['forced_or_no_answer_rate'])}）；"
             f"轮数 {lb['turns']}；SQL 次数 {lb['sql_runs']}；探查 {lb['probe_runs']} 次；"
             f"检查退回 {lb['refusals'] or '无'}")
    L.append("")
    L.append("**每批（中转站速度看对话调用耗时中位数）**")
    L.append("")
    L.append("| 批 | 组 | 轮 | 答对 | 用时（分） | 对话请求 | Embedding | 对话调用耗时中位数（ms） |")
    L.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
    for b in s["batches"]:
        L.append(f"| {b['index']} | {NAME.get(b['mode'], b['mode'])} | {b['round']} | "
                 f"{b.get('correct')}/{b.get('items')} | "
                 f"{num((b.get('wall_s') or 0) / 60)} | {b.get('chat_attempts')} | {b.get('embedding_attempts')} | "
                 f"{b.get('chat_call_ms_median')} |")
    t = s.get("totals") or {}
    caps = s.get("caps") or {}
    L.append("")
    failed_calls = sum(s["cost"][m]["failed_calls"] for m in MODES)
    retried_calls = sum(s["cost"][m]["retried_calls"] for m in MODES)
    L.append(f"**调用量**：对话请求 {t.get('chat_attempts')}（上限 {caps.get('chat')}，"
             f"成功 {t.get('chat_ok')}，HTTP 错误 {t.get('chat_http_errors')}，"
             f"无响应 {t.get('chat_no_response')}）；Embedding {t.get('embedding_attempts')}"
             f"（上限 {caps.get('embedding')}，成功 {t.get('embedding_ok')}）；"
             f"其他 {t.get('other_attempts')}；模型调用失败 {failed_calls}、重试 {retried_calls}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.exit(main())
