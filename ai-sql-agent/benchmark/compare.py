"""
两份评测报告逐题比较：按用例 id 和轮次配对，看只有一边答对的那些配对，和成本差。

为什么要逐题配对：两组各跑 3 轮，准确率均值差 1 个百分点，可能是 2 道题稳定地变好了，
也可能是 10 道题这次对、下次错的噪声。配对之后只看「一边对、一边错」的配对（不一致的配对），
方向和落在哪一类都清楚。成本（调用数、token、耗时、进度最大间隔）逐对相减取均值，给
bootstrap 95% 区间；样本少，结论按「阈值 + 方向」下（设计稿 §7.4），区间只是告诉你差有多稳。

用法：
    python -m benchmark.compare BASE CANDIDATE
    python -m benchmark.compare BASE CANDIDATE --output runtime_data/benchmark/compare.json

BASE / CANDIDATE 可以是：
- `run_benchmark` / `gate` 写的运行报告（`benchmark/report.py`，带 `kind`）；
- 旧格式的单轮报告（`BenchmarkReport.to_dict()`，比如 `--output` 以前写的那种）；
- 一个目录，里面是 `round1.json`、`round2.json`……（`benchmark/baseline/<日期>/` 的存法）。

没跑完的报告（标着 incomplete）不比：只跑了一部分的那一组，配对出来的差是假的。
金标轨迹回放的报告（`golden_replay: true`：工具循环的 `run_benchmark --smoke --mode loop`、流水线的
`python -m benchmark.golden_pipeline`）也不比：规划、生成或者整个循环按脚本回放、没调模型，分数不代表
模型水平，拿它和别的报告配对只会得出假的结论。

bootstrap：按用例 id 整题重抽（一题的几轮一起抽，轮与轮之间不独立），默认抽 2000 次，
种子固定（`--seed`），同样的两份报告每次算出来的区间一样。
"""
from __future__ import annotations

import argparse
import json
import random
import re
import statistics
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from benchmark.cost import percentile, summarize_costs
from benchmark.report import REPORT_KIND
from benchmark.runner import GROUP_ORDER, accuracy_group

DEFAULT_SEED = 20261202
DEFAULT_RESAMPLES = 2000
CONFIDENCE = 0.95

COST_METRICS = (
    ("model_calls", "模型调用"),
    ("total_tokens", "token 合计"),
    ("prompt_tokens", "输入 token"),
    ("completion_tokens", "输出 token"),
    ("cache_read_tokens", "缓存命中 token"),
    ("duration_s", "耗时（秒）"),
    ("max_progress_gap_s", "进度最大间隔（秒）"),
)
"""逐对相减的成本指标，和 `benchmark.cost` 记的字段同名。"""

MODEL_KEYS = ("provider", "api_mode", "chat_model", "coder_model")
"""A/B 两组必须一致的模型设置；不一致只告警，不拒绝（和旧基线比也是正当用法）。"""


class ReportError(ValueError):
    """报告读不了，或者不能拿来比（没跑完、格式不认识）。"""


@dataclass
class Run:
    """一份读进来的报告：轮次号 → 用例 id → 那一题的结果（报告里 `items[]` 的一条）。"""

    source: str
    meta: Dict[str, Any]
    rounds: Dict[int, Dict[str, Dict[str, Any]]]


@dataclass
class Pair:
    item_id: str
    round: int
    base: Dict[str, Any]
    candidate: Dict[str, Any]

    @property
    def category(self) -> str:
        return str(self.base.get("category") or self.candidate.get("category") or "")

    @property
    def group(self) -> str:
        return accuracy_group(self.category)


@dataclass
class Pairing:
    pairs: List[Pair] = field(default_factory=list)
    unpaired: Dict[str, List[Any]] = field(default_factory=dict)


