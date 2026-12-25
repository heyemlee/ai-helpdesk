"""
回复里只登和问题有关的政策：模型点句子，程序把那条政策整条照登，别的只报名字。

政策原文取自生产问答（2026-12-25）：「送货改期要提前多久？」的答案埋在三段、一千四百多字里。
"""
import json
import re
from pathlib import Path

import pytest
from test_ask_marker import PAYLOAD
from test_ask_marker import _request as _ask_request

from app.agents.agent_orchestrator import BaseAgent, OrderAgent, _Trailers
from app.core.answer_policy import AnswerPolicy
from app.core.business_facts import render_draft, verified_cells
from app.core.policy_excerpts import GAP, cited, closures, excerpt, limits, missed, sentences, tag, tagged

DOCS = {d["title"]: d["content"] for d in json.loads(
    (Path(__file__).parents[1] / "data/demo_docs/sample_ca_factory_knowledge.json").read_text(encoding="utf-8"))}
DELIVERY, OUT_OF_STATE, STORAGE = (DOCS[t] for t in ("送货区域与运费标准（2026 版）", "州外发货与长途货运", "完工后暂存与延期收货"))
RULE = "改期须至少提前 48 小时提出，否则收取 95 美元的二次送货费。"
SAID = "送货改期至少要提前 48 小时提出，否则收 95 美元。"


def _of(text, words):
    [found] = [s for s in sentences(text) if words in s]
    return found


# ── 句子和记号 ────────────────────────────────────────────────────────────────

def test_the_model_sees_the_same_text_with_a_tag_on_every_sentence():
    for text in [*DOCS.values(), "First rule. Costs $3.50 per item.\n- Second rule\n", "没有句号"]:
        shown = tagged(text, 600)
        assert re.sub("〔[a-z]{5}〕", "", shown) == text[:600]
        assert len(text) > 600 or shown.count("〔") == len(sentences(text))
    cut = tagged(DELIVERY, 60)
    assert cut.count("〔") == len([s for s in sentences(DELIVERY) if s in DELIVERY[:60]])


def test_tags_tell_every_sentence_apart_and_carry_no_number():
    tags = [tag(s, text) for text in DOCS.values() for s in sentences(text)]
    assert len(set(tags)) == len(tags) > 350       # 「生效日期：2026-01-01。」在每条政策里各有各的记号
    assert all(t.isalpha() and t != "none" for t in tags)
    assert AnswerPolicy().enforce(f"[[cite:{','.join(tags[:40])}]]", []).blocked_count == 0


def test_any_sentence_of_a_policy_cites_it_and_no_other():
    effective = sentences(STORAGE)[1]
    assert effective == "生效日期：2026-01-01。" and effective in sentences(OUT_OF_STATE)
    for sentence in sentences(STORAGE):
        assert cited(STORAGE, {tag(sentence, STORAGE)}) and not cited(OUT_OF_STATE, {tag(sentence, STORAGE)})
    assert not cited(STORAGE, {"zzzzz"}) and not cited("", {"zzzzz"})


def test_an_excerpt_keeps_whom_it_covers_and_shows_what_was_left_out():
    assert excerpt(DELIVERY, {tag(RULE, DELIVERY)}).split("\n") == [
        sentences(DELIVERY)[0], GAP, _of(DELIVERY, "不含搬运上楼"), GAP, RULE, _of(DELIVERY, "必须有年满 18 岁")]
    assert excerpt(DELIVERY, {"zzzz"}) is None and excerpt(DELIVERY, set()) is None
    assert GAP not in excerpt(DELIVERY, {tag(s, DELIVERY) for s in sentences(DELIVERY)})


