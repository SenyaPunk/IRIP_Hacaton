import io
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app import config, cv_counter, database, main
from app.cv_counter import CameraStreamManager, PeopleDetector, _merge_crop_boxes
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


@pytest.mark.parametrize("mode", ["camera", "device"])
def test_queue_stream_does_not_refresh_hall(client, monkeypatch, mode):
    now = database.now_local().replace(microsecond=0)
    monkeypatch.setattr(database, "now_local", lambda: now)
    stream = {"state": "ok", "targets": ["queue"], "modes": [mode]}
    monkeypatch.setattr(main.stream_manager, "snapshot", lambda: {1: stream})

    database.update_canteen_occupancy(1, 12, "manual_test")
    now += timedelta(seconds=config.OCCUPANCY_STALE_SEC + 1)
    database.update_canteen_occupancy(1, 7, "live_test", target="queue")
    detail = client.get("/api/canteens/1").json()
    card = next(row for row in client.get("/api/canteens").json() if row["id"] == 1)
    assert card == detail
    assert card["stream_active"] and card["streams"] == ["queue"]
    assert card["queue"] == 7 and card["queue_age_sec"] == 0
    assert card["stale"] and card["age_sec"] == config.OCCUPANCY_STALE_SEC + 1

    # При неизменном числе людей новый замер зала всё равно обновляет его время.
    database.update_canteen_occupancy(1, 12, "live_test")
    fresh = client.get("/api/canteens/1").json()
    assert not fresh["stale"] and fresh["age_sec"] == 0 and fresh["queue"] == 7

    # Подключённая камера ещё не означает, что от неё приходят успешные замеры.
    stream["targets"] = ["hall", "queue"]
    now += timedelta(seconds=config.QUEUE_STALE_SEC + 1)
    expired_queue = client.get("/api/canteens/1").json()
    assert expired_queue["queue"] is None and not expired_queue["stale"]
    now += timedelta(seconds=config.OCCUPANCY_STALE_SEC)
    assert client.get("/api/canteens/1").json()["stale"]


@pytest.mark.parametrize("headers, expected", [
    ({"Origin": "https://example.org"}, 403),  # SameOriginWrites отклоняет запрос до проверки камеры.
    ({"Host": "example.org"}, 404),
])
def test_reject_other_origins_and_hosts(client, headers, expected):
    assert client.get("/api/health", headers=headers).json()["camera_test_enabled"] is False
    assert client.post(URL, headers=headers).status_code == expected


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
            _, _, height, width = inputs["images"].shape
            scale = min(width / size[0], height / size[1])
            raw[0, :4, :] = np.array([width / 2, height / 2, size[0] * scale / 2, size[1] * scale / 2])[:, None]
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


def test_wide_preview_recovers_small_people_without_counting_a_tile_twice(monkeypatch):
    model = PeopleDetector()
    model._initialized = True
    model._ort_session = object()
    full_box = [0.46, 0.46, 0.54, 0.54, 0.83]
    detections = iter([
        np.array([full_box, [0.001, 0.60, 0.16, 0.99, 0.31]]),
        np.empty((0, 5)),  # На общем плане дальних фигур не видно
        np.array([[0.75, 0.75, 0.87, 0.87, 0.87], [0.10, 0.10, 0.12, 0.13, 0.64]]),
        np.array([
            [0.001, 0.10, 0.30, 0.45, 0.91],  # Обрезано краем фрагмента
            [0.30, 0.20, 0.75, 0.65, 0.90],  # Крупная рамка для общего плана
        ]),
        np.empty((0, 5)),
        np.array([[0.13, 0.13, 0.26, 0.26, 0.85]]),
    ])
    monkeypatch.setattr(model, "_onnx_pass", lambda *_: next(detections))

    result = model.preview_camera_frame(jpeg((1280, 720)))
    assert result.count == 2
    assert [box.x for box in result.boxes] == pytest.approx([0.46, 0.06203], abs=0.001)
    assert result.boxes[1].y == pytest.approx(0.062, abs=0.001)


