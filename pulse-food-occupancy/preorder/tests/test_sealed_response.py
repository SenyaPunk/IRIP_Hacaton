"""Сохранённый ответ «Оформить»: токен и код только зашифрованными (шаг 2, раздел 7)."""

import json

import pytest
from cryptography.fernet import InvalidToken

from preorder.idempotency import seal, unseal

RESPONSE = {"order_id": 5012, "number": 184, "pickup_token": "PF1RI7VYGPCPMCNNIODR6PFWIGXUQ",
            "short_code": "407215", "ticket_version": 1}


def test_token_and_code_are_stored_encrypted():
    stored = json.dumps(seal(RESPONSE, "test-code"))
    assert "PF1RI7VYGPCPMCNNIODR6PFWIGXUQ" not in stored
    assert "407215" not in stored
    assert '"number": 184' in stored                        # остальное — как есть


def test_repeat_gets_the_same_token_and_code_back():
    assert unseal(seal(RESPONSE, "test-code"), "test-code") == RESPONSE


def test_other_secret_cannot_open_the_response():
    with pytest.raises(InvalidToken):
        unseal(seal(RESPONSE, "test-code"), "other-secret")


def test_response_without_secrets_is_unchanged():
    plain = {"order_id": 5012, "status": "paid"}
    assert seal(plain, "test-code") == plain
    assert unseal(plain, "test-code") == plain


def test_nested_ticket_is_encrypted_too():
    response = {"order": {"number": 184}, "ticket": {"pickup_token": "PF1RI7VYGPCPMCNNIODR6PFWIGXUQ", "short_code": "407215"}}
    stored = json.dumps(seal(response, "test-code"))
    assert "PF1RI7VYGPCPMCNNIODR6PFWIGXUQ" not in stored
    assert "407215" not in stored
    assert unseal(json.loads(stored), "test-code") == response
