"""
A/B 第二轮汇总（不联网、不调模型、不读设置）。第二轮只跑了工具循环（loop），拿第一轮（2026-12-04）的流水线组比。

1. 拼一份「第一轮流水线组 + 第二轮循环组」的输入（OUT/combined/，格式和 ab_run.py 的输出一样），
   用第一轮的 ab_stats.py 原样汇总：五条切换条件、门禁八条线、准确率、成本，写在 OUT/combined/ab-stats.md。
   - 留出集第二轮没跑：它只量检索，检索没变。门禁八条线里的留出集召回率沿用第一轮循环组那一批。
   - 拼报告时两组各记各的提交，compare.py 会提醒「两边提交不一样」：这一轮本来就是拿两个提交比。
   - ab-stats.md 末尾的「合计」是第二轮的调用量；每批的表里两轮的批都有，编号相同的批是同一类批。
2. 两轮循环组逐题比（compare.py，第一轮作基线），写在 OUT/loop-vs-loop/。
3. 点名要看的：第一轮循环组输给流水线的门禁题次、客户问法和难例，这一轮修回来几个；两轮循环组之间
   新输的题次，q117 和大中间结果单列；q043 每轮的 SQL。
4. 两轮循环组逐批的对话调用耗时中位数（中转站快慢），这一轮的调用量、失败和重试。
写 OUT/run2-stats.json 和 OUT/run2-stats.md。

用法（在 ai-sql-agent/ 下，PYTHONPATH=src:.）：
    python benchmark/baseline/2026-12-07/run2_stats.py RUN1_DIR RUN2_DIR [OUT_DIR]
RUN1_DIR 是第一轮入库的结果（benchmark/baseline/2026-12-04），RUN2_DIR 是这一轮 ab_run.py 的输出，
OUT_DIR 不给就写回 RUN2_DIR。输出里的文件路径都写成相对 OUT_DIR 的。
"""
from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "2026-12-04"))

import ab_stats  # noqa: E402  第一轮那份，原样用

CASE_FILES = ("dataset.json", "holdout.json", "thresholds.json", "hard_cases.json", "hard_cases_bizdb.json",
              "customer_cases.json")
RUN1_CASE_SHA8 = {"dataset.json": "52b8041f", "holdout.json": "4623583f", "thresholds.json": "05198cb9",
                  "hard_cases.json": "5f6c6ab8", "hard_cases_bizdb.json": "eab24332",
                  "customer_cases.json": "2b518109"}
"""第一轮 README 记的题集 sha256 前八位：题目没变，两轮才比得上。"""
WATCH_GATE = ("q043", "q049", "q111", "q125", "q056", "q069", "q103", "q117")
LARGE = "hard_large_intermediate"


def case_hashes() -> dict:
    return {name: hashlib.sha256(Path("benchmark", name).read_bytes()).hexdigest()[:8] for name in CASE_FILES}


def embedding_used(meta) -> list:
    """每建一个评测器时 Schema 检索实际在用的向量（后端、模型、维数、退回）；两轮都应只有远端那一种。"""
    seen = {(e.get("backend"), e.get("model"), e.get("dimensions"), e.get("fallback") or "")
            for e in ((r.get("embedding") or {}) for r in meta.get("runners") or [])}
    return sorted(seen, key=str)


def write_json(path: Path, payload, out: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, ensure_ascii=False, indent=1, default=str)
    path.write_text(ab_stats.relative(text, out), encoding="utf-8")


