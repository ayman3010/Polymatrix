"""Outcome asset ids of a Gamma market, for CTF markets and Polymarket Protocol V2 markets.

A CTF market lists its outcome token ids in `clobTokenIds`. A Protocol V2 market lists position ids in
`positionIds` and has `clobTokenIds` null; the CLOB books and orders then use the position id, and an
order for it is signed for Exchange V3 (py-clob-client-v2 >= 1.2.0, `position_id=` on the order args).
"""

import json
from typing import Any, Dict, List


def _as_list(value: Any) -> List[str]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (TypeError, ValueError):
            return []
    if not isinstance(value, (list, tuple)):
        return []
    return [str(item) for item in value if item]


def is_protocol_v2_market(market: Dict[str, Any]) -> bool:
    """True when Gamma marks the market as Polymarket Protocol V2 (position ids, Exchange V3)."""
    if str(market.get("version") or "").lower() == "v2":
        return True
    return not _as_list(market.get("clobTokenIds")) and bool(_as_list(market.get("positionIds")))


def outcome_asset_ids(market: Dict[str, Any]) -> List[str]:
    """The market's outcome asset ids in outcome order: position ids on a V2 market, else token ids."""
    if is_protocol_v2_market(market):
        return _as_list(market.get("positionIds")) or _as_list(market.get("clobTokenIds"))
    return _as_list(market.get("clobTokenIds"))