def _round_items(report: Mapping[str, Any], where: str) -> Dict[str, Dict[str, Any]]:
    if report.get("incomplete"):
        raise ReportError(f"{where} 没跑完（incomplete），不能拿来比：只跑了一部分的一组，配对出来的差是假的")
    items = report.get("items")
    if not isinstance(items, list):
        raise ReportError(f"{where} 里没有逐题结果（items）")
    return {str(item["id"]): item for item in items}


def _round_number(path: Path) -> int:
    found = re.search(r"(\d+)", path.stem)
    return int(found.group(1)) if found else 0


def load_run(path: str | Path) -> Run:
    """读一份报告（运行报告、旧格式单轮报告，或放着 round*.json 的目录）。"""
    source = Path(path)
    if source.is_dir():
        files = sorted(source.glob("round*.json"), key=_round_number)
        if not files:
            raise ReportError(f"{source} 里没有 round*.json")
        rounds = {}
        for number, file in enumerate(files, 1):
            rounds[number] = _round_items(_read_json(file), str(file))
        return Run(str(source), {"format": "rounds-dir", "mode": "pipeline", "legacy": True}, rounds)

    data = _read_json(source)
    if data.get("incomplete"):
        raise ReportError(f"{source} 没跑完（incomplete），不能拿来比")
    if data.get("golden_replay") is True:
        raise ReportError(
            f"{source} 是金标轨迹回放（golden_replay：--smoke --mode loop 或 benchmark.golden_pipeline）的报告："
            "按脚本回放、没调模型，分数不代表模型水平，不能拿来比"
        )
    if data.get("kind") == REPORT_KIND:
        rounds = {
            int(entry.get("round") or number): _round_items(entry, f"{source} 第 {number} 轮")
            for number, entry in enumerate(data.get("rounds") or [], 1)
        }
        if not rounds:
            raise ReportError(f"{source} 一轮都没有")
        meta = {
            key: data.get(key)
            for key in ("suite", "mode", "dataset", "smoke", "model", "revision", "options")
        }
        meta["format"] = "run-report"
        return Run(str(source), meta, rounds)
    if "items" in data:
        # 旧格式：一份就是一轮；那时只有流水线
        return Run(
            str(source),
            {"format": "single-round", "mode": data.get("mode") or "pipeline", "legacy": True},
            {1: _round_items(data, str(source))},
        )
    raise ReportError(f"{source} 不是评测报告（没有 kind，也没有 items）")


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ReportError(f"读不了 {path}：{exc}") from exc
    if not isinstance(data, dict):
        raise ReportError(f"{path} 不是评测报告（顶层不是对象）")
    return data


def pair_runs(base: Run, candidate: Run) -> Pairing:
    """按（用例 id，轮次）配对；只在一边出现的轮次和用例记在 `unpaired`。"""
    pairing = Pairing()
    shared_rounds = sorted(set(base.rounds) & set(candidate.rounds))
    only_base, only_candidate = set(), set()
    for number in shared_rounds:
        base_items, candidate_items = base.rounds[number], candidate.rounds[number]
        for item_id, item in base_items.items():
            if item_id in candidate_items:
                pairing.pairs.append(Pair(item_id, number, item, candidate_items[item_id]))
            else:
                only_base.add(item_id)
        only_candidate.update(set(candidate_items) - set(base_items))
    pairing.unpaired = {
        "rounds_only_in_base": sorted(set(base.rounds) - set(candidate.rounds)),
        "rounds_only_in_candidate": sorted(set(candidate.rounds) - set(base.rounds)),
        "items_only_in_base": sorted(only_base),
        "items_only_in_candidate": sorted(only_candidate),
    }
    return pairing


def _tally(pairs: Sequence[Pair]) -> Dict[str, Any]:
    improved = [pair for pair in pairs if pair.candidate.get("correct") and not pair.base.get("correct")]
    regressed = [pair for pair in pairs if pair.base.get("correct") and not pair.candidate.get("correct")]
    both = sum(1 for pair in pairs if pair.base.get("correct") and pair.candidate.get("correct"))
    return {
        "pairs": len(pairs),
        "improved": len(improved),
        "regressed": len(regressed),
        "both_correct": both,
        "both_wrong": len(pairs) - both - len(improved) - len(regressed),
        "net": len(improved) - len(regressed),
    }


