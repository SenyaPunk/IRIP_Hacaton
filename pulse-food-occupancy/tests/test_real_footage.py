"""Подсчёт на настоящих записях камер, а не только на синтетике.

Кадры и ролик — из открытого набора Intel sample-videos (CC BY 4.0), людей на каждом кадре отметили вручную.
Здесь проверяются пути, которыми идут камера на сервере, камера устройства оператора и загруженное видео.
"""
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from app import config, cv_counter
from app.cv_counter import PeopleDetector

REAL = Path(__file__).with_name("fixtures") / "real"
PEOPLE = {
    "store-aisle-detection_00392": 1,      # мужчина у края кадра, видна половина
    "store-aisle-detection_01176": 3,
    "store-aisle-detection_01960": 5,
    "store-aisle-detection_02744": 4,      # один присел у полки
    "store-aisle-detection_03528": 5,      # дальний ряд у стеллажей
    "people-detection_00298": 0,           # пустой зал
    "people-detection_00536": 1,
    "one-by-one-person-detection_00697": 1,  # у края кадра видна только нога
}


@pytest.fixture(scope="module")
def model():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cv_counter, "CV_DETECTOR_MODE", "onnx")
        patch.setattr(cv_counter, "ONNX_MODEL_PATH", config.MODELS_DIR / "yolo11s.onnx")
        detector = PeopleDetector()
        assert detector.backend_name == "onnx:yolo11s.onnx"
        yield detector


def bgr(stem: str) -> np.ndarray:
    with Image.open(REAL / f"{stem}.jpg") as image:
        return np.ascontiguousarray(np.asarray(image.convert("RGB"))[:, :, ::-1])


@pytest.mark.parametrize("stem", PEOPLE)
def test_server_camera_counts_real_footage(model, stem):
    count, _, _ = model.count_live_bgr(bgr(stem))
    assert count == PEOPLE[stem]


@pytest.mark.parametrize("stem", PEOPLE)
def test_operator_device_camera_counts_real_footage(model, stem):
    data = (REAL / f"{stem}.jpg").read_bytes()
    result = model.preview_camera_frame(data, live=True)
    assert result.count == len(result.boxes) == PEOPLE[stem]


@pytest.mark.skipif(cv_counter.cv2 is None, reason="Для видео нужен OpenCV")
def test_uploaded_real_video_counts_people(model):
    count, frames, _ = model.count_video_bytes((REAL / "store_aisle_5_people.mp4").read_bytes(), suffix=".mp4")
    assert (count, frames) == (5, 8)
