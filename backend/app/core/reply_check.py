"""
模型写的回复，哪些句子能发给客户。

有查询证据的轮次，正文由程序按记录和政策原文排版（business_facts.render_draft），模型写的
字以前一句都不发：编出来的数字到不了客户，但「请给一下订单号」和对的解释也一起没了。这里
逐句核对，能放行的放在排版资料的前面，其余的照旧不发。

放行只有两种：

  - 追问：整句只是向客户要资料，不带数字，也不夹带别的说法；
  - 业务记录的转述：至少有一个数字或日期，而且全都来自本轮核过的业务记录。

政策的转述一律不发，数字对得上也不发：「自提要提前 48 小时」里的 48 小时在政策里，但那是改期的
规定，自提是 24 小时。数字核得出，说的是哪条规定、有没有说反核不出，客户看下面的政策原文。

没有数字、又不是追问的断言（「已经开料了」）也核实不了，不发。这里只收紧不放宽：发出去的句子
之前已经过了 AnswerPolicy。拿不准一律不发，下面还有原始资料，少一句不会让客户没有答案。

靠业务记录作证的句子，说法也要对：所有的值出自同一格，除了连接词，每个词都得是这一格的字段名或值，
点了单号的只看这个单号的行。「余额 150 美元已结清」数字对得上，但记录里没有「结清」，不发。追问也
一样，整句只能由要资料的词组成。列一份不许说的词去拦总会漏，所以都反过来，只认能说的。
"""
from __future__ import annotations

import re
from collections.abc import Container, Iterable
from dataclasses import dataclass, field
from decimal import Decimal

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
        found.numbers.add((number if ":" in number else format(Decimal(number).normalize(), "f"), kind))
        found.rest += text[end:match.start()] + " "
        end = unit.end() if unit else match.end()
    found.rest += text[end:]
    return found


def _dated(day: _Date, known: Iterable[_Date]) -> bool:
    """回复没写年份时按月日对；写了年份而出处没写，算没有出处。"""
    return any(day[1:] == k[1:] and day[0] in (None, k[0]) for k in known)


# ── 句子的说法 ────────────────────────────────────────────────────────────────

_MATERIALS_ZH = frozenset("单号 订单号 合同号 柜号 编号 型号 照片 图片 截图 凭证 发票 签收单".split())
_MATERIAL = ("|".join(sorted(_MATERIALS_ZH, key=len, reverse=True)) +
             r"|(?:order|cabinet|job|contract|po|model|reference|tracking)\s+(?:numbers?|no\b)|photos?\b|pictures?\b|screenshots?\b|invoice\b|receipt\b")
# 只认祈使句和「能不能发一下」：「工厂发错了型号」里也有「发」和「型号」，但那是一个说法
_ASK = re.compile(
    rf"^(?:也|还|再)?(?:请|麻烦|烦请|劳烦|还请|方便)(?:您|你)?[^。]{{0,8}}?(?:提供|发|告诉|告知|补充|给)[^。]{{0,16}}?(?:{_MATERIAL})"
    rf"|^(?:请|麻烦|烦请)?(?:您|你)?(?:把|将)[^。]{{0,8}}?(?:{_MATERIAL})[^。]{{0,8}}?(?:发给我|发我|告诉我|提供给我)们?"
    rf"|^(?:发|提供|给)[^。]{{0,6}}?(?:{_MATERIAL})(?:也行|也可以|即可)$"
    rf"|^(?:(?:could|can|would|will)\s+you|please)\b[^.]{{0,24}}?\b(?:share|send|provide|tell|give|confirm)\b[^.]{{0,40}}?(?:{_MATERIAL})", re.I)
_SO_I_CAN = re.compile(r"\bso (?:that )?(?:i|we) can (?:check|look|verify|find)\b(.*)$", re.I)
# 「好让我查……」后面能接的：查单子、查政策适不适用。「查您的新门板何时发货」等于答应了换新
_TO_CHECK_EN = frozenset(
    "whether if that this the it your order orders delivery status record records details date policy rule applies apply "
    "to for on of up into".split())
