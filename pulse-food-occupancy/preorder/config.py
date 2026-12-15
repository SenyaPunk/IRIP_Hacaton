"""Настройки из переменных окружения (infra/.env) через pydantic-settings."""

from functools import lru_cache

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

MIN_SECRET_LENGTH = 32


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    database_url: str
    app_tz: str = "Europe/Moscow"
    demo_mode: bool = False                 # демо-маршруты и документация API — только при DEMO_MODE=true
    payment_provider: str = "simulator"
    simulator_auto_refunds: bool = False
    jwt_secret: str
    jwt_ttl_hours: int = 12                 # срок токена входа; считается по настоящим часам, не по часам демо
    code_secret: str                        # HMAC 6-значных кодов и шифрование сохранённых ответов
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = ""
    # адреса подписок push — только серверы уведомлений браузеров (список pushpad/known-push-services):
    # иначе воркер отправлял бы запросы на адрес, который прислал студент (SSRF). «*.» — любой поддомен
    push_service_hosts: str = ("fcm.googleapis.com,android.googleapis.com,jmt17.google.com,"
                               "updates.push.services.mozilla.com,*.notify.windows.com,*.push.apple.com")
    occupancy_api_keys: str = ""             # «модуль:ключ» через запятую: cameras:dev-camera-key (раздел 13)
    queue_high: int = 10                    # очередь у кассы больше 10 человек — лимит дорожки на 1 минуту меньше
    queue_low: int = 6                      # меньше 6 — обычный лимит; разные пороги не дают лимиту прыгать

    @model_validator(mode="after")
    def strong_secrets_outside_demo(self) -> "Settings":
        """Без DEMO_MODE (пилот) сервер не стартует со слабыми секретами: по JWT_SECRET можно подделать вход."""
        if not self.demo_mode:
            for name in ("jwt_secret", "code_secret"):
                if len(getattr(self, name)) < MIN_SECRET_LENGTH:
                    raise ValueError(f"{name.upper()} должен быть не короче {MIN_SECRET_LENGTH} символов")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
