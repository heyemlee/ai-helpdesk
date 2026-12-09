"""
句柄回填真跑（设计稿 pipeline-large-intermediate §8.2）的运行脚本：照 2026-12-07 的 ab_run.py 复制，
改成按回填做法分组。汇总和判据在开跑前冻结的 `benchmark/backfill_ab_stats.py`（§8.3）；这次的数据和
复算方法见同目录的 README.md。计数和上限用的是第一轮那份 pilot_instrument.py（原样导入）。

分组、题和顺序都从 backfill_ab_stats.py 导入（`GROUPS`、`IDS`、`ORDER`），两边不会走样：
- P0 是流水线 + `--backfill literal`（开关关，今天的默认），P1 是流水线 + `--backfill handle`（开关开）；
- 只跑 `benchmark/hard_cases_bizdb.json` 里的 hard21–25，每批正好这 5 题；
- 6 批，编号 0–5：P0 第 1 轮、P1 第 1 轮、P1 第 2 轮、P0 第 2 轮、P0 第 3 轮、P1 第 3 轮。

和 2026-12-07 的 ab_run.py 一样的：
- 每批现建评测器：按固定种子现建精简业务库（同 `--hard` 里业务库那一份，`benchmark.customer.simple_erp_runner`）。
  建之前清掉共用 Embedding client 里查询时算的向量、只留建索引的：每批都从冷缓存开始，两组对称。
- 每建一个评测器就看 Schema 检索实际在用的向量：不是远端、或者记了退回，就在调用任何对话模型之前
  退出（退出码 4）。
- 每一次 HTTP 请求在发出之前计数（`pilot_instrument`，失败和重试都算）；到了上限就在发出之前停下
  （退出码 5）。"其他"请求上限 0。
- 逐题记下：对话 / Embedding 请求数、墙钟、对错、每次模型调用的组件和耗时（取 `model.call` 事件）。
  每题写盘，每批的评测报告单独存一份：中途停下也留得住。
- 模型服务中断（评测器遇到降级答复或模型访问故障就停，报告记没跑完）：这一批的报告照样存下，
  剩下的批不跑（退出码 3）。
- 不读、不打印 Key 和地址。

和 2026-12-07 不一样的：
- 只有难例一套、只有流水线一种模式，按回填做法分组。计划、每批的 `ab_batch` 和逐题计数都多记
  `group`、`backfill`（做法），逐题再记这一题实际走的回填路径 `path`。批的文件名是
  `NN-hard-<做法>-r<轮>.json`。
- 每题一开始就记一个空的 `calls`：一次模型调用都没有的题（离线回放）记成 0 次，不是没记。
- 跑一批之前先核对评测器挑出来的题正好是 hard21–25 各一题，不是就在这一批调用任何模型之前退出（退出码 6）。
- 每批记下建评测器（建库、建索引）期间发的请求（`requests_during_construct`）。
- 没有 --start-at、--check-first、--modes、--only-suites：批次不全就不下结论，补跑之前先问（§8.3）。
- 输出目录里已经有 ab-calls.json 就不跑，免得盖掉上一次的计数。
- Ctrl-C 停下记退出码 130，不会记成 0。

用法（在 ai-sql-agent/ 下，PYTHONPATH=src:.，模型和远端 Embedding 先配好）：
    python benchmark/baseline/2026-12-09/ab_run.py OUT_DIR --chat-cap 400 --embed-cap 80 [--offline]
    python -m benchmark.backfill_ab_stats OUT_DIR

--offline 只给离线验管道用：流水线换成金标轨迹回放（`benchmark.golden_pipeline` 的 golden 脚本：规划和
SQL 生成按脚本、不调模型），不要求远端向量，上限照传（应当给 0）。每批报告标 `golden_replay`。
预期 P0 0/15 答对、全部 flagged，P1 15/15 答对、全部 handle；分数不代表任何东西。

退出码：0 跑完；3 模型服务中断（没跑完，已完成的批照样留着）；4 没在用远端向量；5 到了上限；
6 别的异常（看日志里的 Traceback）；130 被 Ctrl-C 停下。
"""
from __future__ import annotations

import argparse
import json
import logging
import statistics
import subprocess
import sys
import time
import traceback
from contextlib import ExitStack
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "2026-12-04"))

# 计数与观测是第一轮那份，原样用；分组、题和顺序从冻结的统计脚本导入
import pilot_instrument as pi

from benchmark.backfill_ab_stats import GROUPS, IDS, ORDER