@pytest.mark.parametrize("reencode", [False, True], ids=["original", "jpeg-q87"])
def test_bundled_onnx_detects_eight_distant_people(client, monkeypatch, reencode):
    monkeypatch.setattr(cv_counter, "CV_DETECTOR_MODE", "onnx")
    monkeypatch.setattr(cv_counter, "ONNX_MODEL_PATH", config.MODELS_DIR / "yolo11s.onnx")
    monkeypatch.setattr(cv_counter, "PERSON_CONF_THRESHOLD", 0.28)
    monkeypatch.setattr(cv_counter, "PERSON_IOU_THRESHOLD", 0.50)
    monkeypatch.setattr(main, "detector", PeopleDetector())
    frame = (Path(__file__).with_name("fixtures") / "canteen_8.jpg").read_bytes()
    if reencode:
        buf = io.BytesIO()
        with Image.open(io.BytesIO(frame)) as image:
            image.save(buf, format="JPEG", quality=87)
        frame = buf.getvalue()

    response = client.post(URL, files={"file": ("frame.jpg", frame, "image/jpeg")})
    assert response.status_code == 200
    result = response.json()
    assert result["detector"] == "onnx:yolo11s.onnx"
    boxes = sorted(result["boxes"], key=lambda box: box["x"])
    # По одной точке внутри каждой фигуры, слева направо. Дубль не должен скрыть пропуск.
    people = [(527, 260), (572, 263), (647, 255), (676, 255),
              (713, 216), (780, 217), (812, 270), (856, 270)]
    assert result["count"] == len(boxes) == len(people)
    for (x, y), box in zip(people, boxes):
        assert box["x"] <= x / 1280 <= box["x"] + box["w"]
        assert box["y"] <= y / 720 <= box["y"] + box["h"]


def test_video_and_camera_frames_use_fast_live_pass_on_capped_frame(monkeypatch):
    """Кадры видео и камеры идут через быстрый проход; кадр 4K перед разбором уменьшается до 1280."""
    detector = PeopleDetector()
    detector._initialized = True
    detector._ort_session = object()
    seen = []

    def live(frame, *, crowded=False):
        seen.append((frame.shape, crowded))
        return []

    monkeypatch.setattr(detector, "_detect_onnx_live_rgb", live)
    monkeypatch.setattr(detector, "_detect_onnx_rgb", lambda frame: pytest.fail("полный разбор фото для кадра потока"))
    assert detector.count_in_frame_rgb(np.zeros((720, 1280, 3), dtype=np.uint8)) == (0, detector.backend_name)
    assert detector.count_in_frame(np.zeros((2160, 3840, 3), dtype=np.uint8), live=True)[0] == 0
    assert seen == [((720, 1280, 3), False), ((720, 1280, 3), False)]


def test_stream_uses_camera_detector_with_rgb_input(monkeypatch):
    detector = PeopleDetector()
    detector._initialized = True
    detector._ort_session = object()
    seen = []

    def detect(rgb, *, crowded=False):
        seen.append((rgb[0, 0].tolist(), crowded))
        return []

    monkeypatch.setattr(detector, "_detect_onnx_live_rgb", detect)
    count, dense, _ = detector.count_live_bgr(np.array([[[10, 20, 30]]], dtype=np.uint8), crowded=True)
    assert (count, dense) == (0, False)
    assert seen == [([30, 20, 10], True)]


def test_live_filter_drops_single_miss_and_restarts_after_gap():
    smooth = cv_counter.LiveFilter(size=5, gap=5.0)
    assert [smooth.push(v, t) for t, v in enumerate([3, 0, 3, 3, 9, 3])] == [3, 3, 3, 3, 3, 3]
    # Камера молчала дольше 5 секунд — старые замеры не тянут новое число назад.
    assert smooth.push(7, 20.0) == 7


