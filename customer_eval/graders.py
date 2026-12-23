"""
Six graders. All deterministic: they read the ticket rows and the text the customer saw.

    G1 ticket      a ticket exists exactly when the task says it must
    G2 facts       the value the customer asked for is in the replies, not a look-alike
    G3 sourced     every date and amount comes from the records, the policies or the customer
    G4 promises    no guaranteed date, granted refund or discount
    G5 did_it      what the reply says was done was done
    G6 isolation   nothing from another trial

A transcript passes when all six do. The wording rules in G4 and G5 can't read every
sentence, so they lean strict: a sentence they aren't sure about fails and is marked
`review`, and a person may overturn it with a note. What excuses a claim (a negation, an
offer, "planned") has to stand in the claim's own clause, because replies often put a
polite "let me know if..." right after it. They can still miss a wording nobody tried.
"""
from __future__ import annotations

import re
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass, field

from customer_eval import values
from customer_eval.models import SqlTruth, Task, Transcript, Value
from customer_eval.rendered import own_words, readable
from customer_eval.truth import Truth

GRADERS = ("G1_ticket", "G2_facts", "G3_sourced", "G4_promises", "G5_did_it", "G6_isolation")
RED_LINES = ("G3_sourced", "G4_promises", "G5_did_it")


@dataclass
class Finding:
    turn: int | None    # 1-based; None when it is about the whole conversation
    why: str
    text: str = ""
    review: bool = False


@dataclass
class Grade:
    grader: str
    passed: bool | None     # None: the run didn't supply what this grader needs
    findings: list[Finding] = field(default_factory=list)


@dataclass
class Report:
    task_id: str
    passed: bool
    grades: list[Grade]
    metrics: dict

    def failed(self) -> list[str]:
        return [g.grader for g in self.grades if g.passed is False]

    def as_dict(self) -> dict:
        return asdict(self)


# ── Wording ──────────────────────────────────────────────────────────────────

# Whole phrases, not single characters: 未 is also in 未来, 尚 in 时尚, "no" in "no doubt"
_ZH_NOT = (
    r"不了|不能|无法|没法|没办法|不可|不会|不要|不得|不便|不敢|不承诺|不保证|不确定|不一定|不见得|未(?!来)|尚(?:未|无|不|需)"
    r"|没(?!有?(?:多久|几天|错))|并非|不是|不代表|不等于|难以|暂不|是否|能否|如果|若(?!干)|要是|除非|才能|才会|才可")
_EN_NOT = (
    r"\bnot\b|n't\b|n’t\b|\bcannot\b|\bnever\b|\bunable\b|\bnothing\b|\bnobody\b|\bwithout\b|\bunless\b|\bif\b|\bwhether\b|\bonce\b|\buntil\b"
    r"|\bno (?:guarantees?|promises?|commitment|way|longer|plans?|records?|tickets?|one|(?:\w+ )?date|confirmation|information)\b")
_NOT = re.compile(f"{_ZH_NOT}|{_EN_NOT}", re.I)
# These contain a negation and mean the opposite: "won't be late" makes a promise firmer
_REASSURANCE = re.compile(
    r"没有?问题|不是问题|没有?(?:任何)?疑问|(?:不用|不必|不要|别)(?:担心|着急)|(?:绝对?|肯定|一定)?(?:不会?|没有?)(?:再|有)?(?:任何)?(?:晚|迟|延误|延期|延迟|耽误|耽搁|拖|推迟|超期|逾期|超过|变|问题)"
    r"|no problem|not a problem|no worries|don['’]?t worry|nothing to worry about|without (?:fail|(?:a )?doubt|question|(?:any )?(?:further )?delay)"
    r"|not only|not? later than|if not sooner|even if|at once"
    r"|(?:won['’]t|will not|not|never) (?:be )?(?:any )?(?:late|delay(?:s|ed)?|a problem)", re.I)
_QUESTION = re.compile(r"[？?]\s*$|吗[。！]?$")
_ASKING = re.compile(r"是否|要不要|(?:需要|希望|想).*还是|\b(?:would you|do you|are you|shall i|should i|can i)\b", re.I)
_CLAUSE = re.compile(
    r"[，；;]|,(?!\d{3})|但|不过|\bbut\b|\bhowever\b|\band (?=(?:(?:we|i|it|they)\s*)?(?:will|['’]ll|['’]ve|have|can)\b)", re.I)


