"""Bot spec: one YAML document per bot (docs/engine_plan.md section 3).

    spec = load_spec(text)          # parse + validate; raises SpecError with every problem found
    spec.version                    # sha256 of the canonical JSON, 12 hex chars: the spec version
    store.put(spec, ...)            # live specs are immutable (see SpecStore.put)

Schema version 1. A rule can register its own params schema in RULE_PARAMS (name -> {param: type}); the rule files
of step 6 fill it. Unknown top-level keys are an error, so a typo cannot silently drop a risk setting.
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from typing import Any

import yaml

SCHEMA_VERSION = 1
SOURCES = ("updown", "gamma_tags", "release")
INTERVALS = ("5m", "15m", "1h", "4h", "1d")
STEP_ON = ("binance_trade", "book", "timer", "chainlink", "trade_print")
TOP_KEYS = {"schema", "id", "rule", "market", "step_on", "params", "size", "engine", "risk", "modes", "fill_model"}
REQUIRED = ("id", "rule", "market", "size", "engine", "risk", "modes")
RULE_PARAMS: dict[str, dict[str, type | tuple]] = {}   # rule name -> {param: type}; filled by the rule modules

_ID = re.compile(r"^[a-z0-9][a-z0-9_.-]{1,62}$")
_RULE = re.compile(r"^([a-z][a-z0-9_]*)@([A-Za-z0-9_.-]+)$")


class SpecError(ValueError):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


@dataclass(frozen=True)
class Spec:
    raw: dict
    version: str

    @property
    def id(self) -> str:
        return self.raw["id"]

    @property
    def rule(self) -> str:
        return self.raw["rule"]

    @property
    def live(self) -> bool:
        return bool(self.raw["modes"].get("live"))

    @property
    def risk(self) -> dict:
        return self.raw["risk"]

    @property
    def size(self) -> dict:
        return self.raw["size"]

    @property
    def engine(self) -> dict:
        return self.raw["engine"]


def _num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def canonical(raw: dict) -> str:
    return json.dumps(raw, sort_keys=True, separators=(",", ":"), default=str)


def version_of(raw: dict) -> str:
    return hashlib.sha256(canonical(raw).encode()).hexdigest()[:12]


def validate(raw: Any) -> list[str]:
    """Every problem of the spec (an empty list = valid)."""
    p: list[str] = []
    if not isinstance(raw, dict):
        return ["the spec is not a mapping"]
    for k in sorted(set(raw) - TOP_KEYS):
        p.append(f"unknown key {k!r}")
    for k in REQUIRED:
        if k not in raw:
            p.append(f"missing key {k!r}")
    if raw.get("schema", SCHEMA_VERSION) != SCHEMA_VERSION:
        p.append(f"schema {raw.get('schema')!r} is not {SCHEMA_VERSION}")
    if "id" in raw and not (isinstance(raw["id"], str) and _ID.match(raw["id"])):
        p.append("id must be 2-63 chars of a-z 0-9 _ . -")
    rule_name = None
    if "rule" in raw:
        m = _RULE.match(str(raw["rule"]))
        if not m:
            p.append("rule must be <name>@<version>")
        else:
            rule_name = m.group(1)
    mk = raw.get("market")
    if mk is not None:
        if not isinstance(mk, dict):
            p.append("market must be a mapping")
        else:
            if mk.get("source") not in SOURCES:
                p.append(f"market.source must be one of {SOURCES}")
            if mk.get("source") == "updown":
                coins = mk.get("coins")
                if not (isinstance(coins, list) and coins and all(isinstance(c, str) for c in coins)):
                    p.append("market.coins must be a list of coin names")
                if mk.get("interval") not in INTERVALS:
                    p.append(f"market.interval must be one of {INTERVALS}")
            band = mk.get("band")
            if band is not None and not (isinstance(band, list) and len(band) == 2 and all(_num(b) for b in band)
                                         and 0 <= band[0] < band[1] <= 1):
                p.append("market.band must be [lo, hi] with 0 <= lo < hi <= 1")
    so = raw.get("step_on", [])
    if not (isinstance(so, list) and all(s in STEP_ON for s in so)):
        p.append(f"step_on must be a list of {STEP_ON}")
    params = raw.get("params", {})
    if not isinstance(params, dict):
        p.append("params must be a mapping")
    elif rule_name in RULE_PARAMS:
        schema = RULE_PARAMS[rule_name]
        for k in sorted(set(params) - set(schema)):
            p.append(f"params.{k} is not a setting of rule {rule_name}")
        for k, t in schema.items():
            if k in params and not isinstance(params[k], t):
                p.append(f"params.{k} has the wrong type")
    sz = raw.get("size")
    if sz is not None:
        if not isinstance(sz, dict) or len(sz) != 1 or not (set(sz) <= {"shares", "usd"}):
            p.append("size must be {shares: n} or {usd: x}")
        elif not (_num(next(iter(sz.values()))) and next(iter(sz.values())) > 0):
            p.append("size must be above 0")
    en = raw.get("engine")
    if en is not None:
        if not isinstance(en, dict):
            p.append("engine must be a mapping")
        else:
            for k in ("fast", "live_allowed", "recover"):
                if k in en and not isinstance(en[k], bool):
                    p.append(f"engine.{k} must be true or false")
            for k in ("max_places", "replace_gap_s", "ghost_s"):
                if k in en and not (_num(en[k]) and en[k] >= 0):
                    p.append(f"engine.{k} must be a number >= 0")
    rk = raw.get("risk")
    if rk is not None:
        if not isinstance(rk, dict):
            p.append("risk must be a mapping")
        else:
            if not (_num(rk.get("stop_usd")) and rk["stop_usd"] > 0):
                p.append("risk.stop_usd must be above 0 (a bot without a stop is not allowed)")
            if "max_fills_day" in rk and not (isinstance(rk["max_fills_day"], int) and rk["max_fills_day"] >= 0):
                p.append("risk.max_fills_day must be an integer >= 0")
            mc = rk.get("market_cap", "auto")
            if not (mc == "auto" or (_num(mc) and mc > 0)):
                p.append("risk.market_cap must be auto or a USD amount above 0")
            for k in ("opening_pnl", "net_budget_usd"):
                if k in rk and not _num(rk[k]):
                    p.append(f"risk.{k} must be a number")
    md = raw.get("modes")
    if md is not None:
        if not (isinstance(md, dict) and set(md) <= {"live", "paper_twin"}
                and all(isinstance(v, bool) for v in md.values())):
            p.append("modes must be {live: bool, paper_twin: bool}")
        elif md.get("live") and not (isinstance(en, dict) and en.get("live_allowed") is True):
            p.append("modes.live needs engine.live_allowed: true")
    fm = raw.get("fill_model")
    if fm is not None and not (isinstance(fm, dict) and isinstance(fm.get("version"), str)):
        p.append("fill_model must have a version")
    return p


def from_dict(raw: dict) -> Spec:
    problems = validate(raw)
    if problems:
        raise SpecError(problems)
    return Spec(raw=raw, version=version_of(raw))


def load_spec(text: str) -> Spec:
    try:
        raw = yaml.safe_load(text)
    except yaml.YAMLError as e:
        raise SpecError([f"YAML: {e}"]) from e
    return from_dict(raw)


class ImmutableSpec(PermissionError):
    pass


@dataclass
class Stage:
    spec: Spec
    stage_id: str
    t: float


@dataclass
class SpecStore:
    """In-memory spec registry (the engine_bot table is its durable copy, step 4).

    put() rules:
      - a new bot: any valid spec;
      - the same version again: no change;
      - a paper spec: a new version replaces it (new stage_id);
      - a live spec (old or new is live): refused, except by the owner command (owner=True) while the bot is
        paused. Each change makes a new stage_id."""
    stages: dict[str, list[Stage]] = field(default_factory=dict)

    def current(self, bot_id: str) -> Stage | None:
        s = self.stages.get(bot_id)
        return s[-1] if s else None

    def put(self, spec: Spec, *, owner: bool = False, paused: bool = False, now: float | None = None) -> Stage:
        cur = self.current(spec.id)
        if cur and cur.spec.version == spec.version:
            return cur
        if cur and (cur.spec.live or spec.live) and not (owner and paused):
            raise ImmutableSpec(f"{spec.id}: a live spec changes only by the owner command while the bot is paused")
        n = len(self.stages.get(spec.id, [])) + 1
        stage = Stage(spec=spec, stage_id=f"{spec.id}:{n}:{spec.version}", t=now if now is not None else time.time())
        self.stages.setdefault(spec.id, []).append(stage)
        return stage