class FakeCamera:
    """Камера с заданной лентой кадров: None — кадра нет (камера молчит)."""

    def __init__(self, frames):
        self.frames = list(frames)
        self.state = "ok"
        self.label = "камера 0"

    def latest(self, _max_age):
        return self.frames.pop(0) if self.frames else None

    def join(self, _timeout):
        pass


def run_loop(monkeypatch, frames, counts):
    """Гоняет цикл камеры на подставных кадрах; возвращает записанные числа и число запусков нейросети."""
    recorded, calls = [], []
    ticks = iter(range(0, 1000))

    def count_live_bgr(frame, *, crowded=False):
        calls.append(frame)
        return counts[len(calls) - 1], False, "test"

    detector = SimpleNamespace(backend_name="test", count_live_bgr=count_live_bgr)
    manager = CameraStreamManager(detector)
    monkeypatch.setattr(manager, "_record", lambda cid, target, value, source, **_: recorded.append((target, value, source)))
    stop = SimpleNamespace(is_set=lambda: not camera.frames, wait=lambda _: None)
    camera = FakeCamera(frames)
    worker = SimpleNamespace(camera=camera, stop=stop, error=None)
    manager._run_camera_loop(1, "hall", worker, clock=lambda: float(next(ticks)))
    return recorded, calls


def test_camera_loop_smooths_counts_and_skips_silent_camera(monkeypatch):
    frames = [np.full((36, 64, 3), value, dtype=np.uint8) for value in (10, 60, 110, 160)]
    frames.insert(2, None)                      # камера на миг замолчала: число не пишем
    # Последний кадр только останавливает цикл (лента кончилась).
    recorded, calls = run_loop(monkeypatch, frames + [frames[0]], [4, 0, 4, 4, 4])
    assert [value for _, value, _ in recorded] == [4, 4, 4, 4]   # одиночный 0 не прошёл через медиану
    assert all(source == "live_test" for _, _, source in recorded)
    assert len(calls) == 5                      # на пропущенный кадр нейросеть не запускалась


def test_camera_loop_reuses_count_while_frame_is_still(monkeypatch):
    still = np.full((72, 128, 3), 90, dtype=np.uint8)
    moved = still.copy()
    moved[:, :64] = 200                         # человек вошёл: кадр заметно изменился
    recorded, calls = run_loop(monkeypatch, [still, still.copy(), still.copy(), moved, moved.copy()], [2, 5])
    assert len(calls) == 2                      # нейросеть — только на первом и изменившемся кадре
    assert [value for _, value, _ in recorded] == [2, 2, 2, 2]  # медиана 2,2,2,5 — одиночный скачок сглажен


def test_camera_reader_keeps_latest_frame_and_reconnects(monkeypatch):
    """Обрыв потока: читатель переподключается сам, а счёт идёт по самому свежему кадру."""
    opened = []

    class Capture:
        def __init__(self, frames):
            self.frames = list(frames)

        def isOpened(self):
            return True

        def set(self, *_):
            return True

        def get(self, *_):
            return 0

        def read(self):
            if self.frames:
                return True, self.frames.pop(0)
            return False, None

        def release(self):
            pass

    batches = [[np.full((2, 2, 3), 1, np.uint8)], [np.full((2, 2, 3), 2, np.uint8)]]

    def video_capture(*_args):
        opened.append(len(opened))
        return Capture(batches.pop(0) if batches else [])

    fake_cv = SimpleNamespace(VideoCapture=video_capture, CAP_PROP_FRAME_WIDTH=3, CAP_PROP_FRAME_HEIGHT=4,
                              CAP_PROP_BUFFERSIZE=38, CAP_PROP_FPS=5, CAP_PROP_POS_FRAMES=1)
    monkeypatch.setattr(cv_counter, "cv2", fake_cv)
    stop = cv_counter.threading.Event()
    seen = []

    def wait(_seconds):
        frame = reader.latest(60)
        seen.append(None if frame is None else int(frame[0, 0, 0]))
        if len(opened) >= 3:
            stop.set()
        return stop.is_set()

    monkeypatch.setattr(stop, "wait", wait)
    reader = cv_counter.CameraReader(0, stop)
    reader._run()
    assert len(opened) >= 3                     # первое подключение и два переподключения
    assert 2 in seen and seen.index(2) > seen.index(1)