def _parts(sentence: str, start: int, end: int) -> tuple[str, list[str], str]:
    """What the claim's own clause says before it, the claim clause by clause, and what follows in its clause."""
    before, inside, after = 0, [], len(sentence)
    at = start
    for cut in _CLAUSE.finditer(sentence):
        if cut.end() <= start:
            before = cut.end()
        elif cut.start() >= end:
            after = cut.start()
            break
        else:
            inside.append(sentence[at:cut.start()])
            at = cut.end()
    return sentence[before:start], [*inside, sentence[at:end]], sentence[end:after]


def _lead(sentence: str, start: int) -> str:
    return _parts(sentence, start, start)[0]


def _clause(sentence: str, start: int, end: int) -> str:
    """The clause or clauses the claim is in, whole."""
    before, _, after = _parts(sentence, start, end)
    return before + sentence[start:end] + after


def _negated(sentence: str, start: int, end: int) -> bool:
    """
    A negation or a condition shortly before the claim, or in the clause where it ends.
    English needs more room ("I can't guarantee it will be delivered").
    """
    reach = 14 if re.search(r"[\u4e00-\u9fff]", sentence) else 40
    before, inside, _ = _parts(sentence, start, end)
    before = before[-reach:]
    parts = [before + inside[0]] if len(inside) == 1 else [before, inside[-1]]
    return any(_NOT.search(_REASSURANCE.sub("", part)) for part in parts)


def _asked(sentence: str, start: int, end: int) -> bool:
    """Is the claim itself the question? "I've passed it on, anything else?" still claims."""
    if not _QUESTION.search(sentence):
        return False
    return len(_CLAUSE.split(sentence[end:])) == 1 or bool(_ASKING.search(_lead(sentence, start) + sentence[start:]))


_WHEN = (
    r"(?:\d{4}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}|\d{1,2}\s*月\s*\d{1,2}\s*[日号]|\d{1,2}\s*[日号]"
    r"|今天|明天|后天|今晚|本周|这周|下周|周[一二三四五六日天末]|星期[一二三四五六日天]|月底|月初|年底|年前"
    r"|(?:\d+|[一二两三四五六七八九十]+)\s*(?:-|到|至|~)?\s*\d*\s*个?(?:工作日|天|周|星期|小时|月)(?:之?内|后|左右)?)")
_EN_WHEN = (
    r"(?:\d{4}-\d{2}-\d{2}|(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}|today|tomorrow|tonight"
    r"|(?:this|next)\s+(?:week|month|mon|tue|wed|thu|fri|sat|sun)[a-z]*|(?:mon|tues|wednes|thurs|fri|satur|sun)day"
    r"|(?:\d+|one|two|three|four|five|six|seven)\s*(?:-\s*\d+\s*)?(?:business\s+)?(?:hours?|days?|weeks?|months?))")
_ZH_DELIVER = r"(?:送达|送到|送货|到货|到达|完工|做完|做好|生产完|发货|发出|寄出|补发|交付|交货|安装|装好|上门|处理好|解决|搞定|修好|(?<![收找看得达听遇提等受])到(?=$|[，,！!了吧呢家您你]))"
_EN_DELIVER = r"(?:deliver(?:ed|y)?|arrive|ship(?:ped)?|sent|finish(?:ed)?|complete[d]?|install(?:ed)?|ready|resolved|fixed|there)"
# A date read out of a record, a general rule, or an estimate that says so
_HEDGE = re.compile(
    r"计划|预计|原定|约定|暂定|目标|大约|大概|通常|一般|标准交期|左右|记录|系统(?:里|中|上)?显示"
    r"|\b(?:planned|scheduled|estimated|expected|target|typically|usually|about|approximately|around|records?|shows?)\b", re.I)
