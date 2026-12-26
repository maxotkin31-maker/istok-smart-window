"""Платформа button: калибровка и обновление статуса."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import IstokWindowConfigEntry
from .ble_client import IstokWindowError
from .const import DOMAIN
from .entity import IstokWindowEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IstokWindowConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator = entry.runtime_data
    async_add_entities(
        [IstokCalibrateButton(coordinator), IstokRefreshButton(coordinator)]
    )


class IstokCalibrateButton(IstokWindowEntity, ButtonEntity):
    """Калибровка крайних положений полным ходом."""

    _attr_translation_key = "calibrate"
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "calibrate")

    async def async_press(self) -> None:
        # Калибровка идёт в фоне; команда движения или «Стоп» её прервёт.
        self.coordinator.client.request_calibration()


class IstokRefreshButton(IstokWindowEntity, ButtonEntity):
    """Принудительный опрос состояния, заряда и температуры."""

    _attr_translation_key = "refresh"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "refresh")

    async def async_press(self) -> None:
        await self.coordinator.async_request_refresh()
