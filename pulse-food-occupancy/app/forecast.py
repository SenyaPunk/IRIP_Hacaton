from pathlib import Path
from typing import Optional

from app.config import MIN_FORECAST_SAMPLES
from app.database import get_conn
from app.models import ForecastHourPoint, ForecastOut, compute_status
from app.time_utils import moscow_now

DAY_NAMES = [
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
]


def build_forecast(
    canteen_id: int,
    day_of_week: Optional[int] = None,
    db_path: Optional[Path] = None,
) -> Optional[ForecastOut]:
    """
    Строит прогноз «Когда людно» (История 4):
    - агрегирует накопленную статистику по часам выбранного дня недели;
    - выделяет пиковый час и ближайшее «тихое» окно;
    - при недостатке данных (< MIN_FORECAST_SAMPLES) возвращает понятную заглушку.
    """
    now = moscow_now()
    if day_of_week is None:
        day_of_week = now.weekday()
    if day_of_week < 0 or day_of_week > 6:
        raise ValueError("day_of_week должен быть от 0 (Пн) до 6 (Вс)")

    with get_conn(db_path) as conn:
        canteen = conn.execute(
            "SELECT id, name, capacity FROM canteens WHERE id = ?",
            (canteen_id,),
        ).fetchone()
        if not canteen:
            return None

        total_samples = conn.execute(
            "SELECT COUNT(*) FROM occupancy_logs WHERE canteen_id = ? AND day_of_week = ?",
            (canteen_id, day_of_week),
        ).fetchone()[0]

        if total_samples < MIN_FORECAST_SAMPLES:
            return ForecastOut(
                canteen_id=canteen["id"],
                canteen_name=canteen["name"],
                day_of_week=day_of_week,
                day_name=DAY_NAMES[day_of_week],
                has_enough_data=False,
                total_samples=total_samples,
                min_required_samples=MIN_FORECAST_SAMPLES,
                message=(
                    f"Недостаточно данных для прогноза на {DAY_NAMES[day_of_week].lower()}: "
                    f"собрано {total_samples} из {MIN_FORECAST_SAMPLES} замеров. "
                    "График появится автоматически после накопления статистики."
                ),
                hours=[],
            )

        rows = conn.execute(
            """
            SELECT
                hour,
                AVG(occupied) AS avg_occupied,
                AVG(CAST(occupied AS REAL) / CASE WHEN capacity > 0 THEN capacity ELSE 1 END * 100.0) AS avg_pct,
                COUNT(*) AS samples
            FROM occupancy_logs
            WHERE canteen_id = ? AND day_of_week = ?
            GROUP BY hour
            ORDER BY hour
            """,
            (canteen_id, day_of_week),
        ).fetchall()

    cap = max(1, int(canteen["capacity"]))
    points: list[ForecastHourPoint] = []
    for r in rows:
        avg_occ = round(float(r["avg_occupied"]), 1)
        avg_pct = round(max(0.0, min(100.0, float(r["avg_pct"]))), 1)
        status, _, _ = compute_status(int(round(avg_occ)), cap)
        h = int(r["hour"])
        points.append(
            ForecastHourPoint(
                hour=h,
                label=f"{h:02d}:00",
                avg_occupied=avg_occ,
                avg_pct=avg_pct,
                samples=int(r["samples"]),
                status=status,
            )
        )

    peak_point = max(points, key=lambda p: p.avg_pct)
    peak_point.is_peak = True

    # Ближайшее «тихое» окно:
    # если выбран сегодняшний день — ищем среди оставшихся часов (>= текущего часа) самый тихий вариант (<50% или минимум);
    # для другого дня — самый тихий час среди дневных часов (10..17), иначе общий минимум.
    if day_of_week == now.weekday():
        upcoming = [p for p in points if p.hour >= now.hour]
        candidates = upcoming if upcoming else points
    else:
        daytime = [p for p in points if 10 <= p.hour <= 17]
        candidates = daytime if daytime else points

    free_candidates = [p for p in candidates if p.avg_pct < 50.0]
    quiet_point = free_candidates[0] if free_candidates else min(candidates, key=lambda p: p.avg_pct)
    quiet_point.is_quiet_recommended = True

    return ForecastOut(
        canteen_id=canteen["id"],
        canteen_name=canteen["name"],
        day_of_week=day_of_week,
        day_name=DAY_NAMES[day_of_week],
        has_enough_data=True,
        total_samples=total_samples,
        min_required_samples=MIN_FORECAST_SAMPLES,
        message=None,
        peak_hour=peak_point.hour,
        peak_label=peak_point.label,
        peak_pct=peak_point.avg_pct,
        quiet_hour=quiet_point.hour,
        quiet_label=quiet_point.label,
        quiet_pct=quiet_point.avg_pct,
        hours=points,
    )
