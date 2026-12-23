"""
模型写的回复，哪些句子能发给客户。

有查询证据的轮次，正文由程序按记录和政策原文排版（business_facts.render_draft），模型写的
字以前一句都不发：编出来的数字到不了客户，但「请给一下订单号」和对的解释也一起没了。这里
逐句核对，能放行的放在排版资料的前面，其余的照旧不发。

放行只有两种：

  - 追问：整句只是向客户要资料，不带数字，也不夹带别的说法；
  - 有出处的说明：至少有一个数字或日期来自本轮证据，而且句子里所有的数字、日期都出自
    同一份证据（同一篇政策，或者本轮核过的业务记录），单号要在证据或客户的话里出现过。

没有数字、又不是追问的断言（「已经开料了」）规则核实不了，不发。这里只收紧不放宽：发出去的
句子之前已经过了 AnswerPolicy。拿不准一律不发，下面还有原始资料，少一句不会让客户没有答案。

核不出来的：数字对、说法不对。日期的「计划 / 实际」会对一下字段名，别的说法靠下面的原始记录对照。
"""
from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field

from app.core.answer_policy import split_sentences

# ── 句子里的值 ────────────────────────────────────────────────────────────────

_CODE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z]{1,8}-?\d[A-Za-z0-9]*(?:-[A-Za-z0-9]+)*(?![A-Za-z0-9])")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_MONTH = (r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|aug(?:ust)?"
          r"|sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)\b\.?")
_DATES = tuple(re.compile(p, re.I) for p in (
    r"(?<!\d)(?P<y>20\d\d)\s*[-/.]\s*(?P<m>\d{1,2})\s*[-/.]\s*(?P<d>\d{1,2})(?!\d)(?:T[\d:.]+(?:Z|[+-]\d\d:\d\d)?)?",
    r"(?:(?<!\d)(?P<y>20\d\d)\s*年\s*)?(?<!\d)(?P<m>\d{1,2})\s*月\s*(?P<d>\d{1,2})\s*[日号]",
    rf"\b{_MONTH}\s*(?P<d>\d{{1,2}})(?:st|nd|rd|th)?(?!\d)(?:\s*,?\s*(?P<y>20\d\d)(?!\d))?",
    rf"(?<!\d)(?P<d>\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?{_MONTH}(?:\s*,?\s*(?P<y>20\d\d)(?!\d))?",
))
# 单位归成类，中文政策里的「48 小时」才能当英文回复「48 hours」的出处。认不出的单位记空串，
# 只和同样认不出的比；类对不上就当没有出处
_UNITS = (
    ("workday", r"个?\s*工作日|(?:business|working)[\s-]+days?\b"),
    ("hour", r"个?\s*小时|-?\s*(?:hours?|hrs?)\b"),
    ("minute", r"分钟|-?\s*(?:minutes?|mins?)\b"),
    ("day", r"天|日|-?\s*days?\b"),
    ("week", r"周|个?\s*星期|-?\s*weeks?\b"),
    ("month", r"个\s*月|-?\s*months?\b"),
    ("year", r"年|-?\s*years?\b"),
    ("usd", r"美元|美金|usd\b|dollars?\b"),
    ("cny", r"元|人民币|cny\b|rmb\b"),
    ("percent", r"[%％]|percent\b"),
    ("piece", r"[件个套台块]|pieces?\b|pcs\b|units?\b|items?\b|cabinets?\b"),
)
_UNIT = re.compile(r"\s*(?:" + "|".join(f"(?P<{name}>{p})" for name, p in _UNITS) + ")", re.I)
_NUMBER = re.compile(r"(?P<usd>US\$|\$)?(?P<cny>[¥￥])?\s*(?P<n>\d[\d,]*(?:\.\d+)?(?::\d\d)?)")
_ZH_NUMBER = re.compile(r"[一二两三四五六七八九十]+(?=\s*(?:个?\s*(?:工作日|小时|星期|月)|天|周|年|分钟|美元|元|件|套|台))")
_EN_NUMBER = re.compile(r"\b(?:one|two|three|four|five|six|seven|eight|nine|ten)\b"
                        r"(?=[\s-]+(?:(?:business|working)[\s-]+)?(?:minute|hour|day|week|month|year|dollar|percent|piece|item|unit|cabinet)s?\b)", re.I)
