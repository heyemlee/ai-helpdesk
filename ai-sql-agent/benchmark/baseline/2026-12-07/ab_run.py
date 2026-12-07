"""
A/B 第二轮的运行脚本：照 2026-12-04 的 ab_run.py 复制，多了两个选项：--modes 可以只跑一组，
--check-first 先跑几批、没到线就停。第二轮只跑工具循环（loop），和第一轮流水线组的数字比；结论见
docs/evaluation/sql-loop-ab.md 的 Run 2，这次的数据和复算方法见同目录的 README.md。
计数和上限用的是第一轮那份 pilot_instrument.py（原样导入）。

规模（精简版）：门禁评测集每类 N 条 × R 轮、留出集 1 轮、难例集 R 轮、客户问法 1 轮。
--modes 给两组时和第一轮一样按批交替（同一时段两组都跑），每批记下对话调用耗时的中位数，
免得把中转站的时段差当成模式差；只给一组时没有同时段的对照，比耗时要看这个中位数。

- 批的顺序和编号照第一轮：门禁第 1 轮（流水线、循环）、第 2 轮（循环、流水线）、第 3 轮（流水线、循环）、
  留出集、难例第 1–3 轮、客户问法；每一对里谁先跑轮流换。--only-suites、--modes 只是挑出其中几批，
  编号（也是报告的文件名）不变：第二轮循环组的报告和第一轮循环组的同名，能直接逐批对照。
- 每批现建评测器（和 `run_benchmark` 每次调用一样）。建之前清掉共用 Embedding client 里查询时算的
  向量、只留建索引的：每批都从冷缓存开始，两组对称。
- 每建一个评测器就看 Schema 检索实际在用的向量：不是远端、或者记了退回，就在调用任何对话模型之前
  退出（退出码 4）。
- 每一次 HTTP 请求在发出之前计数（`pilot_instrument`，失败和重试都算）；到了上限就在发出之前停下
  （退出码 5）。"其他"请求上限 0。
- 逐题记下：对话 / Embedding 请求数、墙钟、对错、每次模型调用的组件和耗时（取 `model.call` 事件）、
  循环的收尾（取 `agent_loop.finished` 事件）。每题写盘，每批的评测报告单独存一份：中途停下也留得住。
- 门禁批照 `benchmark/gate.py` 的算法算出这一轮的各项值（`gate_values`），汇总时取均值再对阈值。
- 不读、不打印 Key 和地址。

用法（在 ai-sql-agent/ 下，PYTHONPATH=src:.，模型和远端 Embedding 先配好）：
    python benchmark/baseline/2026-12-07/ab_run.py OUT_DIR --chat-cap N --embed-cap M [--per-category 10]
        [--rounds 3] [--seed 20261202] [--full-categories cross_db] [--start-at K]
        [--only-suites gate,holdout,...] [--modes pipeline,loop] [--check-first gate-r1:72,customer-r1:18]
        [--offline]

--start-at 按上面的编号算（从 0 数），编号小于 K 的批不跑。

--check-first 写成「套件-r轮:最少答对」，逗号隔开。这几批照写的先后最先跑，跑完一起判断：
有一批答对的题数不到线，就停下（退出码 7），剩下的批不跑；都到线才按原来的顺序跑剩下的。
编号和报告文件名不变，只是先后变了。第二轮的用法是 gate-r1:72,customer-r1:18：
- 循环组的 pass^3 不会超过门禁第 1 轮答对的题数，而第一轮流水线组的 pass^3 是 72/75（条件 1）；
- 第一轮流水线组的客户问法是 18/24（条件 3）。
不和 --start-at 一起用：没跑完要接着跑，得重新定。

--offline 只给离线验管道用：门禁题换成冒烟的 4 题，循环组用金标轨迹回放，不要求远端向量，
上限照传（应当给 0）。循环没有离线 Mock，所以循环组的难例和客户问法也换成冒烟 4 题的回放，
文件名和套件名照旧。分数不代表任何东西。

退出码：0 跑完；3 模型服务中断（没跑完，已完成的批照样留着）；4 没在用远端向量；5 到了上限；
6 别的异常（看日志里的 Traceback）；7 --check-first 有一批没到线，按约定停下。
"""
from __future__ import annotations

