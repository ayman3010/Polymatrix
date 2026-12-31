"""Every strategy-lab rule has a plain description for the bot page (shared/lab_rules.json).

Run with the server environment:  server/.venv/bin/python -m pytest tests -q
"""
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))

from _workers.services.strategies.lab import rules  # noqa: E402

DESCRIPTIONS = json.loads((ROOT / "shared" / "lab_rules.json").read_text())


def test_every_rule_has_a_description():
    described = DESCRIPTIONS["rules"]
    for kind, table in (("taker", rules.TAKER_RULES), ("maker", rules.MAKER_RULES)):
        for name in table:
            assert name in described, f"add a description for lab rule {name!r} to shared/lab_rules.json"
            assert described[name]["kind"] == kind, f"lab rule {name!r} is a {kind} rule"
            for key in ("title", "does", "when", "why"):
                assert described[name][key].strip(), f"lab rule {name!r} has no {key!r} text"


def test_no_description_without_a_rule():
    known = set(rules.TAKER_RULES) | set(rules.MAKER_RULES)
    assert set(DESCRIPTIONS["rules"]) <= known


def test_every_setting_text_is_there():
    settings = DESCRIPTIONS["settings"]
    assert set(settings["scratch"]) == {str(k) for k, rule in rules.SCRATCHES.items() if rule is not None}
    for base, _ in rules.LEGACY_RULES.values():
        assert base in DESCRIPTIONS["rules"], f"{base!r} describes its old twins through settings"
