from pathlib import Path
from typing import Optional

from app import config
from app.database import get_conn
from app.models import ForecastHourPoint, ForecastOut, now_local, status_for_pct

DAY_NAMES = [
    "Понедельник",
    "Вторник",
    "Среда",
    "Четверг",
    "Пятница",
    "Суббота",
    "Воскресенье",
]

# Сначала усредняем каждый день отдельно, потом дни между собой: час, когда камера работала дольше,
# не перевешивает остальные. Отрезок — 15 минут, чтобы перемена не размазывалась по всему часу.
SLOTS_QUERY = """
    WITH per_day AS (
        SELECT substr(recorded_at, 1, 10) AS day,
               (hour * 60 + minute) / :slot AS slot,
               AVG(CAST(occupied AS REAL) * 100.0 / CASE WHEN capacity > 0 THEN capacity ELSE 1 END) AS pct,
               AVG(occupied) AS occupied,
               COUNT(*) AS samples
          FROM occupancy_logs
         WHERE canteen_id = :canteen AND day_of_week = :dow AND {sources}
         GROUP BY day, slot
    )
    SELECT slot, AVG(pct) AS avg_pct, AVG(occupied) AS avg_occupied, SUM(samples) AS samples
      FROM per_day
     GROUP BY slot
     ORDER BY slot
"""
REAL = "source != 'historical_seed'"
ANY = "1 = 1"


def _count(conn, canteen_id: int, dow: int, sources: str) -> tuple[int, int]:
    row = conn.execute(
        f"SELECT COUNT(*), COUNT(DISTINCT substr(recorded_at, 1, 10)) FROM occupancy_logs "
        f"WHERE canteen_id = ? AND day_of_week = ? AND {sources}",
        (canteen_id, dow),
    ).fetchone()
    return int(row[0]), int(row[1])


def build_forecast(
    canteen_id: int,
    day_of_week: int,
    db_path: Optional[Path] = None,
) -> Optional[ForecastOut]:
    """
    Строит прогноз «Когда людно» (История 4):
    - средняя загрузка выбранного дня недели по 15-минутным отрезкам;
    - пиковый отрезок и ближайшее «тихое» окно;
    - если настоящих замеров достаточно, придуманная демо-история не используется;
    - при недостатке данных (< MIN_FORECAST_SAMPLES) возвращает понятную заглушку.
    """
    if day_of_week < 0 or day_of_week > 6:
        raise ValueError("day_of_week должен быть от 0 (Пн) до 6 (Вс)")
    slot = config.FORECAST_SLOT_MINUTES

    with get_conn(db_path) as conn:
        canteen = conn.execute(
            "SELECT id, name, capacity FROM canteens WHERE id = ?",
            (canteen_id,),
        ).fetchone()
        if not canteen:
            return None

        sources = REAL
        total_samples, days = _count(conn, canteen_id, day_of_week, REAL)
        demo = False
        if total_samples < config.MIN_FORECAST_SAMPLES and config.DEMO_HISTORY:
            with_demo, demo_days = _count(conn, canteen_id, day_of_week, ANY)
            if with_demo > total_samples:
                sources, total_samples, days, demo = ANY, with_demo, demo_days, True

        if total_samples < config.MIN_FORECAST_SAMPLES:
            return ForecastOut(
                canteen_id=canteen["id"],
                canteen_name=canteen["name"],
                day_of_week=day_of_week,
                day_name=DAY_NAMES[day_of_week],
                has_enough_data=False,
                total_samples=total_samples,
                min_required_samples=config.MIN_FORECAST_SAMPLES,
                slot_minutes=slot,
                message=(
                    f"Недостаточно данных для прогноза на {DAY_NAMES[day_of_week].lower()}: "
                    f"собрано {total_samples} из {config.MIN_FORECAST_SAMPLES} замеров. "
                    "График появится автоматически после накопления статистики."
                ),
                hours=[],
            )

        rows = conn.execute(
            SLOTS_QUERY.format(sources=sources),
            {"slot": slot, "canteen": canteen_id, "dow": day_of_week},
        ).fetchall()

    points: list[ForecastHourPoint] = []
    for r in rows:
        start = int(r["slot"]) * slot
        avg_pct = round(max(0.0, min(100.0, float(r["avg_pct"]))), 1)
        points.append(
            ForecastHourPoint(
                hour=start // 60,
                minute=start % 60,
                label=f"{start // 60:02d}:{start % 60:02d}",
                avg_occupied=round(float(r["avg_occupied"]), 1),
                avg_pct=avg_pct,
                samples=int(r["samples"]),
                status=status_for_pct(avg_pct)[0],
            )
        )

    peak_point = max(points, key=lambda p: p.avg_pct)
    peak_point.is_peak = True

    # Ближайшее «тихое» окно: сегодня — среди оставшихся отрезков, в другой день — среди дневных 10:00–17:59.
    now = now_local()
    today = day_of_week == now.weekday()
    if today:
        current = now.hour * 60 + now.minute
        # На графике сохраняем весь день, но советуем только ещё доступное время начала.
        candidates = [p for p in points if p.hour * 60 + p.minute >= current]
    else:
        daytime = [p for p in points if 10 <= p.hour <= 17]
        candidates = daytime if daytime else points

    candidates = [p for p in candidates if not p.is_peak]
    quiet_point = next((p for p in candidates if p.avg_pct < config.MODERATE_THRESHOLD_PCT), None)
    if quiet_point is None:
        quiet_point = min(candidates, key=lambda p: p.avg_pct, default=None)
    if quiet_point is not None:
        quiet_point.is_quiet_recommended = True

    return ForecastOut(
        canteen_id=canteen["id"],
        canteen_name=canteen["name"],
        day_of_week=day_of_week,
        day_name=DAY_NAMES[day_of_week],
        has_enough_data=True,
        total_samples=total_samples,
        min_required_samples=config.MIN_FORECAST_SAMPLES,
        message="На сегодня тихих интервалов больше нет." if today and quiet_point is None else None,
        peak_hour=peak_point.hour,
        peak_label=peak_point.label,
        peak_pct=peak_point.avg_pct,
        quiet_hour=quiet_point.hour if quiet_point else None,
        quiet_label=quiet_point.label if quiet_point else None,
        quiet_pct=quiet_point.avg_pct if quiet_point else None,
        slot_minutes=slot,
        days_observed=days,
        demo_data=demo,
        hours=points,
    )