@pytest.mark.parametrize("text,cited,kept", [
    ("可以退货。但定制柜体不退。运费自付。", "可以退货。", ["可以退货。", "但定制柜体不退。", GAP]),
    ("可以退货。但定制柜体不退。运费自付。", "但定制柜体不退。", ["可以退货。", "但定制柜体不退。", GAP]),
    ("先付定金。免费存放 14 天。超过 14 天每周 40 美元。", "超过 14 天每周 40 美元。",
     [GAP, "免费存放 14 天。", "超过 14 天每周 40 美元。"]),
    ("Returns are accepted. Unless custom made. Unless opened. We ship daily.", "Returns are accepted.",
     ["Returns are accepted.", "Unless custom made.", "Unless opened.", GAP]),
    ("标准送货费 95 美元。以上价格不含税。该费用不退。周末不送。", "标准送货费 95 美元。",
     ["标准送货费 95 美元。", "以上价格不含税。", "该费用不退。", GAP]),
    ("Delivery is $95. This fee does not apply over $5000. We ship daily.", "Delivery is $95.",
     ["Delivery is $95.", "This fee does not apply over $5000.", GAP]),
    ("标准送货费 95 美元。周末送货加收 30 美元。以上价格均不含税。", "标准送货费 95 美元。",
     ["标准送货费 95 美元。", GAP, "以上价格均不含税。"]),
    ("Delivery is $95. Weekends add $30. All the above prices exclude tax.", "Delivery is $95.",
     ["Delivery is $95.", GAP, "All the above prices exclude tax."]),
    ("定制柜体不适用以下改期规则。改期须至少提前 48 小时提出。周末不送。", "改期须至少提前 48 小时提出。",
     ["定制柜体不适用以下改期规则。", "改期须至少提前 48 小时提出。", GAP]),
    ("Custom units are excluded from the following. We ship daily. Give 48 hours.", "Give 48 hours.",
     ["Custom units are excluded from the following.", GAP, "Give 48 hours."]),
    ("5 万美元以下没有折扣。以下情况不能加急：定制色。改期提前 48 小时。", "改期提前 48 小时。", [GAP, "以下情况不能加急：定制色。", "改期提前 48 小时。"]),
    ("We ship daily. Samples cost $5. They are refunded.", "They are refunded.", [GAP, "Samples cost $5.", "They are refunded."]),
])
def test_a_sentence_brings_its_exception_and_what_it_refers_to(text, cited, kept):
    assert excerpt(text, {tag(cited, text)}).split("\n") == kept


@pytest.mark.parametrize("text", [
    "## 定制柜体\n改期须至少提前 7 天提出。\n## 标准柜体\n改期须至少提前 48 小时提出。",
    "**适用范围**：零售订单。\n改期须至少提前 7 天提出。费用自付。",
    "定制柜体\n改期须至少提前 7 天提出。\n\n标准柜体\n改期须至少提前 48 小时提出。",
    "| 柜体 | 期限 |\n| 定制 | 改期须至少提前 7 天提出。 |\n| 标准 | 48 小时 |",
])
def test_a_policy_laid_out_in_lines_is_quoted_whole(text):
    """审查意见（PR #81）：限定写在小标题里，单看句子看不出来。"""
    [cited] = [s for s in sentences(text) if "7 天" in s]
    assert excerpt(text, {tag(cited, text)}) == text
    assert excerpt(text, {"zzzzz"}) is None


def test_the_policies_we_have_are_plain_paragraphs():
    assert not [title for title, text in DOCS.items() if "\n" in text.strip()]      # 不然它们就不会再摘句了


def test_an_excerpt_brings_what_the_policy_rules_out():
    text = DOCS["加急生产（Rush Order）"]
    shown = excerpt(text, {tag(_of(text, "10 个工作日"), text)})
    assert "以下情况不能加急：进阶线和定制线订单" in shown and "必须由工厂书面确认后才成立" in shown
    assert GAP in shown and len(shown) < len(text) * 0.8


def test_excerpts_stay_much_shorter_than_the_policies():
    lengths = [(len(shown), len(text)) for text in DOCS.values() for s in sentences(text)
               if (shown := excerpt(text, {tag(s, text)}))]
    assert sum(a for a, _ in lengths) < 0.4 * sum(b for _, b in lengths)


def test_an_estimate_is_never_quoted_without_saying_it_is_no_quote():
    text = DOCS["价格参考：每延英尺估价"]
    warning = _of(text, "以上数字只用于")
    for sentence in sentences(text)[2:]:
        assert warning in excerpt(text, {tag(sentence, text)})


# ── 标记 ──────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("raw,cites", [
    ("答。\n[[cite:bqktv,mzrwd]]\n[[handoff:no]]", {"bqktv", "mzrwd"}), ("答。\n[[CITE： BQKTV 、 mzrwd]]", {"bqktv", "mzrwd"}),
    ("答。\n[[cite:〔bqktv〕]]", {"bqktv"}), ("答。\n[[cite:bqktv\n", {"bqktv"}), ("答。\n[[cite:none]]", set()),
    ("答。\n[[cite]]", set()), ("答。", None),
])
def test_the_marker_is_read_and_removed(raw, cites):
    trailers = _Trailers()
    assert trailers.strip(raw).strip() == "答。" and trailers.cites == cites