_EN_DIGIT = {w: str(i) for i, w in enumerate(("one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten"), 1)}
_ZH_DIGIT = {c: i for i, c in enumerate("一二三四五六七八九", 1)} | {"两": 2}

_Date = tuple[int | None, int, int]
_Number = tuple[str, str]


@dataclass
class Values:
    codes: set[str] = field(default_factory=set)
    dates: set[_Date] = field(default_factory=set)
    numbers: set[_Number] = field(default_factory=set)      # (数, 单位的类)


def _zh_number(match: re.Match) -> str:
    tens, ten, ones = match[0].rpartition("十")
    if not ten:
        return str(_ZH_DIGIT[ones]) if len(ones) == 1 else match[0]     # 「三五天」是约数，留着就核不过
    return str((_ZH_DIGIT.get(tens, 1)) * 10 + _ZH_DIGIT.get(ones, 0))


def values_in(text: str) -> Values:
    found, text = Values(), re.sub(r"[*`]|\\(?=\W)", "", text)

    def code(match: re.Match) -> str:
        found.codes.add(match[0].upper())
        return " "

    def date(match: re.Match) -> str:
        g = match.groupdict()
        month = _MONTHS.index(g["mon"][:3].lower()) + 1 if g.get("mon") else int(g["m"])
        found.dates.add((int(g["y"]) if g.get("y") else None, month, int(g["d"])))
        return " "

    for form in _DATES:
        text = form.sub(date, text)
    text = _CODE.sub(code, text)
    text = _EN_NUMBER.sub(lambda m: _EN_DIGIT[m[0].lower()], _ZH_NUMBER.sub(_zh_number, text))
    for match in _NUMBER.finditer(text):
        unit = _UNIT.match(text, match.end())
        kind = "usd" if match["usd"] else "cny" if match["cny"] else unit.lastgroup if unit else ""
        number = match["n"].replace(",", "")
        found.numbers.add((number if ":" in number else f"{float(number):g}", kind))
    return found


def _dated(day: _Date, known: Iterable[_Date]) -> bool:
    """回复没写年份时按月日对；写了年份而出处没写，算没有出处。"""
    return any(day[1:] == k[1:] and day[0] in (None, k[0]) for k in known)


# ── 句子的说法 ────────────────────────────────────────────────────────────────

_MATERIAL = (r"单号|合同号|柜号|编号|型号|照片|图片|截图|凭证|发票|签收单"
             r"|(?:order|cabinet|job|contract|po|model|reference|tracking)\s+(?:numbers?|no\b)|photos?\b|pictures?\b|screenshots?\b|invoice\b|receipt\b")
# 只认祈使句和「能不能发一下」：「工厂发错了型号」里也有「发」和「型号」，但那是一个说法
_ASK = re.compile(
    rf"^(?:也|还|再)?(?:请|麻烦|烦请|劳烦|还请|方便)(?:您|你)?[^。]{{0,8}}?(?:提供|发|告诉|告知|补充|给)[^。]{{0,16}}?(?:{_MATERIAL})"
    rf"|^(?:请|麻烦|烦请)?(?:您|你)?(?:把|将)[^。]{{0,8}}?(?:{_MATERIAL})[^。]{{0,8}}?(?:发给我|发我|告诉我|提供给我)们?"
    rf"|^(?:发|提供|给)[^。]{{0,6}}?(?:{_MATERIAL})(?:也行|也可以|即可)$"
    rf"|^(?:(?:could|can|would|will)\s+you|please)\b[^.]{{0,24}}?\b(?:share|send|provide|tell|give|confirm)\b[^.]{{0,40}}?(?:{_MATERIAL})", re.I)
_SO_I_CAN = re.compile(r"\bso (?:that )?(?:i|we) can (?:check|look|verify|find)\b.*$", re.I)
# 要的资料后面还跟着一个说法（「请给订单号因为货已经在仓库」）就不是单纯的追问
_AND_ALSO = re.compile(r"[是在都就会]|因为|由于|\b(?:is|are|was|were|will|because|since|as|but)\b", re.I)
# 追问那句里可以带的别的分句：手边没有怎么办、现在还查不了、拿到之后去查。都不说业务上怎么了
_AROUND_ASK = re.compile(
    rf"^(?:可以|好的|您好|你好|sure|of course|hi|hello|thanks|thank you)$"
    rf"|^(?:如果|若|要是)?(?:您|你)?(?:手边|手头|暂时|现在)*(?:没有|有|找不到|记不清)[^。]{{0,6}}?(?:{_MATERIAL})(?:的话)?$"
    rf"|^if you (?:have|can find|know) (?:it|them|one|(?:the|your) (?:{_MATERIAL}))$"
    r"|^(?:目前|现在|暂时|这边)?(?:还|暂时)?(?:无法|不能|没法)(?:确认|查到|核实|查询)[^。]{0,30}$"
    r"|^(?:以便|方便)?(?:我|我们)(?:才能|好|可以|再)?(?:帮您|为您|给您)?(?:查|核对|核实|确认)(?!到|过|了)[^。是在有]{0,20}$"
    r"|^(?:以及|和)?(?:付款日期|付款方式|退款原因|问题描述)[^。]{0,10}$", re.I)