def build_combined(run1: Path, run2: Path, target: Path, meta1, batches1, items1, meta2, batches2, items2):
    """第一轮的流水线组和留出集（两组都留），加第二轮的循环组。"""
    if target.exists():
        shutil.rmtree(target)
    (target / "batches").mkdir(parents=True)
    keep1 = {i for i, b in batches1.items() if b["mode"] == "pipeline" or b["suite"] == "holdout"}
    take2 = {i for i, b in batches2.items() if b["mode"] == "loop" and b["suite"] != "holdout"}
    clash = keep1 & take2
    if clash:
        raise SystemExit(f"两轮的批编号撞了：{sorted(clash)}")
    for index in sorted(keep1):
        shutil.copy2(run1 / "batches" / batches1[index]["file"], target / "batches" / batches1[index]["file"])
    for index in sorted(take2):
        shutil.copy2(run2 / "batches" / batches2[index]["file"], target / "batches" / batches2[index]["file"])
    plan1 = {b["index"]: b for b in meta1.get("plan") or []}
    plan2 = {b["index"]: b for b in meta2.get("plan") or []}
    payload = {
        "note": "第一轮（2026-12-04）的流水线组和留出集 + 第二轮的循环组；合计是第二轮的",
        "caps": meta2.get("caps"), "options": meta2.get("options"), "gate_ids": meta2.get("gate_ids"),
        "plan": [plan1[i] if i in keep1 else plan2[i] for i in sorted(keep1 | take2)],
        "started_at": meta2.get("started_at"), "finished_at": meta2.get("finished_at"),
        "revision": meta2.get("revision"), "revision_run1": meta1.get("revision"),
        "model_status": meta2.get("model_status"), "model_status_run1": meta1.get("model_status"),
        "totals": meta2.get("totals"), "exit": meta2.get("exit"), "abort": meta2.get("abort"),
        "batches": [batches1[i] for i in sorted(keep1)] + [batches2[i] for i in sorted(take2)],
        "items": [e for (b, _), e in sorted(items1.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))) if b in keep1]
        + [e for (b, _), e in sorted(items2.items(), key=lambda kv: (kv[0][0], str(kv[0][1]))) if b in take2],
    }
    (target / "ab-calls.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str),
                                          encoding="utf-8")
    return keep1, take2


def run_ab_stats(target: Path, rev_pipeline, rev_loop) -> dict:
    """用第一轮的 ab_stats.main 原样汇总；只把拼报告时记的提交改成各组自己的。"""
    original = ab_stats.merged_report

    def merged_report(reports, suite, mode, meta, revision):
        return original(reports, suite, mode, meta, rev_pipeline if mode == "pipeline" else rev_loop)

    ab_stats.merged_report = merged_report
    argv = sys.argv
    sys.argv = [argv[0], str(target)]
    try:
        ab_stats.main()
    finally:
        sys.argv = argv
        ab_stats.merged_report = original
    return json.loads((target / "ab-stats.json").read_text(encoding="utf-8"))


def compare_loops(out: Path, reports1, meta1, reports2, meta2) -> dict:
    """两轮循环组逐题比：第一轮作基线，compare.py 原样用。"""
    folder = out / "loop-vs-loop"
    result = {}
    for suite in ab_stats.SCORED:
        base = ab_stats.merged_report(reports1, suite, "loop", meta1, meta1.get("revision"))
        cand = ab_stats.merged_report(reports2, suite, "loop", meta2, meta2.get("revision"))
        if not (base and cand):
            result[suite] = None
            continue
        base_path = folder / "merged" / f"{suite}-loop-run1.json"
        cand_path = folder / "merged" / f"{suite}-loop-run2.json"
        write_json(base_path, base, out)
        write_json(cand_path, cand, out)
        target = folder / f"{suite}.json"
        done = subprocess.run([sys.executable, "-m", "benchmark.compare", str(base_path), str(cand_path),
                               "--list", "40", "--output", str(target)], capture_output=True, text=True, check=False)
        text = done.stdout + (("\n[stderr]\n" + done.stderr) if done.stderr else "")
        (folder / f"{suite}.txt").write_text(ab_stats.relative(text, out), encoding="utf-8")
        if target.exists():
            target.write_text(ab_stats.relative(target.read_text(encoding="utf-8"), out), encoding="utf-8")
            result[suite] = json.loads(target.read_text(encoding="utf-8"))
        else:
            result[suite] = None
    return result


def outcome(rows) -> dict:
    """（套件, 组, 轮, 题号）→ 对错。"""
    return {(r["suite"], r["mode"], r["round"], r["id"]): r["correct"] for r in rows if r["suite"] in ab_stats.SCORED}


def report_items(reports) -> dict:
    """（套件, 组, 轮, 题号）→ 报告里的那一题（取 SQL 用）。"""
    found = {}
    for (suite, mode, rnd), payload in reports.items():
        for item in payload.get("items") or []:
            found[(suite, mode, rnd, str(item["id"]))] = item
    return found