SUITE = "hard"
MODE = "pipeline"
FIELDS_ATTR = "ai_sql_fields"  # ai_sql_agent.core.logging_setup._FIELDS_ATTR
CALL_KEYS = ("component", "status", "attempt", "duration_ms", "prompt_tokens", "completion_tokens",
             "cache_read_tokens", "reasoning_tokens")


class NotRemote(BaseException):
    """Schema 检索没在用远端向量。"""


class Incomplete(Exception):
    """这一批没跑完（模型服务中断）。"""


class WrongItems(Exception):
    """评测器挑出来的题不是 hard21–25 各一题。"""


def now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def revision() -> dict:
    """跑的是哪个提交、跟踪的文件有没有改动（没跟踪的文件不算，比如这个目录里新加的脚本）。"""
    def git(*args):
        done = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
        return done.stdout.strip() if done.returncode == 0 else ""
    return {"commit": git("rev-parse", "HEAD"), "dirty": bool(git("status", "--porcelain", "--untracked-files=no"))}


def build_plan() -> list:
    """照 §8.2 的顺序（`ORDER`）排 6 批：编号从 0 数，位置从 1 数。"""
    return [
        {"index": index, "suite": SUITE, "mode": MODE, "group": group, "backfill": GROUPS[group],
         "round": rnd, "position": index + 1}
        for index, (group, rnd) in enumerate(ORDER)
    ]


class Capture(logging.Handler):
    """把这一题里的 `model.call` 事件记到当前题上。"""

    def __init__(self, current: dict):
        super().__init__(level=logging.INFO)
        self.current = current

    def emit(self, record: logging.LogRecord) -> None:
        entry = self.current.get("entry")
        if entry is None:
            return
        event = record.msg if isinstance(record.msg, str) else ""
        fields = getattr(record, FIELDS_ATTR, None) or {}
        if event == "model.call":
            entry.setdefault("calls", []).append({key: fields.get(key) for key in CALL_KEYS})


