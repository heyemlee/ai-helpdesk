"""回复语言判定：策略守卫按句子选安全话术（detect_language），每一轮定一次回复语言（reply_language）。"""
import pytest

from app.core.text_lang import EN, ZH, detect_language, message_language, reply_language


@pytest.mark.parametrize("text,expected", [
    ("送来的门板有划痕，能补发吗？", ZH),
    ("总共 980 元。", ZH),
    ("The cabinet door arrived damaged.", EN),
    ("How much will the replacement cost?", EN),
])
def test_plain_text_is_classified_by_its_own_language(text, expected):
    assert detect_language(text) == expected


@pytest.mark.parametrize("text,expected", [
    # 英文提问里夹中文型号很常见——按"有没有汉字"判会判成中文，
    # 然后给英文客户回中文、插中文安全话术。
    ("Can you send a replacement for the W3012 橱柜?", EN),
    ("The fabrication fee is 800 元.", EN),
    # 反过来，中文提问里夹英文型号更常见，不能因此判成英文
    ("这个 SKU W3012 有色差吗", ZH),
    ("W3012 这块板子对不齐，需要返工吗？", ZH),
])
def test_mixed_text_follows_the_dominant_language(text, expected):
    assert detect_language(text) == expected


@pytest.mark.parametrize("text", ["", "W3012", "12800", "   ", "$12,800.00"])
def test_undecidable_text_falls_back_to_english(text):
    """
    判不出来时回退英文：英文脚手架对中文模型的干扰，
    小于中文脚手架对英文回复的干扰。
    """
    assert detect_language(text) == EN


# ── 这一轮用什么语言回客户 ────────────────────────────────────────────────────

@pytest.mark.parametrize("text", [
    "", "   ", "J26-00038", "j26-00038", "J26 00038", "#12345", "J26-00038, J26-00039!",
    "SO-2024-001", "PO 12345", "PO#12345", "SKU: W3012", "W3012", "DB24-3",
    "12/23/2026", "2026-12-23", "Dec 23", "Dec. 23, 2026", "23rd December",
    "$12,800.00", "36 x 24", "👍",
])
def test_codes_numbers_dates_and_symbols_carry_no_language(text):
    assert message_language(text) == ""


@pytest.mark.parametrize("text,expected", [
    ("J26-00038 呢", ZH),
    ("J26-00038 please", EN),
    ("where is J26-00038", EN),
    # 月份和编号前缀只有挨着数字才算，平时就是普通单词
    ("may I change it", EN),
    ("so when is it coming", EN),
    # 编号再长也不算英文单词
    ("SHAKER-WHITE-3DB24 呢", ZH),
    # 中文提问带整串英文术语或项目名，英文提问带一个中文品名：都看主体
    ("curbside delivery 包含卸货吗", ZH),
    ("Maple Ridge 到哪了", ZH),
    ("Can you send a replacement for the W3012 橱柜?", EN),
    ("The fabrication fee is 800 元.", EN),
])
def test_a_message_with_words_decides_for_itself(text, expected):
    assert message_language(text) == expected
    # 之前说什么语言都不影响它
    assert {reply_language(text, [earlier]) for earlier in ("我的柜子到哪了", "Where is my order?")} == {expected}


@pytest.mark.parametrize("earlier,expected", [
    (["我的柜子到哪了"], ZH),
    (["Where is my order?"], EN),
    (["Where is my order?", "我换中文说吧"], ZH),
    (["我的柜子到哪了", "J26-00039", "12345"], ZH),
    ([], EN),
    (["J26-00039"], EN),
])
def test_a_bare_code_takes_the_language_the_customer_last_used(earlier, expected):
    assert reply_language("J26-00038", earlier) == expected


def test_the_default_is_only_used_when_nothing_was_said_in_any_language():
    assert reply_language("J26-00038", ["J26-00039"], default=ZH) == ZH
    assert reply_language("J26-00038", ["Where is my order?"], default=ZH) == EN
