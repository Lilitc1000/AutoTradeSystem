"""Market-center product categories shared by research portfolio allocation.

Mirrors frontend/src/lib/product_categories.ts (the market-center grouping).
PL (丙烯) and bz (纯苯) are petrochemical products and are added to 化工;
the frontend map is updated in the same change. Unknown symbols fall back
to 其他.
"""

from __future__ import annotations

OTHER = "其他"

CATEGORY_BY_SYMBOL: dict[str, str] = {
    "a": "农副",
    "ad": "有色",
    "ag": "贵金属",
    "al": "有色",
    "ao": "有色",
    "ap": "农副",
    "au": "贵金属",
    "b": "农副",
    "bb": "农副",
    "bc": "有色",
    "br": "化工",
    "bu": "能源",
    "bz": "化工",
    "c": "农副",
    "cf": "农副",
    "cj": "农副",
    "cs": "农副",
    "cu": "有色",
    "cy": "农副",
    "eb": "化工",
    "ec": "金融",
    "eg": "化工",
    "fb": "农副",
    "fg": "工业品",
    "fu": "能源",
    "hc": "黑色",
    "i": "黑色",
    "ic": "金融",
    "if": "金融",
    "ih": "金融",
    "im": "金融",
    "j": "黑色",
    "jd": "农副",
    "jm": "黑色",
    "jr": "农副",
    "l": "化工",
    "lc": "有色",
    "lg": "工业品",
    "lh": "农副",
    "lr": "农副",
    "lu": "能源",
    "m": "农副",
    "ma": "化工",
    "ni": "有色",
    "nr": "化工",
    "oi": "农副",
    "p": "农副",
    "pb": "有色",
    "pf": "化工",
    "pg": "能源",
    "pk": "农副",
    "pl": "化工",
    "pm": "农副",
    "pp": "化工",
    "pr": "化工",
    "ps": "工业品",
    "px": "化工",
    "rb": "黑色",
    "ri": "农副",
    "rm": "农副",
    "rr": "农副",
    "rs": "农副",
    "ru": "化工",
    "sa": "化工",
    "sc": "能源",
    "sf": "黑色",
    "sh": "化工",
    "si": "工业品",
    "sm": "黑色",
    "sn": "有色",
    "sp": "工业品",
    "sr": "农副",
    "ss": "黑色",
    "t": "金融",
    "ta": "化工",
    "tf": "金融",
    "tl": "金融",
    "ts": "金融",
    "ur": "化工",
    "v": "化工",
    "wh": "农副",
    "wr": "黑色",
    "y": "农副",
    "zc": "能源",
    "zj": "工业品",
    "zn": "有色",
}


def category_of(symbol: str) -> str:
    """Case-insensitive product category; unknown symbols -> 其他."""
    return CATEGORY_BY_SYMBOL.get(str(symbol).strip().lower(), OTHER)


__all__ = ["CATEGORY_BY_SYMBOL", "OTHER", "category_of"]