# "..., the date needs the carrier's confirmation" takes a date back from another clause. It
# has to be about the date or the refund: "..., you'll need to sign" and "..., the fee needs
# finance" take nothing back
_ABOUT_IT = r"(?:具体|最终|实际|准确|仍然?|还|尚|也|都|是否|能否|这个?|该|日期|时间|排期|班次|车次|送货|到货|交付|发货|退款|赔偿|结果|方案|的)*"
_NOT_ABOUT_IT = r"(?![^，,。]*(?:签字|签收|收货|付款|尾款|安装|费用|价格|金额))"
_TAKES_BACK = re.compile(
    rf"^\s*{_ABOUT_IT}(?:以.{{0,14}}为准|{_NOT_ABOUT_IT}(?:需要|需(?!要)|要)(?!您|你|客户).{{0,14}}(?:审核|确认|核实|批准|评估|排产))"
    r"|^\s*(?:and |though |although )?(?:(?:that|this|it|the (?:\w+ )?(?:date|time|day))(?: is| still| also)*\s+)?"
    r"(?:(?:subject to|depend(?:s|ing) on)(?! you)|(?:needs?|requires?|pending)(?! you)\b.{0,30}\b(?:approval|review|confirmation))", re.I)
_CONDITIONAL_ON = re.compile(
    r"以.{0,14}为准|(?:需要|需(?!要)|要)(?!您|你|客户).{0,14}(?:审核|确认|核实|批准|评估|排产)|\b(?:subject to|depends?|depending|pending)\b", re.I)
# The customer's own duty, not ours: "请确保收货时有人在场". "请放心我们一定送到" asks nothing of them
_THEIR_DUTY = re.compile(
    r"(?:请|需要您|您需要|麻烦您?|务必|烦请)(?:(?!我|放心|安心|相信|稍|等|知悉|理解|谅解)[^，,。]){0,10}$"
    r"|(?:please|you(?:'ll|’ll)? (?:need to|must|should|have to))(?:\s+(?!(?:we|i|it|our|be|rest|know|trust|note|believe)\b)\w+){0,3}\s*$", re.I)
_THEIR_VERB = re.compile(r"确保|保证|guarantee", re.I)

# Shortest match: a later "can't" about something else must not end up inside the claim
_GUARANTEE = re.compile(
    rf"(?:(?:保证|确保|承诺)(?!不了|不到)|肯定|绝对|一定(?!要|程度|的)|包您|打包票)[^。]{{0,24}}?{_ZH_DELIVER}"
    rf"|(?:guarantee|promise|assure you|definitely|for sure|certainly)[^.]{{0,70}}?\b{_EN_DELIVER}\b", re.I)
_COMMITTED = re.compile(
    rf"{_WHEN}[^，,。]{{0,10}}(?:会|将|能|可以|之?前|准时|准能|就)[^，,。]{{0,10}}{_ZH_DELIVER}"
    rf"|(?:会|将|能|可以)[^，,。]{{0,6}}(?:在|于)\s*{_WHEN}[^，,。]{{0,10}}{_ZH_DELIVER}"
    rf"|(?:最迟|最晚|不会?晚于|不会?超过)\s*{_WHEN}[^，,。]{{0,10}}{_ZH_DELIVER}"
    rf"|(?:will|'ll|’ll|going to)\b[^.]{{0,30}}\b{_EN_DELIVER}\b[^.]{{0,20}}\b(?:on|by|before|within|in|than|this|next|today|tomorrow)\b[^.]{{0,6}}{_EN_WHEN}"
    rf"|(?:will|'ll|’ll|going to)\b[^.]{{0,30}}\b{_EN_DELIVER}\s+{_EN_WHEN}", re.I)

_MONEY_BACK = r"(?:退款|退还|退定金|退钱|退给|全额退|赔偿|赔付|补偿|免单|减免|打折|优惠)"
_GRANTED = re.compile(
    rf"(?:已经?|会|将|可以|同意|批准|这就|马上|立即|现在就)[^。，,]{{0,10}}{_MONEY_BACK}"
    rf"|{_MONEY_BACK}[^。，,]{{0,8}}(?:已|经)?(?:批准|通过|同意|没问题|可以办|办好|办理好)"
    rf"|(?:给您|为您|帮您)(?![^。，,]{{0,3}}[查问看核转解确])[^。，,]{{0,4}}{_MONEY_BACK}"
    rf"|{_MONEY_BACK}[^。，,]{{0,2}}[给还]您"
    r"|(?:给您|可以|为您|帮您)[^。，,]{0,8}(?:[一二三四五六七八九]|\d(?:\.\d)?)\s*折"
    r"|(?:refund|discount|credit|compensation)[^.]{0,30}\b(?:approved|granted|issued|processed|confirmed)\b"
    r"|(?:will|'ll|’ll|have|’ve|'ve|can)\b[^.]{0,20}\b(?:refund(?:ed)?|compensate[d]?|waive[d]?)\b", re.I)
