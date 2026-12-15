"""Оплата у провайдера: интерфейс (provider.py), симулятор банка (simulator.py) и выбор провайдера."""

from sqlalchemy import Engine

from preorder.config import Settings
from preorder.payments.provider import PaymentProvider
from preorder.payments.simulator import SimulatorProvider


def make_provider(settings: Settings, engine: Engine) -> PaymentProvider:
    """В MVP — только симулятор; ЮKassa подключается на этапе «Пилот» тем же интерфейсом."""
    if settings.payment_provider != "simulator":
        raise ValueError("PAYMENT_PROVIDER: в MVP есть только simulator, ЮKassa - этап «Пилот»")
    return SimulatorProvider(engine, auto_refunds=settings.demo_mode and settings.simulator_auto_refunds)