def main() -> int:
    parser = argparse.ArgumentParser(description="句柄回填真跑：hard21–25 × 3 轮 × P0 / P1（§8.2）")
    parser.add_argument("out_dir")
    parser.add_argument("--chat-cap", type=int, required=True)
    parser.add_argument("--embed-cap", type=int, required=True)
    parser.add_argument("--offline", action="store_true")
    opts = parser.parse_args()

    out = Path(opts.out_dir)
    calls_path = out / "ab-calls.json"
    if calls_path.exists():
        parser.error(f"{out.name} 里已经有 ab-calls.json：换一个空目录，别盖掉上一次的计数")
    (out / "batches").mkdir(parents=True, exist_ok=True)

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
    from benchmark.report import relative_dataset
    from benchmark.runner import HARD_CASES_BIZDB

    plan = build_plan()
    record = {
        "caps": {"chat": opts.chat_cap, "embedding": opts.embed_cap, "other": 0},
        "options": {"offline": opts.offline, "suite": SUITE, "mode": MODE, "ids": list(IDS),
                    "dataset": relative_dataset(HARD_CASES_BIZDB), "groups": dict(GROUPS)},
        "plan": plan,
        "started_at": now(),
        "revision": revision(),
        "model_status": pi.masked_status(),
        "runners": [],
        "batches": [],
        "items": [],
    }
    where = {"batch": None, "round": None, "group": None, "backfill": None, "label": ""}

    def save() -> None:
        with pi.LOCK:
            extra_state = {"http_errors": json.loads(json.dumps(pi.STATE["http_errors"])),
                           "blocked": list(pi.STATE["blocked"])}
        payload = dict(record, totals=pi.snapshot(), **extra_state)
        tmp = calls_path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
        tmp.replace(calls_path)

    # 1. 建评测器：查向量后端（建库、建索引在这之前，整段都记作建索引）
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
                                  "mode": self.mode, "backfill": self.backfill, "embedding": status,
                                  "requests_during_init": pi.diff(before, after)})
        save()
        print(f"[ab] 评测器 {Path(str(self.dataset_path)).name}（{self.mode}，--backfill {self.backfill}）："
              f"向量 {status.get('backend')} {status.get('model')}", flush=True)
        if not opts.offline and (status.get("backend") != "remote" or status.get("fallback")):
            raise NotRemote(status)

    runner_mod.BenchmarkRunner.__init__ = init_checked

    # 2. 逐题
    original_run_item = runner_mod.BenchmarkRunner._run_item

    def progress(entry: dict, after: dict) -> None:
        print(f"[ab] {where['label']} {entry['id']}：答对={entry.get('correct')} 路径={entry.get('path')} "
              f"对话 {entry['chat_attempts']}（累计 {after['chat_attempts']}/{opts.chat_cap}）"
              f"Embedding {entry['embedding_attempts']}（累计 {after['embedding_attempts']}/{opts.embed_cap}）"
              f"{entry['wall_s']}s", flush=True)

    def run_item(self, item):
        before = pi.snapshot()
        started = time.time()
        entry = {"batch": where["batch"], "suite": SUITE, "mode": self.mode, "group": where["group"],
                 "backfill": where["backfill"], "round": where["round"], "id": item["id"],
                 "category": item["category"], "calls": []}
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
                             silent=bool(getattr(result, "silent_error", False)),
                             path=getattr(result, "backfill", None), error=result.error)
            save()
            progress(entry, after)

    runner_mod.BenchmarkRunner._run_item = run_item

    def call_ms_median(batch_index: int):
        values = [call["duration_ms"] for entry in record["items"] if entry.get("batch") == batch_index
                  for call in entry.get("calls", []) if call.get("component") != "embedding"
                  and call.get("status") == "ok" and isinstance(call.get("duration_ms"), (int, float))]
        return round(statistics.median(values), 1) if values else None

    def build_runner(stack: ExitStack, setting: str):
        """现建这一批的评测器：离线时是金标轨迹回放，否则是业务库上的真流水线。"""
        if opts.offline:
            from benchmark.golden_pipeline import golden_pipeline_runner

            return stack.enter_context(golden_pipeline_runner(scenario="golden", backfill=setting))
        from benchmark.customer import simple_erp_runner

        return stack.enter_context(simple_erp_runner(
            dataset_path=HARD_CASES_BIZDB, mode=MODE, backfill=setting, prefix="hard-cases-"))

    def run_batch(batch: dict) -> None:
        group, setting, rnd = batch["group"], batch["backfill"], batch["round"]
        label = f"批 {batch['position']:02d}/{len(plan)} {SUITE}-{group}-{setting}-r{rnd}"
        where.update(batch=batch["index"], round=rnd, group=group, backfill=setting, label=label)
        ensure_capture()
        evicted = pi.evict_query_vectors(shared_clients.values())
        before = pi.snapshot()
        started = time.time()
        info = {**batch, "started_at": now(), "cache_reset": evicted}
        record["batches"].append(info)
        save()
        print(f"[ab] {label} 开始；清掉查询向量 {evicted.get('evicted_query_vectors')} 个、"
              f"留下索引向量 {evicted.get('kept_index_vectors')} 个", flush=True)
        name = f"{batch['index']:02d}-{SUITE}-{setting}-r{rnd}.json"
        with ExitStack() as stack:
            constructing = pi.snapshot()
            pi.CONSTRUCTING["on"] = True
            try:
                runner = build_runner(stack, setting)
            finally:
                pi.CONSTRUCTING["on"] = False
            info["requests_during_construct"] = pi.diff(constructing, pi.snapshot())
            save()
            selected = sorted(str(item["id"]) for item in runner.select(ids=list(IDS)))
            if selected != sorted(IDS):
                raise WrongItems(f"{label} 挑出来的题是 {selected}，应该正好是 {sorted(IDS)}")
            report = runner.run(ids=list(IDS))
            case_file = relative_dataset(runner.dataset_path)
            for item in report.items:
                item.case_file = case_file  # 同 `--hard`（benchmark.hard.CombinedRunner）
            payload = report.to_dict()
            incomplete = bool(report.incomplete)
        if opts.offline:
            payload["golden_replay"] = True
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

    print(f"[ab] 开跑：{len(plan)} 批（{' → '.join(f'{g} 第 {r} 轮' for g, r in ORDER)}），"
          f"每批 {'、'.join(IDS)}；上限 对话 {opts.chat_cap}、Embedding {opts.embed_cap}、其他 0"
          f"{'；离线：金标轨迹回放' if opts.offline else ''}", flush=True)
    save()
    code = 0
    try:
        for batch in plan:
            run_batch(batch)
    except Incomplete as exc:
        code = 3
        record["abort"] = f"incomplete: {exc}"
    except NotRemote as exc:
        code = 4
        record["abort"] = f"not_remote: {exc}"
    except pi.BudgetExceeded as exc:
        code = 5
        record["abort"] = f"budget: {exc}"
    except KeyboardInterrupt:
        code = 130
        record["abort"] = "interrupted"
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
          f"Embedding 请求 {totals['embedding_attempts']}（成功 {totals['embedding_ok']}），"
          f"其他 {totals['other_attempts']}", flush=True)
    return code


if __name__ == "__main__":
    sys.exit(main())