import argparse
import json
import logging
import random
import statistics
import subprocess
import sys
import time
import traceback
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "2026-12-04"))

import pilot_instrument as pi  # noqa: E402  第一轮那份，原样用

MODES = ("pipeline", "loop")
SUITES = ("gate", "holdout", "hard", "customer")
FIELDS_ATTR = "ai_sql_fields"  # ai_sql_agent.core.logging_setup._FIELDS_ATTR
CALL_KEYS = ("component", "status", "attempt", "duration_ms", "prompt_tokens", "completion_tokens",
             "cache_read_tokens", "reasoning_tokens")


class NotRemote(BaseException):
    """Schema 检索没在用远端向量。"""


class Incomplete(Exception):
    """这一批没跑完（模型服务中断）。"""


class CheckFailed(Exception):
    """--check-first 里有一批答对的题数没到线。"""


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def revision() -> dict:
    """跑的是哪个提交、跟踪的文件有没有改动（没跟踪的文件不算，比如这个目录里新加的脚本）。"""
    def git(*args):
        done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
        return done.stdout.strip() if done.returncode == 0 else ""
    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}


def gate_subset(per_category: int, seed: int, full_categories=()) -> list:
    """
    门禁评测集每类抽 per_category 题：类别按名字排好、同一个种子依次抽，题号排好。
    full_categories 里的类别整类都跑；抽样照样先抽一遍，别的类别抽到的题不因此改变。
    """
    data = json.loads(Path("benchmark/dataset.json").read_text(encoding="utf-8"))
    by_category: dict = {}
    for item in data:
        by_category.setdefault(item["category"], []).append(item["id"])
    rng = random.Random(seed)
    chosen = []
    for category in sorted(by_category):
        ids = by_category[category]
        sampled = sorted(rng.sample(ids, min(per_category, len(ids))))
        chosen += sorted(ids) if category in full_categories else sampled
    return chosen


def build_plan(rounds: int, suites, modes=MODES) -> list:
    """先照第一轮排出全部批（四套、两组）并编号，再挑出要跑的；编号不因挑选而变。"""
    pairs = [("gate", r) for r in range(1, rounds + 1)] + [("holdout", 1)]
    pairs += [("hard", r) for r in range(1, rounds + 1)] + [("customer", 1)]
    layout = []
    for k, (suite, rnd) in enumerate(pairs):
        order = MODES if k % 2 == 0 else tuple(reversed(MODES))
        for mode in order:
            layout.append({"index": len(layout), "suite": suite, "mode": mode, "round": rnd})
    plan = [batch for batch in layout if batch["suite"] in suites and batch["mode"] in modes]
    for position, batch in enumerate(plan, 1):
        batch["position"] = position
    return plan


def parse_checks(text: str) -> dict:
    """「gate-r1:72,customer-r1:18」→ {"gate-r1": 72, "customer-r1": 18}，保留写的先后。"""
    checks: dict = {}
    for part in (p.strip() for p in text.split(",") if p.strip()):
        key, _, minimum = part.partition(":")
        suite, _, rnd = key.partition("-r")
        if suite not in SUITES or not rnd.isdigit() or not minimum.isdigit():
            raise ValueError(f"看不懂 {part!r}，要写成 套件-r轮:最少答对，比如 gate-r1:72")
        checks[key] = int(minimum)
    return checks


def checks_first(plan: list, checks: dict) -> list:
    """要判断的批照 --check-first 的先后排在最前，剩下的保持原来的顺序；编号不变，位置重排。"""
    first = []
    for key in checks:
        matched = [batch for batch in plan if f"{batch['suite']}-r{batch['round']}" == key]
        if not matched:
            raise ValueError(f"--check-first 的 {key} 不在这次要跑的批里")
        first += matched
    ordered = first + [batch for batch in plan if batch not in first]
    for position, batch in enumerate(ordered, 1):
        batch["position"] = position
        batch["check_min"] = checks.get(f"{batch['suite']}-r{batch['round']}")
    return ordered


