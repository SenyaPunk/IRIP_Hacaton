import io
import logging
import os
import random
import re
import tempfile
import threading
import time
from collections import deque
from pathlib import Path
from typing import Callable, Optional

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

from app import config
from app.config import (
    CV_DETECTOR_MODE,
    MAX_CAMERA_PIXELS,
    ONNX_MODEL_PATH,
    PERSON_CONF_THRESHOLD,
    PERSON_IOU_THRESHOLD,
    YOLO_MODEL_NAME,
)
from app.database import get_canteen, update_canteen_occupancy
from app.models import CameraTestOut, LiveFrameOut, PersonBox

logger = logging.getLogger(__name__)

PRIVACY_NOTE = (
    "Персональные данные и лица не распознаются. "
    "Кадры обработаны в памяти и удалены; в базу записано только число людей."
)
# Доля кадра, ниже которой фигуру дополнительно ищем на увеличенных фрагментах.
DETAIL_MAX_BOX_AREA = 0.02
CROWD_BOOST_MIN_PEOPLE = 10
CROWD_BOX_AREA = 0.035
CROWD_DETAIL_CONF = 0.15
DETAIL_EDGE_MARGIN = 0.015
OVERVIEW_SIZE = 640
CLOSEUP_RESCUE_SIZE = 480
LIVE_FAST_SIZE = 768
LIVE_CROWD_SIZE = 1536
CROWD_SIZE = 1792
CROWD_ROW_SIZE = 2240
FRAME_SIZE = 1120
DETAIL_TILE_SIZE = 704
# Кадр потока больше этого уменьшаем до разбора: камера 4K иначе считается в разы дольше без выигрыша в точности.
LIVE_MAX_EDGE = 1280
# Порог потока. Проверено на кадрах настоящих камер и снимках COCO: 0,28 и выше теряет дальних людей.
LIVE_CONF = 0.25
# Кадр почти не изменился (средняя разница уменьшенных кадров меньше порога) — людей столько же,
# нейросеть не запускаем. Раз в 30 секунд считаем заново в любом случае.
STILL_FRAME_DIFF = 2.0
STILL_FRAME_MAX_REUSE_SEC = 30.0

# Классы COCO, которые чаще всего путают с человеком (пустые стулья с куртками, рюкзаки, сумки).
DISTRACTOR_CLASS_IDS = (24, 26, 28, 56, 57)  # backpack, handbag, suitcase, chair, couch
LARGE_FOREGROUND_AREA = 0.16
LARGE_FOREGROUND_MIN_CONF = 0.72
DISTRACTOR_CONFLICT_MAX_PERSON_CONF = 0.72
DISTRACTOR_MIN_CONF = 0.35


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
        iou = np.divide(inter, union, out=np.zeros_like(inter), where=union > 0.0)
        order = rest[iou <= iou_thresh]
    return keep