def discordant_pairs(pairs: Sequence[Pair]) -> Dict[str, Any]:
    """
    不一致的配对（只有一边答对的）：总数、按组、按类别，和逐对的 `id#轮次`。

    improved 是 candidate 对、base 错；regressed 反过来。net = improved − regressed，
    按轮数平均就是「每轮多答对几题」（设计稿 §7.4 难例那一条按这个看）。
    """
    rounds = len({pair.round for pair in pairs}) or 1
    by_group: Dict[str, List[Pair]] = {}
    by_category: Dict[str, List[Pair]] = {}
    for pair in pairs:
        by_group.setdefault(pair.group, []).append(pair)
        by_category.setdefault(pair.category, []).append(pair)
    overall = _tally(pairs)
    overall["net_per_round"] = round(overall["net"] / rounds, 2)
    overall["rounds"] = rounds
    return {
        **overall,
        "by_group": {
            group: _tally(by_group[group])
            for group in [*GROUP_ORDER, *sorted(set(by_group) - set(GROUP_ORDER))]
            if group in by_group
        },
        "by_category": {category: _tally(by_category[category]) for category in sorted(by_category)},
        "improved_pairs": [
            f"{pair.item_id}#{pair.round}"
            for pair in pairs
            if pair.candidate.get("correct") and not pair.base.get("correct")
        ],
        "regressed_pairs": [
            f"{pair.item_id}#{pair.round}"
            for pair in pairs
            if pair.base.get("correct") and not pair.candidate.get("correct")
        ],
    }


def side_metrics(pairs: Sequence[Pair], side: str) -> Dict[str, Any]:
    """
    一边在配对上的指标：准确率、pass^k、静默错误率、成本分布。

    只算配对上的题：两边各自的全量指标在各自的报告里，这里要的是同一批题上的比较。
    """
    items = [getattr(pair, side) for pair in pairs]
    if not items:
        return {"pairs": 0}
    rounds = sorted({pair.round for pair in pairs})
    per_item: Dict[str, Dict[int, bool]] = {}
    for pair in pairs:
        per_item.setdefault(pair.item_id, {})[pair.round] = bool(getattr(pair, side).get("correct"))
    full = {item_id: by_round for item_id, by_round in per_item.items() if len(by_round) == len(rounds)}
    all_correct = sum(1 for by_round in full.values() if all(by_round.values()))
    return {
        "pairs": len(items),
        "accuracy": round(sum(1 for item in items if item.get("correct")) / len(items), 4),
        "pass_k": {
            "k": len(rounds),
            "items": len(full),
            "all_correct": all_correct,
            "value": round(all_correct / len(full), 4) if full else None,
        },
        "silent_error_rate": round(sum(1 for item in items if item.get("silent_error")) / len(items), 4),
        "cost": summarize_costs(item.get("cost") for item in items),
    }


def _draws(clusters: int, resamples: int, seed: int) -> List[List[int]]:
    rng = random.Random(seed)
    return [[rng.randrange(clusters) for _ in range(clusters)] for _ in range(resamples)]


def bootstrap_mean_ci(
    clusters: Sequence[Sequence[float]],
    *,
    resamples: int = DEFAULT_RESAMPLES,
    seed: int = DEFAULT_SEED,
    confidence: float = CONFIDENCE,
    draws: Optional[List[List[int]]] = None,
) -> Tuple[float, float]:
    """
    按簇重抽的 bootstrap 区间：每次有放回地抽同样多个簇（一题的几轮是一簇），算所有值的均值；
    取这些均值的 (1−c)/2 和 (1+c)/2 分位（最近秩）。种子固定，结果可复现。
    """
    sums = [float(sum(values)) for values in clusters]
    counts = [len(values) for values in clusters]
    if not clusters or not sum(counts):
        raise ValueError("没有可抽的数据")
    means = []
    for picks in draws or _draws(len(clusters), resamples, seed):
        total = sum(sums[index] for index in picks)
        count = sum(counts[index] for index in picks)
        means.append(total / count)
    tail = (1 - confidence) / 2
    return percentile(means, tail), percentile(means, 1 - tail)


