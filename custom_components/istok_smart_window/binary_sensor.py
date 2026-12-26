"""Платформа binary_sensor: зарядка аккумулятора."""

from __future__ import annotations

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import IstokWindowConfigEntry
from .entity import IstokWindowEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IstokWindowConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([IstokChargingSensor(entry.runtime_data)])


class IstokChargingSensor(IstokWindowEntity, BinarySensorEntity):
    _attr_translation_key = "charging"
    _attr_device_class = BinarySensorDeviceClass.BATTERY_CHARGING
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator) -> None:
        super().__init__(coordinator, "charging")

    @property
    def is_on(self) -> bool | None:
        data = self.coordinator.data
        return data.battery.charging if data and data.battery else None