_CLAUSE = re.compile(r"[，,；;：:]|\s[—–-]\s")

# 说业务上已经发生了什么：只有本轮业务记录里有同样的字才算有出处，政策条文不算
_HAPPENED = re.compile(
    r"取消|退款|退回|到达|离开|出厂|批准|通过|开料|排产|发货|出库|签收|送达|送到|安装|付款|付清|到账|补发|完成|完工|转(?:交|给|接)|登记|改期|更改"
    r"|\b(?:left|arrived|departed|cancel+ed|refunded|approved|shipped|dispatched|delivered|signed for|installed|paid|completed|replaced|rescheduled|transferred|escalated|filed|logged)\b", re.I)
_DONE = re.compile(r"已经?|过了|(?<!不)了[，。！]?$|\b(?:has|have)\s+(?:been|already|\w+(?:ed|nt|ne)\b)|\b(?:was|were|is|been|already)\b|['’]ve\b", re.I)
# 「如果是 1 月 1 日以后签的、在加州境内配送，……」说的是适用条件，不是这张单发生了什么
_CONDITION = re.compile(r"(?:如果|若是|若|要是|假如)[^，,；;]*[，,；;]|\b(?:if|unless|once|when)\b[^,;]*,?\s*(?:20\d\d\s*,)?(?:\s*(?:and|or)\s[^,;]*,)*", re.I)
# 给钱、免费、打折、转人工：这几样不由一句回复决定，有没有数字都不发
_GRANTS = re.compile(
    r"(?:会|将|可以|能|给您|为您|帮您|我们).{0,12}(?:退款|退还|退给|赔|补偿|免费|免收|减免|打折|优惠)"
    r"|\b(?:we|i|you)\b.{0,24}\b(?:refund|reimburse|compensat\w*|waive\w*|discount|free of charge)"
    r"|免费|全免|包邮|\bfree\b|\bno charge\b"
    r"|转(?:交|给|接)?人工|(?:hand|pass|transfer|escalat)\w*\b.{0,24}\b(?:team|person|colleague|agent|support)", re.I)
# 「不需要提前 48 小时」数字对得上，意思正好相反
_NOT_NEEDED = re.compile(r"(?:不|无|没)(?:需要?|必|用|要求|有?必要)|不受|(?:n['’]t|\bnot|\bnever|\bno)\s+(?:have to|need|required?|necessary|apply|longer)", re.I)
_PROMISES = re.compile(r"一定|肯定|必定|保证|承诺|绝对|包退|包赔|\bguarantee|\bdefinitely|\bpromise|\bfor sure\b", re.I)
_PLANNED = re.compile(r"计划|预计|原定|\b(?:planned|scheduled|expected|estimated)\b", re.I)
_ACTUAL = re.compile(r"实际|已于|\b(?:actual|actually)\b|\b(?:was|were) delivered\b", re.I)
_NOT = re.compile(r"不是|并非|而非|不算|\bnot\b|\brather than\b", re.I)
_AS_OF = re.compile(r"查询|截至|数据时点|\bas of\b|\bqueried\b|\bchecked\b", re.I)


def _is_ask(sentence: str) -> bool:
    clauses = [c.strip() for c in _CLAUSE.split(sentence.strip().rstrip("。.！!？?")) if c.strip()]

    def only_asks(clause: str) -> bool:
        clause = _SO_I_CAN.sub("", clause)
        ask = _ASK.search(clause)
        return bool(ask) and not _AND_ALSO.search(clause[ask.end():])

    return (any(only_asks(c) for c in clauses) and all(only_asks(c) or _AROUND_ASK.search(c) for c in clauses)
            and not _DONE.search(sentence) and not _GRANTS.search(sentence) and not _PROMISES.search(sentence))


