"""A bot trades real money only when the request asks for live trading."""

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_flag_function():
    source = (ROOT / "server/_api/bots_api.py").read_text()
    tree = ast.parse(source)
    func = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "_live_trading_flag")
    namespace: dict = {}
    exec(compile(ast.Module(body=[func], type_ignores=[]), "bots_api", "exec"), namespace)
    return namespace["_live_trading_flag"]


def test_omitted_flag_is_paper():
    flag = _load_flag_function()
    assert flag({}) is False
    assert flag({"live_trading": None}) is False


def test_explicit_flag_is_kept():
    flag = _load_flag_function()
    assert flag({"live_trading": True}) is True
    assert flag({"live_trading": "true"}) is True
    assert flag({"live_trading": False}) is False
    assert flag({"live_trading": "off"}) is False


def test_monitor_treats_orphan_bot_rows_as_paper():
    sql = (ROOT / "server/_workers/services/monitoring/orderbook_monitor_service.py").read_text()
    assert "COALESCE(si.live_trading, TRUE)" not in sql
    assert sql.count("COALESCE(si.live_trading, FALSE)") == 2
