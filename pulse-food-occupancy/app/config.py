import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
MODELS_DIR = BASE_DIR / "models"
DATA_DIR.mkdir(parents=True, exist_ok=True)
MODELS_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.getenv("OCCUPANCY_DB_PATH", str(DATA_DIR / "occupancy.db")))
FOOD_STAFF_PASSWORD = os.getenv("FOOD_STAFF_PASSWORD")

# Пороги цветовых статусов загруженности (в процентах от вместимости)
MODERATE_THRESHOLD_PCT = 50.0
BUSY_THRESHOLD_PCT = 80.0

# Минимальное число замеров для построения прогноза «Когда людно»
MIN_FORECAST_SAMPLES = 5

# Интервал фонового обновления камеры / симулятора (секунды)
STREAM_UPDATE_INTERVAL_SEC = 3.0

# Ограничения валидации
MIN_CAPACITY = 1
MAX_CAPACITY = 2000
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB для тестового видео/фото

# Предзаказ включается по корпусам. Пустой список отключает его, данные сохраняются.
ORDER_CAMPUS_IDS = frozenset(
    campus.strip().lower() for campus in os.getenv("ORDER_CAMPUS_IDS", "v78").split(",") if campus.strip()
)

# Инструменты отладки работают только при локальном подключении.
FOOD_OPERATOR_CLOCK = os.getenv("FOOD_OPERATOR_CLOCK", "1").strip().lower() in {"1", "true", "yes", "on"}
FOOD_TEST_TOOLS = os.getenv("FOOD_TEST_TOOLS", "0").strip().lower() in {"1", "true", "yes", "on"}
CAMERA_TEST_ENABLED = os.getenv("CAMERA_TEST_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
MAX_CAMERA_REQUEST_BYTES = 1024 * 1024
MAX_CAMERA_PIXELS = 1920 * 1080

# Выбор детектора: auto (ONNX YOLO11s -> ultralytics YOLO -> OpenCV HOG), onnx, yolo, hog
CV_DETECTOR_MODE = os.getenv("CV_DETECTOR_MODE", "auto").lower()
ONNX_MODEL_PATH = Path(os.getenv("ONNX_MODEL_PATH", str(MODELS_DIR / "yolo11s.onnx")))
YOLO_MODEL_NAME = os.getenv("YOLO_MODEL_NAME", "yolo11s.pt")

# Пороги детекции людей (только class=0 person, без распознавания лиц)
PERSON_CONF_THRESHOLD = float(os.getenv("PERSON_CONF_THRESHOLD", "0.28"))
PERSON_IOU_THRESHOLD = float(os.getenv("PERSON_IOU_THRESHOLD", "0.50"))