def _letterbox_rgb(
    img_rgb: np.ndarray, target: int, input_hw: tuple[int | None, int | None],
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Масштабирует кадр без искажений. Для динамической модели дополняет до шага 32."""
    h, w = img_rgb.shape[:2]
    input_h, input_w = input_hw
    scale = min((input_h or target) / h, (input_w or target) / w)
    new_w = max(1, int(round(w * scale)))
    new_h = max(1, int(round(h * scale)))

    # Одинаковая подготовка входа ONNX независимо от наличия OpenCV для видеопотока.
    resized = img_rgb
    if (new_w, new_h) != (w, h):
        resized = np.asarray(Image.fromarray(img_rgb).resize((new_w, new_h), Image.Resampling.BILINEAR))

    canvas_h = input_h or ((new_h + 31) // 32) * 32
    canvas_w = input_w or ((new_w + 31) // 32) * 32
    canvas = np.full((canvas_h, canvas_w, 3), 114, dtype=np.uint8)
    pad_y = (canvas_h - new_h) // 2
    pad_x = (canvas_w - new_w) // 2
    canvas[pad_y : pad_y + new_h, pad_x : pad_x + new_w] = resized
    return canvas, np.array([pad_x, pad_y, pad_x, pad_y]), np.array([new_w, new_h, new_w, new_h])


def _merge_crop_boxes(full_frame: np.ndarray, crops: np.ndarray, *, crowded: bool = False) -> np.ndarray:
    """Объединяет совпадающие рамки между масштабами и отбрасывает слабые дубли частей тела."""
    accepted = list(full_frame)
    for candidate in sorted(crops, key=lambda row: row[4], reverse=True):
        bounds = candidate[:4]
        if accepted:
            accepted_boxes = np.asarray(accepted)
            others = accepted_boxes[:, :4]
            size = bounds[2:] - bounds[:2]
            other_sizes = others[:, 2:] - others[:, :2]
            overlap = np.maximum(
                0, np.minimum(bounds[2:], others[:, 2:]) - np.maximum(bounds[:2], others[:, :2])
            )
            inter = overlap.prod(axis=1)
            area, other_areas = size.prod(), other_sizes.prod(axis=1)
            iou = inter / (area + other_areas - inter)
            center_delta = np.abs((bounds[:2] + bounds[2:] - others[:, :2] - others[:, 2:]) / 2)
            same_center = np.all(center_delta <= np.minimum(size, other_sizes) * 0.35, axis=1)
            contained = inter / np.minimum(area, other_areas) >= 0.75
            similar_width = np.minimum(size[0], other_sizes[:, 0]) / np.maximum(size[0], other_sizes[:, 0]) >= 0.65
            same_column = center_delta[:, 0] <= np.minimum(size[0], other_sizes[:, 0]) * 0.25
            same_top = np.abs(bounds[1] - others[:, 1]) <= np.minimum(size[1], other_sizes[:, 1]) * 0.15
            # Дубль одного человека между масштабами (верхняя часть тела внутри полной рамки с тем же верхом головы).
            same_person_body = (
                (inter / np.minimum(area, other_areas) >= 0.85)
                & (np.minimum(size[0], other_sizes[:, 0]) / np.maximum(size[0], other_sizes[:, 0]) >= 0.75)
                & (center_delta[:, 0] <= np.minimum(size[0], other_sizes[:, 0]) * 0.20)
                & same_top
            )
            weaker_part = (
                (candidate[4] < 0.45) & (accepted_boxes[:, 4] - candidate[4] >= 0.10)
                & similar_width & same_column & contained
            )
            if crowded:
                # На большом увеличении YOLO иногда обводит отдельно голову и туловище.
                # Сравниваем верх рамок, чтобы не склеить сидящих друг за другом.
                coverage = inter / np.minimum(area, other_areas)
                aligned = (
                    (np.abs(bounds[1] - others[:, 1]) < np.maximum(size[1], other_sizes[:, 1]) * 0.34)
                    & (center_delta[:, 0] < np.maximum(size[0], other_sizes[:, 0]) * 0.45)
                )
                if np.any((iou > 0.4) | ((coverage > 0.65) & aligned) | ((coverage > 0.9) & (candidate[4] < 0.35))):
                    continue
            if np.any((iou > PERSON_IOU_THRESHOLD) | (same_center & contained) | same_person_body | weaker_part):
                continue
        accepted.append(candidate)
    return np.asarray(accepted).reshape(-1, 5)


def _crowded(boxes: np.ndarray) -> bool:
    areas = np.prod(boxes[:, 2:4] - boxes[:, :2], axis=1)
    return np.count_nonzero((areas <= CROWD_BOX_AREA) & (boxes[:, 4] >= 0.25)) >= CROWD_BOOST_MIN_PEOPLE


def _merge_crowd(*passes: np.ndarray) -> np.ndarray:
    """Сортировка общая для всех масштабов, слабый повтор не заменяет уверенную рамку."""
    boxes = np.concatenate(passes)
    if not len(boxes):
        return boxes
    areas = np.prod(boxes[:, 2:4] - boxes[:, :2], axis=1)
    # Единичные мелкие предметы на столе не должны добавляться при низком пороге.
    keep = (areas >= np.median(areas) * 0.13) | (boxes[:, 4] >= 0.35)
    return _merge_crop_boxes(np.empty((0, 5)), boxes[keep], crowded=True)


def _distant_region(boxes: np.ndarray, *, crowded: bool) -> np.ndarray | None:
    """Находим самую плотную полосу мелких фигур независимо от положения камеры."""
    if len(boxes) < 3:
        return None
    areas = np.prod(boxes[:, 2:4] - boxes[:, :2], axis=1)
    limit = min(np.quantile(areas, 0.35), 0.012) if crowded else 0.006
    small = boxes[areas <= limit]
    if len(small) < 3:
        return None
    width, height = np.median(small[:, 2:4] - small[:, :2], axis=0)
    centers = (small[:, 1] + small[:, 3]) / 2
    rows = np.abs(centers[:, None] - centers) < height * 1.15
    group = small[rows[rows.sum(axis=1).argmax()]]
    if len(group) < 3:
        return None
    pad = np.array([width * 1.8, height * 0.8])
    start = np.maximum(0, group[:, :2].min(axis=0) - pad)
    end = np.minimum(1, group[:, 2:4].max(axis=0) + pad)
    # Не увеличиваем почти весь кадр, если группы разбросаны.
    if (end - start).prod() > (0.36 if crowded else 0.25):
        return None
    return np.concatenate([start, end])


def _fit(frame: np.ndarray, edge: int = LIVE_MAX_EDGE) -> np.ndarray:
    """Уменьшает кадр по длинной стороне. Пропорции сохраняются."""
    h, w = frame.shape[:2]
    if max(h, w) <= edge:
        return frame
    scale = edge / max(h, w)
    size = (max(1, round(w * scale)), max(1, round(h * scale)))
    if cv2 is not None:
        return cv2.resize(frame, size, interpolation=cv2.INTER_AREA)
    return np.asarray(Image.fromarray(np.ascontiguousarray(frame)).resize(size, Image.Resampling.BILINEAR))


def frame_signature(frame: np.ndarray) -> np.ndarray:
    """Крошечная серая копия кадра для сравнения «изменилось ли что-то»."""
    small = frame[:: max(1, frame.shape[0] // 36), :: max(1, frame.shape[1] // 64)]
    return small.mean(axis=2, dtype=np.float32) if small.ndim == 3 else small.astype(np.float32)


def still_frame(previous: Optional[np.ndarray], current: np.ndarray) -> bool:
    return previous is not None and previous.shape == current.shape and float(
        np.abs(previous - current).mean()
    ) < STILL_FRAME_DIFF


def dense_scene(boxes: list[PersonBox]) -> bool:
    """Плотный зал: десять и больше мелких уверенных фигур. Тот же признак, что у проверки камеры в браузере."""
    return sum(1 for b in boxes if b.w * b.h <= CROWD_BOX_AREA and b.confidence >= 0.25) >= CROWD_BOOST_MIN_PEOPLE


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
        self._ort_input_hw: tuple[int | None, int | None] = (None, None)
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
                    if config.CV_ONNX_MAX_EDGE > 0:
                        # Не удерживаем буферы предыдущих размеров после обработки кадра.
                        sess_opts.enable_cpu_mem_arena = False
                    cores = os.cpu_count() or 2
                    sess_opts.intra_op_num_threads = min(8, cores, max(4, cores // 2))
                    sess = ort.InferenceSession(
                        str(ONNX_MODEL_PATH),
                        sess_options=sess_opts,
                        providers=["CPUExecutionProvider"],
                    )
                    inp = sess.get_inputs()[0]
                    height, width = inp.shape[2:4]
                    self._ort_session = sess
                    self._ort_input_name = inp.name
                    self._ort_input_hw = (
                        height if isinstance(height, int) else None,
                        width if isinstance(width, int) else None,
                    )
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
            # В OpenCV 5 детектор HOG убран из основного пакета.
            if cv2 is not None and hasattr(cv2, "HOGDescriptor") and CV_DETECTOR_MODE in ("auto", "hog", "yolo", "onnx"):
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

    def _onnx_pass(
        self, frame_rgb: np.ndarray, target: int, threshold: float, *, min_side: int = 0,
    ) -> np.ndarray:
        assert self._ort_session is not None and self._ort_input_name is not None
        if config.CV_ONNX_MAX_EDGE > 0:
            target = min(target, config.CV_ONNX_MAX_EDGE)
        boxed, padding, size = _letterbox_rgb(frame_rgb, target, self._ort_input_hw)
        blob = np.ascontiguousarray(boxed.transpose(2, 0, 1), dtype=np.float32)
        blob *= 1.0 / 255.0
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

        candidates = preds[preds[:, 4] >= threshold]
        valid = np.isfinite(candidates[:, :5]).all(axis=1)
        if min_side:
            valid &= (candidates[:, 2] >= min_side) & (candidates[:, 3] >= min_side)
        people = candidates[valid & (np.argmax(candidates[:, 4:], axis=1) == 0)]
        sel_boxes = people[:, :4]  # cx, cy, w, h
        sel_scores = people[:, 4]

        cx, cy, bw, bh = sel_boxes[:, 0], sel_boxes[:, 1], sel_boxes[:, 2], sel_boxes[:, 3]
        xyxy = np.stack([cx - bw / 2.0, cy - bh / 2.0, cx + bw / 2.0, cy + bh / 2.0], axis=1)

        coords = np.clip((xyxy - padding) / size, 0, 1)
        valid = np.all(coords[:, 2:] > coords[:, :2], axis=1)
        coords, scores = coords[valid], sel_scores[valid]
        keep = _nms_xyxy(coords, scores, PERSON_IOU_THRESHOLD)
        p_coords, p_scores = coords[keep], scores[keep]
        if len(p_coords) == 0:
            return np.empty((0, 5), dtype=np.float32)

        # Защита от ложных срабатываний на куртки/пуховики на стульях и рюкзаки
        # из того же выхода YOLO (без дополнительных проходов нейросети).
        d_cols = np.array([4 + cls_id for cls_id in DISTRACTOR_CLASS_IDS])
        d_max = preds[:, d_cols].max(axis=1)
        d_mask = np.isfinite(preds[:, :4]).all(axis=1) & (d_max >= 0.30)
        d_coords = np.empty((0, 4), dtype=np.float32)
        d_scores = np.empty((0,), dtype=np.float32)
        if np.any(d_mask):
            dc = preds[d_mask]
            ds = d_max[d_mask]
            dcx, dcy, dbw, dbh = dc[:, 0], dc[:, 1], dc[:, 2], dc[:, 3]
            dxyxy = np.stack([dcx - dbw / 2.0, dcy - dbh / 2.0, dcx + dbw / 2.0, dcy + dbh / 2.0], axis=1)
            dc_norm = np.clip((dxyxy - padding) / size, 0, 1)
            dv = np.all(dc_norm[:, 2:] > dc_norm[:, :2], axis=1)
            dc_norm, ds = dc_norm[dv], ds[dv]
            if len(dc_norm):
                d_keep = _nms_xyxy(dc_norm, ds, 0.55)
                d_coords, d_scores = dc_norm[d_keep], ds[d_keep]

        final_mask = np.ones(len(p_coords), dtype=bool)
        p_areas = np.prod(p_coords[:, 2:] - p_coords[:, :2], axis=1)
        crowded = _crowded(np.column_stack((p_coords, p_scores)))
        d_areas = np.prod(d_coords[:, 2:] - d_coords[:, :2], axis=1) if len(d_coords) else np.empty((0,))
        for i in range(len(p_coords)):
            sc = float(p_scores[i])
            area = float(p_areas[i])
            # Крупный силуэт на переднем плане (>= 16% кадра) с неуверенным скором — почти всегда куртка/стул.
            if area >= LARGE_FOREGROUND_AREA and sc < LARGE_FOREGROUND_MIN_CONF:
                final_mask[i] = False
                continue
            # Сомнительный человек (< 0.72), сильно пересекающийся со стулом/сумкой сопоставимой уверенности.
            if sc < DISTRACTOR_CONFLICT_MAX_PERSON_CONF and len(d_coords):
                ov = np.maximum(
                    0.0,
                    np.minimum(p_coords[i, 2:], d_coords[:, 2:]) - np.maximum(p_coords[i, :2], d_coords[:, :2]),
                )
                inter = ov.prod(axis=1)
                union = area + d_areas - inter
                iou = np.divide(inter, union, out=np.zeros_like(inter), where=union > 0.0)
                cover_p = inter / max(area, 1e-6)
                rival = (
                    (d_scores >= DISTRACTOR_MIN_CONF)
                    & ((sc - d_scores) < 0.30)
                    & ((iou >= 0.45) | (cover_p >= 0.55))
                )
                if crowded and area <= CROWD_BOX_AREA:
                    # За столом спинка часто перекрывает нижнюю часть сидящего.
                    # В плотном ряду отсеиваем лишь почти совпадающие рамки.
                    rival &= iou >= 0.75
                if np.any(rival):
                    final_mask[i] = False

        return np.column_stack((p_coords[final_mask], p_scores[final_mask]))

    def _crop_pass(
        self, frame: np.ndarray, rect: tuple[int, int, int, int], target: int, threshold: float,
    ) -> np.ndarray:
        """Возвращает только целые фигуры в координатах исходного кадра."""
        h, w = frame.shape[:2]
        x, y, right, bottom = rect
        if right <= x or bottom <= y:
            return np.empty((0, 5))
        # Ограничиваем затраты для почти квадратного фрагмента (~2.5 Мп).
        ratio = max(right - x, bottom - y) / min(right - x, bottom - y)
        target = min(target, int(np.sqrt(2_500_000 * ratio) // 32) * 32)
        boxes = self._onnx_pass(frame[y:bottom, x:right], target, threshold)
        inside = np.ones(len(boxes), dtype=bool)
        if x > 0:
            inside &= boxes[:, 0] > DETAIL_EDGE_MARGIN
        if y > 0:
            inside &= boxes[:, 1] > DETAIL_EDGE_MARGIN
        if right < w:
            inside &= boxes[:, 2] < 1 - DETAIL_EDGE_MARGIN
        if bottom < h:
            inside &= boxes[:, 3] < 1 - DETAIL_EDGE_MARGIN
        boxes = boxes[inside]
        boxes[:, :4] = (
            boxes[:, :4] * [right - x, bottom - y, right - x, bottom - y] + [x, y, x, y]
        ) / [w, h, w, h]
        return boxes

    def _overview_pass(self, frame: np.ndarray, target: int, threshold: float) -> tuple[np.ndarray, bool]:
        # Несколько фигур меньше 0.1% площади кадра могут все оказаться ниже
        # обычного порога. Слабые кандидаты только запускают проверку с увеличением.
        proposals = self._onnx_pass(frame, target, min(threshold, 0.10))
        accepted = proposals[proposals[:, 4] >= threshold]
        areas = np.prod(proposals[:, 2:4] - proposals[:, :2], axis=1)
        zoom = _crowded(accepted) or np.count_nonzero(areas <= 0.001) >= 4
        return accepted, zoom

    def _refine_crowd(self, frame: np.ndarray, first: np.ndarray, *, live: bool) -> np.ndarray:
        # Большой проход заменяет четыре почти равномасштабных фрагмента.
        target = LIVE_CROWD_SIZE if live else CROWD_SIZE
        detail = self._onnx_pass(frame, target, min(PERSON_CONF_THRESHOLD, CROWD_DETAIL_CONF))
        boxes = _merge_crowd(first, detail)
        if not live:
            region = _distant_region(boxes, crowded=True)
            if region is not None:
                h, w = frame.shape[:2]
                rect = tuple(np.rint(region * [w, h, w, h]).astype(int))
                row = self._crop_pass(frame, rect, CROWD_ROW_SIZE, 0.18)
                boxes = _merge_crowd(boxes, row)
        return boxes

    def _detect_onnx_live_rgb(self, frame_rgb: np.ndarray, *, crowded: bool = False) -> list[PersonBox]:
        """Один проход на обычном кадре, дополнительный зум только при необходимости."""
        h, w = frame_rgb.shape[:2]
        longest = max(h, w)
        live_conf = min(PERSON_CONF_THRESHOLD, LIVE_CONF)
        target = OVERVIEW_SIZE if longest <= OVERVIEW_SIZE else LIVE_FAST_SIZE
        if crowded:
            # Подсказка от предыдущего кадра экономит обзорный проход. Состав
            # зала проверяем заново, сервер не хранит снимки или историю камер.
            detections = self._onnx_pass(frame_rgb, LIVE_CROWD_SIZE, min(live_conf, CROWD_DETAIL_CONF))
            dense = _crowded(detections)
            if dense:
                detections = _merge_crowd(detections)
            else:
                detections = detections[detections[:, 4] >= live_conf]
        if not crowded or not len(detections):
            detections, dense = self._overview_pass(frame_rgb, target, live_conf)
            if dense:
                detections = self._refine_crowd(frame_rgb, detections, live=True)
        if len(detections) == 0 and longest >= OVERVIEW_SIZE:
            detections = self._onnx_pass(frame_rgb, CLOSEUP_RESCUE_SIZE, max(live_conf, 0.32))
        elif not dense:
            region = _distant_region(detections, crowded=False)
            if region is not None:
                rect = tuple(np.rint(region * [w, h, w, h]).astype(int))
                extra = self._crop_pass(frame_rgb, rect, 512, live_conf)
                areas = np.prod(extra[:, 2:4] - extra[:, :2], axis=1)
                detections = _merge_crop_boxes(detections, extra[areas <= DETAIL_MAX_BOX_AREA])

        if len(detections) and not dense:
            detections = _merge_crop_boxes(np.empty((0, 5)), detections)
            at_edge = np.any(detections[:, :2] < DETAIL_EDGE_MARGIN, axis=1) | np.any(
                detections[:, 2:4] > 1 - DETAIL_EDGE_MARGIN, axis=1
            )
            areas = np.prod(detections[:, 2:4] - detections[:, :2], axis=1)
            tiny_edge_noise = at_edge & (areas < 0.05) & (detections[:, 4] < 0.36)
            detections = detections[~tiny_edge_noise]

        return [
            PersonBox(x=x1, y=y1, w=x2 - x1, h=y2 - y1, confidence=score)
            for x1, y1, x2, y2, score in detections
        ]

    def _detect_onnx_rgb(self, frame_rgb: np.ndarray) -> list[PersonBox]:
        h, w = frame_rgb.shape[:2]
        longest = max(h, w)
        target = OVERVIEW_SIZE if longest < 640 else (960 if longest <= 960 else FRAME_SIZE)
        detections, zoom = self._overview_pass(frame_rgb, target, PERSON_CONF_THRESHOLD)

        if zoom:
            detections = self._refine_crowd(frame_rgb, detections, live=False)
        elif target > OVERVIEW_SIZE:
            crop_threshold = max(PERSON_CONF_THRESHOLD, 0.36)
            overview = self._onnx_pass(frame_rgb, OVERVIEW_SIZE, max(PERSON_CONF_THRESHOLD, 0.42))
            overview_area = np.prod(overview[:, 2:4] - overview[:, :2], axis=1)
            near = overview[overview_area > DETAIL_MAX_BOX_AREA]
            at_edge = np.any(detections[:, :2] < DETAIL_EDGE_MARGIN, axis=1) | np.any(
                detections[:, 2:4] > 1 - DETAIL_EDGE_MARGIN, axis=1
            )
            areas = np.prod(detections[:, 2:4] - detections[:, :2], axis=1)
            confident_near = detections[:, 4] >= max(PERSON_CONF_THRESHOLD, 0.70)
            mid_non_edge = (
                (areas > DETAIL_MAX_BOX_AREA)
                & (areas <= 0.14)
                & (~at_edge)
                & (detections[:, 4] >= 0.62)
            )
            credible_far = (areas <= DETAIL_MAX_BOX_AREA) & (~at_edge | (detections[:, 4] >= crop_threshold))
            detections = _merge_crop_boxes(near, detections[confident_near | mid_non_edge | credible_far])

            if longest >= 720 and min(h, w) >= 400:
                tile_h, tile_w = round(h * 0.62), round(w * 0.62)
                tiles = []
                for y in (0, h - tile_h):
                    for x in (0, w - tile_w):
                        rect = (x, y, x + tile_w, y + tile_h)
                        boxes = self._crop_pass(frame_rgb, rect, DETAIL_TILE_SIZE, crop_threshold)
                        areas = np.prod(boxes[:, 2:4] - boxes[:, :2], axis=1)
                        tiles.append(boxes[areas <= DETAIL_MAX_BOX_AREA])
                detections = _merge_crop_boxes(detections, np.concatenate(tiles))

        return [
            PersonBox(x=x1, y=y1, w=x2 - x1, h=y2 - y1, confidence=score)
            for x1, y1, x2, y2, score in detections
        ]

    def preview_camera_frame(
        self, data: bytes, *, live: bool = False, crowded: bool = False,
    ) -> CameraTestOut:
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
            boxes = self._detect_onnx_live_rgb(frame, crowded=crowded) if live else self._detect_onnx_rgb(frame)
            return CameraTestOut(count=len(boxes), detector=self._backend_name, boxes=boxes)
        count, backend = self.count_in_frame_rgb(frame, live=live)
        return CameraTestOut(count=count, detector=backend, boxes=[])

    def count_in_frame_rgb(self, frame_rgb: np.ndarray, *, live: bool = False) -> tuple[int, str]:
        """Возвращает (количество людей в RGB-кадре, имя детектора)."""
        self._ensure_init()
        if frame_rgb is None or frame_rgb.size == 0:
            raise ValueError("Пустой или повреждённый кадр изображения")

        if self._ort_session is not None:
            # Кадры камеры и видео: быстрый проход с увеличением дальних рядов. На тестовых сценах он так же точен,
            # как полный разбор фото, и в 3–4 раза быстрее (~0,3 с на кадр 1280×720 против ~1,1 с).
            return len(self._detect_onnx_live_rgb(_fit(frame_rgb))), self._backend_name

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

    def count_in_frame(self, frame_bgr: np.ndarray, *, live: bool = False) -> tuple[int, str]:
        """Совместимость с OpenCV BGR-кадрами (веб-камера / видео)."""
        if frame_bgr is None or frame_bgr.size == 0:
            raise ValueError("Пустой или повреждённый кадр изображения")
        return self.count_in_frame_rgb(np.ascontiguousarray(_fit(frame_bgr)[:, :, ::-1]), live=live)

    def count_live_bgr(self, frame_bgr: np.ndarray, *, crowded: bool = False) -> tuple[int, bool, str]:
        """Кадр потока камеры: (людей, плотный ли зал, детектор).
        Подсказка crowded из прошлого кадра экономит обзорный проход в плотном зале."""
        self._ensure_init()
        if frame_bgr is None or frame_bgr.size == 0:
            raise ValueError("Пустой или повреждённый кадр изображения")
        frame_rgb = np.ascontiguousarray(_fit(frame_bgr)[:, :, ::-1])
        if self._ort_session is not None:
            boxes = self._detect_onnx_live_rgb(frame_rgb, crowded=crowded)
            return len(boxes), dense_scene(boxes), self._backend_name
        count, backend = self.count_in_frame_rgb(frame_rgb)
        return count, False, backend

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

        self._ensure_init()
        if self._ort_session is not None:
            return len(self._detect_onnx_rgb(frame_rgb)), 1, self._backend_name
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
                # Кадры равномерно по всему ролику, а не только из начала.
                indices = sorted({int(total_frames * (i + 0.5) / max_samples) for i in range(max_samples)})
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

            # Медиана кадров: человек, на миг закрытый другим, не теряется, а прошедший мимо не добавляется.
            median_count = sorted(counts)[len(counts) // 2]
            return median_count, len(counts), backend
        finally:
            if cap is not None:
                cap.release()
            if tmp_path and os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass


CAMERA_SCHEMES = ("rtsp://", "rtsps://", "rtmp://", "http://", "https://")
TARGET_NAMES = {"hall": "зал", "queue": "очередь"}


class StreamConflict(ValueError):
    """Точку уже считает другая камера."""


def safe_label(source: int | str) -> str:
    """Адрес камеры для экрана и журнала без логина и пароля: rtsp://user:pass@host → rtsp://***@host."""
    if isinstance(source, int):
        return f"камера {source}"
    text = re.sub(r"//[^/@\s]+@", "//***@", str(source))
    if not text.lower().startswith(CAMERA_SCHEMES):
        text = Path(text).name
    return text if len(text) <= 60 else text[:57] + "…"


def parse_source(text: Optional[str], *, allow_files: bool = False) -> int | str:
    """«0» — камера, подключённая к серверу, «rtsp://…» — сетевая камера. Файл видео — только в тестовом режиме."""
    part = (text or "").strip()
    if not part:
        raise ValueError("Укажите номер камеры (например, 0) или адрес потока rtsp://…")
    if part.isdigit() and int(part) < 64:
        return int(part)
    if part.lower().startswith(CAMERA_SCHEMES) and not re.search(r"\s", part):
        return part
    if allow_files and Path(part).is_file():
        return part
    raise ValueError(
        f"«{safe_label(part)}» — не номер камеры и не адрес потока. Пример: 0 или rtsp://10.0.0.5/stream"
    )


class LiveFilter:
    """Медиана последних замеров: одиночный пропуск или ложная находка не меняют число.
    После перерыва в кадрах история начинается заново."""

    def __init__(self, size: int = config.LIVE_SMOOTHING_FRAMES, gap: float = config.CAMERA_FRAME_MAX_AGE_SEC):
        self._values: deque[int] = deque(maxlen=size)
        self._gap = gap
        self._last = -float("inf")

    def push(self, value: int, now: float) -> int:
        if now - self._last > self._gap:
            self._values.clear()
        self._last = now
        self._values.append(int(value))
        ordered = sorted(self._values)
        return ordered[len(ordered) // 2]


class CameraReader:
    """Читает поток в своём потоке и держит только последний кадр: счёт всегда идёт по свежему кадру,
    а не по кадрам, накопившимся в буфере RTSP за время разбора. При обрыве переподключается сам."""

    def __init__(self, source: int | str, stop: threading.Event):
        self.source = source
        self.label = safe_label(source)
        self.state = "connecting"
        self._stop = stop
        self._lock = threading.Lock()
        self._frame: Optional[np.ndarray] = None
        self._frame_at = 0.0
        self._cap = None
        self._file = isinstance(source, str) and not source.lower().startswith(CAMERA_SCHEMES)
        self._thread = threading.Thread(target=self._run, daemon=True, name=f"camera-{self.label}")

    def open(self):
        assert cv2 is not None
        if isinstance(self.source, int):
            cap = cv2.VideoCapture(self.source)
            if cap.isOpened():
                cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
                cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        elif self._file:
            cap = cv2.VideoCapture(self.source)
        else:
            # Без таймаута недоступная камера держит подключение 30 секунд.
            cap = cv2.VideoCapture(self.source, cv2.CAP_FFMPEG, [
                cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, 5000, cv2.CAP_PROP_READ_TIMEOUT_MSEC, 5000,
            ])
        if cap is not None and cap.isOpened():
            try:
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            except Exception:  # noqa: BLE001 — не все источники поддерживают размер буфера
                pass
            return cap
        if cap is not None:
            cap.release()
        return None

    def start(self, cap=None) -> None:
        self._cap = cap
        self._thread.start()

    def join(self, timeout: float) -> None:
        if self._thread.is_alive():
            self._thread.join(timeout)

    def latest(self, max_age: float) -> Optional[np.ndarray]:
        with self._lock:
            if self._frame is None or time.monotonic() - self._frame_at > max_age:
                return None
            return self._frame

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            cap, self._cap = self._cap or self.open(), None
            if cap is None:
                self.state = "no_signal"
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            backoff = 1.0
            pace = 0.0
            if self._file:
                fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
                pace = 1.0 / max(1.0, min(fps, 60.0))
            failures = 0
            try:
                while not self._stop.is_set():
                    ok, frame = cap.read()
                    if not ok or frame is None:
                        failures += 1
                        if self._file and failures == 1:
                            cap.set(cv2.CAP_PROP_POS_FRAMES, 0)   # видео в тестовом режиме идёт по кругу
                            continue
                        if failures >= 3:
                            break
                        self._stop.wait(0.2)
                        continue
                    failures = 0
                    with self._lock:
                        self._frame, self._frame_at = frame, time.monotonic()
                    self.state = "ok"
                    if pace:
                        self._stop.wait(pace)
            finally:
                cap.release()
            if not self._stop.is_set():
                self.state = "no_signal"
                logger.warning("Camera %s lost; reconnecting", self.label)
                self._stop.wait(1.0)


class _Worker:
    def __init__(self, mode: str, targets: tuple[str, ...], stop: threading.Event,
                 camera: Optional[CameraReader] = None):
        self.mode = mode
        self.targets = targets
        self.camera = camera
        self.stop = stop
        self.thread: Optional[threading.Thread] = None
        self.error: Optional[str] = None

    def alive(self) -> bool:
        return self.thread is not None and self.thread.is_alive()


class CameraStreamManager:
    """
    Фоновые источники загруженности по точкам питания:
    - mode='simulator': симулятор зала и очереди для демо (обновление каждые 3 сек);
    - mode='camera': камера зала и, если нужно, отдельная камера очереди у кассы. Кадры читаются непрерывно,
      людей считаем раз в секунду по самому свежему кадру, кадры не сохраняются;
    - камера устройства оператора: браузер присылает кадры, сервер сглаживает и записывает число.
    В историю для прогноза пишется один замер в минуту, на карточку — каждый.
    """

    def __init__(self, detector: PeopleDetector) -> None:
        self._detector = detector
        self._lock = threading.Lock()
        self._workers: dict[tuple[int, str], _Worker] = {}
        self._device_seen: dict[tuple[int, str], float] = {}
        self._filters: dict[tuple[int, str], LiveFilter] = {}
        self._written_at: dict[tuple[int, str], float] = {}
        self._logged_at: dict[int, float] = {}

    # ---------- состояние ----------

    def _alive_workers(self) -> dict[tuple[int, str], _Worker]:
        with self._lock:
            for key in [k for k, w in self._workers.items() if not w.alive()]:
                self._workers.pop(key, None)
            return dict(self._workers)

    def _device_keys(self) -> set[tuple[int, str]]:
        now = time.monotonic()
        with self._lock:
            return {k for k, seen in self._device_seen.items() if now - seen <= config.DEVICE_CAMERA_ACTIVE_SEC}

    def active_ids(self) -> set[int]:
        return {cid for cid, _ in self._alive_workers()} | {cid for cid, _ in self._device_keys()}

    def snapshot(self) -> dict[int, dict]:
        """Точка → состояние источников для карточки оператора: работает, подключается или нет сигнала."""
        rank = {"ok": 0, "connecting": 1, "no_signal": 2}
        result: dict[int, dict] = {}

        def merge(cid: int, mode: str, targets, state: str, message: Optional[str]) -> None:
            entry = result.setdefault(cid, {"state": "ok", "message": None, "targets": set(), "modes": set()})
            entry["targets"].update(targets)
            entry["modes"].add(mode)
            if rank[state] > rank[entry["state"]]:
                entry["state"] = state
            if message and rank[state] >= rank[entry["state"]]:
                entry["message"] = message

        for (cid, target), worker in self._alive_workers().items():
            if worker.mode == "simulator":
                merge(cid, "simulator", worker.targets, "ok", None)
                continue
            # Адрес камеры не показываем: список точек открыт всем, а в адресе бывает IP внутренней сети.
            where = "камеры зала" if target == "hall" else "камеры очереди"
            state = worker.camera.state if worker.camera else "no_signal"
            if state == "no_signal":
                merge(cid, "camera", worker.targets, "no_signal", f"Нет сигнала от {where}. Переподключаемся…")
            elif state == "connecting":
                merge(cid, "camera", worker.targets, "connecting", f"Подключаем {where.replace('камеры', 'камеру')}…")
            else:
                merge(cid, "camera", worker.targets, "ok", worker.error)
        for cid, target in self._device_keys():
            merge(cid, "device", (target,), "ok", None)
        for entry in result.values():
            entry["targets"] = sorted(entry["targets"])
            entry["modes"] = sorted(entry["modes"])
        return result

    # ---------- запись замеров ----------

    def _record(self, canteen_id: int, target: str, value: int, source: str, *, force: bool = False) -> Optional[dict]:
        """На карточку — не чаще раза в секунду, в историю прогноза — раз в минуту."""
        now = time.monotonic()
        key = (canteen_id, target)
        with self._lock:
            if not force and now - self._written_at.get(key, -float("inf")) < 0.9:
                return None
            self._written_at[key] = now
            log = target == "hall" and now - self._logged_at.get(canteen_id, -float("inf")) >= config.OCCUPANCY_LOG_INTERVAL_SEC
            if log:
                self._logged_at[canteen_id] = now
        return update_canteen_occupancy(canteen_id, value, source=source, record_log=log, target=target)

    # ---------- запуск и остановка ----------

    def start_stream(
        self,
        canteen_id: int,
        mode: str = "simulator",
        camera_source: Optional[str] = None,
        *,
        target: str = "hall",
        allow_files: bool = False,
    ) -> str:
        canteen = get_canteen(canteen_id)
        if not canteen:
            raise KeyError("Точка питания не найдена")

        if mode == "simulator":
            self.stop_stream(canteen_id)
            worker = _Worker("simulator", ("hall", "queue"), threading.Event())
            worker.thread = threading.Thread(target=self._run_simulator_loop, args=(canteen_id, worker.stop),
                                             daemon=True, name=f"sim-canteen-{canteen_id}")
            with self._lock:
                self._workers[(canteen_id, "hall")] = worker
            worker.thread.start()
            return "simulator"

        if cv2 is None:
            raise ValueError(
                "Для подключения камеры установите OpenCV: pip install opencv-python-headless "
                "(или загрузите фото / запустите режим симулятора)."
            )
        source = parse_source(camera_source, allow_files=allow_files)
        if (canteen_id, target) in self._device_keys():
            raise StreamConflict(
                "Эту точку сейчас считает камера устройства оператора. Закройте её окно и повторите."
            )
        stop = threading.Event()
        camera = CameraReader(source, stop)
        # Сразу проверяем, что камера открывается: ошибку в адресе оператор увидит в ответ на «Подключить».
        cap = camera.open()
        if cap is None:
            raise ValueError(
                f"Не удалось подключиться к источнику «{camera.label}». Проверьте номер или адрес камеры "
                "и что она не занята другой программой."
            )

        # Камера зала заменяет симулятор и прежнюю камеру зала, камера очереди работает рядом с камерой зала.
        self._stop_keys([key for key, w in self._alive_workers().items()
                         if key[0] == canteen_id and (key[1] == target or w.mode == "simulator")])
        worker = _Worker("camera", (target,), stop, camera)
        worker.thread = threading.Thread(target=self._run_camera_loop, args=(canteen_id, target, worker),
                                         daemon=True, name=f"cam-canteen-{canteen_id}-{target}")
        with self._lock:
            self._workers[(canteen_id, target)] = worker
            self._filters.pop((canteen_id, target), None)
        camera.start(cap)
        worker.thread.start()
        return "camera:" + camera.label

    def _stop_keys(self, keys: list[tuple[int, str]]) -> bool:
        with self._lock:
            workers = [self._workers.pop(key) for key in keys if key in self._workers]
        for worker in workers:
            worker.stop.set()
        for worker in workers:
            if worker.thread is not None:
                worker.thread.join(timeout=3.0)
            if worker.camera is not None:
                worker.camera.join(timeout=3.0)
        return bool(workers)

    def stop_stream(self, canteen_id: int, target: Optional[str] = None) -> bool:
        with self._lock:
            keys = [key for key in self._workers if key[0] == canteen_id and target in (None, key[1])]
            device = [key for key in self._device_seen if key[0] == canteen_id and target in (None, key[1])]
            for key in device:
                self._device_seen.pop(key, None)
        return self._stop_keys(keys) or bool(device)

    def stop_all(self) -> None:
        with self._lock:
            keys = list(self._workers)
        self._stop_keys(keys)

    # ---------- камера устройства оператора ----------

    def device_frame(self, canteen_id: int, target: str, data: bytes, *, crowded: bool = False) -> LiveFrameOut:
        """Кадр с камеры ноутбука или телефона оператора: рамки для экрана и сглаженное число в точку."""
        key = (canteen_id, target)
        workers = self._alive_workers()
        if key in workers or any(k[0] == canteen_id and w.mode == "simulator" for k, w in workers.items()):
            raise StreamConflict("Эту точку уже считает камера сервера или симулятор. Остановите их и повторите.")
        result = self._detector.preview_camera_frame(data, live=True, crowded=crowded)
        now = time.monotonic()
        with self._lock:
            self._device_seen[key] = now
            smoother = self._filters.setdefault(key, LiveFilter())
            value = smoother.push(result.count, now)
        updated = self._record(canteen_id, target, value, f"live_device_{result.detector}")
        if updated is None:
            updated = get_canteen(canteen_id)
        if updated is None:
            raise KeyError("Точка питания не найдена")
        return LiveFrameOut(
            **result.model_dump(), canteen_id=canteen_id, target=target, recorded=value,
            capacity=updated["capacity"], occupied=updated["occupied"], queue=updated["queue"],
        )

    # ---------- фоновые циклы ----------

    def _run_simulator_loop(self, canteen_id: int, stop_event: threading.Event) -> None:
        direction = random.choice([-1, 1])
        queue = 0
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
            # Очередь растёт, когда зал заполняется, и тает, когда пустеет.
            queue = max(0, min(int(cap * 0.2), queue + direction * random.randint(0, 2) + random.choice((-1, 0, 1))))
            self._record(canteen_id, "hall", next_val, "live_simulator", force=True)
            self._record(canteen_id, "queue", queue, "live_simulator", force=True)
            stop_event.wait(config.SIMULATOR_INTERVAL_SEC)

    def _run_camera_loop(self, canteen_id: int, target: str, worker: _Worker,
                         clock: Callable[[], float] = time.monotonic) -> None:
        assert worker.camera is not None
        smoother = LiveFilter()
        crowded = False
        # Подпись последнего разобранного кадра, его число и когда его считали.
        signature: Optional[np.ndarray] = None
        count, counted_at = 0, -float("inf")
        backend = self._detector.backend_name
        stop = worker.stop
        while not stop.is_set():
            started = clock()
            # Кадр старше 5 секунд — камера молчит: число не пишем, карточка устареет сама.
            frame = worker.camera.latest(config.CAMERA_FRAME_MAX_AGE_SEC)
            if frame is not None:
                try:
                    current = frame_signature(frame)
                    # В пустом или спокойном зале кадр почти не меняется: нейросеть не запускаем, экономим процессор.
                    if not (still_frame(signature, current) and started - counted_at < STILL_FRAME_MAX_REUSE_SEC):
                        count, crowded, backend = self._detector.count_live_bgr(frame, crowded=crowded)
                        signature, counted_at = current, started
                except Exception as exc:  # noqa: BLE001 — сбой одного кадра не останавливает поток
                    worker.error = "Не удалось обработать кадр, пробуем следующий."
                    logger.warning("Frame count error for canteen %s: %s", canteen_id, exc)
                else:
                    if stop.is_set():
                        break
                    worker.error = None
                    self._record(canteen_id, target, smoother.push(count, clock()), f"live_{backend}", force=True)
            stop.wait(max(0.05, config.STREAM_UPDATE_INTERVAL_SEC - (clock() - started)))


detector = PeopleDetector()
stream_manager = CameraStreamManager(detector)
