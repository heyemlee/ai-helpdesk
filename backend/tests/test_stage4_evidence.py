"""Negative controls exercise the production cell verifier and deterministic renderer."""
import copy
import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest

from app.core.business_facts import COUNT_LEGEND, render_cells, render_draft, verified_cells
from app.core.evidence import assess, normalize_delegation_result


def evidence_payload(rows=None, *, units=None, as_of=None, observed_at=None):
    clock = datetime.now(UTC).isoformat()
    rows = rows or [{"order_ref": "SO-Ab", "model": "Cab-A", "amount": 150, "status": "shipped"}]
    step = dict(database="erp_db", final_sql="SELECT * FROM orders", success=True, truncated=False,
                row_count=len(rows), rows=rows, as_of=as_of or clock, as_of_source="snapshot" if as_of else "query_time",
                source_records=[], column_units=units if units is not None else {"amount": "USD"})
    qh = hashlib.sha256(step["final_sql"].encode()).hexdigest()
    cells = []
    for ri, row in enumerate(rows):
        for field, value in row.items():
            identity = [step['database'], qh, step['as_of'], 0, ri, field, value]
            cells.append(dict(evidence_id="ev_"+hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest(),
                              entity={"kind": "query_row", "query_hash": qh, "row_index": ri}, field=field, value=value,
                              unit=step["column_units"].get(field), as_of=step["as_of"], as_of_source=step["as_of_source"],
                              database=step["database"], step_index=0, row_index=ri, query_hash=qh, source_records=[], issues=[]))
    return dict(queried_database=True, has_risk=False, degraded=False, execution_status="success", route="database_query",
                trace_id="test-trace", steps=[step], evidence=cells, observed_at=observed_at or clock,
                answer="正确金额 $150，另外赔偿 $5000，仅供参考。")


def test_answer_prose_never_becomes_evidence_and_every_entity_is_preserved():
    payload = evidence_payload()
    cells, issues = verified_cells(payload)
    assert cells and not issues
    text = render_draft([], {"attempted": True, "evidence": cells})
    assert "150" in text and "5000" not in text and 'Cab-A' in text and 'SO-Ab' in text
    assert normalize_delegation_result(payload)["evidence"] == payload["evidence"]


@pytest.mark.parametrize("change", [
    lambda d: d.pop("execution_status"),
    lambda d: d["steps"][0].update(success=False),
    lambda d: d["steps"][0].update(error="failed"),
    lambda d: d["steps"][0].update(row_count=88),
    lambda d: d["steps"][0].update(rows=[None]),
    lambda d: d["evidence"][0].update(field=[]),
    lambda d: d["evidence"][0].update(field={}),
    lambda d: d["evidence"][0].update(step_index=-1),
    lambda d: d["evidence"][0].update(value="another-order"),
    lambda d: d["evidence"].append(copy.deepcopy(d["evidence"][0])),
    lambda d: d["evidence"].pop(),
    lambda d: d.update(evidence=[None]),
    lambda d: d.update(result_truncated=True),
    lambda d: d["steps"][0].update(truncated=True),
])
def test_malformed_conflicting_or_incomplete_payload_cannot_confirm(change):
    payload = evidence_payload()
    change(payload)
    cells, issues = verified_cells(payload)
    assert not cells and issues


def test_observation_expiry_is_separate_from_historical_snapshot():
    historical = evidence_payload(as_of="2020-01-01T00:00:00Z")
    assert verified_cells(historical)[0]
    historical["observed_at"] = (datetime.now(UTC) - timedelta(seconds=301)).isoformat()
    cells, issues = verified_cells(historical)
    assert not cells and "missing_or_stale_time" in issues


def test_unit_and_trace_gaps_are_not_filled_from_global_currency():
    payload = evidence_payload(units={})
    payload["currency"] = "USD"
    cells, issues = verified_cells(payload)
    assert "missing_unit" in issues and not any(c["field"] == "amount" for c in cells)
    payload.pop("trace_id")
    assert not verified_cells(payload)[0]


COUNT_ROWS = [{"order_status": "已交付", "order_count": 129}, {"order_status": "已取消", "order_count": 7}]