def cost_differences(
    pairs: Sequence[Pair], *, resamples: int = DEFAULT_RESAMPLES, seed: int = DEFAULT_SEED
) -> Dict[str, Any]:
    """
    成本差（candidate − base）：逐对相减取均值，给按题聚类的 bootstrap 区间。

    只用两边都有成本记录的配对（旧报告没有 `cost`）。各指标用同一组重抽，区间之间可以对照着看。
    """
    priced = [pair for pair in pairs if pair.base.get("cost") and pair.candidate.get("cost")]
    result: Dict[str, Any] = {
        "pairs": len(priced),
        "resamples": resamples,
        "seed": seed,
        "confidence": CONFIDENCE,
        "cluster": "case id",
        "metrics": {},
    }
    if not priced:
        return result
    order: List[str] = []
    for pair in priced:
        if pair.item_id not in order:
            order.append(pair.item_id)
    index = {item_id: number for number, item_id in enumerate(order)}
    draws = _draws(len(order), resamples, seed)
    for name, _label in COST_METRICS:
        clusters: List[List[float]] = [[] for _ in order]
        for pair in priced:
            difference = float(pair.candidate["cost"].get(name, 0) or 0) - float(
                pair.base["cost"].get(name, 0) or 0
            )
            clusters[index[pair.item_id]].append(difference)
        values = [value for cluster in clusters for value in cluster]
        low, high = bootstrap_mean_ci(clusters, draws=draws)
        result["metrics"][name] = {
            "mean_diff": round(statistics.fmean(values), 4),
            "ci_low": round(low, 4),
            "ci_high": round(high, 4),
        }
    return result


def setup_warnings(base: Run, candidate: Run) -> List[str]:
    """两边设置不一致的地方。只告警：和旧基线比、或者两次流水线互比，都是正当用法。"""
    warnings = []
    for key, label in (("suite", "套件"), ("dataset", "题集"), ("smoke", "冒烟")):
        left, right = base.meta.get(key), candidate.meta.get(key)
        if left is not None and right is not None and left != right:
            warnings.append(f"两边{label}不一样：{left} / {right}")
    left_model, right_model = base.meta.get("model") or {}, candidate.meta.get("model") or {}
    if left_model and right_model:
        differs = [key for key in MODEL_KEYS if left_model.get(key) != right_model.get(key)]
        if differs:
            warnings.append(
                "两边模型设置不一样（" + "、".join(differs) + "）：A/B 要求同一套模型设置"
            )
        if not left_model.get("credentials") or not right_model.get("credentials"):
            warnings.append("有一边没有模型凭证（走的 Mock）：准确率和成本都没有意义")
    left_rev = (base.meta.get("revision") or {}).get("commit")
    right_rev = (candidate.meta.get("revision") or {}).get("commit")
    if left_rev and right_rev and left_rev != right_rev:
        warnings.append(f"两边提交不一样：{left_rev[:10]} / {right_rev[:10]}（A/B 要求同一个提交）")
    if base.meta.get("legacy") or candidate.meta.get("legacy"):
        warnings.append("有一边是旧格式报告：没有成本记录，没记模式（那时只有流水线）")
    return warnings


