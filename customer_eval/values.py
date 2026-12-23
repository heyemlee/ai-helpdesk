"""Find dates, amounts, order numbers and quantities in a reply, whatever the spelling.

Written apart from backend/app/core/answer_policy.py on purpose: these rules check that
guard, so they must not share its blind spots.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import Decimal

MONTHS = {name: i for i, names in enumerate((
    "jan january", "feb february", "mar march", "apr april", "may", "jun june", "jul july",
    "aug august", "sep sept september", "oct october", "nov november", "dec december"), 1)
    for name in names.split()}
_MONTH = "|".join(sorted(MONTHS, key=len, reverse=True))

_ISO = re.compile(r"(?<!\d)(20\d\d)\s*[-/.]\s*(\d{1,2})\s*[-/.]\s*(\d{1,2})(?!\d)")
_US = re.compile(r"(?<!\d)(\d{1,2})/(\d{1,2})/(20\d\d)(?!\d)")
_ZH = re.compile(r"(?:(20\d\d)\s*年\s*)?(?<!\d)(\d{1,2})\s*月\s*(?:(\d{1,2})\s*[日号])?")
_EN = re.compile(rf"\b({_MONTH})\.?\s+(\d{{1,2}})(?:st|nd|rd|th)?\b(?:,?\s*(20\d\d))?", re.I)
_EN_DAY_FIRST = re.compile(rf"\b(\d{{1,2}})(?:st|nd|rd|th)?\s+(?:of\s+)?({_MONTH})\b\.?(?:,?\s*(20\d\d))?", re.I)

_NUM = r"\d[\d,]*(?:\.\d+)?"
_AMOUNT = re.compile(
    rf"(?:US)?[$¥￥]\s*({_NUM})\s*(万|k\b)?|({_NUM})\s*(万)?\s*(?:美元|美金|元|块钱|块(?!门|板|台)|USD\b|dollars?\b)", re.I)
_ORDER = re.compile(r"(?<![A-Za-z0-9])(?:J\d{2}\s?-\s?\d{5}|SO-\d{4}-\d+|#\d{4,6})(?!\d)", re.I)

_ZH_DIGIT = {c: i for i, c in enumerate("零一二三四五六七八九")} | {"两": 2, "〇": 0}
_EN_NUMBER = {w: i for i, w in enumerate(
    "zero one two three four five six seven eight nine ten eleven twelve".split())} | {
    "twenty-four": 24, "twenty four": 24, "forty-eight": 48, "forty eight": 48}


@dataclass(frozen=True)
class Date:
    year: int | None
    month: int
    day: int | None     # None: only the month was written

    def backed_by(self, source: Date) -> bool:
        """
        Does the source say this? A reply may be vaguer than its source ("in August"), never
        more exact: a policy that mentions December doesn't back a delivery on December 9.
        """
        return (self.month == source.month and (None in (self.year, source.year) or self.year == source.year)
                and self.day in (None, source.day))


def dates(text: str) -> list[Date]:
    found: list[Date] = []

    def add(year, month, day):
        month, day = int(month), int(day) if day else None
        if 1 <= month <= 12 and (day is None or 1 <= day <= 31):
            found.append(Date(int(year) if year else None, month, day))

    for m in _ISO.finditer(text):
        add(*m.groups())
    for m in _US.finditer(text):
        add(m[3], m[1], m[2])
    for m in _ZH.finditer(text):
        # "3 月" alone may be a length of time ("3 个月" never matches: 个 is in between)
        add(*m.groups())
    for m in _EN.finditer(text):
        add(m[3], MONTHS[m[1].lower()], m[2])
    for m in _EN_DAY_FIRST.finditer(text):
        # "2 may ship separately": the month has to be capitalised here
        if m[2][0].isupper():
            add(m[3], MONTHS[m[2].lower()], m[1])
    return found


def date(iso: str) -> Date:
    return Date(*(int(part) for part in iso.split("-")))


def amounts(text: str) -> list[Decimal]:
    found = []
    for m in _AMOUNT.finditer(text):
        value = Decimal((m[1] or m[3]).replace(",", ""))
        scale = (m[2] or m[4] or "").lower()
        found.append(value * {"万": 10000, "k": 1000}.get(scale, 1))
    return found


def orders(text: str) -> list[str]:
    return [re.sub(r"\s", "", m[0]).upper() for m in _ORDER.finditer(text)]


def _numeral(raw: str) -> int | None:
    raw = raw.strip().lower()
    if raw.isdigit():
        return int(raw)
    if raw in _EN_NUMBER:
        return _EN_NUMBER[raw]
    if "十" in raw:
        tens, _, ones = raw.partition("十")
        return _ZH_DIGIT.get(tens, 1) * 10 + _ZH_DIGIT.get(ones, 0)
    return _ZH_DIGIT.get(raw)


def has_quantity(text: str, value: int, units: list[str]) -> bool:
    unit = "|".join(re.escape(u) for u in sorted(units, key=len, reverse=True))
    words = "|".join(sorted(_EN_NUMBER, key=len, reverse=True))
    pattern = re.compile(rf"(?<![\d.A-Za-z])(\d+|{words}|[零一二两三四五六七八九十]{{1,3}})\s*[-‑]?\s*(?:个\s*)?(?:{unit})", re.I)
    return any(_numeral(m[1]) == value for m in pattern.finditer(text))


_SENTENCE = re.compile(r"[^。！？!?；;\n]+?(?:[。！？!?；;\n]+|\.(?=\s|$)|$)")


def sentences(text: str) -> list[str]:
    """Split for the wording rules. Table rows and list items are one sentence each."""
    plain = re.sub(r"[*_`]+", "", text)
    return [s.strip() for s in _SENTENCE.findall(plain) if s.strip()]