# 还查不了、要去查的是什么，只认这些
_TO_CHECK_ZH = (r"(?:一下|您的|这单|这张|订单|柜子|柜体|门板|送货|签收|送达|送到|到货|发货|实际|日期|时间|进度|状态|情况|记录"
                r"|是否|是哪天|哪天|哪一天|什么时候|何时|的|和)*")
# 追问整句只能是「请您发」这样的开头，加上下面这些词。「请发照片，我们换门板」「please send it and I'll tell
# our manager」夹带的说法千变万化，拦不完，所以只认要资料用得着的词。词表里没有主语，也没有「可以」「给您」
# can、have：有了它们就能拼出第二句话，「请发照片我们可以给您门板」
_ASK_OPENING = re.compile(
    r"^(?:(?:could|can|would|will)\s+you\b|please\b)"
    r"|^(?:也|还|再)?(?:请|麻烦|烦请|劳烦|还请|方便)?(?:您|你)?(?:方便)?(?:先|再|也)?(?:给(?!您|你|我))?", re.I)
_IF_YOU_HAVE_IT = re.compile(r"\s+if you have (?:it|them|one)$", re.I)
_ASKING_ZH = frozenset(
    "您的 你的 先 再 也 还 一并 一起 一下 提供 发 发送 发来 告诉 告知 补充 给我 给我们 发我 告诉我 告诉我们 把 将 过来 "
    "这单 这张 这个 这笔 的 或 或者 和 以及 及 与 现场 整体 近照 清晰 原 原报修 报修 五金 问题 部位 订单 合同 柜子 柜体 门板 "
    "也行 也可以 即可 吗 好吗 付款日期 付款方式 退款原因 问题描述".split())
_ASKING_EN = frozenset(
    "please also kindly just share send provide tell give confirm me us with the a an your this that "
    "it them any one both all of for or and on in from order cabinet cabinets job contract po model reference tracking "
    "number numbers no photo photos picture pictures screenshot screenshots invoice receipt label labels missing damaged part "
    "parts item items door doors panel panels clear first here".split())
# 追问那句里可以带的别的分句：手边没有怎么办、现在还查不了、拿到之后去查。都不说业务上怎么了
_AROUND_ASK = re.compile(
    rf"^(?:可以|好的|您好|你好|sure|of course|hi|hello|thanks|thank you)$"
    rf"|^(?:如果|若|要是)?(?:您|你)?(?:手边|手头|暂时|现在)*(?:没有|有|找不到|记不清)(?:这单的?|对应的?|相关的?)?(?:{_MATERIAL})(?:的话)?$"
    rf"|^if you (?:have|can find|know) (?:it|them|one|(?:the|your) (?:{_MATERIAL}))$"
    rf"|^(?:目前|现在|暂时|这边)?(?:还|暂时)?(?:无法|不能|没法)(?:确认|查到|核实|查询){_TO_CHECK_ZH}$"
    # 要说明是拿到资料以后才去查：光说「我们确认送达」「我们可以确认送达」是在下结论
    rf"|^(?:(?:以便|方便)(?:我|我们)(?:再)?|(?:我|我们)(?:才能|才好|再))(?:帮您|为您|给您)?(?:查询?|核对|核实|确认){_TO_CHECK_ZH}$"
    rf"|^(?:我|我们)(?:可以|好)?(?:帮您|为您|给您)(?:查询?|核对){_TO_CHECK_ZH}$"
    r"|^(?:以及|和)?(?:付款日期|付款方式|退款原因|问题描述)(?:(?:、|和|以及)(?:付款日期|付款方式|退款原因|问题描述))*$", re.I)
_CLAUSE = re.compile(r"[，,；;：:]|\s[—–-]\s")