def main() -> int:
    run1, run2 = Path(sys.argv[1]), Path(sys.argv[2])
    out = Path(sys.argv[3]) if len(sys.argv) > 3 else run2
    out.mkdir(parents=True, exist_ok=True)
    meta1, batches1, items1, reports1 = ab_stats.load(run1)
    meta2, batches2, items2, reports2 = ab_stats.load(run2)
    rows1, rows2 = ab_stats.joined_items(items1, reports1), ab_stats.joined_items(items2, reports2)
    stats: dict = {}

    # 0. 两轮比得上：题集没变、门禁子集同一批题、模型设置一样
    hashes = case_hashes()
    status1, status2 = meta1.get("model_status") or {}, meta2.get("model_status") or {}
    stats["comparable"] = {
        "case_files_sha8": hashes,
        "case_files_same_as_run1": {k: hashes[k] == v for k, v in RUN1_CASE_SHA8.items()},
        "gate_ids_same": meta1.get("gate_ids") == meta2.get("gate_ids"),
        "model_same": {k: (status1.get(k), status2.get(k))
                       for k in ("provider", "api_mode", "chat_model", "coder_model")},
        "embedding_used": {"run1": embedding_used(meta1), "run2": embedding_used(meta2)},
        "revision_run1": meta1.get("revision"), "revision_run2": meta2.get("revision"),
        "options_run2": meta2.get("options"),
    }

    # 1. 第一轮流水线组 + 第二轮循环组，照第一轮的算法汇总
    combined = out / "combined"
    keep1, take2 = build_combined(run1, run2, combined, meta1, batches1, items1, meta2, batches2, items2)
    combined_stats = run_ab_stats(combined, meta1.get("revision"), meta2.get("revision"))
    stats["combined_batches"] = {"run1": sorted(keep1), "run2": sorted(take2)}
    stats["conditions"] = combined_stats.get("conditions")

    # 2. 两轮循环组逐题比
    loops = compare_loops(out, reports1, meta1, reports2, meta2)
    stats["loop_vs_loop"] = {s: (c or {}).get("discordant") for s, c in loops.items()}

    # 3. 点名要看的
    o1, o2 = outcome(rows1), outcome(rows2)
    lost_r1 = sorted(k for k, v in o1.items() if k[1] == "loop" and not v and o1.get((k[0], "pipeline", k[2], k[3])))
    fixed = [k for k in lost_r1 if o2.get(k)]
    stats["lost_to_pipeline_in_run1"] = {
        suite: {"runs": [f"r{k[2]} {k[3]}" for k in lost_r1 if k[0] == suite],
                "fixed": [f"r{k[2]} {k[3]}" for k in fixed if k[0] == suite],
                "still_wrong": [f"r{k[2]} {k[3]}" for k in lost_r1 if k[0] == suite and o2.get(k) is False],
                "missing_in_run2": [f"r{k[2]} {k[3]}" for k in lost_r1 if k[0] == suite and k not in o2]}
        for suite in ab_stats.SCORED
    }
    loop1 = {k: v for k, v in o1.items() if k[1] == "loop"}
    stats["loop_transitions"] = {
        suite: {"fixed": sorted(f"r{k[2]} {k[3]}" for k, v in loop1.items() if k[0] == suite and not v and o2.get(k)),
                "new_losses": sorted(f"r{k[2]} {k[3]}" for k, v in loop1.items()
                                     if k[0] == suite and v and o2.get(k) is False)}
        for suite in ab_stats.SCORED
    }

    def tally(o, suite, mode, item_id):
        values = [v for (s, m, _, i), v in o.items() if s == suite and m == mode and i == item_id]
        return f"{sum(1 for v in values if v)}/{len(values)}" if values else "—"

    def three(suite, item_id):
        return {"pipeline_run1": tally(o1, suite, "pipeline", item_id), "loop_run1": tally(o1, suite, "loop", item_id),
                "loop_run2": tally(o2, suite, "loop", item_id)}

    stats["watch_gate"] = {i: three("gate", i) for i in WATCH_GATE}
    customer_ids = sorted({k[3] for k in o1 if k[0] == "customer"}, key=lambda x: (len(x), x))
    stats["customer"] = {i: three("customer", i) for i in customer_ids}
    hard_lost_ids = sorted({k[3] for k in lost_r1 if k[0] == "hard"})
    stats["hard_watch"] = {i: three("hard", i) for i in hard_lost_ids}

    def large(rows):
        mine = [r for r in rows if r["suite"] == "hard" and r["mode"] == "loop" and r["category"] == LARGE]
        return f"{sum(1 for r in mine if r['correct'])}/{len(mine)}"

    stats["large_intermediate_loop"] = {"run1": large(rows1), "run2": large(rows2)}

    # q043 每轮的 SQL：有没有 DISTINCT、有没有多带 record_id
    found1, found2 = report_items(reports1), report_items(reports2)
    q043 = []
    for label, found in (("run1", found1), ("run2", found2)):
        for rnd in (1, 2, 3):
            item = found.get(("gate", "loop", rnd, "q043"))
            if not item:
                continue
            sql = item.get("predicted_sql") or ""
            q043.append({"run": label, "round": rnd, "correct": item.get("correct"), "silent": item.get("silent_error"),
                         "distinct": "DISTINCT" in sql.upper(), "record_id": "record_id" in sql, "sql": sql,
                         "mismatch": item.get("mismatch")})
    stats["q043"] = q043

    # 4. 中转站快慢、调用量
    speed = []
    for index, b in sorted(batches2.items()):
        b1 = batches1.get(index) or {}
        speed.append({"index": index, "suite": b["suite"], "round": b["round"],
                      "run1_ms": b1.get("chat_call_ms_median"), "run2_ms": b.get("chat_call_ms_median"),
                      "run1_min": round((b1.get("wall_s") or 0) / 60, 1),
                      "run2_min": round((b.get("wall_s") or 0) / 60, 1),
                      "run1_chat": b1.get("chat_attempts"), "run2_chat": b.get("chat_attempts"),
                      "run1_embedding": b1.get("embedding_attempts"), "run2_embedding": b.get("embedding_attempts")})
    stats["batches"] = speed
    loop_rows2 = [r for r in rows2 if r["mode"] == "loop"]
    stats["calls_run2"] = {
        "totals": meta2.get("totals"), "caps": meta2.get("caps"),
        "exit": meta2.get("exit"), "abort": meta2.get("abort"),
        "http_errors": meta2.get("http_errors"), "blocked": meta2.get("blocked"),
        "failed_calls": sum(r["failed_calls"] for r in loop_rows2),
        "retried_calls": sum(r["retried_calls"] for r in loop_rows2),
        "index_build_embedding": sum((r.get("requests_during_init") or {}).get("embedding_attempts", 0)
                                     for r in meta2.get("runners") or []),
        "tokens": {k: sum(r[k] or 0 for r in loop_rows2) for k in
                   ("prompt_tokens", "completion_tokens", "cache_read_tokens", "reasoning_tokens", "total_tokens")},
        "started_at": meta2.get("started_at"), "finished_at": meta2.get("finished_at"),
    }
    loop_rows1 = [r for r in rows1 if r["mode"] == "loop" and r["suite"] in ab_stats.SCORED]
    stats["calls_run1_loop"] = {
        "chat_http": sum(r["chat_http"] or 0 for r in loop_rows1),
        "embedding_http": sum(r["embedding_http"] or 0 for r in loop_rows1),
        "tokens": {k: sum(r[k] or 0 for r in loop_rows1) for k in
                   ("prompt_tokens", "completion_tokens", "cache_read_tokens", "reasoning_tokens", "total_tokens")},
    }

    write_json(out / "run2-stats.json", stats, out)
    md = render(stats, combined_stats)
    (out / "run2-stats.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


def render(stats, combined) -> str:
    L = []
    c = stats["comparable"]
    L.append("**两轮比得上吗**")
    L.append("")
    L.append(f"- 题集和第一轮相同：{c['case_files_same_as_run1']}；门禁子集同一批题：{c['gate_ids_same']}")
    L.append(f"- 模型（第一轮, 第二轮）：{c['model_same']}")
    L.append(f"- 每个评测器实际用的向量（后端、模型、维数、退回）：第一轮 {c['embedding_used']['run1']}，"
             f"第二轮 {c['embedding_used']['run2']}")
    rev1, rev2 = c["revision_run1"] or {}, c["revision_run2"] or {}
    L.append(f"- 提交：第一轮 {rev1.get('commit', '')[:7]}，第二轮 {rev2.get('commit', '')[:7]}"
             f"（跟踪的文件有改动：{rev2.get('dirty')}）")
    L.append("")
    L.append("**切换条件（第一轮流水线组 对 第二轮循环组；全部数字见 combined/ab-stats.md）**")
    L.append("")
    L.append("| 条件 | 结果 | 数 |")
    L.append("| --- | --- | --- |")
    for cnd in stats["conditions"] or []:
        L.append(f"| {cnd['no']}. {cnd['name']} | {'满足' if cnd['ok'] else '不满足'} | "
                 f"`{json.dumps(cnd['parts'], ensure_ascii=False, default=str)}` |")
    L.append("")
    L.append("**第一轮循环组输给流水线的题次，这一轮怎样（同一轮次比）**")
    L.append("")
    for suite, v in stats["lost_to_pipeline_in_run1"].items():
        L.append(f"- {ab_stats.SUITE_NAME[suite]}：{len(v['runs'])} 个题次，修回来 {len(v['fixed'])} 个"
                 f"（{'、'.join(v['fixed']) or '无'}）；还错 {'、'.join(v['still_wrong']) or '无'}"
                 + (f"；这一轮没跑到 {'、'.join(v['missing_in_run2'])}" if v["missing_in_run2"] else ""))
    L.append("")
    L.append("**两轮循环组之间（同一轮次比）**")
    L.append("")
    for suite, v in stats["loop_transitions"].items():
        d = stats["loop_vs_loop"].get(suite) or {}
        L.append(f"- {ab_stats.SUITE_NAME[suite]}：变好 {len(v['fixed'])}（{'、'.join(v['fixed']) or '无'}）；"
                 f"新输 {len(v['new_losses'])}（{'、'.join(v['new_losses']) or '无'}）；"
                 f"compare.py 每轮净多答对 {d.get('net_per_round')}")
    L.append(f"- 大中间结果（难例 {LARGE}）：第一轮 {stats['large_intermediate_loop']['run1']}，"
             f"第二轮 {stats['large_intermediate_loop']['run2']}")
    L.append("")
    L.append("**点名的门禁题（答对/题次）**")
    L.append("")
    L.append("| 题 | 第一轮流水线 | 第一轮循环 | 第二轮循环 |")
    L.append("| --- | --- | --- | --- |")
    for i, v in stats["watch_gate"].items():
        L.append(f"| {i} | {v['pipeline_run1']} | {v['loop_run1']} | {v['loop_run2']} |")
    for i, v in stats["hard_watch"].items():
        L.append(f"| {i}（难例） | {v['pipeline_run1']} | {v['loop_run1']} | {v['loop_run2']} |")
    L.append("")
    L.append("**客户问法逐题（答对/题次）**")
    L.append("")
    L.append("| 题 | 第一轮流水线 | 第一轮循环 | 第二轮循环 |")
    L.append("| --- | --- | --- | --- |")
    for i, v in stats["customer"].items():
        L.append(f"| {i} | {v['pipeline_run1']} | {v['loop_run1']} | {v['loop_run2']} |")
    L.append("")
    L.append("**q043 每轮的 SQL**")
    L.append("")
    for q in stats["q043"]:
        L.append(f"- {q['run']} r{q['round']}：答对={q['correct']} 静默={q['silent']} DISTINCT={q['distinct']} "
                 f"record_id={q['record_id']}：`{q['sql']}`")
    L.append("")
    L.append("**两轮循环组逐批（编号相同是同一类批；对话调用耗时中位数看中转站快慢）**")
    L.append("")
    L.append("| 编号 | 套件 | 轮 | 耗时中位数 ms（第一轮 → 第二轮） | 用时 分 | 对话请求 | Embedding |")
    L.append("| --- | --- | --- | --- | --- | --- | --- |")
    for b in stats["batches"]:
        L.append(f"| {b['index']} | {ab_stats.SUITE_NAME.get(b['suite'], b['suite'])} | {b['round']} | "
                 f"{b['run1_ms']} → {b['run2_ms']} | {b['run1_min']} → {b['run2_min']} | "
                 f"{b['run1_chat']} → {b['run2_chat']} | {b['run1_embedding']} → {b['run2_embedding']} |")
    k = stats["calls_run2"]
    t = k.get("totals") or {}
    L.append("")
    L.append(f"**第二轮调用量**：对话请求 {t.get('chat_attempts')}（上限 {(k.get('caps') or {}).get('chat')}，成功 "
             f"{t.get('chat_ok')}，HTTP 错误 {t.get('chat_http_errors')}，无响应 {t.get('chat_no_response')}）；"
             f"Embedding {t.get('embedding_attempts')}（上限 {(k.get('caps') or {}).get('embedding')}，成功 "
             f"{t.get('embedding_ok')}，其中建评测器期间 {k.get('index_build_embedding')}）；"
             f"其他 {t.get('other_attempts')}；"
             f"模型调用失败 {k['failed_calls']}、重试 {k['retried_calls']}；退出码 {k.get('exit')}"
             + (f"；{k.get('abort')}" if k.get("abort") else ""))
    L.append(f"- token（循环组三套合计）：第一轮 {stats['calls_run1_loop']['tokens']}，第二轮 {k['tokens']}")
    L.append(f"- 时间（UTC）：{k.get('started_at')} – {k.get('finished_at')}")
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    sys.exit(main())
