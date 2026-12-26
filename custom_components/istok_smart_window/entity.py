"""Базовая сущность интеграции «Умное окно Исток-Смарт»."""

from __future__ import annotations

from homeassistant.helpers.device_registry import CONNECTION_BLUETOOTH, DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, MANUFACTURER, MODEL
from .coordinator import IstokWindowCoordinator


class IstokWindowEntity(CoordinatorEntity[IstokWindowCoordinator]):
    """Общие атрибуты сущностей одного привода."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: IstokWindowCoordinator, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.address}_{key}"
        self._attr_device_info = DeviceInfo(
            connections={(CONNECTION_BLUETOOTH, coordinator.address)},
            identifiers={(DOMAIN, coordinator.address)},
            manufacturer=MANUFACTURER,
            model=MODEL,
        )
