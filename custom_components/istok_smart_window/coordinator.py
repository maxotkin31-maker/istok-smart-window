"""Координатор опроса привода «Умное окно»."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .ble_client import (
    BatteryInfo,
    IstokWindowClient,
    IstokWindowError,
    WindowStatus,
)
from .const import CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)


@dataclass
class IstokWindowData:
    """Последние известные данные привода."""

    status: WindowStatus | None = None
    battery: BatteryInfo | None = None
    temperature: float | None = None
    extra: dict = field(default_factory=dict)


class IstokWindowCoordinator(DataUpdateCoordinator[IstokWindowData]):
    """Опрашивает привод короткими BLE-сеансами."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: IstokWindowClient
    ) -> None:
        minutes = int(entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL))
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=timedelta(minutes=minutes),
        )
        self.client = client
        self.address = client.address
        client.set_progress_callback(self.async_apply_status)

    async def _async_update_data(self) -> IstokWindowData:
        previous = self.data or IstokWindowData()
        if self.client.movement_active:
            # Не мешаем текущему движению: оставляем последние известные данные.
            _LOGGER.debug("Опрос пропущен: выполняется команда движения")
            return previous
        try:
            status, battery, temperature = await self.client.read_all()
        except IstokWindowError as err:
            raise UpdateFailed(str(err)) from err
        except Exception as err:  # noqa: BLE001
            raise UpdateFailed(f"Ошибка связи с приводом: {err}") from err
        return IstokWindowData(
            status=status or previous.status,
            battery=battery or previous.battery,
            temperature=temperature if temperature is not None else previous.temperature,
        )

    def async_apply_status(self, status: WindowStatus | None) -> None:
        """Обновить состояние после команды движения без нового опроса."""
        if status is None:
            return
        current = self.data or IstokWindowData()
        if status.position is None and current.status is not None:
            status.position = current.status.position
        self.async_set_updated_data(
            IstokWindowData(
                status=status,
                battery=current.battery,
                temperature=current.temperature,
            )
        )