def test_the_prompt_explains_the_marker():
    assert "[[cite:bqktv,mzrwd]]" in OrderAgent(None, "unused")._build_system_prompt()


# ── 发给客户的正文 ────────────────────────────────────────────────────────────

def _refs():
    return [{"doc_id": str(i), "chunk_id": str(i), "title": title, "policy_revision": "v1", "content": text,
             "policy_as_of": "2026-12-25T09:00:00Z", "policy": {
                 "version": "2026", "product": "*", "region": "CA", "audience": "*",
                 "effective_at": "2026-01-01T00:00:00Z", "expires_at": "2027-01-01T00:00:00Z"}}
            for i, (title, text) in enumerate((("州外", OUT_OF_STATE), ("运费", DELIVERY), ("暂存", STORAGE)))]


async def _shown(marker, said=SAID, *, business=False, language="zh", asked="送货能改期吗？"):
    req = _ask_request(language, business=business)
    req.message = asked
    req.fact_evidence["knowledge"] = {"attempted": True, "sources": _refs(), "lookup_status": "found"}
    req.reference_times, req.customer_said = {}, []
    trailers = _Trailers()
    trailers.strip(marker)
    text = await BaseAgent(None, "unused")._factual_text(req, said, trailers)
    assert [r["content"] for r in req.fact_evidence["knowledge"]["sources"]] == [OUT_OF_STATE, DELIVERY, STORAGE]
    assert not any("quoted" in r for r in req.fact_evidence["knowledge"]["sources"])   # 依据卡片仍是全文
    return text


async def test_only_the_cited_policy_is_shown_whole_and_under_its_own_number():
    text = await _shown(f"[[cite:{tag(RULE, DELIVERY)}]]")
    heading, first = text.split("\n")[:2]
    assert heading.startswith("政策摘录 [P2]：运费（版本 2026；") and "只列相关条款" not in text
    assert first == f"> {DELIVERY}"
    assert "另外查到、这里没有摘录的政策：[P1] 州外；[P3] 暂存。" in text      # 省掉的要让客户知道有这回事
    assert text.count("政策摘录") == 1 and "尾板" not in text and "保修期" not in text
    assert len(text) < 0.5 * len(await _shown(""))
    english = await _shown(f"[[cite:{tag(RULE, DELIVERY)}]]", language="en")
    assert english.startswith("Policy excerpt [P2]: 运费 (version 2026; ") and "relevant sentences only" not in english
    assert "Also found but not quoted here: [P1] 州外; [P3] 暂存." in english


async def test_nothing_the_cited_policy_says_is_lost():
    """
    真实模型验证（2026-12-25）：「门板保修几年？」只点了年限那句，「以下不在保修范围」没登出来。
    """
    warranty = "柜体和门板质保 5 年，自安装验收签字之日起算。以下不在保修范围：客户自行拆改柜体。保修仅限原始购买人。"
    req = _ask_request("zh", business=False)
    req.message, req.reference_times, req.customer_said = "门板保修几年？", {}, []
    policies = [*DOCS.values(), warranty]
    for text in policies:
        refs = [{"title": "甲", "content": text}, {"title": "乙", "content": "周末不送货。"}]
        for sentence in sentences(text):
            shown = BaseAgent(None, "unused")._relevant_policies(req, "好。", refs, {"attempted": False}, {tag(sentence, text)})
            assert shown[0] == refs[0] and shown[1]["quoted"] == ""


async def test_the_other_passages_found_of_a_cited_policy_are_shown_too():
    """长的政策分几段存：例外在第二段时，不能只说「另外查到」同一条政策。"""
    refs = [{"doc_id": "a", "title": "保修", "content": "门板质保 5 年。"}, {"doc_id": "b", "title": "清洁", "content": "用软布擦拭。"},
            {"doc_id": "a", "title": "保修", "content": "以下不在保修范围：自行拆改。"}]
    req = _ask_request("zh", business=False)
    req.message, req.reference_times, req.customer_said = "门板保修几年？", {}, []
    cites = {tag(refs[0]["content"], refs[0]["content"])}
    shown = BaseAgent(None, "unused")._relevant_policies(req, "5 年。", refs, {"attempted": False}, cites)
    assert shown == [refs[0], {**refs[1], "quoted": ""}, refs[2]]


