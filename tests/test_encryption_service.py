"""Credential encryption: each stored field carries its own IV, and rows written with one record IV still decrypt.

Run from the repository root:  python3 -m pytest -q tests/test_encryption_service.py
"""
import base64
import os
import secrets
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "server"))
os.environ.setdefault("ENCRYPTION_KEY", base64.b64encode(secrets.token_bytes(32)).decode())

from _core.encryption_service import FIELD_IV_SEPARATOR, encryption_service as es  # noqa: E402

CREDENTIALS = {"private_key": "0xdeadbeef", "api_key": "key-1", "api_secret": "secret-1", "api_passphrase": "pass-1"}


def _fields(encrypted):
    return {k: v for k, v in encrypted.items() if k.startswith("encrypted_")}


def test_every_field_decrypts_with_its_own_iv():
    encrypted = es.encrypt_credentials(CREDENTIALS)
    assert es.decrypt_credentials(_fields(encrypted), encrypted["encryption_iv"]) == CREDENTIALS
    ivs = {v.split(FIELD_IV_SEPARATOR, 1)[0] for v in _fields(encrypted).values()}
    assert len(ivs) == 4                                   # AES-GCM: never the same IV twice under one key
    assert encrypted["encryption_iv"] in ivs
    assert es.decrypt_credentials(_fields(encrypted), None) == CREDENTIALS   # the record IV is not needed


def test_fields_written_with_the_record_iv_still_decrypt():
    ciphertext, iv = es.encrypt("0xold")
    assert FIELD_IV_SEPARATOR not in ciphertext
    assert es.decrypt_field(ciphertext, iv) == "0xold"
    assert es.decrypt_credentials({"encrypted_private_key": ciphertext, "encrypted_api_key": None}, iv) == {
        "private_key": "0xold", "api_key": None}
    with pytest.raises(ValueError, match="no IV"):
        es.decrypt_field(ciphertext, None)


def test_the_error_names_the_first_field_that_does_not_decrypt():
    # The shape of the old bug: the private key was written with the record IV, the API key with a lost one.
    private_key, iv = es.encrypt("0xold")
    api_key, _ = es.encrypt("key-1")
    with pytest.raises(ValueError, match="Failed to decrypt encrypted_api_key"):
        es.decrypt_credentials({"encrypted_private_key": private_key, "encrypted_api_key": api_key}, iv)
    assert es.decrypt_credentials({"encrypted_private_key": private_key}, iv) == {"private_key": "0xold"}
