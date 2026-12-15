"""Реальное время залов и камер не зависит от тестовых часов предзаказа."""
from datetime import datetime

from preorder import clock


def moscow_now() -> datetime:
    return clock.real_now().astimezone(clock.MSK)


def moscow_now_iso() -> str:
    return moscow_now().isoformat(timespec="seconds")


def parse_moscow_time(value: str) -> datetime:
    """В старых базах SQLite время уже московское, но без смещения."""
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=clock.MSK)
    return moment.astimezone(clock.MSK)