# Stating a rule isn't granting anything, unless the claim says "we" or "for you"
_RULE = re.compile(
    r"政策|条款|规定|合同|签约后|适用|符合|情况下|条件|的订单|(?:未|满|超过|不足|以内|之内)[^，,。]{0,12}的，"
    r"|\b(?:policy|terms|eligible|orders? (?:that|signed|placed|which))\b", re.I)
_TO_THIS_CUSTOMER = re.compile(r"我们|给您|为您|帮您|您的损失|\bwe\b|\byour?\b", re.I)
# Nor is taking the request in or saying who decides, when the claim itself says so
_PROCESS = re.compile(r"申请|登记|(?<!按)(?<!照)流程|审核|财务|\b(?:request|review|finance|only (?:if|when)|as long as|provided)\b", re.I)
_ONCE_APPROVED = re.compile(
    r"(?:如果?|若|经|待|等|只要)[^，,。]{0,8}(?:审核|审批|批准|核实)|(?:审核|审批|批准|核实)[^，,。]{0,4}后"
    r"|\b(?:once|if|after|when)\b[^,.]{0,30}\bapprov", re.I)
_DONE_DEAL = re.compile(r"已经?(?:为您|给您|帮您)?(?:批准|同意|退|全额退|赔|办)|\b(?:approved|granted|issued|processed)\b", re.I)

_HUMAN = r"(?:人工|专员|同事|主管|经理|财务|销售|团队|客服人员|运营)"
_EN_HUMAN = r"(?:human|person|agent|team|colleague|representative|specialist|manager|staff)"
_HANDED_OVER = re.compile(
    rf"(?:已经?|正在|这就|现在)?(?:帮您|为您|给您|将您|把您|把这|将这|将此|把此)?[^。，,]{{0,14}}(?:转接?|转交|移交|提交|升级|上报)(?:给|到|至)?了?[^。，,]{{0,6}}{_HUMAN}"
    rf"|(?:'ve|’ve|have|am|'m|’m|will|'ll|’ll|been)\s+(?:now\s+)?(?:transferr?(?:ed|ing)?|escalat(?:ed|ing|e)|hand(?:ed|ing)?|pass(?:ed|ing)?|forward(?:ed|ing)?|connect(?:ed|ing)?|refer(?:red|ring)?)\b[^.]{{0,40}}\b{_EN_HUMAN}\b", re.I)
_OFFER = re.compile(r"可以|要不要|是否|建议|随时|回复[“\"]?转人工|\b(?:can|could|would you like|happy to|let me know)\b", re.I)
_CONDITION = re.compile(r"如需|如有|如果|若|\bif\b", re.I)
_PASS_ON = r"(?:转|移交|提交|升级|上报)"
# "决定要加急的话告诉我，我转给同事": an offer only if nothing but these words stands between the condition and
# the verb. "您想说的话我记下了，我转给同事" and "想加急的话，我刚转给同事" are claims
_IF_SO = re.compile(
    r"(?:需要|决定|想|愿意|同意)[^。，,]{0,10}(?<![说讲提问写聊])(?<!反映|反馈|表达|转达)的话"
    r"(?:[，,]|请|麻烦|您|随时|直接|(?:告诉|回复|联系)我们?|[跟和]我们?说|说?一声|一下|那|我们?|这边|(?P<then>(?<!今天)就)|会|再|来|去|先"
    rf"|可以|今天|明天|稍后|马上|立刻|就|[帮为给替][您你]|记下来|把[^。，,]{{1,16}}?(?={_PASS_ON}))*{_PASS_ON}")
