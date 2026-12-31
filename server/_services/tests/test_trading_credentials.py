"""Sign-up credentials: only the private key is needed, and only for live trading."""
import os
import sys

import pytest

SERVER_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 2))
if SERVER_DIR not in sys.path:
    sys.path.insert(0, SERVER_DIR)

from _services.auth_service import trading_credentials  # noqa: E402

KEY = "0x" + "ab" * 32


def test_no_private_key_means_no_credentials():
    assert trading_credentials(None) is None
    assert trading_credentials({}) is None
    assert trading_credentials({"private_key": "  ", "api_key": "k"}) is None


def test_the_api_fields_are_optional_and_the_key_is_normalized():
    creds = trading_credentials({"private_key": " " + KEY[2:] + " ", "signature_type": "3"})
    assert creds == {"private_key": KEY, "funder_address": None, "signature_type": 3,
                     "api_key": "", "api_secret": "", "api_passphrase": ""}
    assert trading_credentials({"private_key": KEY, "api_key": "k"})["api_key"] == "k"


@pytest.mark.parametrize("bad", ["0x" + "ab" * 20, "0x1234", "not a key"])
def test_an_address_or_a_short_value_is_not_a_private_key(bad):
    with pytest.raises(ValueError, match="64 hex"):
        trading_credentials({"private_key": bad})


def test_funder_and_signature_type_are_checked():
    with pytest.raises(ValueError, match="funder"):
        trading_credentials({"private_key": KEY, "funder_address": "0x12"})
    with pytest.raises(ValueError, match="signature type"):
        trading_credentials({"private_key": KEY, "signature_type": 5})



class _Cursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, sql, params=()):
        self.conn.calls.append((sql, params))

    def fetchone(self):
        return self.conn.row

    def close(self):
        pass


class _Conn:
    def __init__(self, row):
        self.row, self.calls, self.committed = row, [], False

    def cursor(self, cursor_factory=None):
        return _Cursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass

    def close(self):
        pass


def _service(monkeypatch, row):
    from _core import encryption_service as enc
    from _services.auth_service import AuthService

    service = AuthService.__new__(AuthService)
    service._initialized = True
    conn = _Conn(row)
    service._get_db_connection = lambda: conn
    monkeypatch.setattr(enc.encryption_service, "encrypt", lambda value: (f"ct[{value}]", "iv"))
    return service, conn


def test_the_settings_summary_lists_every_field_and_never_a_secret(monkeypatch):
    import base64
    import datetime as dt

    def stored(n):                        # an "<iv>:<ciphertext>" of an n-byte value (AES-GCM: value + 16-byte tag)
        return "aXY=:" + base64.b64encode(b"x" * (n + 16)).decode()

    row = {"funder_address": "0x" + "b9" * 20, "signature_type": 3, "created_at": dt.datetime(2026, 10, 20, 9, 0),
           "updated_at": dt.datetime(2026, 10, 24, 21, 5), "encrypted_private_key": stored(66),
           "encrypted_api_key": stored(0), "encrypted_api_secret": base64.b64encode(b"x" * 16).decode(),
           "encrypted_api_passphrase": None}
    service, conn = _service(monkeypatch, row)
    assert service.credentials_summary("u1") == {
        "funder_address": "0x" + "b9" * 20, "signature_type": 3, "wallet_type": "Deposit Wallet",
        "created_at": "2026-10-20T09:00:00", "updated_at": "2026-10-24T21:05:00",
        "private_key_set": True, "api_key_set": False, "api_secret_set": False, "api_passphrase_set": False}
    conn.row = None
    assert service.credentials_summary("u1") is None


def test_an_edit_changes_only_the_fields_given(monkeypatch):
    service, conn = _service(monkeypatch, {"id": "c1"})
    monkeypatch.setattr("_core.service_container.container", None, raising=False)
    service.update_credential_fields("u1", {"funder_address": "", "signature_type": "3", "api_key": "  ",
                                             "api_secret": "s"})
    sql, params = conn.calls[-1]
    assert sql.startswith("UPDATE user_credentials SET funder_address = %s, signature_type = %s, "
                          "encrypted_api_secret = %s, updated_at")
    assert params == (None, 3, "iv:ct[s]", "u1") and conn.committed
    assert "encrypted_private_key" not in sql and "encrypted_api_key" not in sql


def test_a_new_private_key_empties_the_api_fields_so_they_are_derived(monkeypatch):
    service, conn = _service(monkeypatch, {"id": "c1"})
    service.update_credential_fields("u1", {"private_key": KEY[2:]})
    sql, params = conn.calls[-1]
    assert "encrypted_private_key = %s, encrypted_api_key = %s, encrypted_api_secret = %s, " \
           "encrypted_api_passphrase = %s" in sql
    assert params == (f"iv:ct[{KEY}]", "iv:ct[]", "iv:ct[]", "iv:ct[]", "u1")


def test_an_edit_checks_the_fields_and_the_first_save_needs_a_key(monkeypatch):
    service, conn = _service(monkeypatch, {"id": "c1"})
    with pytest.raises(ValueError, match="funder"):
        service.update_credential_fields("u1", {"funder_address": "0x12"})
    with pytest.raises(ValueError, match="signature type"):
        service.update_credential_fields("u1", {"signature_type": 7})
    with pytest.raises(ValueError, match="64 hex"):
        service.update_credential_fields("u1", {"private_key": "0x1234"})
    with pytest.raises(ValueError, match="Nothing"):
        service.update_credential_fields("u1", {"api_key": ""})
    conn.row = None
    with pytest.raises(ValueError, match="private key is required"):
        service.update_credential_fields("u1", {"signature_type": 3})