async def test_citing_only_whom_a_policy_covers_still_points_at_that_policy():
    """真实模型验证（2026-12-25）：「哪天能送到？」只点了「适用范围」那句，又退回三段全文。"""
    scope = sentences(DELIVERY)[0]
    assert await _shown(f"[[cite:{tag(scope, DELIVERY)}]]") == await _shown(f"[[cite:{tag(RULE, DELIVERY)}]]")


def test_an_excerpt_carries_the_same_version_scope_and_dates_as_the_full_text():
    """审查意见（PR #81）：只列相关句子时，版本、适用范围、生效和失效时间也不能少。"""
    for language in ("zh", "en"):
        [ref] = [r for r in _refs() if r["content"] == DELIVERY]
        full, part = (render_draft([r], {}, language=language) for r in (ref, {**ref, "quoted": excerpt(DELIVERY, {tag(RULE, DELIVERY)})}))
        heading, _, *rest = full.split("\n")
        assert part.startswith(heading) and part.split("\n")[0] != heading and GAP in part
        dates = {line for line in rest if line.startswith(("生效时点", "Effective:"))}
        assert len(dates) == 1 and dates < set(part.split("\n"))


@pytest.mark.parametrize("marker", ["", "[[cite:none]]", "[[cite:zzzz]]", "[[cite:RULE 48]]"])
async def test_the_full_text_is_shown_when_the_marker_is_no_help(marker):
    assert await _shown(marker) == render_draft(_refs(), {}, language="zh", knowledge_state={"attempted": True})


async def test_saying_no_policy_helps_hides_none_even_with_verified_records():
    """
    审查意见（PR #81）：「能改送货日期吗？要收费吗？」查到了订单，模型写 none 又没提数字，
    客户就看不到提前多久、收多少钱。
    """
    cells, _ = verified_cells(PAYLOAD)
    assert cells
    text = await _shown("[[cite:none]]", "可以改期。", business=True)
    assert text.count("政策摘录") == 3 and RULE in text and "只列相关条款" not in text
    picked = await _shown(f"[[cite:{tag(RULE, DELIVERY)}]]", "可以改期。", business=True)
    assert picked.count("政策摘录") == 1 and RULE in picked


async def test_a_citation_that_misses_the_fee_the_customer_asked_about_is_not_enough():
    """审查意见（PR #81）：问收不收费，模型点的政策里没有费用，回答里又没有数字。"""
    plain, fee = "周末不送货。", "改期收取 95 美元。"
    refs = [{"title": t, "content": c} for t, c in (("时间窗", plain), ("改期", fee), ("清洁", "用软布擦拭。"))]
    req = _ask_request("zh", business=False)
    req.reference_times, req.customer_said = {}, []

    def quoted(question, cites):
        req.message = question
        return [r.get("quoted", r["content"]) for r in BaseAgent(None, "unused")._relevant_policies(req, "可以。", refs, {"attempted": False}, cites)]
    assert quoted("能换一天吗？要收费吗？", {tag(plain, plain)}) == [plain, fee, ""]
    assert quoted("周末送吗？", {tag(plain, plain)}) == [plain, "", ""]
    assert quoted("要收费吗？", {tag(fee, fee)}) == ["", fee, ""]


async def test_a_lead_time_comes_with_the_shutdown_from_another_policy():
    """审查意见（PR #81）：年终停工期里问生产多久，模型只点了周期那句，停工政策不能只剩一个名字。"""
    holidays, lead_time = DOCS["节假日与工厂停工安排"], DOCS["加急生产（Rush Order）"]
    req = _ask_request("zh", business=False)
    refs = [{"title": "加急", "content": lead_time}, {"title": "停工", "content": holidays}, {"title": "暂存", "content": STORAGE}]
    req.reference_times, req.customer_said = {}, []
    cites = {tag(_of(lead_time, "10 个工作日"), lead_time)}

    def quoted(question):
        req.message = question
        shown = BaseAgent(None, "unused")._relevant_policies(req, "大约两周。", refs, {"attempted": False}, cites)
        return [ref.get("quoted", ref["content"]) for ref in shown]
    for question in ("加急生产要多久？", "加急的话什么时候能好？", "When would a rush order be ready?"):
        _, closed, storage = quoted(question)
        assert "12 月 24 日到次年 1 月 1 日为年终停工期" in closed and GAP in closed and storage == "", question
    assert quoted("加急需要什么材料？")[1:] == ["", ""]


