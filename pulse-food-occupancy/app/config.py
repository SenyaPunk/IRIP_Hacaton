import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
PUBLIC_MODE = os.getenv("FOOD_PUBLIC_MODE", "0").lower() in {"1", "true", "yes", "on"}
DATA_DIR = Path(os.getenv("FOOD_DATA_DIR", BASE_DIR / "data"))
MODELS_DIR = BASE_DIR / "models"
DATA_DIR.mkdir(parents=True, exist_ok=True)
if not PUBLIC_MODE:
    MODELS_DIR.mkdir(parents=True, exist_ok=True)

DB_PATH = Path(os.getenv("OCCUPANCY_DB_PATH", str(DATA_DIR / "occupancy.db")))
FOOD_STAFF_PASSWORD = os.getenv("FOOD_STAFF_PASSWORD")

# Время столовых — московское, независимо от часового пояса сервера.
TIMEZONE = os.getenv("PULSE_TIMEZONE", "Europe/Moscow")

# Пороги цветовых статусов загруженности (в процентах от вместимости)
MODERATE_THRESHOLD_PCT = 50.0
BUSY_THRESHOLD_PCT = 80.0

# Прогноз «Когда людно»: шаг 15 минут (перемены короче часа), минимум замеров за выбранный день недели.
FORECAST_SLOT_MINUTES = 15
MIN_FORECAST_SAMPLES = 20
# Придуманная история для демо. При накоплении настоящих замеров прогноз перестаёт её использовать.
DEMO_HISTORY = os.getenv("PULSE_DEMO_HISTORY", "1").strip().lower() not in {"0", "false", "no", "off"}
# Хранить замеры не дольше полугода.
KEEP_LOGS_DAYS = 183

# Камера считает людей каждую секунду (замер ~0,3 с на ноутбучном процессоре), в историю — раз в минуту.
STREAM_UPDATE_INTERVAL_SEC = float(os.getenv("CAMERA_INTERVAL_SEC", "1.0"))
SIMULATOR_INTERVAL_SEC = 3.0
LIVE_SMOOTHING_FRAMES = 5
OCCUPANCY_LOG_INTERVAL_SEC = 60
# Кадр старше этого считается потерянным: камера зависла или сеть пропала.
CAMERA_FRAME_MAX_AGE_SEC = 5.0
# Замер старше — на карточке «Нет свежих данных». Очередь меняется быстрее, чем зал.
OCCUPANCY_STALE_SEC = 20 * 60
QUEUE_STALE_SEC = 10 * 60
# Камера устройства оператора считается активной, пока кадры приходят чаще этого.
DEVICE_CAMERA_ACTIVE_SEC = 6.0

# Сессии оператора и защита входа от подбора пароля.
SESSION_TTL_HOURS = 7 * 24
LOGIN_MAX_FAILURES = 8
LOGIN_FAILURE_WINDOW_SEC = 5 * 60

# Ограничения валидации
MAX_QUEUE = 500
MIN_CAPACITY = 1
MAX_CAPACITY = 2000
MAX_UPLOAD_BYTES = 25 * 1024 * 1024  # 25 MB для тестового видео/фото

# Предзаказ включается по корпусам. Пустой список отключает его, данные сохраняются.
ORDER_CAMPUS_IDS = frozenset(
    campus.strip().lower() for campus in os.getenv("ORDER_CAMPUS_IDS", "v78").split(",") if campus.strip()
)

# Инструменты отладки работают только при локальном подключении.
FOOD_TEST_TOOLS = os.getenv("FOOD_TEST_TOOLS", "0").strip().lower() in {"1", "true", "yes", "on"}
# На публичном сервере изменение времени сотрудником включается явно, отдельно от инструментов отладки.
FOOD_OPERATOR_CLOCK = os.getenv("FOOD_OPERATOR_CLOCK", "0" if PUBLIC_MODE else "1").strip().lower() in {"1", "true", "yes", "on"}
CAMERA_TEST_ENABLED = os.getenv("CAMERA_TEST_ENABLED", "0").strip().lower() in {"1", "true", "yes", "on"}
MAX_CAMERA_REQUEST_BYTES = 1024 * 1024
MAX_CAMERA_PIXELS = 1920 * 1080

# Выбор детектора: auto (ONNX YOLO11s -> ultralytics YOLO -> OpenCV HOG), onnx, yolo, hog
CV_DETECTOR_MODE = os.getenv("CV_DETECTOR_MODE", "auto").lower()
# Лимит для малых серверов. 0 оставляет исходные размеры всех проходов.
CV_ONNX_MAX_EDGE = int(os.getenv("CV_ONNX_MAX_EDGE", "0"))
ONNX_MODEL_PATH = Path(os.getenv("ONNX_MODEL_PATH", str(MODELS_DIR / "yolo11s.onnx")))
YOLO_MODEL_NAME = os.getenv("YOLO_MODEL_NAME", "yolo11s.pt")

# Пороги детекции людей (только class=0 person, без распознавания лиц)
PERSON_CONF_THRESHOLD = float(os.getenv("PERSON_CONF_THRESHOLD", "0.28"))
PERSON_IOU_THRESHOLD = float(os.getenv("PERSON_IOU_THRESHOLD", "0.50"))
