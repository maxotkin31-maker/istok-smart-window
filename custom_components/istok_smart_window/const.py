"""Константы интеграции «Умное окно Исток-Смарт»."""

from __future__ import annotations

DOMAIN = "istok_smart_window"

CONF_KEY = "key"
CONF_POLL_INTERVAL = "poll_interval"

DEFAULT_NAME = "Умное окно"
DEFAULT_POLL_INTERVAL = 30  # минут
MIN_POLL_INTERVAL = 5  # минут
MAX_POLL_INTERVAL = 1440  # минут

LOCAL_NAME_PREFIX = "Window_"

MANUFACTURER = "Исток-Аудио (Исток-Смарт)"
MODEL = "Умное окно"