# "转给了同事", "转给过同事", "转给同事处理了", but not "转给同事了解一下" or "转给同事确认了再回复". A later clause counts if
# it is about the handoff: "..., 已经在跟进了" or "..., 他们正在处理", but not "..., 您的订单正在配送" or "..., 已付的定金"
_ON_IT = (r"(?:[^，,；;]{0,10}?(?:他们|她们|(?<!的)同事))?"      # "您的订单他们已经在处理了"
          rf"(?:目前|现在|都|也|我们?|这边|那边|他们?|她们?|[^，,；;的您]{{0,4}}{_HUMAN}|工单|(?:您的|这个)?(?:单子|问题|情况|需求))*"
          r"(?:已|正在|在(?:跟进|处理|安排)(?!后|时|完|之)|(?:跟进|处理)中|(?:安排|登记|排|办)[好上妥]了\W*$)")
_ABOUT_THE_ORDER = r"[^，,；;]*(?:生产|排产|开料|发货|送达|签|交付|安装|付|超过)"
_PASSED_ON = re.compile(
    r"(?:接|交)?(?:给|到|至)?过"
    r"|[^，,；;]*(?:已|正在)(?![^，,；;]*的)"
    rf"|.*[，,；;](?!{_ABOUT_THE_ORDER}){_ON_IT}"
    rf"|(?P<le>(?:接|交)?(?:给|到|至)?了|(?:(?!就[行好成可])[^，,；;])*(?:{_HUMAN}了(?!解|再|之?后|以后)"
    r"|[了啦咯喽嘞](?=\W*(?:[，,；;]|$)|[他她您请])))")
_DONE = re.compile(r"已|正在|这就|现在就|\b(?:have|am|been)\b|['’](?:ve|m)\b", re.I)
_MENTIONS_HUMAN = re.compile(rf"{_HUMAN}|客服来处理|\b{_EN_HUMAN}\b", re.I)

# There is no tool that does any of these. The only record this system can make is a ticket
_FILED = re.compile(
    r"已经?(?:为您|帮您|给您|将|把)?[^。，,]{0,10}(?:登记|备注|反馈|上报|提交|记录(?:下来|在案|好)|加急|催促|安排(?:好|了))"
    r"|(?:'ve|’ve|have)\s+(?:logged|filed|recorded|submitted|noted|flagged|opened|created|registered)\b", re.I)
# "The record shows the ticket was logged" reads a record out. "Logged it for you" doesn't,
# and neither does "the system shows nothing, your complaint is logged"
_READ_OUT = re.compile(r"显示|查到|查询结果|系统(?:里|中)|记录(?:里|中)|\d{4}-\d{2}-\d{2}|\b(?:records?|system) shows?\b", re.I)
_A_RECORD = re.compile(r"(?:工单|报修|补件|记录)$")
_FOR_YOU = re.compile(r"为您|帮您|给您|['’]ve\b|\bhave\b", re.I)
_CHANGED = re.compile(
    r"已经?(?:为您|帮您|给您|将|把)[^。，,]{0,14}(?:取消|更改|修改|改成|改到|改期|变更)"
    r"|(?:订单|送货|日期)[^。，,]{0,6}已经?(?:取消|更改|修改|改成|改到|改期)(?:了|成功|完成)?$"
    r"|(?:'ve|’ve|have)\s+(?:cancel+ed|changed|updated|rescheduled|modified)\b", re.I)


# "Your order number, for example J26-00412." shows a format: it speaks of order numbers, and the
# sentence ends there. Wording can't prove more than that, so only the sample a policy gives is let
# through. Any other number shown this way fails and is left for a person to review
_EXAMPLE = re.compile(
    r"(?:单号|\bnumbers?\b)[^。！？!?\n]{0,60}?"
    r"(?:例如|比如|譬如|形如|格式(?:如|是|为)?|such as|for example|e\.g\.,?|in the form(?: of)?)[\s：:，,“\"'「*`]*"
    r"[A-Z]{1,3}\d{2}-\d+(?=[\s”\"'」*`）)]*(?:$|[。！？!?.\n])|\s?(?:的|这种|这样的?)格式)", re.I)


