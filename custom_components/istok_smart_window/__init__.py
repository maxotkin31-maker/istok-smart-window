"""Интеграция «Умное окно Исток-Смарт»."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_ADDRESS, Platform
from homeassistant.core import HomeAssistant

from .ble_client import IstokWindowClient
from .const import CONF_KEY, DOMAIN
from .coordinator import IstokWindowCoordinator

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.COVER,
    Platform.SENSOR,
]

type IstokWindowConfigEntry = ConfigEntry[IstokWindowCoordinator]


async def async_setup_entry(hass: HomeAssistant, entry: IstokWindowConfigEntry) -> bool:
    """Настроить запись интеграции."""
    address: str = entry.data[CONF_ADDRESS]
    key = bytes.fromhex(entry.data[CONF_KEY])
    client = IstokWindowClient(hass, address, key)
    coordinator = IstokWindowCoordinator(hass, entry, client)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_options_updated))
    return True


async def _async_options_updated(hass: HomeAssistant, entry: IstokWindowConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: IstokWindowConfigEntry) -> bool:
    """Выгрузить запись интеграции."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
