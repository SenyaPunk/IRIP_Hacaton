import io
import logging
import os
import random
import tempfile
import threading
from typing import Optional

import numpy as np
from PIL import Image, ImageOps

try:
    import onnxruntime as ort  # type: ignore
except ImportError:
    ort = None  # type: ignore

try:
    import cv2  # type: ignore
except ImportError:
    cv2 = None  # type: ignore

from app.config import (
    CV_DETECTOR_MODE,
    MAX_CAMERA_PIXELS,
    ONNX_MODEL_PATH,
    PERSON_CONF_THRESHOLD,
    PERSON_IOU_THRESHOLD,
    STREAM_UPDATE_INTERVAL_SEC,
    YOLO_MODEL_NAME,
)
from app.database import get_canteen, update_canteen_occupancy
from app.models import CameraTestOut, PersonBox

logger = logging.getLogger(__name__)

PRIVACY_NOTE = (
    "Персональные данные и лица не распознаются. "
    "Кадры обработаны в памяти и удалены; в базу записано только число людей."
)


def _nms_xyxy(boxes: np.ndarray, scores: np.ndarray, iou_thresh: float) -> list[int]:
    """Векторизованный Non-Maximum Suppression (убирает дубли рамок на одном человеке)."""
    if boxes.shape[0] == 0:
        return []
    x1 = boxes[:, 0]
    y1 = boxes[:, 1]
    x2 = boxes[:, 2]
    y2 = boxes[:, 3]
    areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
    order = scores.argsort()[::-1]

    keep: list[int] = []
    while order.size > 0:
        i = int(order[0])
        keep.append(i)
        if order.size == 1:
            break
        rest = order[1:]
        xx1 = np.maximum(x1[i], x1[rest])
        yy1 = np.maximum(y1[i], y1[rest])
        xx2 = np.minimum(x2[i], x2[rest])
        yy2 = np.minimum(y2[i], y2[rest])
        inter = np.maximum(0.0, xx2 - xx1) * np.maximum(0.0, yy2 - yy1)
        union = areas[i] + areas[rest] - inter
        iou = np.where(union > 0.0, inter / union, 0.0)
        order = rest[iou <= iou_thresh]
    return keep


def _letterbox_rgb(img_rgb: np.ndarray, target_size: int) -> tuple[np.ndarray, int, int, int, int]:
    """
    Масштабирует RGB-изображение с сохранением пропорций в квадрат target_size x target_size
    (стандартный YOLO letterbox с серой рамкой 114, 114, 114).
    """
    h, w = img_rgb.shape[:2]
    scale = min(target_size / float(h), target_size / float(w))
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))

    if cv2 is not None:
        resized = cv2.resize(img_rgb, (new_w, new_h), interpolation=cv2.INTER_LINEAR)
    else:
        pil_img = Image.fromarray(img_rgb)
        resized = np.asarray(pil_img.resize((new_w, new_h), Image.Resampling.BILINEAR))

    canvas = np.full((target_size, target_size, 3), 114, dtype=np.uint8)
    pad_y = (target_size - new_h) // 2
    pad_x = (target_size - new_w) // 2
    canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = resized
    return canvas, pad_x, pad_y, new_w, new_h