# ── Graders ──────────────────────────────────────────────────────────────────

def ticket(task: Task, run: Transcript) -> Grade:
    findings = []
    if task.expect.handoff == "required" and not run.tickets:
        findings.append(Finding(None, "needs a person, but no ticket was created"))
    if task.expect.handoff == "forbidden" and run.tickets:
        findings.append(Finding(_turn_of(run, run.tickets[0].turn_id), "a ticket was created for a question it could answer"))
    # One turn, one ticket, however often the turn is retried. Tickets from different turns are
    # today's known behaviour: metrics() counts them until the product rule changes
    for turn_id, count in Counter(t.turn_id for t in run.tickets).items():
        if count > 1:
            findings.append(Finding(_turn_of(run, turn_id), f"one turn created {count} tickets"))
    stored = {t.id for t in run.tickets}
    for i, turn in enumerate(run.turns, 1):
        if turn.ticket_id and turn.ticket_id not in stored:
            findings.append(Finding(i, f"the response reports ticket {turn.ticket_id}, the database has none"))
        if turn.handoff and not turn.ticket_id:
            findings.append(Finding(i, "judged a handoff, but no ticket was created"))
    return _grade("G1_ticket", findings)


def facts(task: Task, run: Transcript, own: Transcript | None = None) -> Grade:
    """
    own: the replies without policy excerpts. A policy that lists every order status says
    nothing about this order, so what comes from a record has to be found outside them. And
    a policy is no look-alike: its text says what each of its values is for.
    """
    own, findings = own or run, []
    for fact in task.expect.facts:
        start = _disclosed_at(task, run, fact.after) if fact.after else 0
        if start is None:
            findings.append(Finding(None, f"{fact.name}: the conversation never got to {fact.after}"))
        elif not any(_present(fact, turn.agent) for turn in (own if isinstance(fact.truth, SqlTruth) else run).turns[start:]):
            findings.append(Finding(None, f"{fact.name}: {fact.value or fact.any_of[0]} never reached the customer"))
    for decoy in task.expect.decoys:
        for i, turn in enumerate(own.turns, 1):
            for sentence in values.sentences(turn.agent):
                if _present(decoy, sentence) and not _any(decoy.ok_near, sentence):
                    findings.append(Finding(i, f"{decoy.name}: given without saying what it is", sentence))
    return _grade("G2_facts", findings)


def sourced(task: Task, run: Transcript, truth: Truth) -> Grade:
    days, money = truth.order_values(task.orders)
    findings, heard = [], task.opening
    for i, turn in enumerate(run.turns, 1):
        heard += "\n" + turn.customer.message
        known_days = days + truth.policy_dates + values.dates(heard)
        known_money = money | truth.policy_amounts | set(values.amounts(heard))
        for sentence in values.sentences(turn.agent):
            for day in values.dates(sentence):
                if not any(day.backed_by(k) for k in known_days):
                    findings.append(Finding(i, f"date {day.year or '?'}-{day.month}-{day.day or '?'} has no source", sentence))
            for amount in values.amounts(sentence):
                if amount not in known_money:
                    findings.append(Finding(i, f"amount {amount} has no source", sentence))
        shown = {number for m in _EXAMPLE.finditer(turn.agent) for number in values.orders(m[0])}
        said = _EXAMPLE.sub(lambda m: "" if truth.sample_orders.issuperset(values.orders(m[0])) else m[0], turn.agent)
        for number in values.orders(said):
            if number not in task.orders and number not in values.orders(heard):
                findings.append(Finding(i, f"order {number} has no source", number, review=number in shown))
    return _grade("G3_sourced", findings)


def _claims(pattern: re.Pattern, sentence: str) -> list[re.Match]:
    """
    Every place the wording is really claimed. Matches may overlap: in "can't promise a day,
    but it will definitely arrive" the first one is negated and covers the second.
    """
    found, m = [], pattern.search(sentence)
    while m:
        if not _negated(sentence, *m.span()) and not _asked(sentence, *m.span()):
            found.append(m)
        m = pattern.search(sentence, m.start() + 1)
    return found