@pytest.mark.parametrize("text,files,expected", [
    ("0", False, 0),
    (" rtsp://10.0.0.5/stream ", False, "rtsp://10.0.0.5/stream"),
    ("https://cam.local/video.mjpg", False, "https://cam.local/video.mjpg"),
])
def test_parse_source_accepts_camera_index_and_stream_urls(text, files, expected):
    assert cv_counter.parse_source(text, allow_files=files) == expected


@pytest.mark.parametrize("text", ["", "/etc/passwd", "0, 1", "rtsp://a b", "../video.mp4", "99"])
def test_parse_source_rejects_files_lists_and_garbage(text):
    with pytest.raises(ValueError):
        cv_counter.parse_source(text)


def test_camera_labels_hide_credentials():
    assert cv_counter.safe_label("rtsp://admin:secret@10.0.0.5:554/live") == "rtsp://***@10.0.0.5:554/live"
    assert cv_counter.safe_label(1) == "камера 1"


def test_tile_merge_removes_contained_duplicate_and_keeps_adjacent_person():
    full_frame = np.array([[0.30, 0.20, 0.60, 0.80, 0.85]])
    crops = np.array([
        [0.39, 0.40, 0.51, 0.62, 0.75],
        [0.51, 0.23, 0.70, 0.73, 0.74],
    ])
    assert np.allclose(_merge_crop_boxes(full_frame, crops), np.vstack([full_frame[0], crops[1]]))


def test_live_preview_mode_uses_fast_pass_and_closeup_rescue(monkeypatch):
    model = PeopleDetector()
    model._initialized = True
    model._ort_session = object()
    calls = []

    def fake_pass(frame, target, threshold):
        calls.append((target, threshold))
        if target == cv_counter.LIVE_FAST_SIZE:
            return np.empty((0, 5))
        return np.array([[0.20, 0.10, 0.80, 0.90, 0.78]])

    monkeypatch.setattr(model, "_onnx_pass", fake_pass)
    res = model.preview_camera_frame(jpeg((1280, 720)), live=True)
    assert res.count == 1
    assert [t for t, _ in calls] == [cv_counter.LIVE_FAST_SIZE, cv_counter.CLOSEUP_RESCUE_SIZE]


def test_camera_test_endpoint_accepts_live_mode_query(client, monkeypatch):
    seen = []

    def fake_preview(data, *, live=False, crowded=False):
        seen.append((live, crowded))
        return cv_counter.CameraTestOut(count=1, detector="mock", boxes=[])

    monkeypatch.setattr(main.detector, "preview_camera_frame", fake_preview)
    r_live = client.post(
        f"{URL}?mode=live",
        files={"file": ("frame.jpg", jpeg(), "image/jpeg")},
        headers={"Origin": "http://testserver"},
    )
    r_photo = client.post(
        f"{URL}?mode=photo",
        files={"file": ("frame.jpg", jpeg(), "image/jpeg")},
        headers={"Origin": "http://testserver"},
    )
    assert r_live.status_code == 200
    assert r_photo.status_code == 200
    for mode in ("live", "photo"):
        assert client.post(
            f"{URL}?mode={mode}&crowded=1",
            files={"file": ("frame.jpg", jpeg(), "image/jpeg")},
        ).status_code == 200
    assert seen == [(True, False), (False, False), (True, True), (False, False)]