_DONE = re.compile(r"已|过了|(?<!不)了[，。！]?$|\b(?:has|have)\s+(?:been|already|\w+(?:ed|nt|ne)\b)|\b(?:was|were|is|been|already)\b|['’]ve\b", re.I)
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
# 剩下的字符也只认这些：「-$150」「>150」「150~200」里的符号会改变数的意思
_PLAIN_TEXT = re.compile(r"[a-z\u4e00-\u9fff\s,.:;!()'\"，。：；！（）、’“”]*", re.I)
_BULLET = re.compile(r"^\s*[-•·]\s+")
_NEGATED_EN = re.compile(r"\b(?:not|no|never|non|un|without|pending|awaiting|outstanding|unpaid|yet|to be)\b", re.I)
_NEGATED_ZH = "未不没无待应尚非"
# 记的是已经发生的事的字段（实际送达日期、paid_amount）。「退款金额」不算：它没说钱退了没有
_HAPPENED = re.compile(
    r"实际|已|\b(?:actual|delivered|shipped|dispatched|received|signed|installed|completed|finished|paid|refunded|cancell?ed|closed|sent)\b", re.I)


def _made_of(text: str, chinese: Container[str], english: Container[str]) -> bool:
    """这段话是不是只由给定的词组成。汉字没有空格，能拆成这些词就算。"""
    return (all(w in english for w in re.findall(r"[a-z]+", text.lower()))
            and all(_splits(run, chinese) for run in re.findall(r"[\u4e00-\u9fff]+", text)))


def _splits(run: str, words: Container[str]) -> bool:
    reached = {0}
    for i in range(len(run)):
        if i in reached:
            reached.update(j for j in range(i + 1, len(run) + 1) if run[i:j] in words)
    return len(run) in reached


def is_ask(sentence: str) -> bool:
    """整句只是向客户要资料。转人工时编排器也用它认出要摘掉的追问，两边口径一致。"""
    clauses = [c.strip() for c in _CLAUSE.split(sentence.strip().rstrip("。.！!？?")) if c.strip()]

    def only_asks(clause: str) -> bool:
        purpose = _SO_I_CAN.search(clause)
        if purpose:
            if not _made_of(purpose[1], (), _TO_CHECK_EN):
                return False
            clause = clause[:purpose.start()]
        if not _ASK.search(clause):
            return False
        clause = _ASK_OPENING.sub("", _IF_YOU_HAVE_IT.sub("", clause.strip()), count=1)
        return _made_of(clause, _ASKING_ZH | _MATERIALS_ZH, _ASKING_EN)

    return (any(only_asks(c) for c in clauses) and all(only_asks(c) or _AROUND_ASK.search(c) for c in clauses)
            and not _DONE.search(sentence))


# ── 证据 ──────────────────────────────────────────────────────────────────────

@dataclass
class _Cell:
    name: str               # 字段叫什么，中英文都算
    value: str
    values: Values
    of: set[str]            # 这一行是哪张单、哪个柜
    planned: bool = False   # 是计划，不是已经发生的

    def states(self, words: str) -> bool:
        """
        这些字是不是都出自这一格。

        名字拆开来意思会变：「Amount not fully paid」里有 paid，「退款金额」里有「退款」，加个「已」就成了
        已退款。所以只有记着已发生的事的字段可以拆开说；别的字段要说出完整的名字，也不能用「已」。
        带否定的，中文只认整个词，英文整段不认。
        """
        parts = [(part, bool(_NEGATED_EN.search(part)), re.findall(r"[\u4e00-\u9fff]+", part))
                 for part in f"{self.name}|{self.value}".lower().split("|")]
        happened = any(_HAPPENED.search(part) and not no and not any(c in part for c in _NEGATED_ZH) for part, no, _ in parts)
        names = [set(re.findall(r"[a-z]+", part)) for part, no, _ in parts if not no]
        english = set().union(*names)
        chinese = {run for _, _, runs in parts for run in runs}
        if happened:
            chinese |= {run[i:j] for run in chinese if not any(c in run for c in _NEGATED_ZH)
                        for i in range(len(run)) for j in range(i + 2, len(run) + 1)}
        else:
            used = set(re.findall(r"[a-z]+", words.lower())) - _LINKING_EN - {"planned", "scheduled"}
            if "已" in words or used and not any(name - _LINKING_EN and name - _LINKING_EN <= used for name in names):
                return False
        if self.planned:        # 名字里常没写「计划」，但句子必须说（why_not 会查）
            english, chinese = english | {"planned", "scheduled"}, chinese | {"计划"}
        words = _BULLET.sub("", words)
        return bool(_PLAIN_TEXT.fullmatch(words)) and _made_of(words, chinese | _LINKING_ZH, english | _LINKING_EN)


