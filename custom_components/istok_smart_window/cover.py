"""Платформа cover: створка окна."""

from __future__ import annotations

from typing import Any

from homeassistant.components.cover import (
    CoverDeviceClass,
    CoverEntity,
    CoverEntityFeature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import IstokWindowConfigEntry
from .ble_client import (
    STATE_CLOSING,
    STATE_OPENING,
    STATE_STOPPED,
    WindowStatus,
)
from .coordinator import IstokWindowCoordinator
from .entity import IstokWindowEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: IstokWindowConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    async_add_entities([IstokWindowCover(entry.runtime_data)])


class IstokWindowCover(IstokWindowEntity, CoverEntity):
    """Створка «Умного окна»."""

    _attr_device_class = CoverDeviceClass.WINDOW
    _attr_name = None
    _attr_supported_features = (
        CoverEntityFeature.OPEN
        | CoverEntityFeature.CLOSE
        | CoverEntityFeature.STOP
        | CoverEntityFeature.SET_POSITION
    )

    def __init__(self, coordinator: IstokWindowCoordinator) -> None:
        super().__init__(coordinator, "cover")

    @property
    def _status(self) -> WindowStatus | None:
        return self.coordinator.data.status if self.coordinator.data else None

    @property
    def current_cover_position(self) -> int | None:
        status = self._status
        return status.position if status else None

    @property
    def is_closed(self) -> bool | None:
        pos = self.current_cover_position
        return None if pos is None else pos == 0

    @property
    def is_opening(self) -> bool:
        status = self._status
        return bool(status and status.state == STATE_OPENING)

    @property
    def is_closing(self) -> bool:
        status = self._status
        return bool(status and status.state == STATE_CLOSING)

    def _optimistic(self, target: int | None) -> None:
        """Сразу показать направление движения, не дожидаясь ответа привода."""
        current = self.current_cover_position
        if target is None:
            state = STATE_STOPPED
        elif current is None or target > current:
            state = STATE_OPENING
        elif target < current:
            state = STATE_CLOSING
        else:
            return
        self.coordinator.async_apply_status(
            WindowStatus(position=current, state=state, target=target)
        )

    async def _move(self, position: int) -> None:
        # Команда ставится в исполнение в фоне; новая команда отменяет предыдущую.
        self._optimistic(position)
        self.coordinator.client.request_position(position)

    async def async_open_cover(self, **kwargs: Any) -> None:
        await self._move(100)

    async def async_close_cover(self, **kwargs: Any) -> None:
        await self._move(0)

    async def async_set_cover_position(self, **kwargs: Any) -> None:
        await self._move(int(kwargs["position"]))

    async def async_stop_cover(self, **kwargs: Any) -> None:
        self.coordinator.client.request_stop()
