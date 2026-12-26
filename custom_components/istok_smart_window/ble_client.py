"""BLE-клиент привода «Умное окно» (Исток-Смарт).

Протокол открытый, без шифрования. Один GATT-сервис:
  сервис  d973f2e0-b19e-11e2-9e96-0800200c9a70
  notify  d973f2e1-b19e-11e2-9e96-0800200c9a70
  write   d973f2e2-b19e-11e2-9e96-0800200c9a70

Команды (первый байт 0x01 — запрос):
  01 21                      запрос привязки; привод мигает красно-синим,
                             после нажатия кнопки на приводе приходит
                             02 21 + 4 байта ключа устройства
  01 22 + key + ts(4, BE)    установка времени (локальное время)
  01 19 + key                запрос состояния -> 02 30/02 40/02 50 + позиция
  01 17                      заряд -> 02 17 + % + мВ(2) + флаг зарядки
  01 16                      температура -> 02 16 + десятые доли °C (2)
  01 30 + key + pos          вывести створку в позицию pos (0..100)
  01 40 + key + pos          то же (кнопка «Закрыть» сервисного экрана)
  01 50 + key                стоп

Ответы (первый байт 0x02):
  02 20                      отказ авторизации
  02 21 + key                ключ устройства
  02 30 + pos ...            открывается
  02 40 + pos ...            закрывается
  02 50 + pos ...            остановлено

Подключение выполняется через стек Bluetooth Home Assistant
(async_ble_device_from_address + bleak_retry_connector), поэтому
работают и локальные адаптеры, и ESPHome Bluetooth Proxy.
Соединение устанавливается только на время команды (on-demand).
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime
import logging
import time

from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.exc import BleakError
from bleak_retry_connector import BleakClientWithServiceCache, establish_connection

from homeassistant.components import bluetooth
from homeassistant.core import HomeAssistant

_LOGGER = logging.getLogger(__name__)

NOTIFY_UUID = "d973f2e1-b19e-11e2-9e96-0800200c9a70"
WRITE_UUID = "d973f2e2-b19e-11e2-9e96-0800200c9a70"

CMD_TEMPERATURE = 0x16
CMD_BATTERY = 0x17
CMD_STATE = 0x19
CMD_PAIR = 0x21
CMD_SET_TIME = 0x22
CMD_SET_POSITION = 0x30
CMD_STOP = 0x50

RSP_AUTH_FAIL = 0x20
RSP_AUTH_KEY = 0x21
RSP_OPENING = 0x30
RSP_CLOSING = 0x40
RSP_STOPPED = 0x50

STATE_STOPPED = "stopped"
STATE_OPENING = "opening"
STATE_CLOSING = "closing"

CONNECT_SETTLE = 1.5
PAIR_TIMEOUT = 45.0
RESPONSE_TIMEOUT = 6.0
MOVE_TIMEOUT = 90.0
POLL_WHILE_MOVING = 3.0
COALESCE_DELAY = 0.3
CALIBRATION_LEG_TIMEOUT = 120.0
# «Стоп» перед каждой командой положения: сколько ждать ответ «остановлено»
# и пауза на успокоение контроллера после остановки.
PRESTOP_TIMEOUT = 0.9
PRESTOP_SETTLE = 0.4
STALE_STOP_GRACE = 2.5


class IstokWindowError(Exception):
    """Ошибка обмена с приводом."""


class IstokWindowAuthError(IstokWindowError):
    """Привод отклонил ключ."""


class IstokWindowNotFound(IstokWindowError):
    """Привод не виден ни одному адаптеру/прокси Bluetooth."""


@dataclass
class WindowStatus:
    """Состояние привода."""

    position: int | None = None
    state: str | None = None
    target: int | None = None


@dataclass
class BatteryInfo:
    """Данные аккумулятора."""

    level: int | None = None
    voltage: float | None = None
    charging: bool | None = None


def _code(data: bytes) -> int | None:
    if len(data) >= 2 and data[0] == 0x02:
        return data[1]
    return None


def parse_state(data: bytes) -> WindowStatus | None:
    """Разобрать уведомление о состоянии/движении."""
    code = _code(data)
    if code not in (RSP_OPENING, RSP_CLOSING, RSP_STOPPED) or len(data) < 3:
        return None
    raw_pos = data[2]
    position = raw_pos if 0 <= raw_pos <= 100 else None
    state = {
        RSP_OPENING: STATE_OPENING,
        RSP_CLOSING: STATE_CLOSING,
        RSP_STOPPED: STATE_STOPPED,
    }[code]
    target = data[3] if len(data) >= 4 and data[3] <= 100 else None
    return WindowStatus(position=position, state=state, target=target)


def parse_battery(data: bytes) -> BatteryInfo | None:
    """Разобрать ответ на запрос заряда."""
    if _code(data) != CMD_BATTERY or len(data) < 3:
        return None
    info = BatteryInfo(level=data[2] if data[2] <= 100 else None)
    if len(data) >= 5:
        info.voltage = round(int.from_bytes(data[3:5], "big") / 1000, 3)
    if len(data) >= 6:
        info.charging = data[5] != 0
    return info


def parse_temperature(data: bytes) -> float | None:
    """Разобрать ответ на запрос температуры."""
    if _code(data) != CMD_TEMPERATURE or len(data) < 4:
        return None
    return int.from_bytes(data[2:4], "big") / 10


class _Session:
    """Один короткий BLE-сеанс."""

    def __init__(self, client: BleakClientWithServiceCache) -> None:
        self.client = client
        self.notifications: list[bytes] = []
        self.event = asyncio.Event()

    def _cb(self, _char: BleakGATTCharacteristic, data: bytearray) -> None:
        self.notifications.append(bytes(data))
        self.event.set()

    async def start(self) -> None:
        for attempt in (1, 2):
            try:
                await self.client.start_notify(NOTIFY_UUID, self._cb)
                return
            except BleakError as err:
                if attempt == 2:
                    raise
                _LOGGER.debug("Не удалось включить уведомления (%s), повтор", err)
                await asyncio.sleep(1.0)

    async def write(self, payload: bytes) -> None:
        await self.client.write_gatt_char(WRITE_UUID, payload, response=True)

    async def wait_for(
        self,
        predicate: Callable[[bytes], bool],
        timeout: float,
        start_index: int = 0,
    ) -> bytes | None:
        """Дождаться уведомления, удовлетворяющего условию."""
        deadline = time.monotonic() + timeout
        index = start_index
        while True:
            while index < len(self.notifications):
                data = self.notifications[index]
                index += 1
                if predicate(data):
                    return data
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not self.client.is_connected:
                return None
            self.event.clear()
            # между проверкой и clear могло прийти уведомление
            if index < len(self.notifications):
                continue
            try:
                await asyncio.wait_for(self.event.wait(), remaining)
            except asyncio.TimeoutError:
                return None


class IstokWindowClient:
    """Клиент одного привода."""

    def __init__(
        self, hass: HomeAssistant, address: str, key: bytes | None = None
    ) -> None:
        self.hass = hass
        self.address = address
        self.key = key
        self._lock = asyncio.Lock()
        # Управление движением: актуальна только последняя команда.
        self._move_seq = 0
        self._pending: tuple[int, str, int | None] | None = None
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._calibrating = False
        self._progress: Callable[[WindowStatus], None] | None = None

    # ---------- соединение ----------

    async def _open(self) -> _Session:
        last_err: Exception | None = None
        for attempt in (1, 2):
            ble_device = bluetooth.async_ble_device_from_address(
                self.hass, self.address, connectable=True
            )
            if ble_device is None:
                raise IstokWindowNotFound(
                    f"Привод {self.address} не найден среди устройств Bluetooth"
                )
            client: BleakClientWithServiceCache | None = None
            try:
                client = await establish_connection(
                    BleakClientWithServiceCache,
                    ble_device,
                    self.address,
                    ble_device_callback=lambda: bluetooth.async_ble_device_from_address(
                        self.hass, self.address, connectable=True
                    ),
                )
                await asyncio.sleep(CONNECT_SETTLE)
                session = _Session(client)
                await session.start()
                return session
            except Exception as err:  # noqa: BLE001
                last_err = err
                _LOGGER.debug(
                    "Подключение к %s не удалось (попытка %s): %s",
                    self.address,
                    attempt,
                    err,
                )
                if client is not None:
                    try:
                        await client.disconnect()
                    except Exception:  # noqa: BLE001
                        pass
                await asyncio.sleep(1.0)
        raise IstokWindowError(f"Не удалось подключиться к {self.address}: {last_err}")

    @staticmethod
    async def _close(session: _Session | None) -> None:
        if session is None:
            return
        client = session.client
        try:
            if client.is_connected:
                try:
                    await client.stop_notify(NOTIFY_UUID)
                except Exception:  # noqa: BLE001
                    pass
            await client.disconnect()
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Ошибка при отключении: %s", err)

    def _key(self) -> bytes:
        if not self.key or len(self.key) != 4:
            raise IstokWindowAuthError("Ключ устройства не задан")
        return self.key

    # ---------- команды ----------

    async def pair(self, timeout: float = PAIR_TIMEOUT) -> bytes:
        """Запросить привязку: отправить 01 21 один раз и ждать ключ."""
        async with self._lock:
            session = await self._open()
            try:
                await session.write(bytes([0x01, CMD_PAIR]))
                data = await session.wait_for(
                    lambda d: _code(d) == RSP_AUTH_KEY and len(d) >= 6, timeout
                )
                if data is None:
                    raise IstokWindowError(
                        "Ключ не получен: кнопка на приводе не была нажата вовремя"
                    )
                key = data[2:6]
                self.key = key
                # сразу выставим время привода
                try:
                    await session.write(self._time_payload(key))
                    await asyncio.sleep(0.5)
                except Exception as err:  # noqa: BLE001
                    _LOGGER.debug("Не удалось установить время после привязки: %s", err)
                return key
            finally:
                await self._close(session)

    @staticmethod
    def _time_payload(key: bytes) -> bytes:
        now = datetime.now().astimezone()
        offset = now.utcoffset()
        local = int(time.time()) + int(offset.total_seconds() if offset else 0)
        return bytes([0x01, CMD_SET_TIME]) + key + local.to_bytes(4, "big")

    async def set_time(self) -> None:
        """Установить время привода."""
        async with self._lock:
            session = await self._open()
            try:
                await session.write(self._time_payload(self._key()))
                await asyncio.sleep(1.0)
                if any(_code(d) == RSP_AUTH_FAIL for d in session.notifications):
                    raise IstokWindowAuthError("Привод отклонил ключ")
            finally:
                await self._close(session)

    async def _request_state(self, session: _Session) -> WindowStatus | None:
        start = len(session.notifications)
        await session.write(bytes([0x01, CMD_STATE]) + self._key())
        data = await session.wait_for(
            lambda d: parse_state(d) is not None
            or _code(d) == RSP_AUTH_FAIL,
            RESPONSE_TIMEOUT,
            start,
        )
        if data is None:
            return None
        if _code(data) == RSP_AUTH_FAIL:
            raise IstokWindowAuthError("Привод отклонил ключ")
        status = parse_state(data)
        # привод иногда дублирует ответ; если первый без позиции — возьмём следующий
        if status is not None and status.position is None:
            await asyncio.sleep(0.5)
            for d in session.notifications[start:]:
                s2 = parse_state(d)
                if s2 is not None and s2.position is not None:
                    return s2
        return status

    async def get_status(self) -> WindowStatus | None:
        """Прочитать текущее состояние и позицию."""
        async with self._lock:
            session = await self._open()
            try:
                return await self._request_state(session)
            finally:
                await self._close(session)

    async def read_all(
        self,
    ) -> tuple[WindowStatus | None, BatteryInfo | None, float | None]:
        """За один сеанс прочитать состояние, заряд и температуру."""
        async with self._lock:
            session = await self._open()
            try:
                status = await self._request_state(session)

                start = len(session.notifications)
                await session.write(bytes([0x01, CMD_BATTERY]))
                data = await session.wait_for(
                    lambda d: _code(d) == CMD_BATTERY, RESPONSE_TIMEOUT, start
                )
                battery = parse_battery(data) if data else None

                start = len(session.notifications)
                await session.write(bytes([0x01, CMD_TEMPERATURE]))
                data = await session.wait_for(
                    lambda d: _code(d) == CMD_TEMPERATURE, RESPONSE_TIMEOUT, start
                )
                temperature = parse_temperature(data) if data else None
                return status, battery, temperature
            finally:
                await self._close(session)

    async def get_battery(self) -> BatteryInfo | None:
        """Прочитать заряд аккумулятора."""
        async with self._lock:
            session = await self._open()
            try:
                start = len(session.notifications)
                await session.write(bytes([0x01, CMD_BATTERY]))
                data = await session.wait_for(
                    lambda d: _code(d) == CMD_BATTERY, RESPONSE_TIMEOUT, start
                )
                return parse_battery(data) if data else None
            finally:
                await self._close(session)

    async def get_temperature(self) -> float | None:
        """Прочитать температуру."""
        async with self._lock:
            session = await self._open()
            try:
                start = len(session.notifications)
                await session.write(bytes([0x01, CMD_TEMPERATURE]))
                data = await session.wait_for(
                    lambda d: _code(d) == CMD_TEMPERATURE, RESPONSE_TIMEOUT, start
                )
                return parse_temperature(data) if data else None
            finally:
                await self._close(session)

    async def _move_and_wait(
        self,
        payload_builder: Callable[[], bytes],
        timeout: float,
        progress: Callable[[WindowStatus], None] | None = None,
    ) -> WindowStatus | None:
        """Отправить команду движения и дождаться остановки.

        Привод сам закрывает BLE-соединение примерно через 30–40 секунд,
        а полный ход может длиться дольше. Поэтому при обрыве связи
        переподключаемся и опрашиваем состояние (01 19), пока привод
        не сообщит «остановлено».
        """
        session: _Session | None = await self._open()
        try:
            start = len(session.notifications)
            await session.write(payload_builder())
            deadline = time.monotonic() + timeout
            last: WindowStatus | None = None
            seen_motion = False
            while True:
                # разбор уведомлений текущего сеанса
                if session is not None:
                    for d in session.notifications[start:]:
                        if _code(d) == RSP_AUTH_FAIL:
                            raise IstokWindowAuthError("Привод отклонил ключ")
                        st = parse_state(d)
                        if st is None:
                            continue
                        if st.state in (STATE_OPENING, STATE_CLOSING):
                            seen_motion = True
                        last = st if st.position is not None or last is None else replace(
                            st, position=last.position
                        )
                        if progress:
                            progress(last)
                        if st.state == STATE_STOPPED:
                            # остановка после начала движения либо ответ «уже в позиции»
                            return last
                    start = len(session.notifications)

                if time.monotonic() >= deadline:
                    return last

                connected = session is not None and session.client.is_connected
                if connected:
                    session.event.clear()
                    try:
                        await asyncio.wait_for(session.event.wait(), POLL_WHILE_MOVING)
                    except asyncio.TimeoutError:
                        pass
                    # если давно нет уведомлений — подстрахуемся опросом
                    continue

                # связь оборвалась: переподключаемся и спрашиваем состояние
                await self._close(session)
                session = None
                await asyncio.sleep(1.0)
                try:
                    session = await self._open()
                except IstokWindowError as err:
                    _LOGGER.debug("Переподключение не удалось: %s", err)
                    await asyncio.sleep(2.0)
                    continue
                start = len(session.notifications)
                st = await self._request_state(session)
                start = len(session.notifications)
                if st is not None:
                    if st.state in (STATE_OPENING, STATE_CLOSING):
                        seen_motion = True
                    if st.position is None and last is not None:
                        st = replace(st, position=last.position)
                    last = st
                    if progress:
                        progress(last)
                    if st.state == STATE_STOPPED:
                        return last
        finally:
            await self._close(session)

    # ---------- движение: последняя команда побеждает ----------

    @property
    def movement_active(self) -> bool:
        """Идёт ли сейчас движение, калибровка или есть неотправленная команда."""
        return (
            self._pending is not None
            or self._calibrating
            or (self._worker is not None and not self._worker.done())
        )

    def set_progress_callback(
        self, progress: Callable[[WindowStatus], None] | None
    ) -> None:
        self._progress = progress

    def _report(self, status: WindowStatus | None) -> None:
        if status is not None and self._progress is not None:
            try:
                self._progress(status)
            except Exception:  # noqa: BLE001
                _LOGGER.debug("Ошибка обработчика состояния", exc_info=True)

    def _submit(self, kind: str, position: int | None) -> int:
        """Запомнить новую команду движения, сбросив предыдущую ожидающую."""
        self._move_seq += 1
        self._pending = (self._move_seq, kind, position)
        self._wake.set()
        if self._worker is None or self._worker.done():
            self._worker = self.hass.async_create_background_task(
                self._move_worker(), f"istok_smart_window_move_{self.address}"
            )
        return self._move_seq

    def request_position(self, position: int) -> int:
        """Запросить движение в позицию. Возвращается сразу, без ожидания хода."""
        position = max(0, min(100, int(position)))
        return self._submit("position", position)

    def request_stop(self) -> int:
        """Запросить остановку. Прерывает движение и калибровку."""
        return self._submit("stop", None)

    def request_calibration(self) -> int:
        """Запустить калибровку в фоне. Новая команда движения её прервёт."""
        return self._submit("calibrate", None)

    def _take_pending(self) -> tuple[int, str, int | None] | None:
        cmd = self._pending
        self._pending = None
        self._wake.clear()
        return cmd

    async def _ensure_session(self, session: _Session | None) -> _Session:
        if session is not None and session.client.is_connected:
            return session
        await self._close(session)
        return await self._open()

    def _scan(
        self, session: _Session, start: int, last: WindowStatus | None
    ) -> tuple[int, WindowStatus | None, bool, bool]:
        """Разобрать новые уведомления. Возвращает (индекс, состояние, остановлено, отказ)."""
        stopped = False
        auth_fail = False
        notes = session.notifications
        while start < len(notes):
            d = notes[start]
            start += 1
            if _code(d) == RSP_AUTH_FAIL:
                auth_fail = True
                continue
            st = parse_state(d)
            if st is None:
                continue
            if st.position is None and last is not None:
                st = replace(st, position=last.position)
            last = st
            self._report(st)
            if st.state == STATE_STOPPED:
                stopped = True
        return start, last, stopped, auth_fail

    async def _wait_event(self, session: _Session | None, timeout: float) -> None:
        """Ждать уведомление, новую команду или таймаут."""
        waiters = [asyncio.ensure_future(self._wake.wait())]
        if session is not None:
            session.event.clear()
            waiters.append(asyncio.ensure_future(session.event.wait()))
        try:
            await asyncio.wait(
                waiters, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for w in waiters:
                w.cancel()

    async def _stop_before_position(
        self, session: _Session
    ) -> tuple[_Session, WindowStatus | None, str | None]:
        """Отправить «Стоп» перед командой положения.

        Контроллер «Исток-Смарт» воспринимает новую команду положения,
        пришедшую во время хода, как «Стоп»: привод останавливается и
        дальше не едет. Поэтому перед каждой установкой позиции сначала
        отправляем «Стоп» (даже если привод уже стоит), ждём ответ
        «остановлено» (не дольше PRESTOP_TIMEOUT) и короткую паузу,
        чтобы ответ на «Стоп» не был принят за завершение новой команды.
        Возвращает (сеанс, последнее состояние, "superseded" | "auth_fail" | None).
        """
        last: WindowStatus | None = None
        start = len(session.notifications)
        await session.write(bytes([0x01, CMD_STOP]) + self._key())
        deadline = time.monotonic() + PRESTOP_TIMEOUT
        stopped = False
        while True:
            if self._pending is not None:
                return session, last, "superseded"
            notes = session.notifications
            while start < len(notes):
                d = notes[start]
                start += 1
                if _code(d) == RSP_AUTH_FAIL:
                    return session, last, "auth_fail"
                st = parse_state(d)
                if st is None:
                    continue
                if st.position is None and last is not None:
                    st = replace(st, position=last.position)
                last = st
                if st.state == STATE_STOPPED:
                    stopped = True
            if stopped or not session.client.is_connected:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            await self._wait_event(session, remaining)
        if stopped and last is not None:
            self._report(last)

        # Пауза на успокоение контроллера, прерываемая новой командой.
        if self._pending is None:
            try:
                await asyncio.wait_for(self._wake.wait(), PRESTOP_SETTLE)
            except asyncio.TimeoutError:
                pass
        if self._pending is not None:
            return session, last, "superseded"
        if not session.client.is_connected:
            session = await self._ensure_session(session)
            if self._pending is not None:
                return session, last, "superseded"
        return session, last, None

    async def _drive(
        self,
        session: _Session | None,
        payload: bytes,
        seq: int,
        timeout: float,
    ) -> tuple[_Session | None, WindowStatus | None, str]:
        """Отправить команду и следить за ходом до остановки или новой команды.

        Результат: "stopped" | "superseded" | "timeout" | "auth_fail".
        Если BLE-связь обрывается во время хода, переподключаемся и
        опрашиваем состояние (01 19), пока привод не остановится.
        """
        session = await self._ensure_session(session)
        # Пока шло подключение, могла прийти более новая команда.
        if self._pending is not None:
            return session, None, "superseded"
        prestopped = False
        if (
            len(payload) >= 2
            and payload[1] == CMD_SET_POSITION
            and not self._calibrating
        ):
            session, pre_last, pre = await self._stop_before_position(session)
            if pre is not None:
                return session, pre_last, pre
            prestopped = True
        # Все уведомления, пришедшие до этого момента (в том числе ответ
        # «остановлено» на предварительный «Стоп»), в разбор не попадают.
        start = len(session.notifications)
        await session.write(payload)
        deadline = time.monotonic() + timeout
        last: WindowStatus | None = None
        sent_at = time.monotonic()
        # После предварительного «Стоп» его запоздавший ответ «остановлено»
        # может прийти уже после отправки позиции. В первые
        # STALE_STOP_GRACE секунд «остановлено» не в целевой позиции
        # считаем устаревшим и не завершаем команду.
        guard_stale = prestopped
        target = (
            payload[6]
            if guard_stale and len(payload) >= 7
            else None
        )
        while True:
            if self._pending is not None:
                return session, last, "superseded"

            if session is not None and session.client.is_connected:
                start, last, stopped, auth_fail = self._scan(session, start, last)
                if auth_fail:
                    return session, last, "auth_fail"
                if (
                    stopped
                    and guard_stale
                    and time.monotonic() - sent_at < STALE_STOP_GRACE
                    and (
                        last is None
                        or last.position is None
                        or last.position != target
                    )
                ):
                    _LOGGER.debug(
                        "Привод %s: пропущено устаревшее «остановлено» после «Стоп»",
                        self.address,
                    )
                    stopped = False
                if stopped:
                    return session, last, "stopped"
                if self._pending is not None:
                    return session, last, "superseded"
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return session, last, "timeout"
                await self._wait_event(session, min(POLL_WHILE_MOVING, remaining))
                # Подстраховка: если привод долго молчит, спросим состояние.
                if (
                    self._pending is None
                    and session.client.is_connected
                    and len(session.notifications) == start
                    and time.monotonic() - sent_at > POLL_WHILE_MOVING
                ):
                    try:
                        st = await self._request_state(session)
                    except IstokWindowAuthError:
                        return session, last, "auth_fail"
                    start = len(session.notifications)
                    if st is not None:
                        if st.position is None and last is not None:
                            st = replace(st, position=last.position)
                        last = st
                        self._report(st)
                        if st.state == STATE_STOPPED and time.monotonic() - sent_at > 2.0:
                            return session, last, "stopped"
                continue

            # Связь оборвалась.
            if time.monotonic() >= deadline:
                return session, last, "timeout"
            await self._close(session)
            session = None
            await asyncio.sleep(1.0)
            if self._pending is not None:
                return session, last, "superseded"
            try:
                session = await self._open()
            except IstokWindowError as err:
                _LOGGER.debug("Переподключение не удалось: %s", err)
                await asyncio.sleep(2.0)
                continue
            if self._pending is not None:
                return session, last, "superseded"
            try:
                st = await self._request_state(session)
            except IstokWindowAuthError:
                return session, last, "auth_fail"
            start = len(session.notifications)
            if st is not None:
                if st.position is None and last is not None:
                    st = replace(st, position=last.position)
                last = st
                self._report(st)
                if st.state == STATE_STOPPED:
                    return session, last, "stopped"

    async def _run_calibration(
        self, session: _Session | None, seq: int
    ) -> _Session | None:
        """Калибровка: 100 % → 0 % → 100 % → 0 %, прерывается новой командой."""
        self._calibrating = True
        try:
            for target in (100, 0, 100, 0):
                if self._pending is not None:
                    return session
                payload = (
                    bytes([0x01, CMD_SET_POSITION]) + self._key() + bytes([target])
                )
                session, _last, outcome = await self._drive(
                    session, payload, seq, CALIBRATION_LEG_TIMEOUT
                )
                if outcome != "stopped":
                    if outcome == "auth_fail":
                        _LOGGER.warning("Калибровка: привод отклонил ключ")
                    return session
                # Пауза между шагами, прерываемая новой командой.
                self._wake.clear()
                if self._pending is None:
                    try:
                        await asyncio.wait_for(self._wake.wait(), 2.0)
                    except asyncio.TimeoutError:
                        pass
        finally:
            self._calibrating = False
        return session

    async def _move_worker(self) -> None:
        """Фоновый исполнитель: всегда выполняет только последнюю команду."""
        session: _Session | None = None
        try:
            async with self._lock:
                try:
                    while self._pending is not None:
                        cmd = self._take_pending()
                        if cmd is None:
                            break
                        seq, kind, position = cmd
                        # Небольшая пауза для склейки быстрых движений ползунка.
                        if kind == "position":
                            await asyncio.sleep(COALESCE_DELAY)
                            if self._pending is not None:
                                continue
                        try:
                            if kind == "calibrate":
                                session = await self._run_calibration(session, seq)
                                continue
                            if kind == "stop":
                                payload = bytes([0x01, CMD_STOP]) + self._key()
                            else:
                                payload = (
                                    bytes([0x01, CMD_SET_POSITION])
                                    + self._key()
                                    + bytes([int(position or 0)])
                                )
                            session, last, outcome = await self._drive(
                                session, payload, seq, MOVE_TIMEOUT
                            )
                            if outcome == "auth_fail":
                                _LOGGER.warning(
                                    "Привод %s отклонил ключ при выполнении команды",
                                    self.address,
                                )
                            elif outcome == "stopped":
                                self._report(last)
                        except IstokWindowError as err:
                            _LOGGER.warning(
                                "Команда движения для %s не выполнена: %s",
                                self.address,
                                err,
                            )
                            await self._close(session)
                            session = None
                        except Exception:  # noqa: BLE001
                            _LOGGER.exception(
                                "Неожиданная ошибка при выполнении команды движения"
                            )
                            await self._close(session)
                            session = None
                finally:
                    await self._close(session)
        finally:
            self._worker = None
            if self._pending is not None:
                self._worker = self.hass.async_create_background_task(
                    self._move_worker(), f"istok_smart_window_move_{self.address}"
                )
