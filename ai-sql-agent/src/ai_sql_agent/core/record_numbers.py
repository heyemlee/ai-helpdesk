"""业务单据编号：问题里怎么认，表里哪一列放的是它。"""
from __future__ import annotations

import re

RECORD_NO = re.compile(r"(?<![A-Za-z0-9-])[A-Za-z]{1,6}-?\d{2,}(?:-\d+)+(?![A-Za-z0-9-])")
"""J26-00310、SO-2024-006。和客服后端认单号的写法一致（turn_prep 的 _RECORD_NO）。"""


def is_business_identifier(column) -> bool:
    """这一列放的是不是业务编号（按字段说明认）；内部编号、流水号不算。"""
    return bool(re.search(r"编号|单号|订单号|业务.*(?:编码|号码)|(?:business|order|invoice|account|reference).*(?:number|code|reference|identifier)", column.description, re.I)
                and not re.search(r"内部|流水|快照|surrogate|internal", column.description, re.I))