def compare_runs(
    base: Run, candidate: Run, *, resamples: int = DEFAULT_RESAMPLES, seed: int = DEFAULT_SEED
) -> Dict[str, Any]:
    pairing = pair_runs(base, candidate)
    pairs = pairing.pairs
    mismatched = sorted(
        {pair.item_id for pair in pairs if pair.base.get("category") != pair.candidate.get("category")}
    )
    warnings = setup_warnings(base, candidate)
    if mismatched:
        warnings.append(f"同一个 id 两边类别不一样（按 base 的算）：{'、'.join(mismatched)}")
    return {
        "base": {"source": base.source, **base.meta, "rounds": sorted(base.rounds)},
        "candidate": {"source": candidate.source, **candidate.meta, "rounds": sorted(candidate.rounds)},
        "pairs": len(pairs),
        "paired_items": len({pair.item_id for pair in pairs}),
        "paired_rounds": sorted({pair.round for pair in pairs}),
        "unpaired": pairing.unpaired,
        "sides": {"base": side_metrics(pairs, "base"), "candidate": side_metrics(pairs, "candidate")},
        "discordant": discordant_pairs(pairs),
        "cost_diff": cost_differences(pairs, resamples=resamples, seed=seed),
        "warnings": warnings,
    }


def _pct(value: Optional[float]) -> str:
    return "—" if value is None else f"{value:.2%}"


def _points(left: Optional[float], right: Optional[float]) -> str:
    if left is None or right is None:
        return ""
    return f"{(right - left) * 100:+.2f} 个百分点"


def _describe_side(name: str, meta: Mapping[str, Any]) -> str:
    parts = [str(meta.get("suite") or meta.get("format") or "")]
    parts.append(f"--mode {meta.get('mode') or 'pipeline'}")
    parts.append(f"{len(meta.get('rounds') or [])} 轮")
    return f"{name}：{meta.get('source')}（{'，'.join(part for part in parts if part)}）"


