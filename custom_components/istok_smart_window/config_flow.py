"""Поток настройки «Умное окно Исток-Смарт»."""

from __future__ import annotations

import re
from typing import Any

import voluptuous as vol

from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import BluetoothServiceInfoBleak
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ADDRESS, CONF_NAME
from homeassistant.core import callback

from .ble_client import IstokWindowClient, IstokWindowError
from .const import (
    CONF_KEY,
    CONF_POLL_INTERVAL,
    DEFAULT_NAME,
    DEFAULT_POLL_INTERVAL,
    DOMAIN,
    LOCAL_NAME_PREFIX,
    MAX_POLL_INTERVAL,
    MIN_POLL_INTERVAL,
)

MODE_PAIR = "pair"
MODE_KEY = "key"
MANUAL = "__manual__"

_MAC_RE = re.compile(r"^([0-9A-F]{2}:){5}[0-9A-F]{2}$")
_KEY_RE = re.compile(r"^[0-9a-fA-F]{8}$")

MODE_LABELS = {
    MODE_PAIR: "Привязать по кнопке на приводе",
    MODE_KEY: "Ввести существующий ключ",
}


def _normalize_key(value: str) -> str | None:
    cleaned = value.replace(" ", "").replace(":", "").replace("-", "").strip()
    return cleaned.lower() if _KEY_RE.match(cleaned) else None


class IstokWindowConfigFlow(ConfigFlow, domain=DOMAIN):
    """Добавление привода через обнаружение Bluetooth или вручную."""

    VERSION = 1

    def __init__(self) -> None:
        self._address: str | None = None
        self._name: str = DEFAULT_NAME
        self._mode: str = MODE_PAIR

    def _discovered_windows(self) -> dict[str, str]:
        current = self._async_current_ids()
        found: dict[str, str] = {}
        for info in bluetooth.async_discovered_service_info(self.hass, connectable=True):
            name = info.name or ""
            if name.startswith(LOCAL_NAME_PREFIX) and info.address not in current:
                found[info.address] = f"{name} ({info.address})"
        return found

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfoBleak
    ) -> ConfigFlowResult:
        """Привод обнаружен по Bluetooth."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()
        self._address = discovery_info.address
        self.context["title_placeholders"] = {
            "name": discovery_info.name or discovery_info.address
        }
        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            self._name = user_input.get(CONF_NAME) or DEFAULT_NAME
            self._mode = user_input["mode"]
            if self._mode == MODE_KEY:
                return await self.async_step_key()
            return await self.async_step_pair()
        return self.async_show_form(
            step_id="bluetooth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
                    vol.Required("mode", default=MODE_PAIR): vol.In(MODE_LABELS),
                }
            ),
            description_placeholders={"address": self._address or ""},
        )

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ручное добавление."""
        errors: dict[str, str] = {}
        if user_input is not None:
            choice = user_input.get("device", MANUAL)
            if choice == MANUAL:
                address = (user_input.get(CONF_ADDRESS) or "").strip().upper()
                if not _MAC_RE.match(address):
                    errors[CONF_ADDRESS] = "invalid_address"
            else:
                address = choice
            if not errors:
                await self.async_set_unique_id(address, raise_on_progress=False)
                self._abort_if_unique_id_configured()
                self._address = address
                self._name = user_input.get(CONF_NAME) or DEFAULT_NAME
                self._mode = user_input["mode"]
                if self._mode == MODE_KEY:
                    return await self.async_step_key()
                return await self.async_step_pair()

        discovered = self._discovered_windows()
        options = dict(discovered)
        options[MANUAL] = "Ввести MAC-адрес вручную"
        default_device = next(iter(discovered), MANUAL)
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required("device", default=default_device): vol.In(options),
                    vol.Optional(CONF_ADDRESS, default=""): str,
                    vol.Optional(CONF_NAME, default=DEFAULT_NAME): str,
                    vol.Required("mode", default=MODE_PAIR): vol.In(MODE_LABELS),
                }
            ),
            errors=errors,
        )

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Привязка по кнопке на приводе."""
        errors: dict[str, str] = {}
        if user_input is not None:
            client = IstokWindowClient(self.hass, self._address or "")
            try:
                key = await client.pair()
            except IstokWindowError:
                errors["base"] = "pair_failed"
            except Exception:  # noqa: BLE001
                errors["base"] = "cannot_connect"
            else:
                return self._create(key.hex())
        return self.async_show_form(
            step_id="pair",
            data_schema=vol.Schema({}),
            errors=errors,
            description_placeholders={"address": self._address or ""},
        )

    async def async_step_key(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Ввод уже известного ключа."""
        errors: dict[str, str] = {}
        if user_input is not None:
            key = _normalize_key(user_input.get(CONF_KEY, ""))
            if key is None:
                errors[CONF_KEY] = "invalid_key"
            else:
                return self._create(key)
        return self.async_show_form(
            step_id="key",
            data_schema=vol.Schema({vol.Required(CONF_KEY): str}),
            errors=errors,
            description_placeholders={"address": self._address or ""},
        )

    def _create(self, key_hex: str) -> ConfigFlowResult:
        return self.async_create_entry(
            title=self._name,
            data={
                CONF_ADDRESS: self._address,
                CONF_NAME: self._name,
                CONF_KEY: key_hex,
            },
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return IstokWindowOptionsFlow()


class IstokWindowOptionsFlow(OptionsFlow):
    """Настройки опроса."""

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = int(
            self.config_entry.options.get(CONF_POLL_INTERVAL, DEFAULT_POLL_INTERVAL)
        )
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_POLL_INTERVAL, default=current): vol.All(
                        vol.Coerce(int),
                        vol.Range(min=MIN_POLL_INTERVAL, max=MAX_POLL_INTERVAL),
                    )
                }
            ),
        )
