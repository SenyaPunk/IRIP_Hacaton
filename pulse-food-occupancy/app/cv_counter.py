import io
import logging
import os
import random
import tempfile
import threading
from collections import deque
from statistics import median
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

    def _onnx_pass(
        self, frame_rgb: np.ndarray, target: int, threshold: float, *, min_side: int = 0,
    ) -> np.ndarray:
        assert self._ort_session is not None and self._ort_input_name is not None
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
        live_conf = min(PERSON_CONF_THRESHOLD, 0.25)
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
            if live:
                return len(self._detect_onnx_rgb(frame_rgb)), self._backend_name
            # На выборках из видео оператора уточняем только плотные сцены.
            target = 960 if max(frame_rgb.shape[:2]) >= 1000 else 640
            detections = self._onnx_pass(frame_rgb, target, PERSON_CONF_THRESHOLD, min_side=12)
            if _crowded(detections):
                detections = self._refine_crowd(frame_rgb, detections, live=True)
            return len(detections), self._backend_name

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
        frame_rgb = frame_bgr[:, :, ::-1]
        return self.count_in_frame_rgb(frame_rgb, live=live)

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
        recent_counts: deque[int] = deque(maxlen=3)
        try:
            if cap.isOpened():
                if isinstance(source, int):
                    cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
                    cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
                cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
            while not stop_event.is_set() and cap.isOpened():
                # Сбрасываем устаревшие кадры из буфера камеры, чтобы всегда считать по свежему кадру.
                if hasattr(cap, "grab"):
                    for _ in range(2):
                        if not cap.grab():
                            break
                ok, frame = cap.read()
                if not ok or frame is None:
                    recent_counts.clear()
                    stop_event.wait(STREAM_UPDATE_INTERVAL_SEC)
                    continue
                try:
                    count, backend = self._detector.count_in_frame(frame, live=True)
                    if stop_event.is_set():
                        break
                    if not recent_counts:
                        recent_counts.extend((count, count))
                    recent_counts.append(count)
                    update_canteen_occupancy(
                        canteen_id,
                        int(median(recent_counts)),
                        source=f"live_{backend}",
                        record_log=True,
                    )
                except Exception as exc:
                    recent_counts.clear()
                    logger.warning("Frame count error for canteen %s: %s", canteen_id, exc)
                stop_event.wait(STREAM_UPDATE_INTERVAL_SEC)
        finally:
            cap.release()


detector = PeopleDetector()
stream_manager = CameraStreamManager(detector)