def test_a_count_with_the_count_unit_is_a_verified_fact_marked_as_a_count():
    """Contract §4.6.5 v1.16: COUNT columns carry `count` and pass the unit rule.
    The staff draft marks them in words, "129（计数）", never "129 count" or a bare 129."""
    cells, issues = verified_cells(evidence_payload(COUNT_ROWS, units={"order_count": "count"}))
    assert not issues
    assert {c["value"]: c["unit"] for c in cells if c["field"] == "order_count"} == {129: "count", 7: "count"}
    zh = render_draft([], {"attempted": True, "evidence": cells}).splitlines()
    assert "- order count: 129（计数）" in zh and "- order count: 7（计数）" in zh
    assert COUNT_LEGEND not in zh and not any(line.endswith(" count") for line in zh)
    en = render_draft([], {"attempted": True, "evidence": cells}, language="en").splitlines()
    assert "- order count: 129 (count)" in en


# The field name is the SQL alias: a count under a quantity-like name must not read as pieces.
ALIASED_COUNT = [{"order_no": "SO-1", "total_quantity": 3}]


def test_a_count_named_like_a_quantity_is_still_marked_as_a_count_in_the_draft():
    cells, issues = verified_cells(evidence_payload(ALIASED_COUNT, units={"total_quantity": "count"}))
    assert not issues
    assert "- total quantity: 3（计数）" in render_draft([], {"attempted": True, "evidence": cells}).splitlines()


@pytest.mark.parametrize("alias,business_label", [
    ("delivered_qty", "送达数量"), ("total_amount", "总金额"), ("quantity", "数量"),
])
def test_a_count_never_borrows_a_business_label_from_its_alias(alias, business_label):
    """`COUNT(*) AS delivered_qty` is the number of matching rows, not goods delivered. Before v1.16
    the cell was rejected as missing_unit; now it is verified, so it must not be shown as
    "送达数量: 3" in the reply or in what the model reads."""
    cells, issues = verified_cells(evidence_payload([{"order_no": "SO-1", alias: 3}], units={alias: "count"}))
    assert not issues
    shown = alias.replace("_", " ")
    for language, mark in (("zh", "（计数）"), ("en", " (count)")):
        draft = render_draft([], {"attempted": True, "evidence": cells}, language=language).splitlines()
        assert f"- {shown}: 3{mark}" in draft
    model = render_cells(cells, model_context=True).splitlines()
    assert f"- {shown}: 3 count" in model and model[-1] == COUNT_LEGEND
    for text in (render_draft([], {"attempted": True, "evidence": cells}), "\n".join(model)):
        assert f"{business_label}: 3" not in text


def test_what_the_model_reads_keeps_the_count_unit_and_says_what_it_means():
    cells, issues = verified_cells(evidence_payload(ALIASED_COUNT, units={"total_quantity": "count"}))
    assert not issues
    lines = render_cells(cells, model_context=True).splitlines()
    assert "- total quantity: 3 count" in lines
    assert lines[-1] == COUNT_LEGEND and "不是货物件数" in COUNT_LEGEND and "不是金额" in COUNT_LEGEND


def test_the_model_receipt_has_no_count_legend_without_counts():
    cells, _ = verified_cells(evidence_payload())
    text = render_cells(cells, model_context=True)
    assert "150 USD" in text and COUNT_LEGEND not in text


def test_the_answer_guard_grounding_keeps_the_count_unit():
    from app.tools.turn_tools import business_grounding

    cells, _ = verified_cells(evidence_payload(COUNT_ROWS, units={"order_count": "count"}))
    grounding = business_grounding("", {"evidence": cells}).splitlines()
    assert "- order count: 129 count" in grounding


@pytest.mark.parametrize("found,zh,en", [
    (0, "没有找到符合这次查询条件的记录", "no record matches this query"),
    (1, "有符合这次查询条件的记录", "at least one record matches this query"),
    (False, "没有找到符合这次查询条件的记录", "no record matches this query"),
    (True, "有符合这次查询条件的记录", "at least one record matches this query"),
])
def test_an_exists_result_is_a_fact_told_in_words(found, zh, en):
    """Contract §4.6.5 v1.17. `EXISTS(...) AS order_exists` is 0/1 in SQLite and a boolean in
    PostgreSQL. It used to fail as missing_unit, so "is this order in the system" went to a person."""
    cells, issues = verified_cells(evidence_payload([{"order_exists": found}], units={"order_exists": "exists"}))
    assert not issues
    assert f"- order exists: {zh}" in render_draft([], {"attempted": True, "evidence": cells}).splitlines()
    assert f"- order exists: {en}" in render_draft([], {"attempted": True, "evidence": cells}, language="en").splitlines()
    assert f"- order exists: {zh}" in render_cells(cells, model_context=True).splitlines()


