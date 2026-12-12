import io

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config, database
from app.cv_counter import PeopleDetector
from app.main import app


URL = "/api/camera-test/count"


def jpeg(size=(640, 360)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", size).save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "CAMERA_TEST_ENABLED", True)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "test.db")
    with TestClient(app) as session:
        yield session


def test_preview_isolated_from_canteen_data(client):
    def snapshot():
        with database.get_conn() as db:
            return list(db.iterdump())

    before = snapshot()
    assert client.get("/api/health").json()["camera_test_enabled"] is True
    response = client.post(
        URL,
        files={"file": ("frame.jpg", jpeg(), "image/jpeg")},
        headers={"Origin": "http://testserver"},
    )
    assert response.status_code == 200
    assert response.json() == {"count": 0, "detector": client.get("/api/health").json()["detector"], "boxes": []}
    assert snapshot() == before


@pytest.mark.parametrize("headers", [{"Origin": "https://example.org"}, {"Host": "example.org"}])
def test_reject_other_origins_and_hosts(client, headers):
    assert client.get("/api/health", headers=headers).json()["camera_test_enabled"] is False
    assert client.post(URL, headers=headers).status_code == 404


@pytest.mark.parametrize("peer, enabled", [("127.0.0.1", True), ("::1", True), ("192.0.2.1", False)])
def test_local_camera_only(monkeypatch, peer, enabled):
    monkeypatch.setattr(config, "CAMERA_TEST_ENABLED", True)
    origin = "http://localhost:8000"
    client = TestClient(app, base_url=origin, client=(peer, 50000))
    response = client.get("/api/health", headers={"Origin": origin})
    assert response.json()["camera_test_enabled"] is enabled
    if not enabled:
        assert client.post(URL).status_code == 404


def test_disabled_preview(client, monkeypatch):
    monkeypatch.setattr(config, "CAMERA_TEST_ENABLED", False)
    assert client.get("/api/health").json()["camera_test_enabled"] is False
    assert client.post(URL, files={"file": ("frame.jpg", jpeg(), "image/jpeg")}).status_code == 404


def test_reject_invalid_frames(client):
    def post(data, mime="image/jpeg"):
        return client.post(URL, files={"file": ("frame.jpg", data, mime)}).status_code

    assert post(jpeg(), "image/png") == 415
    assert post(b"not an image") == 400
    assert post(jpeg((2000, 1100))) == 400
    assert post(b"-" * config.MAX_CAMERA_REQUEST_BYTES) == 413


@pytest.mark.parametrize("size", [(640, 360), (360, 640)])
def test_onnx_preview_reverses_letterbox_and_filters_duplicates(size):
    class FakeSession:
        def run(self, outputs, inputs):
            # Две накладывающиеся рамки людей и объект другого класса.
            raw = np.zeros((1, 84, 3), dtype=np.float32)
            raw[0, :4, :] = np.array([320, 320, size[0] / 2, size[1] / 2])[:, None]
            raw[0, 4, :] = [0.95, 0.8, 0.3]
            raw[0, 5, 2] = 0.9
            return [raw]

    model = PeopleDetector()
    model._initialized = True
    model._ort_session = FakeSession()
    model._ort_input_name = "images"
    result = model.preview_camera_frame(jpeg(size))
    assert result.count == 1
    assert result.boxes[0].model_dump() == pytest.approx(
        {"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5, "confidence": 0.95}
    )
