"""
只把和问题有关的政策句子发给客户。

查过资料的轮次，回复里的政策是程序照登的原文。整段照登时一次三段、一千多字，客户问的那一句埋在里面
（2026-12-25 生产实测：「送货改期要提前多久？」）。现在给模型看的每一句前面带一个记号，模型在末尾列出
用到的几句（[[cite:…]]），程序照登这几句的原文。模型只挑句子，写不进自己的话。

摘句最怕丢条件，所以「适用范围」和说了「不能、必须」的句子一定带上，句子和它的例外、限定、和它所指的
上一句也一起带。多带几句没关系：生产政策上平均 130 字，全文是 368 字。
"""
from __future__ import annotations

import hashlib
import re

from app.core.answer_policy import _DURATION_RE, _PRICE_RE, AnswerPolicy, split_sentences

GAP = "……"
# 只用辅音字母：没有数字，答案守卫不会把记号读成时长或金额；也拼不出 none。五位时全部政策近四百句没有重的
_LETTERS = "bcdfghjklmnpqrstvwxz"
_SCOPE_RE = re.compile(r"\s*(?:适用范围|适用对象|scope\b|applies to\b)", re.I)
_HEADER_RE = re.compile(rf"{_SCOPE_RE.pattern}|\s*(?:生效日期|effective\b)", re.I)
# 开头是例外或转折：前一句的条件在这里
_EXCEPTION = r"但|不过|然而|除|例外|否则|只有|仅|(?:but|however|except|unless|otherwise|only)\b"
# 或者指着上一句说：单独看不知道说的是什么，少了它上一句又缺了限定。两句总是一起登
_REFERS_BACK_RE = re.compile(rf"\s*(?:{_EXCEPTION}|该|此|这|其|上述|以上|超过|(?:this|these|that|those|it|they|such)\b)", re.I)
# 管着前面所有句子，不只是上一句：「以上数字只用于估算，不是报价」
_SUMS_UP_RE = re.compile(r"\s*(?:(?:所有|凡)?(?:以上|上述|前述)|(?:all (?:of )?)?(?:the )?(?:above|foregoing)\b)", re.I)
# 管着后面的句子：「定制柜体不适用以下规则。」。「5 万美元以下」不算；「以下情况不能加急：……」的内容就在同一句里，也不算
_INTRODUCES_RE = re.compile(r"(?<![\d\s元金天日周月年时尺寸里套个件％%])(?:以下|下列|下述)(?!.*[：:].)"
                            r"|\b(?:the following|below)\b(?!\s*\$?\d)(?!.*:.)", re.I | re.S)
# 说了什么不行、什么条件才行：「以下情况不能加急：定制线……」。引用到这条政策就一定带上，不管模型点没点
_RESTRICTS_RE = re.compile(
    r"不能|不可|不得|不适用|不接受|不支持|不提供|不办理|不予|不退|不承诺|不发往|不包|不含|无效|必须|除外|方可|才能|才成立"
    r"|\b(?:cannot|can't|not|must|only|unless|except|void|exclud\w+)\b", re.I)

_ASKS_COST_RE = re.compile(r"多少钱|几块钱|收费|收钱|要钱|费用|运费|手续费|价格|免费|扣多少|\b(?:how much|fees?|costs?|charged?|charges|prices?|free)\b", re.I)
_COST_WORDS_RE = re.compile(r"免费|免收|不收|\d\s*[%％]|\b(?:free|no charge)\b", re.I)
# 「哪天」「什么时候」不算：那是问日期，由业务记录回答
_ASKS_DURATION_RE = re.compile(
    r"多久|多长时间|提前|几天|几周|几个月|几年|几个?小时|几个工作日|期限|时限"
    r"|\b(?:how (?:long|far|early|soon|many (?:hours|days|weeks|months|years))|in advance|deadline|notice)\b", re.I)

_ASKS_WHEN_RE = re.compile(
    r"哪一?天|什么时候|啥时候|何时|几号|几点|日期|时间|交期|工期|周期|今天|明天|后天|(?:周|星期|礼拜)[一二三四五六日天末]|[本这下]个?[周月]"
    r"|\b(?:when|what (?:day|date|time)|which day|lead time|today|tomorrow|(?:mon|tues|wednes|thurs|fri|satur|sun)day|weekend"
    r"|(?:this|next) (?:week|month))\b", re.I)
# 「现场缺件导致停工的」不是工厂停工
_CLOSURE_RE = re.compile(r"停工期|停工时间|年终停工|假日|放假|假期|\bshut ?downs?\b|\bholidays?\b|\bclosed (?:from|on|for|between)\b", re.I)

# 标题里到处都有的词，对上了也说明不了什么
_COMMON_WORDS = frozenset({"订单", "客户", "标准", "说明", "流程", "政策", "安排", "工厂", "时间", "方式", "办理", "常见", "要求",
                           "处理", "产品", "柜体", "橱柜", "服务", "问题", "order", "policy"})


def _words(text: str) -> set[str]:
    """中文按相邻两字切（虚词处断开），英文取四个字母以上的词。"""
    runs = re.findall(r"[\u4e00-\u9fff]+", re.sub(r"[的与和及或了吗呢其它]", " ", text))
    pairs = {run[i:i + 2] for run in runs for i in range(len(run) - 1)}
    return (pairs | {w.lower() for w in re.findall(r"[A-Za-z]{4,}", text)}) - _COMMON_WORDS