@pytest.mark.parametrize("value", [2, -1, "1", 0.5])
def test_an_exists_value_that_is_not_yes_or_no_is_rejected(value):
    cells, issues = verified_cells(evidence_payload([{"order_exists": value}], units={"order_exists": "exists"}))
    assert not cells and "invalid_evidence" in issues


def test_an_exists_result_without_its_unit_is_still_not_a_fact():
    _, issues = verified_cells(evidence_payload([{"order_exists": 0}], units={}))
    assert "missing_unit" in issues


def test_a_count_without_its_unit_is_still_not_a_fact():
    cells, issues = verified_cells(evidence_payload(COUNT_ROWS, units={}))
    assert "missing_unit" in issues and not any(c["field"] == "order_count" for c in cells)


def test_other_units_still_follow_the_value():
    cells, _ = verified_cells(evidence_payload())
    assert any(line.endswith(": 150 USD") for line in render_cells(cells).splitlines())


def test_a_count_does_not_stand_in_for_a_goods_quantity():
    from app.core.request_plan import _typed

    quantity = {"type": "number", "unit": "pcs"}
    assert not _typed("ordered_quantity", {"value": 129, "unit": "count"}, quantity)
    assert _typed("ordered_quantity", {"value": 129, "unit": "pcs"}, quantity)


def test_same_entity_conflicting_statuses_do_not_become_two_confirmations():
    d = evidence_payload([{"order_ref": "A", "model": "X", "status": "paid"},
                          {"order_ref": "A", "model": "X", "status": "unpaid"}])
    assert verified_cells(d) == ([], ["conflicting_records"])


def test_case_sensitive_models_are_different_entities():
    d = evidence_payload([{"order_ref": "A", "model": "X", "status": "paid"},
                          {"order_ref": "A", "model": "x", "status": "unpaid"}])
    assert verified_cells(d)[0]


def test_explicit_status_cannot_hide_failed_step():
    d = evidence_payload()
    d["steps"][0]["success"] = False
    assert not assess(d).usable_as_source


def test_bilingual_short_references_and_markdown_values_are_literal():
    d = evidence_payload([{"order_ref": "SO-Ab", "model": "![x](https://outside.example/x)",
                           "amount": 150, "status": "[shipped](https://outside.example/fake)"}])
    cells, issues = verified_cells(d)
    assert cells and not issues
    en = render_draft([], {"attempted": True, "evidence": cells}, language="en")
    zh = render_draft([], {"attempted": True, "evidence": cells}, language="zh")
    assert "Order SO-Ab" in en and "Amount: 150 USD" in en and "Data as of" in en
    assert "订单 SO-Ab" in zh and "金额: 150 USD" in zh
    assert "[1]" in en and "ev_" not in en and "query_hash" not in en
    assert r"\!\[x\]" in en and r"\[shipped\]" in en
    assert cells[1]["value"] == d["steps"][0]["rows"][0]["model"]


def test_image_short_references_exclude_employee_and_stale_facts():
    clock = datetime.now(UTC).isoformat()
    facts = {"order_ref": {"source": "employee_material", "value": "claimed"},
             "status": {"source": "verified_image", "db_value": "old", "business_source": {"observed_at":"2020-01-01T00:00:00Z"}},
             "model": {"source": "verified_image", "db_value": "Cab-A", "business_source": {"observed_at":clock, "as_of":clock}}}
    text = render_draft([], {}, facts, language="en")
    assert "[I1]" in text and "Cab-A" in text and "[I2]" not in text and "claimed" not in text and "old" not in text


async def test_tool_selected_facts_replace_prefetch_card_and_deduplicate_policy_refs():
    from types import SimpleNamespace as NS
    from unittest.mock import AsyncMock

    from app.agents.agent_orchestrator import BaseAgent
    from app.core.business_facts import collect_evidence

    raw = evidence_payload()
    cells, issues = verified_cells(raw)
    business = {'attempted': True, 'evidence': cells, 'evidence_issues': issues, 'evidence_payload': raw}
    ref = {'doc_id': 'doc', 'chunk_id': 'chunk', 'policy_revision': 'v1', 'content': 'Shipping fee $150.'}
    evidence = {'knowledge': {'attempted': True, 'sources': [ref]}, 'business_data': {'attempted': False}}
    trajectory = [{'tool': 'knowledge_search', 'trace': {'sources': [ref]}}, {'tool': 'order_data_query', 'trace': business}]
    req = NS(fact_evidence=evidence, turn=NS(trajectory=trajectory), response_language='en', message='Order status', policy_ref_validator=AsyncMock(return_value=True))
    rendered = await BaseAgent(None, 'unused')._factual_text(req, 'Other compensation $5000, subject to review.')
    assert '150' in rendered and '5000' not in rendered
    assert req.fact_evidence['business_data']['evidence'] == cells
    assert req.fact_evidence['knowledge']['sources'] == [ref]
    assert collect_evidence(req.fact_evidence, trajectory) == req.fact_evidence