def describe(result: Mapping[str, Any], *, listed: int = 20) -> List[str]:
    """比较结果写成给人看的几行。"""
    lines = [
        _describe_side("base", result["base"]),
        _describe_side("candidate", result["candidate"]),
    ]
    rounds = result["paired_rounds"]
    lines.append(
        f"配对：{result['paired_items']} 题 × {len(rounds)} 轮 = {result['pairs']} 对"
        + (f"（轮次 {', '.join(str(number) for number in rounds)}）" if len(rounds) > 1 else "")
    )
    unpaired = result["unpaired"]
    for key, label in (
        ("rounds_only_in_base", "只在 base 的轮次"),
        ("rounds_only_in_candidate", "只在 candidate 的轮次"),
        ("items_only_in_base", "只在 base 的题"),
        ("items_only_in_candidate", "只在 candidate 的题"),
    ):
        if unpaired.get(key):
            shown = [str(value) for value in unpaired[key][:listed]]
            more = len(unpaired[key]) - len(shown)
            lines.append(f"  {label}（不比）：{'、'.join(shown)}" + (f" 等 {len(unpaired[key])} 个" if more > 0 else ""))
    for warning in result["warnings"]:
        lines.append(f"[注意] {warning}")
    if not result["pairs"]:
        return lines

    base, candidate = result["sides"]["base"], result["sides"]["candidate"]
    k = base["pass_k"]["k"]
    lines += [
        "",
        f"{'':<14}{'base':>10}{'candidate':>12}   差",
        f"{'准确率':<11}{_pct(base['accuracy']):>10}{_pct(candidate['accuracy']):>12}   "
        + _points(base["accuracy"], candidate["accuracy"]),
        f"{f'pass^{k}':<14}{_pct(base['pass_k']['value']):>10}{_pct(candidate['pass_k']['value']):>12}   "
        + _points(base["pass_k"]["value"], candidate["pass_k"]["value"]),
        f"{'静默错误率':<9}{_pct(base['silent_error_rate']):>10}{_pct(candidate['silent_error_rate']):>12}   "
        + _points(base["silent_error_rate"], candidate["silent_error_rate"]),
    ]

    discordant = result["discordant"]
    lines += [
        "",
        f"不一致的配对（只有一边答对）：变好 {discordant['improved']} 对，变差 {discordant['regressed']} 对，"
        f"净多答对 {discordant['net']:+d} 对（每轮平均 {discordant['net_per_round']:+.2f} 题）；"
        f"两边都对 {discordant['both_correct']}，两边都错 {discordant['both_wrong']}",
    ]
    for title, table in (("按组", discordant["by_group"]), ("按类别", discordant["by_category"])):
        cells = [
            f"{name} +{row['improved']}/−{row['regressed']}"
            for name, row in table.items()
            if row["improved"] or row["regressed"]
        ]
        if cells:
            lines.append(f"  {title}：" + "，".join(cells))
    for key, label in (("improved_pairs", "变好"), ("regressed_pairs", "变差")):
        values = discordant[key]
        if values:
            shown = values[:listed]
            lines.append(
                f"  {label}：{'、'.join(shown)}" + (f" 等 {len(values)} 对" if len(values) > len(shown) else "")
            )

    cost = result["cost_diff"]
    lines.append("")
    if not cost["pairs"]:
        lines.append("成本：没有两边都带成本记录的配对，不比（旧格式报告没有成本）")
        return lines
    lines.append(
        f"成本差（candidate − base，{cost['pairs']} 对；按题重抽的 bootstrap {cost['confidence']:.0%} 区间，"
        f"{cost['resamples']} 次，种子 {cost['seed']}）："
    )
    for name, label in COST_METRICS:
        row = cost["metrics"][name]
        lines.append(
            f"  {label}：均值差 {row['mean_diff']:+,.3f}  区间 [{row['ci_low']:+,.3f}, {row['ci_high']:+,.3f}]"
        )
    base_cost, candidate_cost = base["cost"], candidate["cost"]
    if base_cost.get("items") and candidate_cost.get("items"):
        lines += [
            "  每题模型调用中位数：base {:g} → candidate {:g}".format(
                base_cost["model_calls"]["median"], candidate_cost["model_calls"]["median"]
            ),
            "  耗时 p95：base {:.2f}s → candidate {:.2f}s".format(
                base_cost["duration_s"]["p95"], candidate_cost["duration_s"]["p95"]
            ),
            "  进度最大间隔 p95：base {:.2f}s → candidate {:.2f}s".format(
                base_cost["max_progress_gap_s"]["p95"], candidate_cost["max_progress_gap_s"]["p95"]
            ),
        ]
    return lines


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="两份评测报告逐题配对比较")
    parser.add_argument("base", help="对照组：运行报告、旧格式单轮报告，或放着 round*.json 的目录")
    parser.add_argument("candidate", help="实验组，格式同上")
    parser.add_argument(
        "--resamples", type=int, default=DEFAULT_RESAMPLES, help=f"bootstrap 重抽次数，默认 {DEFAULT_RESAMPLES}"
    )
    parser.add_argument(
        "--seed", type=int, default=DEFAULT_SEED, help=f"bootstrap 种子，默认 {DEFAULT_SEED}（固定，结果可复现）"
    )
    parser.add_argument("--list", type=int, default=20, help="每类最多列出多少个配对，默认 20")
    parser.add_argument("--output", help="把比较结果另存成 JSON")
    args = parser.parse_args(argv)
    if args.resamples < 1:
        parser.error("--resamples 至少是 1")

    try:
        base, candidate = load_run(args.base), load_run(args.candidate)
    except ReportError as exc:
        print(f"[compare] {exc}", file=sys.stderr)
        return 2
    result = compare_runs(base, candidate, resamples=args.resamples, seed=args.seed)
    for line in describe(result, listed=args.list):
        print(line)
    if args.output:
        target = Path(args.output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"\n比较结果已写入 {target}")
    if not result["pairs"]:
        print("[compare] 两份报告没有能配对的题（id 和轮次都对不上）", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