class _Records:
    """本轮核过的业务记录。"""

    def __init__(self, cells: Iterable[dict]):
        self.values = Values()
        self.read_at: set[_Date] = set()
        self.cells: list[_Cell] = []
        rows: dict[tuple, set[str]] = {}
        for cell in cells:
            row = rows.setdefault((cell.get("database"), cell.get("step_index"), cell.get("row_index")), set())
            row |= values_in(" ".join(map(str, [cell.get("value"), *(cell.get("entity_keys") or {}).values()]))).codes
            self.read_at |= values_in(str(cell.get("as_of") or "")).dates
            self.values.codes |= row
            # 计数要带「计数」字样；负数的正负号从句子里读不准。这两样只由程序排版
            if cell.get("unit") == "count" or str(cell.get("value")).lstrip().startswith(("-", "−")):
                continue
            meaning = cell.get("column_metadata") or {}
            name = "|".join(str(v) for v in (cell.get("field", "").replace("_", " "), meaning.get("label"),
                                             meaning.get("label_zh"), meaning.get("label_en")) if v)
            unit = str(cell.get("unit") or "")
            got = values_in(f"{cell.get('value')} {unit}")
            # orders.delivery_date 只叫「交付日期」，说明里才写着是计划送货日期
            about = f"{meaning.get('description') or ''} {meaning.get('business_usage') or ''}"
            planned = bool(_PLANNED.search(name) or _PLANNED.search(about) and not _HAPPENED.search(name))
            self.cells.append(_Cell(name, str(cell.get("value")), got, row, planned))
            self.values.dates |= got.dates
            self.values.numbers |= got.numbers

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
        """数字都对得上之后，说的是不是同一张单、同一个字段。"""
        rows = [c for c in self.cells if said.codes <= c.of]
        if not rows:
            return "other_record"
        # 没点单号，或者这张单有好几行：同一个字段有几个值就说不清是哪一个
        if not said.codes and len({frozenset(c.of) for c in rows}) > 1:
            return "which_record"
        why = "unverified_wording"
        for cell in rows:
            if not (all(_dated(d, cell.values.dates) for d in said.dates) and said.numbers <= cell.values.numbers):
                continue
            if len({c.value for c in rows if c.name == cell.name}) > 1:
                return "which_record"
            planned = bool(_PLANNED.search(sentence))
            if said.dates and (cell.planned and (not planned or _ACTUAL.search(sentence))
                               or planned and _ACTUAL.search(cell.name)):
                why = "planned_or_actual"
            elif cell.states(said.rest):
                return ""
        return why


@dataclass
class Checked:
    text: str
    kept: list[str] = field(default_factory=list)
    withheld: list[tuple[str, str]] = field(default_factory=list)      # (原因, 原句)


def check_reply(text: str, *, cells: Iterable[dict] = (), customer: str = "", asks: bool = True) -> Checked:
    """
    text 里能发给客户的句子，段落照旧。

    cells 是核过的业务记录。customer 只用来认单号：客户自己说的金额和日期不能当出处。
    asks=False 时追问也不发（这一轮要转人工，再要资料就自相矛盾了）。
    """
    records = _Records(cells)
    codes = values_in(customer).codes | records.values.codes
    result, lines = Checked(""), []
    for line in (text or "").splitlines():
        sentences, tail = split_sentences(line, final=True)
        kept = ""
        for sentence in [*sentences, tail]:
            if not sentence.strip():
                continue
            why = _why_not(sentence, records, codes, asks)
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


def _why_not(sentence: str, records: _Records, codes: set[str], asks: bool) -> str:
    said = values_in(records.without_read_time(sentence))
    if said.codes - codes:
        return "unknown_code"
    if not said.dates and not said.numbers:
        if not is_ask(sentence):
            return "nothing_to_check"
        return "" if asks else "ask_before_handoff"
    if not (all(_dated(d, records.values.dates) for d in said.dates) and said.numbers <= records.values.numbers):
        return "no_source"
    return records.why_not(sentence, said)