@pytest.mark.parametrize('earlier', ['evidence', 'failed'])
def test_a_later_delegation_that_did_not_query_never_replaces_an_earlier_one(earlier):
    from app.core.business_facts import collect_evidence

    raw = evidence_payload()
    cells, issues = verified_cells(raw)
    first = ({'attempted': True, 'outcome': 'evidence', 'evidence': cells, 'evidence_issues': issues, 'evidence_payload': raw}
             if earlier == 'evidence' else {'attempted': True, 'outcome': 'failed', 'evidence_issues': ['failed']})
    declined = {'enabled': True, 'attempted': True, 'outcome': 'not_applicable'}
    trajectory = [{'actor': 'rule', 'tool': 'order_data_query', 'trace': first},
                  {'actor': 'model', 'tool': 'order_data_query', 'trace': declined}]
    assert collect_evidence({'business_data': first}, trajectory)['business_data'] == first
    # Without an earlier delegation in the turn, the declined one is still what the turn records.
    skipped = {'enabled': True, 'attempted': False, 'outcome': 'skipped'}
    assert collect_evidence({'business_data': skipped}, trajectory[1:])['business_data'] == declined


@pytest.mark.parametrize('outcome', ['unverified', 'failed', 'unavailable', 'error'])
def test_a_later_unusable_lookup_keeps_the_records_already_verified(outcome):
    """查到「封边」之后模型又查一次，那次没过核验：客户以前连「封边」也看不到了。"""
    from app.core.business_facts import collect_evidence

    raw = evidence_payload()
    cells, issues = verified_cells(raw)
    first = {'attempted': True, 'outcome': 'evidence', 'evidence': cells, 'evidence_issues': issues, 'evidence_payload': raw}
    later = {'attempted': True, 'outcome': outcome, 'evidence': [], 'evidence_issues': ['has_risk=true']}
    rule, follow = ({'tool': 'order_data_query', 'trace': t} for t in (first, later))
    kept = collect_evidence({'business_data': first}, [rule, follow])
    assert kept['business_data'] == {**first, 'followup_unverified': True}
    assert collect_evidence(kept, [rule, follow]) == kept
    draft = render_draft([], kept['business_data'])
    assert render_draft([], first).split('\n\n')[0] in draft and '以上记录没有覆盖所问的全部内容。' in draft
    # 之前没有核验过的记录，或者新结果说明记录互相矛盾：照旧以后一次为准
    assert collect_evidence({'business_data': later}, [follow])['business_data'] == later
    clash = {**later, 'evidence_issues': ['conflicting_records']}
    assert collect_evidence({'business_data': first}, [rule, {**follow, 'trace': clash}])['business_data'] == clash
    # 后一次查到了，就用后一次的
    assert collect_evidence({'business_data': later}, [follow, rule])['business_data'] == first


def order_lookup(row, *, units=None):
    """One verified lookup of a turn, with the SQL that names its columns."""
    raw = evidence_payload([row], units=units or {})
    step = raw['steps'][0]
    step['final_sql'] = f"SELECT {', '.join(row)} FROM orders"
    qh = hashlib.sha256(step['final_sql'].encode()).hexdigest()
    for cell in raw['evidence']:
        identity = [step['database'], qh, step['as_of'], 0, 0, cell['field'], cell['value']]
        cell.update(query_hash=qh, entity={**cell['entity'], 'query_hash': qh},
                    evidence_id='ev_' + hashlib.sha256(json.dumps(identity, ensure_ascii=False, sort_keys=True).encode()).hexdigest())
    cells, issues = verified_cells(raw)
    return {'attempted': True, 'outcome': 'evidence', 'evidence': cells, 'evidence_issues': issues, 'evidence_payload': raw}