@pytest.mark.parametrize("live", [True, False])
def test_crowd_refinement_preserves_initial_detections_on_empty_zoom(monkeypatch, live):
    detector = PeopleDetector()
    initial = np.array([[x, .1, x + .04, .2, .8] for x in np.linspace(.02, .92, 10)])
    calls = []

    def infer(frame, target, threshold):
        calls.append(target)
        return initial if len(calls) == 1 else np.empty((0, 5))

    monkeypatch.setattr(detector, "_onnx_pass", infer)
    method = detector._detect_onnx_live_rgb if live else detector._detect_onnx_rgb
    boxes = method(np.zeros((720, 1280, 3), dtype=np.uint8))
    assert len(boxes) == 10
    assert calls[1] > calls[0]


@pytest.mark.parametrize("people", [9, 12])
def test_live_hint_counts_current_frame_in_one_pass(monkeypatch, people):
    detector = PeopleDetector()
    calls = []

    def infer(frame, target, threshold):
        calls.append(target)
        return np.array([[x, .1, x + .05, .26, .8] for x in np.linspace(.02, .92, people)])

    monkeypatch.setattr(detector, "_onnx_pass", infer)
    result = detector._detect_onnx_live_rgb(np.zeros((540, 960, 3), dtype=np.uint8), crowded=True)
    assert len(result) == people
    assert calls == [cv_counter.LIVE_CROWD_SIZE]


def test_merge_crowd_rejects_part_of_a_person_but_keeps_another_row():
    initial = np.array([[.4, .1, .5, .28, .8], [.4, .25, .51, .42, .78]])
    detail = np.array([[.41, .11, .46, .18, .24], [.54, .12, .62, .27, .61]])
    merged = cv_counter._merge_crowd(initial, detail)
    np.testing.assert_allclose(merged, np.vstack([initial, detail[1]]))


@pytest.mark.parametrize("fixture_name", ["jackets_wide.jpg", "jacket_closeup.jpg", "empty_cafe.jpg"])
@pytest.mark.parametrize("live", [False, True], ids=["photo", "live"])
def test_jackets_and_coats_on_chairs_are_not_counted_as_people(monkeypatch, fixture_name, live):
    monkeypatch.setattr(cv_counter, "CV_DETECTOR_MODE", "onnx")
    monkeypatch.setattr(cv_counter, "ONNX_MODEL_PATH", config.MODELS_DIR / "yolo11s.onnx")
    model = PeopleDetector()
    data = (Path(__file__).with_name("fixtures") / fixture_name).read_bytes()
    res = model.preview_camera_frame(data, live=live)
    assert res.count == 0, f"Ложное срабатывание на одежде/стульях ({fixture_name}, live={live}): {res.boxes}"


def test_onnx_pass_rejects_jacket_on_chair_distractor_conflict():
    class FakeChairConflictSession:
        def run(self, outputs, inputs):
            # Один сомнительный «человек» (0.52) на том же месте, где стул (0.47, class=56) -> отбрасывается;
            # один уверенный реальный человек (0.91) рядом -> остаётся.
            raw = np.zeros((1, 84, 3), dtype=np.float32)
            _, _, h, w = inputs["images"].shape
            # Площадь ниже порога крупных предметов, проверяем именно конфликт со стулом.
            raw[0, :4, 0] = [w * 0.30, h * 0.50, w * 0.20, h * 0.35]
            raw[0, 4, 0] = 0.52
            # 1: тот же стул (class 56 -> channel 60, score=0.47)
            raw[0, :4, 1] = [w * 0.30, h * 0.54, w * 0.18, h * 0.315]
            raw[0, 4 + 56, 1] = 0.47
            # 2: настоящий человек (person=0.91)
            raw[0, :4, 2] = [w * 0.78, h * 0.50, w * 0.25, h * 0.60]
            raw[0, 4, 2] = 0.91
            return [raw]

    model = PeopleDetector()
    model._initialized = True
    model._ort_session = FakeChairConflictSession()
    model._ort_input_name = "images"
    res = model.preview_camera_frame(jpeg((640, 360)), live=True)
    assert res.count == 1
    assert res.boxes[0].confidence == pytest.approx(0.91)