async def test_a_ban_in_the_policy_asked_about_is_shown_even_when_another_was_cited():
    """审查意见（PR #81）：问定制线能不能加急，模型只点了交期那条。"""
    rush, lead_time = DOCS["加急生产（Rush Order）"], DOCS["订单状态说明与进度通知"]
    req = _ask_request("zh", business=False)
    refs = [{"title": t, "content": c} for t, c in (("订单状态说明与进度通知", lead_time), ("加急生产（Rush Order）", rush), ("完工后暂存与延期收货", STORAGE))]
    req.reference_times, req.customer_said = {}, []
    cites = {tag(_of(lead_time, "工厂已确认的计划日期"), lead_time)}
    for question in ("定制线能加急吗？", "Can custom cabinets be a rush order?"):
        req.message = question
        shown = BaseAgent(None, "unused")._relevant_policies(req, "可以。", refs, {"attempted": False}, cites)
        assert "以下情况不能加急：进阶线和定制线订单" in shown[1]["quoted"] and shown[2]["quoted"] == "", question


def test_only_a_policy_about_the_question_adds_its_limits():
    rush = DOCS["加急生产（Rush Order）"]
    assert limits("能加急吗？", "加急生产（Rush Order）", rush) and not limits("送货改期要提前多久？", "加急生产（Rush Order）", rush)
    about = {q: {t for t, c in DOCS.items() if limits(q, t, c)}
             for q in ("我的订单到哪了？", "送货改期要提前多久？", "能去工厂自提吗？")}
    assert about["我的订单到哪了？"] == set()
    assert about["送货改期要提前多久？"] <= {"送货区域与运费标准（2026 版）", "送货费标准（2025 版，已废止）"}
    assert about["能去工厂自提吗？"] == {"工厂自提（Will-Call）须知"}


def test_only_closures_of_the_factory_count():
    found = {title: n for title, text in DOCS.items() if (n := len(closures("多久？", text)))}
    assert found == {"节假日与工厂停工安排": 4, "展厅参观与预约": 1, "客服服务时间与联系方式": 1}


@pytest.mark.parametrize("asked,quoted,full", [
    ("改期要收费吗？", ["", "", "送货当天有时间窗。"], {0}), ("Is there a fee?", ["", "", "送货当天有时间窗。"], {0}),
    ("改期要提前多久？", ["", "", "收取 95 美元。"], {0, 1}), ("How early must I ask?", ["", "", "收取 95 美元。"], {0, 1}),
    ("能免费放多久？", ["", "", "免费存放 14 天。"], set()), ("扣多少？", ["", "", "扣除 15%。"], set()),
    ("保修几年？", ["", "", "2026 年起执行。"], {0, 1}),
    ("订单哪天能送到？", ["", "", "没有确认的日期不承诺。"], set()), ("周末能自提吗？", ["", "", "周末不办理。"], set()),
])
def test_what_was_asked_is_checked_against_what_is_quoted(asked, quoted, full):
    texts = ["改期提前 48 小时，否则收取 95 美元。", "台面保修 3 年，2026 年起执行。", quoted[2]]
    assert missed(asked, texts, quoted) == full


def test_nothing_is_added_when_no_policy_states_it():
    assert missed("要收费吗？多久？", ["周末不办理自提。"], ["周末不办理自提。"]) == set()
    assert missed("要收费吗？", ["周末不办理。", "收取 95 美元。"], ["周末不办理。", ""]) == {1}


async def test_a_policy_the_answer_rests_on_is_shown_even_when_it_was_not_cited():
    """模型说了 48 小时却点了别的政策：那段也照登全文。"""
    other = _of(STORAGE, "免费存放 14 天")
    text = await _shown(f"[[cite:{tag(other, STORAGE)}]]")
    assert DELIVERY in text and STORAGE in text and text.count("政策摘录") == 2 and "尾板" not in text


def test_drafts_without_a_selection_are_unchanged():
    whole = render_draft(_refs(), {}, language="zh")
    assert whole.count("政策摘录") == 3 and whole.count("生效时点") == 3 and "没有摘录" not in whole