def collected(*traces):
    from app.core.business_facts import collect_evidence

    trajectory = [{'tool': 'order_data_query', 'trace': t} for t in traces]
    first = collect_evidence({'business_data': traces[0]}, trajectory)
    # The orchestrator stores the result and collects again from the same trajectory.
    assert collect_evidence(first, trajectory) == first
    return first['business_data']


METHOD = {'order_no': 'SO-1', 'delivery_method': '自送'}
SIGNED = {'order_no': 'SO-1', 'signed_date': '2026-12-20', 'address': 'Austin, TX'}


def test_two_verified_lookups_of_a_turn_are_both_shown():
    """先查到「自送」，模型再查签收日期：客户两样都要看到，以前只剩后一次的。"""
    from app.core.business_facts import lookups_hold
    from app.tools.turn_tools import business_grounding

    first, later = order_lookup(METHOD), order_lookup(SIGNED)
    kept = collected(first, later)
    assert kept == {**later, 'earlier_lookups': [first]} and lookups_hold(kept)
    draft = render_draft([], kept)
    for text in (draft, business_grounding('', kept)):
        assert all(value in text for value in ('自送', '2026-12-20', 'Austin, TX'))
    # 两次查询都是第一步第一行，编号不能并成一条
    assert draft.index('2026-12-20') < draft.index('[2]') < draft.index('自送')


def test_a_value_both_lookups_returned_is_shown_once():
    kept = collected(order_lookup({**METHOD, 'order_status': '已签收'}), order_lookup({**SIGNED, 'order_status': '已签收'}))
    draft = render_draft([], kept)
    assert draft.count('已签收') == 1 and '自送' in draft


def test_a_lookup_that_adds_nothing_is_not_kept():
    later = order_lookup({**METHOD, **SIGNED})
    assert collected(order_lookup(METHOD), later) == later
    assert collected(later, later) == later


@pytest.mark.parametrize('extra', [{}, {'id': 7}])
def test_lookups_that_contradict_each_other_leave_only_the_later_one(extra):
    """同一张订单的同一列给出两个值：不能都当真，用后一次查到的。标识列不一样多也认得出来。"""
    later = order_lookup({**SIGNED, 'delivery_method': '自提', **extra})
    assert collected(order_lookup(METHOD), later) == later


def test_lookups_of_different_orders_are_both_kept():
    other = order_lookup({'order_no': 'SO-2', 'delivery_method': '自提'})
    draft = render_draft([], collected(order_lookup(METHOD), other))
    assert 'SO-1' in draft and '自送' in draft and 'SO-2' in draft and '自提' in draft


def test_a_bare_total_is_still_replaced_by_the_later_lookup():
    total = order_lookup({'order_count': 5}, units={'order_count': 'count'})
    later = order_lookup({'delayed_count': 2}, units={'delayed_count': 'count'})
    assert total['evidence'] and collected(total, later) == later


def test_three_lookups_and_an_unusable_last_one_keep_every_record():
    first, second = order_lookup(METHOD), order_lookup(SIGNED)
    third = order_lookup({'order_no': 'SO-1', 'order_status': '已签收'})
    assert collected(first, second, third)['earlier_lookups'] == [second, first]
    failed = {'attempted': True, 'outcome': 'failed', 'evidence': [], 'evidence_issues': ['failed']}
    kept = collected(first, second, third, failed)
    draft = render_draft([], kept)
    assert kept['followup_unverified'] and all(v in draft for v in ('自送', '2026-12-20', '已签收'))


@pytest.mark.parametrize('last', [SIGNED, {**METHOD, **SIGNED}, {**SIGNED, 'delivery_method': '自提'}])
def test_a_failed_follow_up_is_not_forgotten_after_a_later_lookup_succeeds(last):
    """查到 → 失败 → 又查到：最后一次问的是不是失败的那件事，没有依据能判断，照旧说明没覆盖全。"""
    from app.core.business_facts import falls_short

    failed = {'attempted': True, 'outcome': 'failed', 'evidence': [], 'evidence_issues': ['failed']}
    kept = collected(order_lookup(METHOD), failed, order_lookup(last))
    assert falls_short(kept) and '以上记录没有覆盖所问的全部内容。' in render_draft([], kept)
    assert '2026-12-20' in render_draft([], kept)