def _states_cost(text: str) -> bool:
    return bool(_PRICE_RE.search(text) or _COST_WORDS_RE.search(text))


def _states_duration(text: str) -> bool:
    # 「2026 年」是年份，不是时长
    return any(float(m["low"]) < 1000 for m in _DURATION_RE.finditer(AnswerPolicy._normalize(text)))


def sentences(text: str) -> list[str]:
    whole, tail = split_sentences(text, final=True)
    return [s.strip() for s in (*whole, tail) if s.strip()]


def tag(sentence: str, text: str) -> str:
    """
    由这一段政策和句子的内容决定，所以同一轮里预取和后来几次检索的记号不会互相撞上。

    只看句子不行：「生效日期：2026-01-01。」在很多政策里一字不差，点到一处就成了处处都点到
    （2026-12-25 真实模型验证）。
    """
    number = int.from_bytes(hashlib.sha256(f"{text}\n{sentence}".encode()).digest()[:8])
    return "".join(_LETTERS[number // len(_LETTERS) ** i % len(_LETTERS)] for i in range(5))


def tagged(text: str, limit: int) -> str:
    """给模型看的正文，最多 `limit` 字原文，每句前面加上记号。被截断的半句不带记号：它引用不了。"""
    whole = set(sentences(text))
    pieces, tail = split_sentences(text[:limit], final=True)
    return "".join(piece.replace(s, f"〔{tag(s, text)}〕{s}", 1) if (s := piece.strip()) in whole else piece
                   for piece in (*pieces, tail))


def _with_conditions(whole: list[str], cited: set[int]) -> set[int]:
    """补上点到的句子离不开的那些：例外、限定、所指的上一句。补进来的句子也可能带出别的，所以做到不再增加为止。"""
    kept, before = set(cited), None
    while kept != before:
        before = set(kept)
        for i, s in enumerate(whole):
            earlier = any(k < i and not _HEADER_RE.match(whole[k]) for k in before)
            if _SUMS_UP_RE.match(s) and earlier:
                kept.add(i)
            elif i and _REFERS_BACK_RE.match(s) and (i in before or i - 1 in before):
                kept |= {i - 1, i}
            if _INTRODUCES_RE.search(s) and any(k > i for k in before):
                kept.add(i)
    return kept


def excerpt(text: str, cites) -> str | None:
    """
    `cites` 点到的句子，连同不能丢的那几句；中间略去的写成「……」。
    一句都没点到，或者只点到适用范围、生效日期这类开头时是 None：光有开头答不了问题。

    分了行的政策（小标题、列表、表格）点到就给全文：「7 天」只管定制柜体，是上面那行标题说的，
    单看句子看不出来。
    """
    whole = sentences(text)
    kept = {i for i, s in enumerate(whole) if tag(s, text) in cites}
    if all(_HEADER_RE.match(whole[i]) for i in kept):
        return None
    if "\n" in text.strip():
        return text
    kept |= {i for i, s in enumerate(whole) if _RESTRICTS_RE.search(s)}
    kept = _with_conditions(whole, kept) | {i for i, s in enumerate(whole) if _SCOPE_RE.match(s)}
    lines, last = [], -1
    for i in sorted(kept):
        if i != last + 1:
            lines.append(GAP)
        lines.append(whole[i])
        last = i
    return "\n".join([*lines, GAP] if last < len(whole) - 1 else lines)


def cited(text: str, cites) -> str:
    """模型自己点到的那几句，不含程序补上的。"""
    return "\n".join(s for s in sentences(text) if tag(s, text) in cites)


def closures(question: str, text: str) -> set[str]:
    """
    客户问的是时间时，停工和放假的句子的记号。它们改变每一个时间，却常在另一条政策里：
    只登「标准线 N 周」，客户不知道 12 月 24 日起不生产。
    """
    if not (_ASKS_DURATION_RE.search(question or "") or _ASKS_WHEN_RE.search(question or "")):
        return set()
    return {tag(s, text) for s in sentences(text) if _CLOSURE_RE.search(s) and not _HEADER_RE.match(s)}


def limits(question: str, title: str, text: str) -> set[str]:
    """
    标题里的词客户说到了的政策，它说了「不能、必须」的句子的记号。
    「定制线能加急吗？」只点了交期那条，《加急生产》里「定制线不能加急」才是答案。
    不相干的政策不算，不然每条回复又是三段政策。中文标题对不上英文问题，那时只能靠模型点对。
    """
    if not _words(title) & _words(question or ""):
        return set()
    return {tag(s, text) for s in sentences(text) if _RESTRICTS_RE.search(s) and not _HEADER_RE.match(s)}


def missed(question: str, texts: list[str], chosen: list[str]) -> set[int]:
    """
    客户问了费用或时限，模型点到的句子（`cited`）里却一处都没有，政策原文里有：多半是点错了句子。
    返回该登全文的那几段：先看点到过的，它们都没有才看别的。

    同一类里点错的（问提前多久，点了「4 小时时间窗」）这里看不出来。
    """
    found: set[int] = set()
    for asks, states in ((_ASKS_COST_RE, _states_cost), (_ASKS_DURATION_RE, _states_duration)):
        if asks.search(question or "") and not any(map(states, chosen)):
            stating = {i for i, text in enumerate(texts) if states(text)}
            found |= {i for i in stating if chosen[i]} or stating
    return found