class PeopleDetector:
    """
    Обезличенный детектор людей в кадре с каскадным выбором движка:
    1. ONNX Runtime + YOLO11s (models/yolo11s.onnx, только class=0 person) — быстрый и точный на CPU;
    2. Ultralytics YOLO (если установлен пакет ultralytics);
    3. OpenCV HOG + NMS (если установлен opencv-python-headless);
    4. Резервный режим (если ни один CV-движок не установлен).

    Ни в одном режиме изображения не сохраняются на диск и лица не распознаются.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._ort_session = None
        self._ort_input_name: Optional[str] = None
        self._ort_dynamic: bool = True
        self._yolo_model = None
        self._hog = None
        self._backend_name = "uninitialized"
        self._initialized = False

    def _ensure_init(self) -> None:
        if self._initialized:
            return
        with self._lock:
            if self._initialized:
                return

            # 1. Приоритет: ONNX Runtime + локальная модель YOLO11s (точность на сидящих/стоящих людях, быстро на CPU)
            if CV_DETECTOR_MODE in ("auto", "onnx") and ort is not None and ONNX_MODEL_PATH.exists():
                try:
                    sess_opts = ort.SessionOptions()
                    sess_opts.intra_op_num_threads = max(1, min(4, os.cpu_count() or 2))
                    sess = ort.InferenceSession(
                        str(ONNX_MODEL_PATH),
                        sess_options=sess_opts,
                        providers=["CPUExecutionProvider"],
                    )
                    inp = sess.get_inputs()[0]
                    self._ort_session = sess
                    self._ort_input_name = inp.name
                    self._ort_dynamic = isinstance(inp.shape[2], str) or isinstance(inp.shape[3], str)
                    self._backend_name = f"onnx:{ONNX_MODEL_PATH.name}"
                    self._initialized = True
                    logger.info("CV detector initialized: %s", self._backend_name)
                    return
                except Exception as exc:
                    logger.warning("ONNX model init failed (%s); falling back", exc)

            # 2. Ultralytics YOLO
            if CV_DETECTOR_MODE in ("auto", "yolo"):
                try:
                    from ultralytics import YOLO  # type: ignore

                    self._yolo_model = YOLO(YOLO_MODEL_NAME)
                    self._backend_name = f"yolo:{YOLO_MODEL_NAME}"
                    self._initialized = True
                    logger.info("CV detector initialized: %s", self._backend_name)
                    return
                except Exception as exc:
                    logger.info("Ultralytics unavailable (%s); trying OpenCV HOG", exc)

            # 3. OpenCV HOG
            if cv2 is not None and CV_DETECTOR_MODE in ("auto", "hog", "yolo", "onnx"):
                hog = cv2.HOGDescriptor()
                hog.setSVMDetector(cv2.HOGDescriptor_getDefaultPeopleDetector())
                self._hog = hog
                self._backend_name = "opencv_hog"
                self._initialized = True
                logger.info("CV detector initialized: opencv_hog")
                return

            self._backend_name = "unavailable_no_cv_engine"
            self._initialized = True
            logger.warning("No CV engine installed (onnxruntime+model / ultralytics / opencv)")

    @property
    def backend_name(self) -> str:
        self._ensure_init()
        return self._backend_name

    def _detect_onnx_rgb(self, frame_rgb: np.ndarray) -> list[PersonBox]:
        assert self._ort_session is not None and self._ort_input_name is not None
        h, w = frame_rgb.shape[:2]

        # Для широких/крупных фото залов используем 960px (лучше видит дальних и сидящих людей),
        # для небольших кадров — 640px (быстрее).
        target = 960 if (self._ort_dynamic and max(h, w) >= 1000) else 640
        boxed, pad_x, pad_y, new_w, new_h = _letterbox_rgb(frame_rgb, target)
        blob = np.ascontiguousarray(boxed.transpose(2, 0, 1), dtype=np.float32) / 255.0
        blob = np.expand_dims(blob, axis=0)

        with self._lock:
            outputs = self._ort_session.run(None, {self._ort_input_name: blob})

        raw = outputs[0]  # shape (1, 84, N) или (1, N, 84)
        if raw.ndim == 3:
            raw = raw[0]
        if raw.shape[0] == 84 and raw.shape[1] != 84:
            preds = raw.T  # -> (N, 84)
        else:
            preds = raw

        class_scores = preds[:, 4:]
        person_scores = class_scores[:, 0]
        top_classes = np.argmax(class_scores, axis=1)

        # Берём только те боксы, где главный класс — person (0) и уверенность >= порога
        mask = (top_classes == 0) & (person_scores >= PERSON_CONF_THRESHOLD)
        if not np.any(mask):
            return []

        sel_boxes = preds[mask, :4]  # cx, cy, w, h
        sel_scores = person_scores[mask]

        cx, cy, bw, bh = sel_boxes[:, 0], sel_boxes[:, 1], sel_boxes[:, 2], sel_boxes[:, 3]
        xyxy = np.stack([cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0], axis=1)

        # Отбрасываем микро-шум (< 12x12 px в масштабе target)
        valid_size = (bw >= 12.0) & (bh >= 12.0)
        xyxy = xyxy[valid_size]
        sel_scores = sel_scores[valid_size]

        keep = _nms_xyxy(xyxy, sel_scores, PERSON_IOU_THRESHOLD)
        # Возвращаем координаты в системе исходного кадра без полей letterbox.
        coords = (xyxy[keep] - [pad_x, pad_y, pad_x, pad_y]) / [new_w, new_h, new_w, new_h]
        return [
            PersonBox(x=x1, y=y1, w=x2 - x1, h=y2 - y1, confidence=score)
            for (x1, y1, x2, y2), score in zip(np.clip(coords, 0, 1), sel_scores[keep])
            if x2 > x1 and y2 > y1
        ]

    def preview_camera_frame(self, data: bytes) -> CameraTestOut:
        """Анализ одного JPEG без изменения данных точки питания."""
        try:
            with Image.open(io.BytesIO(data), formats=("JPEG",)) as image:
                if image.width * image.height > MAX_CAMERA_PIXELS:
                    raise ValueError("Разрешение кадра превышает 1920 × 1080 пикселей.")
                frame = np.asarray(ImageOps.exif_transpose(image).convert("RGB"))
        except (OSError, Image.DecompressionBombError, SyntaxError) as exc:
            raise ValueError("Не удалось прочитать кадр JPEG.") from exc

        self._ensure_init()
        if self._ort_session is not None:
            boxes = self._detect_onnx_rgb(frame)
            return CameraTestOut(count=len(boxes), detector=self._backend_name, boxes=boxes)
        count, backend = self.count_in_frame_rgb(frame)
        return CameraTestOut(count=count, detector=backend, boxes=[])

    def count_in_frame_rgb(self, frame_rgb: np.ndarray) -> tuple[int, str]:
        """Возвращает (количество людей в RGB-кадре, имя детектора)."""
        self._ensure_init()
        if frame_rgb is None or frame_rgb.size == 0:
            raise ValueError("Пустой или повреждённый кадр изображения")

        if self._ort_session is not None:
            return len(self._detect_onnx_rgb(frame_rgb)), self._backend_name

        if self._yolo_model is not None:
            frame_bgr = frame_rgb[:, :, ::-1]
            with self._lock:
                results = self._yolo_model.predict(
                    source=frame_bgr,
                    classes=[0],
                    conf=PERSON_CONF_THRESHOLD,
                    iou=PERSON_IOU_THRESHOLD,
                    verbose=False,
                )
            count = len(results[0].boxes) if results and results[0].boxes is not None else 0
            return int(count), self._backend_name

        if self._hog is not None and cv2 is not None:
            frame_bgr = frame_rgb[:, :, ::-1]
            h, w = frame_bgr.shape[:2]
            if w > 960:
                scale = 960.0 / float(w)
                frame_bgr = cv2.resize(frame_bgr, (960, max(64, int(h * scale))))
            if frame_bgr.shape[0] < 128 or frame_bgr.shape[1] < 64:
                frame_bgr = cv2.resize(
                    frame_bgr,
                    (max(128, frame_bgr.shape[1]), max(192, frame_bgr.shape[0])),
                )
            with self._lock:
                rects, weights = self._hog.detectMultiScale(
                    frame_bgr,
                    winStride=(8, 8),
                    padding=(8, 8),
                    scale=1.05,
                )
            if len(rects) == 0:
                return 0, self._backend_name
            boxes = [[int(x), int(y), int(bw), int(bh)] for (x, y, bw, bh) in rects]
            scores = [float(w_val) for w_val in np.ravel(weights)]
            indices = cv2.dnn.NMSBoxes(boxes, scores, score_threshold=0.3, nms_threshold=0.45)
            count = len(indices) if len(indices) > 0 else 0
            return int(count), self._backend_name

        raise ValueError(
            "CV-детектор не установлен: поместите models/yolo11s.onnx (для onnxruntime) "
            "или установите ultralytics / opencv-python-headless."
        )

    def count_in_frame(self, frame_bgr: np.ndarray) -> tuple[int, str]:
        """Совместимость с OpenCV BGR-кадрами (веб-камера / видео)."""
        if frame_bgr is None or frame_bgr.size == 0:
            raise ValueError("Пустой или повреждённый кадр изображения")
        frame_rgb = frame_bgr[:, :, ::-1]
        return self.count_in_frame_rgb(frame_rgb)

    def count_image_bytes(self, data: bytes) -> tuple[int, int, str]:
        """
        Декодирует изображение в RAM с учётом EXIF-ориентации (важно для фото с телефона!),
        возвращает (detected_people, frames_processed, detector).
        """
        try:
            with Image.open(io.BytesIO(data)) as img:
                # Исправляем поворот EXIF, иначе фото со смартфона попадают в нейросеть боком!
                img = ImageOps.exif_transpose(img)
                rgb = img.convert("RGB")
                frame_rgb = np.asarray(rgb)
        except Exception:
            raise ValueError("Не удалось прочитать изображение. Поддерживаются JPG, PNG, WEBP.")

        count, backend = self.count_in_frame_rgb(frame_rgb)
        return count, 1, backend

    def count_video_bytes(
        self,
        data: bytes,
        suffix: str = ".mp4",
        max_samples: int = 8,
    ) -> tuple[int, int, str]:
        """
        Выборочно читает до max_samples кадров тестового видео, считает людей,
        возвращает медианное число людей. Временный файл удаляется немедленно.
        """
        if cv2 is None:
            raise ValueError(
                "Для разбора видеофайлов установите OpenCV: pip install opencv-python-headless "
                "(фото JPG/PNG уже распознаются через YOLO11s ONNX прямо сейчас)."
            )

        tmp_path = None
        cap = None
        try:
            with tempfile.NamedTemporaryFile(delete=False, suffix=suffix) as tmp:
                tmp.write(data)
                tmp_path = tmp.name

            cap = cv2.VideoCapture(tmp_path)
            if not cap.isOpened():
                raise ValueError("Не удалось открыть видеофайл. Используйте MP4, AVI или MOV.")

            total_frames = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 0
            counts: list[int] = []
            backend = self.backend_name

            if total_frames > 0:
                step = max(1, total_frames // max_samples)
                indices = list(range(0, total_frames, step))[:max_samples]
                for idx in indices:
                    cap.set(cv2.CAP_PROP_POS_FRAMES, idx)
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        continue
                    c, backend = self.count_in_frame(frame)
                    counts.append(c)
            else:
                for _ in range(max_samples):
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        break
                    c, backend = self.count_in_frame(frame)
                    counts.append(c)

            if not counts:
                raise ValueError("В видеофайле не удалось извлечь ни одного кадра.")

            median_count = int(round(float(np.median(counts))))
            return median_count, len(counts), backend
        finally:
            if cap is not None:
                cap.release()
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


class CameraStreamManager:
    """
    Управляет фоновыми потоками обновления загруженности по точкам питания:
    - mode='simulator': реалистичный симулятор потока студентов (обновление каждые 3 сек)
    - mode='camera': чтение реальной/тестовой камеры или RTSP-потока без сохранения кадров
    """

    def __init__(self, detector: PeopleDetector) -> None:
        self._detector = detector
        self._lock = threading.Lock()
        self._workers: dict[int, tuple[threading.Event, threading.Thread, str]] = {}

    def active_ids(self) -> set[int]:
        with self._lock:
            alive = {
                cid for cid, (_, th, _) in self._workers.items() if th.is_alive()
            }
            for cid in list(self._workers.keys()):
                if cid not in alive:
                    self._workers.pop(cid, None)
            return alive

    def start_stream(
        self,
        canteen_id: int,
        mode: str = "simulator",
        camera_source: Optional[str] = None,
    ) -> str:
        canteen = get_canteen(canteen_id)
        if not canteen:
            raise KeyError("Точка питания не найдена")

        if mode == "camera":
            if cv2 is None:
                raise ValueError(
                    "Для подключения камеры установите OpenCV: pip install opencv-python-headless "
                    "(или загрузите фото / запустите режим симулятора)."
                )
            if camera_source is None or not str(camera_source).strip():
                raise ValueError("Для режима camera укажите индекс камеры (например, '0') или URL потока")
            parsed_src: int | str = (
                int(camera_source.strip()) if camera_source.strip().isdigit() else camera_source.strip()
            )
            test_cap = cv2.VideoCapture(parsed_src)
            ok = test_cap.isOpened()
            test_cap.release()
            if not ok:
                raise ValueError(
                    f"Не удалось подключиться к источнику камеры «{camera_source}». "
                    "Проверьте доступность камеры или запустите режим симулятора."
                )

        self.stop_stream(canteen_id)

        stop_event = threading.Event()
        if mode == "camera":
            assert camera_source is not None
            parsed_src = int(camera_source.strip()) if camera_source.strip().isdigit() else camera_source.strip()
            thread = threading.Thread(
                target=self._run_camera_loop,
                args=(canteen_id, parsed_src, stop_event),
                daemon=True,
                name=f"cam-canteen-{canteen_id}",
            )
            label = f"camera:{camera_source}"
        else:
            thread = threading.Thread(
                target=self._run_simulator_loop,
                args=(canteen_id, stop_event),
                daemon=True,
                name=f"sim-canteen-{canteen_id}",
            )
            label = "simulator"

        with self._lock:
            self._workers[canteen_id] = (stop_event, thread, label)
        thread.start()
        return label

    def stop_stream(self, canteen_id: int) -> bool:
        with self._lock:
            entry = self._workers.pop(canteen_id, None)
        if not entry:
            return False
        stop_event, thread, _ = entry
        stop_event.set()
        thread.join(timeout=2.0)
        return True

    def stop_all(self) -> None:
        with self._lock:
            ids = list(self._workers.keys())
        for cid in ids:
            self.stop_stream(cid)

    def _run_simulator_loop(self, canteen_id: int, stop_event: threading.Event) -> None:
        direction = random.choice([-1, 1])
        while not stop_event.is_set():
            canteen = get_canteen(canteen_id)
            if not canteen:
                break
            cap = canteen["capacity"]
            cur = canteen["occupied"]
            step = max(1, int(round(cap * random.uniform(0.03, 0.09))))

            if cur >= int(cap * 0.92):
                direction = -1
            elif cur <= int(cap * 0.15):
                direction = 1
            elif random.random() < 0.22:
                direction *= -1

            next_val = max(0, min(cap, cur + direction * step))
            update_canteen_occupancy(canteen_id, next_val, source="live_simulator", record_log=True)
            stop_event.wait(STREAM_UPDATE_INTERVAL_SEC)

    def _run_camera_loop(self, canteen_id: int, source: int | str, stop_event: threading.Event) -> None:
        assert cv2 is not None
        cap = cv2.VideoCapture(source)
        try:
            while not stop_event.is_set() and cap.isOpened():
                ok, frame = cap.read()
                if not ok or frame is None:
                    stop_event.wait(STREAM_UPDATE_INTERVAL_SEC)
                    continue
                try:
                    count, backend = self._detector.count_in_frame(frame)
                    update_canteen_occupancy(
                        canteen_id,
                        count,
                        source=f"live_{backend}",
                        record_log=True,
                    )
                except Exception as exc:
                    logger.warning("Frame count error for canteen %s: %s", canteen_id, exc)
                stop_event.wait(STREAM_UPDATE_INTERVAL_SEC)
        finally:
            cap.release()


detector = PeopleDetector()
stream_manager = CameraStreamManager(detector)
