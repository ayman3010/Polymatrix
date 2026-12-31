"""One template per strategy family: the coin and the window length are chosen when a bot is made.

Global templates are named `{coin}_{family}_{interval}` (btc_lab_afterbell_5m, btcusdt_crypto_updown_15m). The
catalogue shows one entry per family, and the new bot gets the name of the chosen coin and window, so the
workers, which read the coin and the window from the bot's name, do not change. The old copies stay in the
table and give a new bot its defaults (those of its window).
"""

from __future__ import annotations

import re
from typing import Dict, Iterable, List, NamedTuple, Optional, Tuple

COINS = ("btc", "eth", "sol", "xrp")
INTERVALS = ("5m", "15m", "1h", "4h")
# Families that cannot trade every coin: btclead follows the BTC move on another coin, and spot10 quotes only
# above the BTC 10 s move threshold (lab/rules.py SPOT10_P90_BP has no other coin).
ONLY_COINS = {"lab_btclead": ("eth", "sol", "xrp"), "lab_spot10": ("btc",)}
# A model template is one trained model for one coin and window: it keeps its own entry.
SINGLE_FAMILIES = frozenset({"crypto_model"})

_NAME = re.compile(r"^(?P<coin>[a-z]+?)(?P<suffix>usdt)?_(?P<family>[a-z0-9_]+?)_(?P<interval>\d+[mh])$")
_TITLE_SUFFIX = re.compile(r"\s*[—–-]\s*(BTC|ETH|SOL|XRP)\s+\d+[mh]\s*$")            # "... — BTC 5m"
_TITLE_COIN = re.compile(r"(^|[—–-]\s*)(BTC|ETH|SOL|XRP)\s+")                         # "BTC UpDown ..."
_TITLE_INTERVAL = re.compile(r"\s*[—–-]\s*\d+\s*(min|hour|m|h)\s*$")                 # "... – 15 min"


class Parts(NamedTuple):
    coin: str
    family: str
    interval: str
    suffix: str          # "usdt" for the older `btcusdt_...` names


def split_name(strat_name: object) -> Optional[Parts]:
    """Coin, family and window of a catalogue name, or None for any other name."""
    match = _NAME.match(str(strat_name or "").strip().lower())
    if not match or match["coin"] not in COINS or match["interval"] not in INTERVALS:
        return None
    return Parts(match["coin"], match["family"], match["interval"], match["suffix"] or "")


def variant_name(parts: Parts, coin: str, interval: str) -> str:
    return f"{coin}{parts.suffix}_{parts.family}_{interval}"


def family_title(title: object) -> str:
    """'Lab M18 after-the-end winner bid — BTC 5m' -> 'Lab M18 after-the-end winner bid'; 'BTC UpDown – 5 min'
    -> 'UpDown'."""
    title = _TITLE_SUFFIX.sub("", str(title or ""))
    return _TITLE_INTERVAL.sub("", _TITLE_COIN.sub(r"\1", title)).strip()


def variant_title(title: object, coin: str, interval: str) -> Optional[str]:
    base = family_title(title)
    return f"{base} — {coin.upper()} {interval}" if base else None


def _order(coin: str, interval: str) -> Tuple[int, int]:
    return COINS.index(coin), INTERVALS.index(interval)


def family_choices(family: str, names: Iterable[str]) -> Dict:
    """Coins and windows a bot of this family can choose. The windows are those of the family's templates (a
    rule is made for its window length); the coins are all four, except those the family cannot trade."""
    parts = [p for p in map(split_name, names) if p and p.family == family]
    coins = list(ONLY_COINS.get(family, COINS))
    out: Dict = {"coins": coins, "intervals": sorted({p.interval for p in parts}, key=INTERVALS.index)}
    default = min(((p.coin, p.interval) for p in parts if p.coin in coins), key=lambda ci: _order(*ci), default=None)
    if default is not None:
        out["coin"], out["interval"] = default
    return out


def pick_template(members: List[dict], coin: Optional[str], interval: Optional[str]) -> Optional[dict]:
    """The template whose defaults a bot gets: the exact coin and window, else the same window on another coin
    (a rule's defaults follow its window)."""
    same = [(split_name(m.get("strat_name")), m) for m in members]
    same = [(p, m) for p, m in same if p and p.interval == interval]
    for p, m in same:
        if p.coin == coin:
            return m
    return min(same, key=lambda pm: _order(pm[0].coin, pm[0].interval), default=(None, None))[1]


def _grouped(row: dict) -> Optional[Parts]:
    if row.get("user_id") is not None or row.get("artifact_storage_key"):
        return None
    parts = split_name(row.get("strat_name"))
    return parts if parts and parts.family not in SINGLE_FAMILIES else None


def group_templates(rows: List[dict]) -> List[dict]:
    """One global template per family (at its default coin and window), with `market_choices`. User
    templates, model templates and other names are kept as they are."""
    families: Dict[str, List[dict]] = {}
    order: List = []
    for row in rows:
        parts = _grouped(row)
        if parts is None:
            order.append(row)
        else:
            if parts.family not in families:
                order.append(parts.family)          # keeps the catalogue order
            families.setdefault(parts.family, []).append(row)
    out = []
    for item in order:
        if isinstance(item, dict):
            out.append(item)
            continue
        members = families[item]
        choices = family_choices(item, [m["strat_name"] for m in members])
        entry = dict(pick_template(members, choices.get("coin"), choices.get("interval")) or members[0])
        entry["title"] = family_title(entry.get("title")) or entry.get("title")
        entry["market_choices"] = choices
        out.append(entry)
    return out


def variant(template_name: str, templates: List[dict], coin: object, interval: object) -> Tuple[str, dict]:
    """(bot name, template with the defaults) for a coin and window chosen on a global template. With no coin
    and no window, or on a template that is not grouped, the template itself (coin and window are ignored).
    Raises ValueError for a choice the family does not have."""
    match = next((t for t in templates if t.get("strat_name") == template_name), None)
    parts = split_name(template_name) if match is not None and _grouped(match) else None
    if parts is None or (coin in (None, "") and interval in (None, "")):
        return template_name, match or {}
    members = [t for t in templates if _grouped(t) and split_name(t["strat_name"]).family == parts.family]
    choices = family_choices(parts.family, [m["strat_name"] for m in members])
    coin = str(coin or parts.coin).strip().lower()
    interval = str(interval or parts.interval).strip().lower()
    if coin not in choices["coins"]:
        raise ValueError(f"coin must be one of {', '.join(c.upper() for c in choices['coins'])}")
    if interval not in choices["intervals"]:
        raise ValueError(f"window must be one of {', '.join(choices['intervals'])}")
    return variant_name(parts, coin, interval), pick_template(members, coin, interval) or {}


def fill_titles(bots: List[dict], templates: List[dict]) -> None:
    """A bot made for a coin or window that has no template of its own gets its family's title."""
    titles: Dict[str, str] = {}
    for row in templates:
        parts = _grouped(row)
        if parts and row.get("title"):
            titles.setdefault(parts.family, row["title"])
    for bot in bots:
        parts = None if bot.get("strategy_title") else split_name(bot.get("strat_name"))
        if parts and parts.family in titles:
            bot["strategy_title"] = variant_title(titles[parts.family], parts.coin, parts.interval)
