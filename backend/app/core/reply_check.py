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

靠业务记录作证的句子，说法也要对：所有的值出自同一格，除了连接词，每个词都得是这一格的字段名或值，
点了单号的只看这个单号的行。「余额 150 美元已结清」数字对得上，但记录里没有「结清」，不发。追问也
一样，整句只能由要资料的词组成。列一份不许说的词去拦总会漏，所以都反过来，只认能说的。
"""
from __future__ import annotations

import re
from collections.abc import Container, Iterable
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

_MATERIALS_ZH = frozenset("单号 订单号 合同号 柜号 编号 型号 照片 图片 截图 凭证 发票 签收单".split())
_MATERIAL = ("|".join(sorted(_MATERIALS_ZH, key=len, reverse=True)) +
             r"|(?:order|cabinet|job|contract|po|model|reference|tracking)\s+(?:numbers?|no\b)|photos?\b|pictures?\b|screenshots?\b|invoice\b|receipt\b")
# 只认祈使句和「能不能发一下」：「工厂发错了型号」里也有「发」和「型号」，但那是一个说法
_ASK = re.compile(
    rf"^(?:也|还|再)?(?:请|麻烦|烦请|劳烦|还请|方便)(?:您|你)?[^。]{{0,8}}?(?:提供|发|告诉|告知|补充|给)[^。]{{0,16}}?(?:{_MATERIAL})"
    rf"|^(?:请|麻烦|烦请)?(?:您|你)?(?:把|将)[^。]{{0,8}}?(?:{_MATERIAL})[^。]{{0,8}}?(?:发给我|发我|告诉我|提供给我)们?"
    rf"|^(?:发|提供|给)[^。]{{0,6}}?(?:{_MATERIAL})(?:也行|也可以|即可)$"
    rf"|^(?:(?:could|can|would|will)\s+you|please)\b[^.]{{0,24}}?\b(?:share|send|provide|tell|give|confirm)\b[^.]{{0,40}}?(?:{_MATERIAL})", re.I)
_SO_I_CAN = re.compile(r"\bso (?:that )?(?:i|we) can (?:check|look|verify|find)\b(?:(?!\b(?:and|then|but|will|before)\b|['’]ll\b).)*$", re.I)
# 追问整句只能由这些词组成。「请发照片，我们换门板」「please send it and I'll tell our manager」夹带的
# 说法千变万化，拦不完，所以只认要资料用得着的词
_ASKING_ZH = frozenset(
    "请 麻烦 烦请 劳烦 还请 方便 您 你 您的 你的 先 再 也 还 一并 一起 一下 提供 发 发送 发来 告诉 告知 补充 给 给我 把 将 过来 "
    "我 我们 这单 这张 这个 这笔 的 或 或者 和 以及 及 与 现场 整体 近照 清晰 原 原报修 报修 五金 问题 部位 订单 合同 柜子 柜体 门板 "
    "也行 也可以 即可 可以 能 吗 好吗 付款日期 付款方式 退款原因 问题描述".split())
_ASKING_EN = frozenset(
    "could can would will you please also kindly just share send provide tell give confirm me us with the a an your this that "
    "it them any one both all of for or and on in from order cabinet cabinets job contract po model reference tracking "
    "number numbers no photo photos picture pictures screenshot screenshots invoice receipt label labels missing damaged part "
    "parts item items door doors panel panels clear if you have so first here".split())
# 追问那句里可以带的别的分句：手边没有怎么办、现在还查不了、拿到之后去查。都不说业务上怎么了
_AROUND_ASK = re.compile(
    rf"^(?:可以|好的|您好|你好|sure|of course|hi|hello|thanks|thank you)$"
    rf"|^(?:如果|若|要是)?(?:您|你)?(?:手边|手头|暂时|现在)*(?:没有|有|找不到|记不清)[^。]{{0,6}}?(?:{_MATERIAL})(?:的话)?$"
    rf"|^if you (?:have|can find|know) (?:it|them|one|(?:the|your) (?:{_MATERIAL}))$"
    r"|^(?:目前|现在|暂时|这边)?(?:还|暂时)?(?:无法|不能|没法)(?:确认|查到|核实|查询)[^。但会后我给换所因]{0,30}$"
    r"|^(?:以便|方便)?(?:我|我们)(?:才能|好|可以|再)?(?:帮您|为您|给您)?(?:查询?|核对|核实|确认)(?:一下|这单|订单|送货|签收|送达|到货|实际|日期|进度|状态|情况|记录|的|和)*$"
    r"|^(?:以及|和)?(?:付款日期|付款方式|退款原因|问题描述)[^。]{0,10}$", re.I)
# 政策只能说规矩。拿它的数去说货什么时候到、哪天装好，就是编了一个交期
_FULFILMENT = re.compile(
    r"(?:您|你)的(?:柜|订单|货|门|台面|补件|配件|五金|包裹)|送到|送达|到货|到家|上门|发货|发出|出货|出厂|交付|交货|装好|做好|完工|生产|排产|开料"
    r"|(?:内|后|能|会|就)(?:可以?|能|会|就)*(?:送|到|发|安装|装|做)|(?:送货|配送|安装|生产)(?:只?需要?|只?要|大概|大约|约|是|在|为)"
    r"|\byour\s+(?:\w+\s+){0,2}(?:cabinets?|orders?|doors?|panels?|parts?|countertops?|replacements?|shipments?|packages?|items?)\b"
    r"|\bdeliver(?:ed|s)\b|\bship(?:s|ped|ping)?\b|\barriv\w*|\binstalled\b|\bready\b|\bcomplet\w*|\bfinish\w*|\breplaced\b|\bsent\b"
    r"|\bexpect\w*|\btakes?\b|\b(?:reach|get to) you\b|\b(?:delivery|installation|production)\s+(?:is|will|would|should|can|in|within|on|by)\b", re.I)
_CLAUSE = re.compile(r"[，,；;：:]|\s[—–-]\s")

_DONE = re.compile(r"已|过了|(?<!不)了[，。！]?$|\b(?:has|have)\s+(?:been|already|\w+(?:ed|nt|ne)\b)|\b(?:was|were|is|been|already)\b|['’]ve\b", re.I)
# 政策只说规矩，不说这位客户的事办到哪一步了
_ABOUT_THIS_CASE = re.compile(
    r"已|过了|(?<!不)了[，。！]?$|(?:您|你)的[^，。]*(?:正在|在路上)"
    r"|\b(?:has|have|had|was|were|been|already)\b|['’]ve\b|\byour\b[^.]*\b(?:is|are)\b", re.I)
# 「如果是 1 月 1 日以后签的、在加州境内配送，……」说的是适用条件，不是这张单发生了什么
# 从句要有逗号收尾才去得掉；once / when 说的常是已经发生的事，不算条件
_CONDITION = re.compile(r"(?:如果|若是|若|要是|假如)[^，,；;]*[，,；;]|\b(?:if|unless)\b[^,;]*[,;](?:\s*20\d\d\s*,)?(?:\s*(?:and|or)\s[^,;]*,)*", re.I)
# 政策常是中文、回复是英文，没法像记录那样逐词对。退钱、没收、取消这类后果说偏了代价最大，
# 不管政策里有没有，都不用模型的话转述，客户看下面的原文
_CONSEQUENCE = re.compile(
    r"退款|退还|退回|退钱|返还|定金|订金|押金|没收|作废|取消|赔|补偿|违约|罚|抵扣|减免"
    r"|\b(?:non-?)?refund\w*|\bforfeit\w*|\bcancel\w*|\bdeposits?\b|\breimburs\w*|\bcompensat\w*|\bpenalt\w*"
    r"|\bcredit(?:s|ed)?\b|\bvoid(?:s|ed)?\b|\bmoney back\b|\b(?:get|give|pay|return)\w*\b[^.]{0,20}\bback\b", re.I)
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
_PROMISES = re.compile(r"(?:我们?|我方)(?:这边)?(?:会|将)|会(?:给|为|帮)(?:您|你)|\b(?:i|we)(?:\s+will|\s+shall|['’]ll)\b|一定|肯定|必定|保证|承诺|绝对|包退|包赔|\bguarantee|\bdefinitely|\bpromise|\bfor sure\b", re.I)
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
        clause = _SO_I_CAN.sub("", clause)
        return bool(_ASK.search(clause)) and _made_of(clause, _ASKING_ZH | _MATERIALS_ZH, _ASKING_EN)

    return (any(only_asks(c) for c in clauses) and all(only_asks(c) or _AROUND_ASK.search(c) for c in clauses)
            and not _DONE.search(sentence) and not _GRANTS.search(sentence) and not _PROMISES.search(sentence))


# ── 证据 ──────────────────────────────────────────────────────────────────────

class _Evidence:
    """一份能当出处的东西：一篇政策，或者本轮核过的业务记录。"""

    def __init__(self, text: str):
        self.values = values_in(text)


@dataclass
class _Cell:
    name: str               # 字段叫什么，中英文都算
    value: str
    values: Values
    of: set[str]            # 这一行是哪张单、哪个柜

    def states(self, words: str) -> bool:
        """这些字是不是都出自这一格。「未付款」「应付款」不能拿来给「付款」作证。"""
        known = f"{self.name} | {self.value}".lower()
        english = set(re.findall(r"[a-z]+", re.sub(rf"\b{_NOT_YET}[\s-]+[a-z]+", " ", known)))
        chinese = {run[i:j] for run in re.findall(r"[\u4e00-\u9fff]+", known) for i in range(len(run))
                   for j in range(i + 2, len(run) + 1) if not i or run[i - 1] not in "未不没无待应"}
        return _made_of(words, chinese | _LINKING_ZH, english | _LINKING_EN)


class _Records(_Evidence):
    def __init__(self, cells: list[dict]):
        super().__init__("")
        self.read_at: set[_Date] = set()
        self.cells: list[_Cell] = []
        rows: dict[tuple, set[str]] = {}
        for cell in cells:
            row = rows.setdefault((cell.get("database"), cell.get("step_index"), cell.get("row_index")), set())
            row |= values_in(" ".join(map(str, [cell.get("value"), *(cell.get("entity_keys") or {}).values()]))).codes
            self.read_at |= values_in(str(cell.get("as_of") or "")).dates
            self.values.codes |= row
            if cell.get("unit") == "count":     # 计数要带「计数」字样，只由程序排版
                continue
            meaning = cell.get("column_metadata") or {}
            name = " ".join(str(v) for v in (cell.get("field", "").replace("_", " "), meaning.get("label"),
                                             meaning.get("label_zh"), meaning.get("label_en")) if v)
            unit = str(cell.get("unit") or "")
            got = values_in(f"{cell.get('value')} {unit}")
            self.cells.append(_Cell(name, str(cell.get("value")), got, row))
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
            if said.dates and (_PLANNED.search(cell.name) and (not planned or _ACTUAL.search(sentence))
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
        if not is_ask(sentence):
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
        if _FULFILMENT.search(_CONDITION.sub(" ", sentence)):
            return "policy_as_schedule"
        return "policy_consequence" if _CONSEQUENCE.search(sentence) else ""
    return records.why_not(sentence, said) if records in backing else "unverified_wording"
