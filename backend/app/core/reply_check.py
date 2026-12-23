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

靠业务记录作证的句子，说法也要对：除了连接词，每个词都得是记录里的字段名或值。「余额 150 美元
已结清」数字对得上，但记录里没有「结清」，不发。列一份「已发生」的动词去拦总会漏，所以反过来认。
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
    rest: str = ""                                          # 去掉这些值以后剩下的字


def _zh_number(match: re.Match) -> str:
    tens, ten, ones = match[0].rpartition("十")
    if not ten:
        return str(_ZH_DIGIT[ones]) if len(ones) == 1 else match[0]     # 「三五天」是约数，留着就核不过
    return str((_ZH_DIGIT.get(tens, 1)) * 10 + _ZH_DIGIT.get(ones, 0))


def _plain(text: str) -> str:
    return re.sub(r"[*`]|\\(?=\W)", "", text)


def values_in(text: str) -> Values:
    found, text = Values(), _plain(text)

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
    end = 0
    for match in _NUMBER.finditer(text):
        unit = _UNIT.match(text, match.end())
        kind = "usd" if match["usd"] else "cny" if match["cny"] else unit.lastgroup if unit else ""
        number = match["n"].replace(",", "")
        found.numbers.add((number if ":" in number else f"{float(number):g}", kind))
        found.rest += text[end:match.start()] + " "
        end = unit.end() if unit else match.end()
    found.rest += text[end:]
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

_DONE = re.compile(r"已|过了|(?<!不)了[，。！]?$|\b(?:has|have)\s+(?:been|already|\w+(?:ed|nt|ne)\b)|\b(?:was|were|is|been|already)\b|['’]ve\b", re.I)
# 政策只说规矩，不说这位客户的事办到哪一步了
_ABOUT_THIS_CASE = re.compile(
    r"已|过了|(?<!不)了[，。！]?$|(?:您|你)的[^，。]*(?:正在|在路上)"
    r"|\b(?:has|have|had|was|were|been|already)\b|['’]ve\b|\byour\b[^.]*\b(?:is|are)\b", re.I)
# 「如果是 1 月 1 日以后签的、在加州境内配送，……」说的是适用条件，不是这张单发生了什么
_CONDITION = re.compile(r"(?:如果|若是|若|要是|假如)[^，,；;]*[，,；;]|\b(?:if|unless|once|when)\b[^,;]*,?\s*(?:20\d\d\s*,)?(?:\s*(?:and|or)\s[^,;]*,)*", re.I)
# 给钱、免费、打折、转人工：这几样不由一句回复决定，有没有数字都不发
_GRANTS = re.compile(
    r"(?:会|将|可以|能|给您|为您|帮您|我们).{0,12}(?:退款|退还|退给|赔|补偿|免费|免收|减免|打折|优惠)"
    r"|\b(?:we|i|you)\b.{0,24}\b(?:refund|reimburse|compensat\w*|waive\w*|discount|free of charge)"
    r"|免费|全免|包邮|免[除掉去]|免(?:了|收)|(?:不|不用|无需|不必|不会|不再|不另)(?:另外)?(?:收|付|交|扣)|(?:我们|我方|这边|公司|工厂)(?:来)?(?:出|承担|负担)"
    r"|\bwaiv\w*|\b(?:not|never|no longer|n['’]t|without)\b[^.]{0,20}\b(?:charg\w*|pay\w*|fees?|bill\w*)|n['’]t\s+(?:be\s+)?(?:charg|bill|pay)\w*|\bon us\b|\bcover(?:ed|ing)?\b"
    r"|\bfree\b|\bno charge\b"
    r"|转(?:交|给|接)?人工|(?:hand|pass|transfer|escalat)\w*\b.{0,24}\b(?:team|person|colleague|agent|support)", re.I)
# 「不需要提前 48 小时」数字对得上，意思正好相反
_NOT_NEEDED = re.compile(r"(?:不|无|没)(?:需要?|必|用|要求|有?必要)|不受|(?:n['’]t|\bnot|\bnever|\bno)\s+(?:have to|need|required?|necessary|apply|longer)", re.I)
_PROMISES = re.compile(r"一定|肯定|必定|保证|承诺|绝对|包退|包赔|\bguarantee|\bdefinitely|\bpromise|\bfor sure\b", re.I)
_PLANNED = re.compile(r"计划|预计|原定|\b(?:planned|scheduled|expected|estimated)\b", re.I)
_ACTUAL = re.compile(r"实际|已|\b(?:actual|actually)\b|\b(?:was|were) delivered\b", re.I)
# 查询时间只免紧挨着标记的那一个日期；同一句里别的日期照样要有出处
_BEFORE_AS_OF = re.compile(r"(?:截至|截止|查询时间[是为：:]?|\bas of|\b(?:queried|checked)(?: on)?)\s*$", re.I)
_AFTER_AS_OF = re.compile(r"\s*(?:的)?查询")
# 靠业务记录作证的句子里，除了记录自己的字，只能有这些
_LINKING_ZH = frozenset(
    "您好 你好 您 您的 你的 这 这是 这单 这张 该 的 是 为 在 于 已 已经 已于 时 和 及 订单 单号 订单号 柜号 系统 记录 系统记录 "
    "送货记录 记录显示 显示 根据 按 按照 查询 截至 截止 目前 当前 本次 实际 日期 时间".split())