# ── 证据 ──────────────────────────────────────────────────────────────────────

class _Evidence:
    """一份能当出处的东西：一篇政策，或者本轮核过的业务记录。"""

    def __init__(self, text: str):
        self.values = values_in(text)


class _Records(_Evidence):
    def __init__(self, cells: list[dict]):
        super().__init__("")
        self.words, self.read_at = "", set()
        self.dated: list[tuple[str, set[_Date]]] = []       # (字段叫什么, 它的日期)
        for cell in cells:
            if cell.get("unit") == "count":     # 计数要带「计数」字样，只由程序排版
                continue
            meaning = cell.get("column_metadata") or {}
            name = " ".join(str(v) for v in (cell.get("field", "").replace("_", " "), meaning.get("label"),
                                             meaning.get("label_zh"), meaning.get("label_en")) if v)
            got = values_in(f"{cell.get('value')} {cell.get('unit') or ''}")
            self.words += f" {name} {cell.get('value')}"
            self.dated.append((name, got.dates))
            self.values.dates |= got.dates
            self.values.numbers |= got.numbers
            self.values.codes |= got.codes | values_in(" ".join(map(str, (cell.get("entity_keys") or {}).values()))).codes
            self.read_at |= values_in(str(cell.get("as_of") or "")).dates


@dataclass
class Checked:
    text: str
    kept: list[str] = field(default_factory=list)
    withheld: list[tuple[str, str]] = field(default_factory=list)      # (原因, 原句)


def check_reply(text: str, *, cells: list[dict] = (), policies: Iterable[str] = (), customer: str = "",
                asks: bool = True) -> Checked:
    """
    text 里能发给客户的句子，段落照旧。

    cells 是核过的业务记录，policies 是本轮校验过的政策原文。customer 只用来认单号：客户自己
    说的金额和日期不能当出处。asks=False 时追问也不发（这一轮要转人工，再要资料就自相矛盾了）。
    """
    records = _Records(list(cells))
    evidence = [records, *(_Evidence(p) for p in policies)]
    codes = values_in(customer).codes.union(*(e.values.codes for e in evidence))
    result, lines = Checked(""), []
    for line in (text or "").splitlines():
        sentences, tail = split_sentences(line, final=True)
        kept = ""
        for sentence in [*sentences, tail]:
            if not sentence.strip():
                continue
            why = _why_not(sentence, records, evidence, codes, asks)
            if why:
                result.withheld.append((why, sentence.strip()))
            else:
                result.kept.append(sentence.strip())
                kept += sentence
        # 整行都不发时连行一起去掉；原来就是空行的留着当段落
        if kept.strip() or not line.strip():
            lines.append(kept.rstrip())
    result.text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return result


def _why_not(sentence: str, records: _Records, evidence: list[_Evidence], codes: set[str], asks: bool) -> str:
    said = values_in(sentence)
    if said.codes - codes:
        return "unknown_code"
    if not said.dates and not said.numbers:
        if not _is_ask(sentence):
            return "nothing_to_check"
        return "" if asks else "ask_before_handoff"
    if _GRANTS.search(sentence) or _PROMISES.search(sentence):
        return "promise"
    if _NOT_NEEDED.search(sentence):
        return "negated"
    dates = {d for d in said.dates if not (_AS_OF.search(sentence) and _dated(d, records.read_at))}
    if not dates and not said.numbers:
        return "nothing_to_check"       # 只有查询时间，没有别的能核的
    backing = [e for e in evidence if all(_dated(d, e.values.dates) for d in dates) and said.numbers <= e.values.numbers]
    if not backing:
        return "no_source"
    stated = _CONDITION.sub(" ", sentence)
    # 靠业务记录作证时，「于 8 月 20 日开料」这种不带「已」的也是在说发生了什么
    if (_DONE.search(stated) or backing == [records]) and any(w.lower() not in records.words.lower() for w in _HAPPENED.findall(stated)):
        return "unverified_event"
    if backing == [records] and not _NOT.search(sentence):
        for day in dates:
            names = [name for name, known in records.dated if _dated(day, known)]
            if (_ACTUAL.search(sentence) and all(_PLANNED.search(n) for n in names)
                    or _PLANNED.search(sentence) and all(_ACTUAL.search(n) for n in names)):
                return "planned_or_actual"
    return ""
