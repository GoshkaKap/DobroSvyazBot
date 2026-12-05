"""Настройки запуска. Общие правила вынесены в константы."""
import hashlib
import json
import os
import tomllib
from dataclasses import dataclass
from zoneinfo import ZoneInfo

from copy_text import secret_phrases

FORM_LIMITS = {"name": (2, 80), "alias": (2, 32), "description": (20, 500)}
PAIR_SECONDS = 48 * 3600
SKIP_SECONDS = 2 * 3600
TICK_SECONDS = 60


def normalize(value):
    return " ".join(value.casefold().replace("ё", "е").split())


@dataclass(frozen=True)
class Config:
    id: str
    zone: ZoneInfo
    phrases: tuple
    admins: frozenset
    version: str = "1"
    activity_hours: int = 72
    retry_hours: int = 72
    protected_meetings: int = 5
    match_interval_minutes: int = 60

    @property
    def bank_version(self):
        return hashlib.sha256(json.dumps(self.phrases, ensure_ascii=False).encode()).hexdigest()

    @classmethod
    def load(cls, path):
        with open(path, "rb") as file:
            data = tomllib.load(file)
        if data.pop("approved_for_launch", False) is not True:
            raise ValueError("Для запуска требуется approved_for_launch = true")
        # Настройки предыдущей версии можно использовать после обновления.
        for key in ("registration", "start", "end", "manual_admission", "classes"):
            data.pop(key, None)
        data["zone"] = ZoneInfo(data["zone"])
        data["admins"] = frozenset(int(value) for value in os.getenv("ADMIN_IDS", "").split(",") if value.strip())
        if not data["admins"] or min(data["admins"]) <= 0:
            raise ValueError("Укажите положительные Telegram ID в ADMIN_IDS")
        config = cls(phrases=secret_phrases(), **data)
        config.validate()
        return config

    def validate(self):
        if len(self.phrases) != 20 or len({normalize(p) for p in self.phrases}) != 20 or any(
            not p.strip() or len(p) > 80 or not p.isprintable() for p in self.phrases
        ):
            raise ValueError("Требуются 20 разных фраз длиной от 1 до 80 символов")
        if min(self.activity_hours, self.retry_hours, self.protected_meetings) < 0:
            raise ValueError("Периоды и порог штрафа должны быть неотрицательными")
        if type(self.match_interval_minutes) is not int or not 30 <= self.match_interval_minutes <= 120:
            raise ValueError("match_interval_minutes должен быть целым числом от 30 до 120")