async def test_an_earlier_lookup_that_expired_is_dropped_before_the_reply():
    from types import SimpleNamespace as NS

    from app.agents.agent_orchestrator import BaseAgent
    from app.core.business_facts import lookups_hold

    first, later = order_lookup(METHOD), order_lookup(SIGNED)
    first['evidence_payload']['observed_at'] = '2020-01-01T00:00:00+00:00'
    assert not lookups_hold({**later, 'earlier_lookups': [first]})
    req = NS(fact_evidence={'business_data': first}, response_language='zh', message='收货方式', policy_ref_validator=None,
             turn=NS(trajectory=[{'tool': 'order_data_query', 'trace': t} for t in (first, later)]))
    rendered = await BaseAgent(None, 'unused')._factual_text(req, '')
    assert '2026-12-20' in rendered and '自送' not in rendered


def test_earlier_lookups_survive_the_event_log_as_text():
    from app.events.shapes import merge_trace, split_trace

    kept = {**collected(order_lookup(METHOD), order_lookup(SIGNED)), 'unanswered': ['没有返回门板颜色']}
    structure, text = split_trace(kept)
    stored = json.dumps(structure, ensure_ascii=False)
    assert '自送' not in stored and '门板颜色' not in stored and merge_trace(structure, text) == kept


@pytest.mark.parametrize('observed_at', [None, '2020-01-01T00:00:00Z'])
def test_image_evidence_never_refreshes_age_from_snapshot(observed_at):
    from test_attachments import evidence, extraction

    from app.attachments.verification import verify

    raw = evidence()
    raw['observed_at'] = observed_at
    result = verify(extraction(), raw, 'SO-1', issue_type='missing_parts')
    assert all(field['outcome'] != 'matched' for field in result['fields'])


@pytest.mark.parametrize('unit,records', [(['USD'], []), ({'unit': 'USD'}, []), ('USD', {'id': 1}), ('USD', [None])])
def test_matching_malformed_units_or_provenance_still_cannot_confirm(unit, records):
    raw = evidence_payload()
    raw['steps'][0]['column_units']['amount'] = unit
    raw['steps'][0]['source_records'] = records
    for cell in raw['evidence']:
        cell['source_records'] = records
        if cell['field'] == 'amount':
            cell['unit'] = unit
    assert not assess(raw).usable_as_source
    assert not verified_cells(raw)[0]


def test_business_values_preserve_decimal_amounts_and_escape_list_markers():
    from app.core.business_facts import display, render_cells

    assert display(1170.25) == "1170.25"
    assert display("1. unsafe list") == r"1\. unsafe list"
    assert display("[untrusted](link)") == r"\[untrusted\](link)"
    body = render_cells([{"database": "erp_db", "step_index": 0, "row_index": 0,
                          "entity_keys": {"order_no": "SO-1"}, "as_of": "2026-11-06T12:00:00Z",
                          "field": "contract_amount", "value": 1170.25, "unit": "USD"}])
    assert "- contract amount: 1170.25 USD" in body


def test_null_field_is_distinct_from_zero_rows_and_query_failure():
    from app.core.business_facts import verified_nulls

    raw = evidence_payload(rows=[{"order_ref": "SO-Ab", "phone": None}], units={})
    raw["evidence"] = [c for c in raw["evidence"] if c["value"] is not None]
    cells, issues = verified_cells(raw)
    assert not issues and cells
    missing = verified_nulls(raw)
    assert len(missing) == 1 and missing[0]["field"] == "phone" and missing[0]["value"] is None
    assert missing[0]["query_hash"] == cells[0]["query_hash"]
    assert missing[0]["entity_keys"] == {"order_ref": "SO-Ab"}
    body = render_draft([], {"attempted": True, "evidence": cells, "evidence_payload": raw})
    assert "电话: 未登记" in body and "订单 SO-Ab" in body and "NULL" not in body
    assert "未找到记录" not in body and "查询失败" not in body
    for change in ("failure", "zero_rows", "stale", "truncated"):
        changed = copy.deepcopy(raw)
        if change == "failure":
            changed["steps"][0]["success"] = False
            changed["execution_status"] = "failed"
        elif change == "zero_rows":
            changed["steps"][0].update(rows=[], row_count=0)
            changed.update(execution_status="no_data", evidence=[])
        elif change == "stale":
            changed["observed_at"] = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
        else:
            changed["steps"][0]["truncated"] = True
        assert not verified_nulls(changed), change
    empty = render_draft([], {"attempted": True, "evidence_issues": ["no_data"]})
    failed = render_draft([], {"attempted": True, "evidence_issues": ["failed"]})
    assert "不能据此认定没有记录" in empty and "未登记" not in empty
    assert "查询失败" in failed and "未登记" not in failed
