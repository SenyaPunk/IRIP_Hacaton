"""Настройки: без DEMO_MODE сервер не стартует со слабыми секретами (раздел 17)."""

import pytest
from pydantic import ValidationError

from preorder.config import Settings

STRONG = "x" * 32


def test_weak_secret_is_refused_without_demo_mode():
    with pytest.raises(ValidationError, match="JWT_SECRET"):
        Settings(database_url="postgresql+psycopg://a@b/c", demo_mode=False, jwt_secret="change-me", code_secret=STRONG)
    with pytest.raises(ValidationError, match="CODE_SECRET"):
        Settings(database_url="postgresql+psycopg://a@b/c", demo_mode=False, jwt_secret=STRONG, code_secret="change-me")


def test_strong_secrets_pass_and_demo_allows_example_values():
    Settings(database_url="postgresql+psycopg://a@b/c", demo_mode=False, jwt_secret=STRONG, code_secret=STRONG)
    Settings(database_url="postgresql+psycopg://a@b/c", demo_mode=True, jwt_secret="change-me", code_secret="change-me")
