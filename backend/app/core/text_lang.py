"""
回复语言判定。

两个问题，两个函数：
  · `reply_language`：这一轮用什么语言回客户。一轮只判一次，由准备阶段（或工单收件时）
    定下来，随编排请求往下传；脚手架、程序渲染的正文、转人工文案都用这一个结果，
    不再各自拿客户原话重判——那样三段文字会各说各的语言。
  · `detect_language`：手里这一句是中文还是英文。策略守卫用它给被替换的那句回复
    挑安全话术，看的是回复里的句子，和客户上一句说了什么无关。重放旧事件也用它：
    没记回复语言的那些轮次，当时就是按这条规则定的（events/replay.py）。

独立成一个模块，而不是塞进 answer_policy 或 agent_orchestrator：几处各写一份的话，
改一边忘另一边，口径就悄悄分叉了（切句正则踩过同一个坑）。

零依赖：答案策略是纯规则、零 LLM 的同步代码，不能因为要判个语言就把
llm_utils（连带 anthropic SDK）拉进来。
"""
from __future__ import annotations

import re
from collections.abc import Iterable

ZH = "zh"
EN = "en"

_CJK_RE   = re.compile(r"[一-鿿]")
_LATIN_RE = re.compile(r"[A-Za-z]")

# 汉字信息密度大约是拉丁字母的 3 倍：20 字的中文句子 ≈ 60 字符的英文。
# 用这个比例判主体语言，而不是"有没有汉字"——
#   "Can you send a replacement for the W3012 橱柜?" 只夹了两个汉字，
#   按"有没有"判会判成中文，然后给英文客户回中文。
_ZH_DENSITY = 3


def detect_language(text: str) -> str:
    """
    判定一段文本按中文还是英文处理。

    只区分这两种：系统的 SOP、知识库和安全话术就这两套，再细分没有对应的
    下游能力，只会多出一条没人处理的分支。判不出来（空串、纯数字、纯符号）
    时返回 EN——英文脚手架对中文模型的干扰，小于中文脚手架对英文回复的干扰。
    """
    if not text:
        return EN
    cjk   = len(_CJK_RE.findall(text))
    latin = len(_LATIN_RE.findall(text))
    return ZH if cjk * _ZH_DENSITY >= latin and cjk > 0 else EN


# ── 这一轮用什么语言回客户 ────────────────────────────────────────────────────
#
# 客户答"请提供订单号"时常常只发一个 J26-00038。编号、数字、日期在两种语言里写法
# 一样，说明不了客户在用哪种语言；拿里面的字母去判，中文对话会突然收到一段英文。

_MONTH = (r"(?:jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
          r"|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
# 月份只有挨着数字才算日期："may I ask" 的 may 是普通单词
_DATE_RE = re.compile(
    rf"(?<![A-Za-z0-9]){_MONTH}\.?[\s-]*\d|\d(?:st|nd|rd|th)?[\s-]*{_MONTH}(?![A-Za-z])", re.I)
# 编号前面单独写的前缀（"PO 12345"、"SKU: W3012"），和 intent_recognizer._ITEM_CODE_RE 认的
# 是同一类；带数字的编号本身由下面的分词去掉
_CODE_PREFIX_RE = re.compile(
    r"(?<![A-Za-z0-9])(?:sku|po|so|job|lot|item|no)[\s.:：#_-]{0,3}(?=[A-Za-z]{0,3}\d)", re.I)
# 用 - 或 _ 连起来的一串算一个词："SO-2024-001" 是一个编号，不是英文单词 SO 加两个数
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+(?:[-_]+[A-Za-z0-9]+)*")


def message_language(text: str) -> str:
    """
    客户这句话用的语言；只有编号、数字、日期、符号，看不出语言时返回空串。

    中英夹杂时比汉字数和英文单词数，不比字母数：客户说中文时常带整串英文术语或项目名
    （"curbside delivery 包含卸货吗"），按字母数会判成英文。
    """
    text = text or ""
    cjk = len(_CJK_RE.findall(text))
    text = _CODE_PREFIX_RE.sub(" ", _DATE_RE.sub(" 0 ", text))
    # 单个字母不算单词："36 x 24"、"柜门 A"
    words = [t for t in _TOKEN_RE.findall(text) if len(t) > 1 and not any(c.isdigit() for c in t)]
    if not cjk and not words:
        return ""
    return ZH if cjk >= len(words) else EN


def reply_language(message: str, earlier: Iterable[str] = (), *, default: str = EN) -> str:
    """
    这一轮用什么语言回客户。

    这句话看得出语言就听它的（客户随时可以换语言）；看不出来，沿用客户在这个会话里
    最近一句看得出语言的话。`earlier` 是客户之前说的话，旧的在前；只传客户的，不传
    助手的。一句都没有时用 `default`。
    """
    for text in (message, *reversed(list(earlier))):
        language = message_language(text)
        if language:
            return language
    return default
