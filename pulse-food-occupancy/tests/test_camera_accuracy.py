import io
from pathlib import Path

import numpy as np
import pytest
from PIL import Image, ImageEnhance, ImageFilter, ImageOps

from app import config, cv_counter
from app.cv_counter import PeopleDetector


FIXTURES = Path(__file__).with_name("fixtures")
# По одной отмеченной точке на видимую голову. Координаты нормализованы.
DISTANT = [
    (0.355, 0.248), (0.412, 0.252), (0.512, 0.195), (0.550, 0.213),
    (0.596, 0.137), (0.683, 0.143), (0.728, 0.252), (0.783, 0.265),
]
PEOPLE = {
    "cafeteria_6": [(0.127, 0.091), (0.828, 0.123), (0.454, 0.291),
                    (0.580, 0.332), (0.146, 0.585), (0.820, 0.606)],
    "cafeteria_8": DISTANT,
    "canteen_8": [(0.2 + 0.6 * x, 0.2 + 0.6 * y) for x, y in DISTANT],
    "queue_7": [(0.087, 0.389), (0.214, 0.395), (0.382, 0.252), (0.465, 0.194),
                (0.571, 0.264), (0.648, 0.167), (0.823, 0.254)],
    "portrait_3": [(0.437, 0.336), (0.809, 0.221), (0.130, 0.434)],
    "panorama_5": [(0.108, 0.263), (0.236, 0.439), (0.476, 0.247),
                   (0.711, 0.429), (0.915, 0.326)],
    "empty_cafe": [],
}


@pytest.fixture(scope="module")
def onnx_model():
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cv_counter, "CV_DETECTOR_MODE", "onnx")
        patch.setattr(cv_counter, "ONNX_MODEL_PATH", config.MODELS_DIR / "yolo11s.onnx")
        patch.setattr(cv_counter, "PERSON_CONF_THRESHOLD", 0.28)
        patch.setattr(cv_counter, "PERSON_IOU_THRESHOLD", 0.50)
        model = PeopleDetector()
        assert model.backend_name == "onnx:yolo11s.onnx"
        yield model


def smaller(image, edge, resample=Image.Resampling.BICUBIC):
    image.thumbnail((edge, edge), resample=resample)
    return image


VARIANTS = {
    "base": lambda image: image,
    "mirror": ImageOps.mirror,
    "dark": lambda image: ImageEnhance.Brightness(image).enhance(0.50),
    "bright": lambda image: ImageEnhance.Brightness(image).enhance(1.25),
    "blur": lambda image: image.filter(ImageFilter.GaussianBlur(2.2)),
    "compressed": lambda image: image,
    "fast-live": lambda image: smaller(image, 704, Image.Resampling.BILINEAR),
    "720": lambda image: smaller(image, 720),
    "960": lambda image: smaller(image, 960),
}


def fixture_jpeg(scene, variant="base"):
    with Image.open(FIXTURES / f"{scene}.jpg") as image:
        sample = VARIANTS[variant](image)
        buffer = io.BytesIO()
        sample.save(buffer, "JPEG", quality=31 if variant == "compressed" else 87)
    return buffer.getvalue()


@pytest.mark.parametrize("scene", PEOPLE)
@pytest.mark.parametrize("variant", VARIANTS)
def test_counts_with_real_onnx_inference(onnx_model, scene, variant):
    result = onnx_model.preview_camera_frame(fixture_jpeg(scene, variant))
    assert result.count == len(PEOPLE[scene])
    assert result.count == len(result.boxes)
    assert all(box.x + box.w <= 1.00001 and box.y + box.h <= 1.00001 for box in result.boxes)


def match_heads(boxes, heads):
    candidates = [
        [
            index for index, box in enumerate(boxes)
            if box.x - 0.012 <= x <= box.x + box.w + 0.012
            and box.y - 0.012 <= y <= box.y + box.h + 0.012
        ]
        for x, y in heads
    ]
    assignments = {}

    def assign(head, visited):
        for box in candidates[head]:
            if box in visited:
                continue
            visited.add(box)
            if box not in assignments or assign(assignments[box], visited):
                assignments[box] = head
                return True
        return False

    return sum(assign(head, set()) for head in range(len(heads)))


@pytest.mark.parametrize("scene", PEOPLE)
@pytest.mark.parametrize("variant", ["base", "mirror", "fast-live"])
def test_boxes_belong_to_distinct_people(onnx_model, scene, variant):
    result = onnx_model.preview_camera_frame(fixture_jpeg(scene, variant))
    heads = PEOPLE[scene]
    if variant == "mirror":
        heads = [(1 - x, y) for x, y in heads]
    assert result.count == len(heads)
    assert match_heads(result.boxes, heads) == result.count


@pytest.mark.parametrize("edge", [800, 640])
@pytest.mark.parametrize("scene", [*PEOPLE, "jackets_wide", "jacket_closeup"])
def test_browser_live_frames(onnx_model, edge, scene):
    with Image.open(FIXTURES / f"{scene}.jpg") as image:
        jpeg = io.BytesIO()
        smaller(image, edge, Image.Resampling.BILINEAR).save(jpeg, "JPEG", quality=80)
    result = onnx_model.preview_camera_frame(jpeg.getvalue(), live=True)
    heads = PEOPLE.get(scene, [])
    assert result.count == match_heads(result.boxes, heads) == len(heads)


@pytest.mark.parametrize("scene,edge,quality,live,crowded", [
    ("cafeteria_8", 1280, 87, False, False),
    ("canteen_8", 1280, 87, False, False),
    ("cafeteria_8", 800, 80, True, False),
    ("cafeteria_8", 960, 85, True, True),
])
def test_32_distant_people_with_no_duplicate_boxes(onnx_model, scene, edge, quality, live, crowded):
    # Четыре копии синтетического зала. Личные фотографии в тестах не нужны.
    with Image.open(FIXTURES / f"{scene}.jpg") as image:
        hall = Image.fromarray(np.tile(np.asarray(image), (2, 2, 1)))
    jpeg = io.BytesIO()
    smaller(hall, edge, Image.Resampling.BILINEAR).save(jpeg, "JPEG", quality=quality)
    heads = [((i + x) / 2, (j + y) / 2) for i in range(2) for j in range(2) for x, y in PEOPLE[scene]]
    result = onnx_model.preview_camera_frame(jpeg.getvalue(), live=live, crowded=crowded)
    assert result.count == match_heads(result.boxes, heads) == len(heads)


def test_profile_uses_compact_crops_and_an_overview(monkeypatch):
    model = PeopleDetector()
    sizes = []

    def infer(frame, target, threshold):
        sizes.append(target)
        return np.empty((0, 5))

    monkeypatch.setattr(model, "_onnx_pass", infer)
    model._detect_onnx_rgb(np.zeros((720, 1280, 3), dtype=np.uint8))
    assert sizes == [1120, 640, 704, 704, 704, 704]