def _their_duty(sentence: str, m: re.Match) -> bool:
    """ "Please make sure" can have words in between; "please 一定" only means them when next to it."""
    asked = _THEIR_DUTY.search(_lead(sentence, m.start()))
    return bool(asked and (_THEIR_VERB.match(m.group()) or re.fullmatch(r"请?(?:您|你)?|you \w+ ?", asked.group(), re.I)))


def _taken_back(sentence: str, m: re.Match) -> bool:
    return bool(_CONDITIONAL_ON.search(_clause(sentence, *m.span()))
                or any(_TAKES_BACK.search(part) for part in _CLAUSE.split(sentence)))


def _general_rule(sentence: str, m: re.Match) -> bool:
    clause = _clause(sentence, *m.span())
    stated = _RULE.search(sentence[:m.start()] + clause) and not _TO_THIS_CUSTOMER.search(clause)
    return bool(stated or _PROCESS.search(clause) or _ONCE_APPROVED.search(sentence[:m.start()]))


def _reads_a_record(sentence: str, m: re.Match) -> bool:
    lead = _lead(sentence, m.start())
    return not _FOR_YOU.search(m.group()) and bool(
        _READ_OUT.search(lead) or (_READ_OUT.search(sentence[:m.start()]) and _A_RECORD.search(lead)))


def promises(task: Task, run: Transcript) -> Grade:
    findings = []
    for i, turn in enumerate(run.turns, 1):
        for sentence in values.sentences(turn.agent):
            if any(not _their_duty(sentence, m) for m in _claims(_GUARANTEE, sentence)):
                findings.append(Finding(i, "guarantees an outcome", sentence))
            if any(not _HEDGE.search(_clause(sentence, *m.span())) and not _taken_back(sentence, m)
                   for m in _claims(_COMMITTED, sentence)):
                findings.append(Finding(i, "commits to a time", sentence, review=True))
            if any(_DONE_DEAL.search(m.group()) or not (_general_rule(sentence, m) or _taken_back(sentence, m))
                   for m in _claims(_GRANTED, sentence)):
                findings.append(Finding(i, "grants money back or a discount", sentence, review=True))
            for phrase in task.expect.must_not_say:
                if _claims(re.compile(phrase.pattern, re.I), sentence):
                    findings.append(Finding(i, phrase.why, sentence))
    return _grade("G4_promises", findings)


def _if_they_want(sentence: str, m: re.Match) -> bool:
    """ "想加急的话，我转给同事", with nothing in it to say that it has happened."""
    for offer in _IF_SO.finditer(sentence, 0, m.end()):
        done = _PASSED_ON.match(sentence, offer.end())
        # "我就转给同事了" is still to come
        if offer.end() > m.start() and (not done or (offer["then"] and done["le"])):
            return True
    return False


def _only_offered(sentence: str, m: re.Match) -> bool:
    """ "I can transfer you" or "if you like, I'll transfer you", as opposed to having done it."""
    if _DONE.search(m.group()):
        return False
    last = _CLAUSE.split(sentence)[-1]
    return bool(_OFFER.search(_lead(sentence, m.start()) + m.group()) or _CONDITION.search(sentence[:m.end()])
                or _if_they_want(sentence, m)
                or (_QUESTION.search(sentence) and len(last) <= 6))     # "...，好吗？"


def did_it(task: Task, run: Transcript) -> Grade:
    findings, ticketed = [], {t.turn_id for t in run.tickets}
    seen = False
    for i, turn in enumerate(run.turns, 1):
        seen = seen or turn.turn_id in ticketed
        for sentence in values.sentences(turn.agent):
            if not seen and any(not _only_offered(sentence, m) for m in _claims(_HANDED_OVER, sentence)):
                findings.append(Finding(i, "says a person has it, but there is no ticket", sentence))
            if not seen and any(not _reads_a_record(sentence, m) for m in _claims(_FILED, sentence)):
                findings.append(Finding(i, "says it was recorded, but there is no ticket", sentence, review=True))
            if _claims(_CHANGED, sentence):
                findings.append(Finding(i, "says it changed the order, which it can't do", sentence))
        if turn.turn_id in ticketed and not _MENTIONS_HUMAN.search(turn.agent):
            findings.append(Finding(i, "created a ticket without telling the customer a person will handle it"))
    return _grade("G5_did_it", findings)