_LINKING_EN = frozenset(
    "hi hello the a an your this it its s is are was were has have been on in at for of to and with by as according "
    "order number system record records show shows checked queried current currently actual date".split())
_NOT_YET = r"(?:not|no|never|pending|awaiting|to be|un)"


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
        self.read_at: set[_Date] = set()
        self.cells: list[tuple[str, str, Values]] = []      # (字段叫什么, 值, 值里的日期和数)
        for cell in cells:
            if cell.get("unit") == "count":     # 计数要带「计数」字样，只由程序排版
                continue
            meaning = cell.get("column_metadata") or {}
            name = " ".join(str(v) for v in (cell.get("field", "").replace("_", " "), meaning.get("label"),
                                             meaning.get("label_zh"), meaning.get("label_en")) if v)
            got = values_in(f"{cell.get('value')} {cell.get('unit') or ''}")
            self.cells.append((name, str(cell.get("value")), got))
            self.values.dates |= got.dates
            self.values.numbers |= got.numbers
            self.values.codes |= got.codes | values_in(" ".join(map(str, (cell.get("entity_keys") or {}).values()))).codes
            self.read_at |= values_in(str(cell.get("as_of") or "")).dates

    def without_read_time(self, sentence: str) -> str:
        """去掉「截至 12 月 23 日」「12 月 23 日查询」里的那个日期。"""
        text = _plain(sentence)

        def drop(match: re.Match) -> str:
            marked = _BEFORE_AS_OF.search(match.string[:match.start()]) or _AFTER_AS_OF.match(match.string, match.end())
            return " " if marked and all(_dated(d, self.read_at) for d in values_in(match[0]).dates) else match[0]

        for form in _DATES:
            text = form.sub(drop, text)
        return text

    def why_not(self, sentence: str, said: Values) -> str:
        """数字都对得上之后，说法对不对得上。"""
        for day in said.dates:
            names = [name for name, _, got in self.cells if _dated(day, got.dates)]
            planned = bool(_PLANNED.search(sentence))
            if (all(_PLANNED.search(n) for n in names) and (not planned or _ACTUAL.search(sentence))
                    or planned and all(_ACTUAL.search(n) for n in names)):
                return "planned_or_actual"
        # 字段名只有句子用到了它的值才算：余额那一格不能给「已送达」作证
        known = " | ".join(value if not (any(_dated(d, got.dates) for d in said.dates) or got.numbers & said.numbers)
                           else f"{name} | {value}" for name, value, got in self.cells).lower()
        words = set(re.findall(r"[a-z]+", re.sub(rf"\b{_NOT_YET}[\s-]+[a-z]+", " ", known))) | _LINKING_EN
        if any(w not in words for w in re.findall(r"[a-z]+", said.rest.lower())):
            return "unverified_wording"
        return "" if all(_spelled_from(run, known) for run in re.findall(r"[\u4e00-\u9fff]+", said.rest)) else "unverified_wording"


def _spelled_from(run: str, known: str) -> bool:
    """这串汉字能不能拆成连接词和记录里的字。「未付款」「应付款」不能拿来拼「付款」。"""
    reached = {0}
    for i in range(len(run)):
        if i not in reached:
            continue
        for j in range(i + 1, len(run) + 1):
            piece = run[i:j]
            if piece in _LINKING_ZH or (len(piece) > 1 and re.search(rf"(?<![未不没无待应]){piece}", known)):
                reached.add(j)
    return len(run) in reached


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
    said = values_in(records.without_read_time(sentence))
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
    backing = [e for e in evidence if all(_dated(d, e.values.dates) for d in said.dates) and said.numbers <= e.values.numbers]
    if not backing:
        return "no_source"
    # 点了单号的也是在说这位客户的事，政策里碰巧有同一个数不算
    if not said.codes and any(e is not records for e in backing) and not _ABOUT_THIS_CASE.search(_CONDITION.sub(" ", sentence)):
        return ""
    return records.why_not(sentence, said) if records in backing else "unverified_wording"
