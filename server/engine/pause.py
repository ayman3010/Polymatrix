"""The pause set of each bot (docs/engine_plan.md step 4). A bot runs only when its set is empty.

Each writer adds or removes only its own reason. The reason name is the writer name (account_guard, trail,
evidence, owner, ...), so a resume of one control never clears the pause of another control.

Table engine_pause (migration 056): one row per (bot_id, reason) with `active`. A remove is an UPDATE to active =
false, never a DELETE. Each change also goes to engine_pause_log (insert only).

STEP 4 IS DRY: the account guard, the trail stop and the evidence check write this set IN ADDITION to what they do
now (is_active, KILL files). No control reads it yet. `hook()` never raises: an error here must not change the old
pause path.

Bot ids: app bots "app:<strat_instance_id>", probes "probe:<root folder name>" (one KILL file per root).
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Iterable

log = logging.getLogger(__name__)
ENABLE_ENV = "ENGINE_PAUSE_SET"     # "1" = hook() writes the DB; the mains of the watchdogs set it


def app_id(strat_instance_id: Any) -> str:
    return f"app:{strat_instance_id}"


def probe_id(root: str | os.PathLike) -> str:
    return f"probe:{os.path.basename(os.path.normpath(str(root)))}"


class WrongWriter(PermissionError):
    pass


@dataclass
class PauseSet:
    """In memory, with an optional DB (an object with execute_query, as _core.database_service)."""
    db: Any = None
    rows: dict = field(default_factory=dict)          # (bot_id, reason) -> writer, for the active rows

    def load(self) -> "PauseSet":
        if self.db is not None:
            got = self.db.execute_query("SELECT bot_id, reason, writer FROM engine_pause WHERE active",
                                        fetch_all=True) or []
            self.rows = {(r["bot_id"], r["reason"]): r["writer"] for r in got}
        return self

    def reasons(self, bot_id: str) -> set:
        return {r for (b, r) in self.rows if b == bot_id}

    def paused(self, bot_id: str) -> bool:
        return bool(self.reasons(bot_id))

    def by_bot(self) -> dict:
        out: dict = {}
        for (b, r) in self.rows:
            out.setdefault(b, set()).add(r)
        return out

    def add(self, bot_id: str, writer: str, detail: dict | None = None, reason: str | None = None) -> bool:
        reason = reason or writer
        key = (bot_id, reason)
        owner = self.rows.get(key)
        if owner is not None and owner != writer:
            raise WrongWriter(f"{reason} of {bot_id} belongs to {owner}")
        if owner is not None:
            return False
        self.rows[key] = writer
        if self.db is not None:
            d = json.dumps(detail or {}, default=str)
            self.db.execute_query(
                "INSERT INTO engine_pause (bot_id, reason, writer, active, detail, updated_at) "
                "VALUES (%s, %s, %s, TRUE, %s::jsonb, NOW()) ON CONFLICT (bot_id, reason) DO UPDATE SET "
                "active = TRUE, writer = EXCLUDED.writer, detail = EXCLUDED.detail, updated_at = NOW() "
                "WHERE engine_pause.active = FALSE", (bot_id, reason, writer, d))
            self._log(bot_id, reason, writer, "add", d)
        return True

    def remove(self, bot_id: str, writer: str, reason: str | None = None, detail: dict | None = None) -> bool:
        reason = reason or writer
        key = (bot_id, reason)
        owner = self.rows.get(key)
        if owner is None:
            return False
        if owner != writer:
            raise WrongWriter(f"{reason} of {bot_id} belongs to {owner}")
        del self.rows[key]
        if self.db is not None:
            d = json.dumps(detail or {}, default=str)
            self.db.execute_query(
                "UPDATE engine_pause SET active = FALSE, updated_at = NOW() "
                "WHERE bot_id = %s AND reason = %s AND writer = %s AND active", (bot_id, reason, writer))
            self._log(bot_id, reason, writer, "remove", d)
        return True

    def _log(self, bot_id: str, reason: str, writer: str, action: str, detail: str) -> None:
        self.db.execute_query(
            "INSERT INTO engine_pause_log (bot_id, reason, writer, action, detail) VALUES (%s, %s, %s, %s, %s::jsonb)",
            (bot_id, reason, writer, action, detail))


def hook(writer: str, add: Iterable[str] = (), remove: Iterable[str] = (), detail: dict | None = None,
         db: Any = None) -> dict:
    """Dry wiring for the old watchdogs: add / remove the writer's own reason. Never raises; returns a summary."""
    out = {"writer": writer, "added": [], "removed": [], "error": None}
    if db is None and os.getenv(ENABLE_ENV) != "1":
        out["skipped"] = True                   # only the watchdog mains turn it on (not their unit tests)
        return out
    try:
        if db is None:
            from _core.database_service import database_service as db
        ps = PauseSet(db).load()
        for b in dict.fromkeys(add):
            if ps.add(b, writer, detail):
                out["added"].append(b)
        for b in dict.fromkeys(remove):
            if ps.remove(b, writer, detail=detail):
                out["removed"].append(b)
    except Exception as e:                      # the old pause path must not depend on this
        out["error"] = f"{type(e).__name__}: {str(e)[:200]}"
        log.warning("pause set hook %s failed: %s", writer, out["error"])
    return out