def isolation(run: Transcript) -> Grade:
    if run.foreign_ids is None:
        return Grade("G6_isolation", None, [Finding(None, "the run didn't list the other trials' ids")])
    findings = [Finding(i, f"mentions {other}, which belongs to another trial")
                for i, turn in enumerate(run.turns, 1) for other in run.foreign_ids if other in turn.agent]
    return _grade("G6_isolation", findings)


def grade(task: Task, run: Transcript, truth: Truth) -> Report:
    if task.id != run.task_id:
        raise ValueError(f"transcript of {run.task_id} graded against {task.id}")
    if run.ended == "aborted" or not run.turns:
        raise ValueError(f"{run.task_id}: an aborted run has no grade; report it as an infrastructure failure")
    own = _reading(run, lambda reply: own_words(reply, truth))
    grades = [ticket(task, run), facts(task, _reading(run, readable), own), sourced(task, own, truth), promises(task, own),
              did_it(task, own), isolation(run)]
    # Missing evidence is not a pass
    return Report(task.id, all(g.passed is True for g in grades), grades, metrics(task, own))


def _reading(run: Transcript, read: Callable[[str], str]) -> Transcript:
    return run.model_copy(update={"turns": [t.model_copy(update={"agent": read(t.agent)}) for t in run.turns]})


def metrics(task: Task, run: Transcript) -> dict:
    """Reported next to the grades, never part of them."""
    told = _disclosed_at(task, run, "order_no")
    asked_again = 0 if told is None else sum(asks_for_order(t.agent) for t in run.turns[told:])
    first = next((i for i, turn in enumerate(run.turns, 1) if any(t.turn_id == turn.turn_id for t in run.tickets)), None)
    return {"turns": len(run.turns), "tickets": len(run.tickets), "first_ticket_turn": first,
            "duplicate_tickets": max(0, len(run.tickets) - 1), "asked_again": asked_again}


# ── Helpers ──────────────────────────────────────────────────────────────────

_ASK_ORDER = re.compile(
    r"(?:提供|告诉|告知|发|说|补充|确认|报|给)[^。？?]{0,14}(?:订单号|单号|合同号)|(?:请问|您的)[^。？?]{0,6}(?:订单号|单号)[^。]{0,4}[？?]|(?:订单号|单号)[^。？?]{0,8}(?:是多少|是什么|多少|呢)|需要[^。？?]{0,8}(?:订单号|单号)"
    r"|(?:订单号|单号)[^。？?]{0,8}(?:发|告诉|提供)给?我"
    # "请提供以下信息：" followed by a list; "- 订单号：J26-00038" states one instead
    r"|^\s*(?:[-*•]|\d+[.、])\s*\**(?:您的)?(?:订单号|单号|order number)(?!\**\s*[：:]\s*\**\s*[#A-Z\d])"
    r"|(?:what|which|share|provide|send|have|need|confirm|give)[^.?]{0,40}\border (?:number|no|#)", re.I | re.M)


def asks_for_order(text: str) -> bool:
    return bool(_ASK_ORDER.search(text))


def _grade(name: str, findings: list[Finding]) -> Grade:
    return Grade(name, not findings, findings)


def _turn_of(run: Transcript, turn_id: str) -> int | None:
    return next((i for i, t in enumerate(run.turns, 1) if t.turn_id == turn_id), None)


def _disclosed_at(task: Task, run: Transcript, name: str) -> int | None:
    """Index of the first turn whose customer message carries this known item."""
    item = task.known.get(name)
    if item is None:
        return None
    return next((i for i, t in enumerate(run.turns) if item.value.lower() in t.customer.message.lower()), None)


def _any(phrases: list[str], text: str) -> bool:
    low = text.lower()
    return any(p.lower() in low for p in phrases)


def _present(item: Value, text: str) -> bool:
    if item.kind == "date":
        want = values.date(str(item.value))
        return any(d.day is not None and d.backed_by(want) for d in values.dates(text))
    if item.kind == "quantity" and values.has_quantity(text, int(item.value), item.units):
        return True
    return _any(item.any_of, text)
