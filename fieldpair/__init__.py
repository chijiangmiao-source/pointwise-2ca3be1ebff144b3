"""fieldpair：声场试验站三卡双通道测段签收录入库。

典型用法::

    import fieldpair
    from fieldpair import FileCard

    with fieldpair.open((FileCard("L.card"), FileCard("R.card"), None)) as st:
        ver = st.put(7, left_page, right_page)
        ver, left, right, diff = st.read(7)

异常：
    fieldpair.Uncovered      单工作卡+交班卡读未整理段（或首次整理中断段）
    fieldpair.CardRejected   卡组合不允许当前操作
    fieldpair.FieldPairError 其余库内错误
"""

from .card import FileCard
from .core import (
    CARD_PAGES,
    PAGE_SIZE,
    SEGMENTS,
    CardRejected,
    FieldPairError,
    Station,
    Uncovered,
    channel_diff,
    open,
)

__all__ = [
    "FileCard",
    "Station",
    "Uncovered",
    "CardRejected",
    "FieldPairError",
    "channel_diff",
    "open",
    "PAGE_SIZE",
    "CARD_PAGES",
    "SEGMENTS",
]
