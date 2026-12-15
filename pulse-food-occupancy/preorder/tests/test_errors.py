"""Общий формат ошибок и полный список кодов (шаг 2, раздел 10)."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import BaseModel

from preorder.errors import STATUS, AppError, install_error_handlers

# коды и статусы из шага 2 плана: без статуса в скобках — 409
EXPECTED = {
    "validation_error": 422, "unauthorized": 401, "forbidden": 403, "not_found": 404,
    "rate_limited": 429, "provider_unavailable": 503,
    "slot_full": 409, "quota_exhausted": 409, "cafe_closed": 409, "after_last_pickup": 409,
    "limit_reached": 409, "cart_too_big": 422, "price_changed": 409, "pay_deadline_passed": 409,
    "decision_closed": 409, "decision_outdated": 409, "invalid_transition": 409,
    "wrong_cafe": 409, "not_ready": 409, "already_issued": 409, "order_cancelled": 409, "not_paid": 409,
    "decision_open": 409, "storage_expired": 409, "token_revoked": 409, "token_not_found": 404,
    "code_mismatch": 400, "too_many_attempts": 429,
    "internal_error": 500,
}


class Cart(BaseModel):
    qty: int


def make_client() -> TestClient:
    app = FastAPI()
    install_error_handlers(app)

    @app.get("/slot-full")
    def slot_full():
        raise AppError("slot_full", "Это время уже заняли", extra={"option": {"cafe_id": "floor-1"}})

    @app.post("/cart")
    def cart(body: Cart):
        return body

    @app.get("/boom")
    def boom():
        raise RuntimeError("секрет, которого не должно быть в ответе")

    return TestClient(app, raise_server_exceptions=False)


def test_all_codes_from_plan_have_their_status():
    assert STATUS == EXPECTED


def test_app_error_has_common_format_and_data_next_to_error():
    response = make_client().get("/slot-full")
    assert response.status_code == 409
    assert response.json() == {
        "error": {"code": "slot_full", "message": "Это время уже заняли"},
        "option": {"cafe_id": "floor-1"},
    }


def test_request_validation_uses_common_format():
    response = make_client().post("/cart", json={"qty": "много"})
    assert response.status_code == 422
    assert response.json()["error"]["code"] == "validation_error"


def test_unknown_route_uses_common_format():
    response = make_client().get("/nowhere")
    assert response.status_code == 404
    assert response.json()["error"]["code"] == "not_found"


def test_unexpected_exception_is_500_internal_error_without_details():
    response = make_client().get("/boom")
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "internal_error"
    assert "секрет" not in response.text


def test_unknown_code_is_a_programming_error():
    with pytest.raises(KeyError):
        AppError("no_such_code", "…")