class Capture(logging.Handler):
    """把这一题里的 `model.call`、`agent_loop.finished` 事件记到当前题上。"""

    def __init__(self, current: dict):
        super().__init__(level=logging.INFO)
        self.current = current

    def emit(self, record: logging.LogRecord) -> None:  # noqa: D401
        entry = self.current.get("entry")
        if entry is None:
            return
        event = record.msg if isinstance(record.msg, str) else ""
        fields = getattr(record, FIELDS_ATTR, None) or {}
        if event == "model.call":
            entry.setdefault("calls", []).append({key: fields.get(key) for key in CALL_KEYS})
        elif event == "agent_loop.finished":
            entry.setdefault("loop_finished", []).append(json.loads(json.dumps(fields, default=str)))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("out_dir")
    parser.add_argument("--chat-cap", type=int, required=True)
    parser.add_argument("--embed-cap", type=int, required=True)
    parser.add_argument("--per-category", type=int, default=10)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--seed", type=int, default=20261202)
    parser.add_argument("--full-categories", default="", help="整类都跑的门禁类别，逗号隔开，比如 cross_db")
    parser.add_argument("--start-at", type=int, default=0, help="编号小于 K（从 0 数）的批不跑")
    parser.add_argument("--only-suites", default=",".join(SUITES))
    parser.add_argument("--modes", default=",".join(MODES), help="跑哪几组，逗号隔开；只跑循环组给 loop")
    parser.add_argument("--check-first", default="",
                        help="先跑这几批再判断，写成 套件-r轮:最少答对，逗号隔开，比如 gate-r1:72,customer-r1:18")
    parser.add_argument("--offline", action="store_true")
    opts = parser.parse_args()
    suites = [s for s in opts.only_suites.split(",") if s]
    if any(s not in SUITES for s in suites):
        parser.error(f"--only-suites 只能是 {SUITES}")
    modes = [m for m in opts.modes.split(",") if m]
    if not modes or any(m not in MODES for m in modes):
        parser.error(f"--modes 只能是 {MODES}")
    try:
        checks = parse_checks(opts.check_first)
    except ValueError as exc:
        parser.error(str(exc))
    if checks and opts.start_at:
        parser.error("--check-first 不和 --start-at 一起用：没跑完要接着跑，得重新定")

    out = Path(opts.out_dir)
    (out / "batches").mkdir(parents=True, exist_ok=True)
    calls_path = out / "ab-calls.json"
    if opts.start_at and calls_path.exists():
        # 接着跑：旧的计数另存，不覆盖
        calls_path.rename(out / f"ab-calls.before-{opts.start_at}.json")

    pi.install({"chat": opts.chat_cap, "embedding": opts.embed_cap, "other": 0})
    pi.observe_tool_turns()
    shared_clients = pi.share_embedding_client()
    pi.track_index_texts()

    from ai_sql_agent.core.logging_setup import configure_logging

    configure_logging()
    current: dict = {"entry": None}
    capture = Capture(current)
    root_logger = logging.getLogger("ai_sql")

    def ensure_capture() -> None:
        if capture not in root_logger.handlers:
            root_logger.addHandler(capture)

    ensure_capture()

    import benchmark.runner as runner_mod
    from benchmark.customer import customer_runner
    from benchmark.hard import hard_runner
    from benchmark.run_benchmark import SMOKE_IDS
    from benchmark.runner import BenchmarkIncomplete, BenchmarkRunner, run_holdout_recall

    full_categories = tuple(c for c in opts.full_categories.split(",") if c)
    gate_ids = list(SMOKE_IDS) if opts.offline else gate_subset(opts.per_category, opts.seed, full_categories)
    holdout_ids = [item.get("id") for item in json.loads(Path("benchmark/holdout.json").read_text(encoding="utf-8"))]
    plan = build_plan(opts.rounds, suites, modes)
    if checks:
        try:
            plan = checks_first(plan, checks)
        except ValueError as exc:
            parser.error(str(exc))

    record = {
        "caps": {"chat": opts.chat_cap, "embedding": opts.embed_cap, "other": 0},
        "options": {"per_category": opts.per_category, "rounds": opts.rounds, "seed": opts.seed,
                    "full_categories": list(full_categories), "start_at": opts.start_at, "suites": suites,
                    "modes": modes, "check_first": checks, "offline": opts.offline},
        "gate_ids": gate_ids,
        "plan": plan,
        "started_at": now(),
        "revision": revision(),
        "model_status": pi.masked_status(),
        "runners": [],
        "batches": [],
        "items": [],
    }
    where = {"batch": None, "suite": None, "round": None, "label": ""}

    def save() -> None:
        with pi.LOCK:
            extra_state = {"http_errors": json.loads(json.dumps(pi.STATE["http_errors"])),
                           "blocked": list(pi.STATE["blocked"])}
        payload = dict(record, totals=pi.snapshot(), **extra_state)
        tmp = calls_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        tmp.replace(calls_path)

    # 1. 建评测器：查向量后端；建索引期间送去 embed 的文本记成索引文本（嵌套构造时不提前关）
    original_init = runner_mod.BenchmarkRunner.__init__

    def init_checked(self, *args, **kwargs):
        before = pi.snapshot()
        previous = pi.CONSTRUCTING["on"]
        pi.CONSTRUCTING["on"] = True
        try:
            original_init(self, *args, **kwargs)
        finally:
            pi.CONSTRUCTING["on"] = previous
        after = pi.snapshot()
        status = dict(getattr(self.pipeline, "embedding_status", {}) or {})
        record["runners"].append({"batch": where["batch"], "dataset": Path(str(self.dataset_path)).name,
                                  "mode": self.mode, "embedding": status,
                                  "requests_during_init": pi.diff(before, after)})
        save()
        print(f"[ab] 评测器 {Path(str(self.dataset_path)).name}（{self.mode}）：向量 {status.get('backend')} "
              f"{status.get('model')}，建索引用了 Embedding 请求 "
              f"{after['embedding_attempts'] - before['embedding_attempts']} 次、对话请求 "
              f"{after['chat_attempts'] - before['chat_attempts']} 次", flush=True)
        if not opts.offline and (status.get("backend") != "remote" or status.get("fallback")):
            raise NotRemote(status)

    runner_mod.BenchmarkRunner.__init__ = init_checked

    # 2. 逐题（门禁、难例、客户问法都走 _run_item）
    original_run_item = runner_mod.BenchmarkRunner._run_item

    def progress(entry: dict, after: dict) -> None:
        print(f"[ab] {where['label']} {entry['id']}：答对={entry.get('correct')} "
              f"对话 {entry['chat_attempts']}（累计 {after['chat_attempts']}/{opts.chat_cap}）"
              f"Embedding {entry['embedding_attempts']}（累计 {after['embedding_attempts']}/{opts.embed_cap}）"
              f"{entry['wall_s']}s", flush=True)

    def run_item(self, item):
        before = pi.snapshot()
        started = time.time()
        entry = {"batch": where["batch"], "suite": where["suite"], "mode": self.mode, "round": where["round"],
                 "id": item["id"], "category": item["category"]}
        record["items"].append(entry)
        current["entry"] = entry
        result = None
        try:
            result = original_run_item(self, item)
            return result
        finally:
            current["entry"] = None
            after = pi.snapshot()
            entry.update(wall_s=round(time.time() - started, 2), **pi.diff(before, after))
            if result is not None:
                entry.update(correct=bool(result.correct), degraded=bool(result.degraded),
                             flagged=bool(getattr(result, "flagged", False)),
                             silent=bool(getattr(result, "silent_error", False)), error=result.error)
            save()
            progress(entry, after)

    runner_mod.BenchmarkRunner._run_item = run_item

    def gate_values(report) -> dict:
        """和 benchmark/gate.py 一样的算法（不含留出集，那一项单独一批）。"""
        values = dict(report.grouped_accuracy())
        values["column_recall"] = report.column_recall
        values["avg_column_ratio"] = report.avg_column_ratio
        values["silent_error_rate"] = report.silent_error_rate
        values["false_alarm_rate"] = report.false_alarm_rate
        values["recall_gap"] = report.recall_gap
        return values

    def call_ms_median(batch_index: int):
        values = [call["duration_ms"] for entry in record["items"] if entry.get("batch") == batch_index
                  for call in entry.get("calls", []) if call.get("component") != "embedding"
                  and call.get("status") == "ok" and isinstance(call.get("duration_ms"), (int, float))]
        return round(statistics.median(values), 1) if values else None

    def run_batch(batch: dict) -> None:
        suite, mode, rnd = batch["suite"], batch["mode"], batch["round"]
        label = f"批 {batch['position']:02d}/{len(plan)} {suite}-{mode}-r{rnd}"
        where.update(batch=batch["index"], suite=suite, round=rnd, label=label)
        ensure_capture()
        evicted = pi.evict_query_vectors(shared_clients.values())
        before = pi.snapshot()
        started = time.time()
        info = {**batch, "started_at": now(), "cache_reset": evicted}
        record["batches"].append(info)
        save()
        print(f"[ab] {label} 开始；清掉查询向量 {evicted.get('evicted_query_vectors')} 个、"
              f"留下索引向量 {evicted.get('kept_index_vectors')} 个", flush=True)
        name = f"{batch['index']:02d}-{suite}-{mode}-r{rnd}.json"
        payload = None
        incomplete = False
        with ExitStack() as stack:
            # 循环没有离线 Mock：离线时循环组的难例和客户问法也换成冒烟题的金标轨迹回放，只为走通管道
            golden = opts.offline and mode == "loop"
            if suite in ("gate", "holdout") or golden:
                if golden:
                    from benchmark.golden_loop import golden_runner
                    runner = golden_runner()
                else:
                    runner = BenchmarkRunner(mode=mode)
                stack.callback(runner.gold_executor.close)
                if suite != "holdout":
                    report = runner.run(ids=gate_ids)
                    payload = report.to_dict()
                    incomplete = bool(report.incomplete)
                    if suite == "gate" and not incomplete:
                        payload["gate_values"] = gate_values(report)
                else:
                    payload = run_holdout(runner, mode)
                    incomplete = bool(payload.get("incomplete"))
            else:
                factory = hard_runner if suite == "hard" else customer_runner
                pi.CONSTRUCTING["on"] = True
                try:
                    runner = stack.enter_context(factory(mode=mode))
                finally:
                    pi.CONSTRUCTING["on"] = False
                report = runner.run()
                payload = report.to_dict()
                incomplete = bool(report.incomplete)
        payload["ab_batch"] = {**batch, "label": label}
        (out / "batches" / name).write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str),
                                            encoding="utf-8")
        done = [e for e in record["items"] if e.get("batch") == batch["index"]]
        info.update(finished_at=now(), wall_s=round(time.time() - started, 1), file=name, incomplete=incomplete,
                    items=len(done), correct=sum(1 for e in done if e.get("correct")),
                    chat_call_ms_median=call_ms_median(batch["index"]), **pi.diff(before, pi.snapshot()))
        save()
        print(f"[ab] {label} 结束：答对 {info['correct']}/{info['items']}，对话 {info['chat_attempts']}、"
              f"Embedding {info['embedding_attempts']}，用时 {info['wall_s'] / 60:.1f} 分；"
              f"对话调用耗时中位数 {info['chat_call_ms_median']} ms{'；没跑完' if incomplete else ''}", flush=True)
        if incomplete:
            raise Incomplete(label)

    def run_holdout(runner, mode: str) -> dict:
        """留出集：和门禁一样调 run_holdout_recall，逐条记成一题。"""
        pipeline = runner.pipeline
        original_pipeline_run = pipeline.run
        counter = {"k": 0}

        def run_one(query, *a, **kw):
            k = counter["k"]
            counter["k"] += 1
            before = pi.snapshot()
            started = time.time()
            entry = {"batch": where["batch"], "suite": "holdout", "mode": mode, "round": where["round"],
                     "id": holdout_ids[k] if k < len(holdout_ids) else f"#{k + 1}", "category": "holdout"}
            record["items"].append(entry)
            current["entry"] = entry
            try:
                return original_pipeline_run(query, *a, **kw)
            finally:
                current["entry"] = None
                after = pi.snapshot()
                entry.update(wall_s=round(time.time() - started, 2), **pi.diff(before, after))
                save()
                progress(entry, after)

        pipeline.run = run_one
        rows: list = []
        try:
            recall = run_holdout_recall(pipeline, access_check=runner.access_check, rows_out=rows)
        except BenchmarkIncomplete as exc:
            return {"incomplete": True, "holdout": exc.to_dict()}
        finally:
            pipeline.__dict__.pop("run", None)
        hits = {row["id"]: bool(row["hit"]) for row in rows}
        for entry in record["items"]:
            if entry.get("batch") == where["batch"] and entry["id"] in hits:
                entry["correct"] = hits[entry["id"]]  # 留出集的"对"是字段全召回
        return {"incomplete": False, "mode": mode, "holdout_recall": recall, "items": rows}

    def judge() -> None:
        """--check-first 的几批都跑完了：有一批答对的题数没到线就停，剩下的不跑。"""
        results = [{"batch": f"{info['index']:02d}-{info['suite']}-{info['mode']}-r{info['round']}",
                    "correct": info["correct"], "items": info["items"], "min": info["check_min"],
                    "ok": info["correct"] >= info["check_min"]}
                   for info in record["batches"] if info.get("check_min") is not None]
        record["check"] = results
        save()
        for result in results:
            print(f"[ab] 判断 {result['batch']}：答对 {result['correct']}/{result['items']}，"
                  f"线 {result['min']}，{'到线' if result['ok'] else '没到线'}", flush=True)
        failed = [result["batch"] for result in results if not result["ok"]]
        if failed:
            raise CheckFailed("、".join(failed))

    last_check = max((b["position"] for b in plan if b.get("check_min") is not None), default=None)
    first_text = "、".join(f"{key} 至少答对 {minimum}" for key, minimum in checks.items())
    print(f"[ab] 开跑：{len(plan)} 批（组 {'、'.join(modes)}；按这个先后跑的编号 {[b['index'] for b in plan]}），"
          f"编号小于 {opts.start_at} 的不跑；门禁每类 {opts.per_category} 题、"
          f"{opts.rounds} 轮（种子 {opts.seed}）；上限 对话 {opts.chat_cap}、Embedding {opts.embed_cap}"
          f"{'；先跑 ' + first_text + '，没到线就停' if checks else ''}", flush=True)
    save()
    code = 0
    try:
        for batch in plan:
            if batch["index"] < opts.start_at:
                continue
            run_batch(batch)
            if batch["position"] == last_check:
                judge()
    except Incomplete as exc:
        code = 3
        record["abort"] = f"incomplete: {exc}"
    except CheckFailed as exc:
        code = 7
        record["abort"] = f"check_failed: {exc}"
    except NotRemote as exc:
        code = 4
        record["abort"] = f"not_remote: {exc}"
    except pi.BudgetExceeded as exc:
        code = 5
        record["abort"] = f"budget: {exc}"
    except Exception as exc:  # noqa: BLE001
        code = 6
        record["abort"] = f"error: {exc!r}"
        traceback.print_exc()
    finally:
        record["finished_at"] = now()
        record["exit"] = code
        save()
        (out / "exit_code").write_text(str(code), encoding="utf-8")
    totals = pi.snapshot()
    print(f"[ab] 结束，退出码 {code}；对话请求 {totals['chat_attempts']}（成功 {totals['chat_ok']}），"
          f"Embedding 请求 {totals['embedding_attempts']}（成功 {totals['embedding_ok']}）", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
