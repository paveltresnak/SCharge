"""Spojení s displejem (BLE most) přes vestavěnou integraci MQTT.

Odebírá témata displeje (kontrakt `docs/mqtt.md` v repu displeje), skládá z nich
stav wallboxu (`MqttState`), hlídá dostupnost, posílá příkazy a páruje je
s výsledky z `last_cmd`. Navíc vynucuje `release/set` podle režimu připojení:
select „Připojení wallboxu“ v SCharge je jediný zdroj pravdy (Wi-Fi a Vypnuto
→ displej pustí BLE = `ON`, BLE most → `OFF`).

MQTT je volitelné: modul `homeassistant.components.mqtt` se importuje jen
v `_mqtt_api` a bez nastavené integrace MQTT se nic neodebírá ani neposílá.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Callable

from homeassistant.core import callback

from .const import BLE_CMD_TIMEOUT, BLE_STALE
from .mqtt_map import MqttState, parse_json

_LOGGER = logging.getLogger(__name__)

QOS = 1
_COMMANDS = ("charging", "current", "lock", "pnc", "loadbalance")
_ON_OFF = ("charging", "lock", "pnc")
_TOPICS = ("status", "release/state", "wallbox/avail", "wallbox/c1",
           "wallbox/c2", "wallbox/dev", "wallbox/last_cmd")


def _mqtt_api(hass):
    """Modul MQTT integrace HA, nebo None (integrace není nastavená / chybí)."""
    try:
        if not hass.config_entries.async_entries("mqtt"):
            return None
        from homeassistant.components import mqtt
    except Exception:          # noqa: BLE001 — bez MQTT prostě není BLE most
        return None
    return mqtt


def _text(payload) -> str | None:
    if isinstance(payload, (bytes, bytearray)):
        try:
            return payload.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return payload if isinstance(payload, str) else None


def _as_int(val) -> int | None:
    """Hodnota z last_cmd jako int (ON/OFF → 1/0); jinak None."""
    if isinstance(val, bool):
        return int(val)
    if isinstance(val, int):
        return val
    if isinstance(val, str):
        if val in ("ON", "OFF"):
            return 1 if val == "ON" else 0
        try:
            return int(val)
        except ValueError:
            return None
    return None


class MqttLink:
    """Odběr témat displeje, dostupnost, příkazy a vynucení `release`."""

    def __init__(self, hass, prefix: str, on_change: Callable[[], None]) -> None:
        self.hass = hass
        self.prefix = prefix
        self.state = MqttState()
        self.started = False
        # time.time() poslední ŽIVÉ (ne retained) zprávy na status/avail/c1/c2/dev.
        # Periodický avail a dev (á 60 s) drží čerstvost i bez auta.
        self.last_rx: float | None = None
        self._on_change = on_change
        self._api = None
        self._unsubs: list[Callable[[], None]] = []
        self._status: str | None = None
        self._avail: str | None = None
        self._has_data = False                 # přišlo od startu c1/c2/dev?
        self._last_online = False
        self._lock = asyncio.Lock()
        self._pending: tuple | None = None     # (cmd, connector, value, future)
        self._release_target: bool | None = None
        self._cfg_payload: str | None = None    # nastavení displeje (retained <prefix>/cfg)
        self._tasks: set[asyncio.Task] = set()

    # ─── Životní cyklus ───────────────────────────────────────────────────

    async def start(self) -> bool:
        """Odebírat témata displeje. False = MQTT není (bez vedlejších účinků)."""
        if self.started:
            return True
        api = _mqtt_api(self.hass)
        if api is None:
            return False
        unsubs: list[Callable[[], None]] = []
        try:
            if not await api.async_wait_for_mqtt_client(self.hass):
                return False
            for t in _TOPICS:
                unsubs.append(await api.async_subscribe(
                    self.hass, f"{self.prefix}/{t}", self._on_message, QOS))
        except Exception:      # noqa: BLE001
            _LOGGER.exception("MQTT: odběr témat displeje (%s/…) selhal", self.prefix)
            for u in unsubs:
                u()
            return False
        self._api = api
        self._unsubs = unsubs
        self.started = True
        _LOGGER.info("MQTT: odebírám témata displeje %s/…", self.prefix)
        if self._release_target is not None:
            await self._publish_release()
        if self._cfg_payload is not None:
            await self._publish_cfg()
        return True

    def stop(self) -> None:
        """Zrušit odběry a zapomenout stav; čekající příkaz skončí jako offline."""
        for u in self._unsubs:
            try:
                u()
            except Exception:  # noqa: BLE001
                _LOGGER.debug("MQTT: odhlášení odběru selhalo", exc_info=True)
        self._unsubs = []
        self.started = False
        self.state.clear()
        self._status = self._avail = None
        self.last_rx = None
        self._has_data = False
        self._last_online = False
        if self._pending is not None and not self._pending[3].done():
            self._pending[3].set_result("offline")

    def clear_data(self) -> None:
        """Zahodit data wallboxu (odběr, status a avail zůstávají).

        Při návratu do režimu BLE: data z minulé BLE session by jinak s čerstvým
        periodickým `avail` vypadala jako aktuální.
        """
        self.state.clear()
        self._has_data = False
        self._last_online = False

    # ─── Dostupnost ───────────────────────────────────────────────────────

    @property
    def online(self) -> bool:
        """Displej online, wallbox online, od startu přišla data a nejsou stará."""
        return (self._status == "online" and self._avail == "online"
                and self._has_data and self.last_rx is not None
                and time.time() - self.last_rx < BLE_STALE)

    def refresh(self) -> None:
        """Přepočítat `online` (stárnutí dat); při změně zavolat on_change."""
        now = self.online
        if now != self._last_online:
            self._last_online = now
            if not now and self.last_rx is not None:
                _LOGGER.warning("BLE most: od displeje nic %.0f s → nedostupné",
                                time.time() - self.last_rx)
            self._on_change()

    def _changed(self) -> None:
        self._last_online = self.online
        self._on_change()

    # ─── Příjem ───────────────────────────────────────────────────────────

    @callback
    def _on_message(self, msg) -> None:
        topic = msg.topic
        if not topic.startswith(self.prefix + "/"):
            return
        key = topic[len(self.prefix) + 1:]
        retained = bool(getattr(msg, "retain", False))
        payload = _text(msg.payload)

        if key == "status":
            prev, self._status = self._status, payload
            if not retained:
                self.last_rx = time.time()
            # Displej se (znovu) připojil k brokeru → vynutit release. Retained
            # `online` hned po odběru ne: to už poslal start().
            if (payload == "online" and prev != "online"
                    and not (prev is None and retained)):
                self._schedule_release("displej je online")
            self._changed()
        elif key == "release/state":
            target = self._release_target
            if target is not None and payload in ("ON", "OFF") and (payload == "ON") != target:
                self._schedule_release(f"release/state={payload} nesouhlasí s režimem")
        elif key == "wallbox/avail":
            self._avail = payload
            if not retained:
                self.last_rx = time.time()
            self._changed()
        elif key in ("wallbox/c1", "wallbox/c2", "wallbox/dev"):
            if retained:
                return                 # starý stav z brokeru, ne živá data
            data = parse_json(payload)
            if data is None:
                _LOGGER.debug("MQTT: %s není JSON objekt, ignoruji", topic)
                return
            if key == "wallbox/dev":
                self.state.set_device(data)
            else:
                self.state.set_connector(int(key[-1]), data)
            self._has_data = True
            self.last_rx = time.time()
            self._changed()
        elif key == "wallbox/last_cmd":
            if retained:
                return
            data = parse_json(payload)
            if data is not None:
                self._match_result(data)

    def _match_result(self, data: dict) -> None:
        """Potvrdit čekající příkaz jen shodným last_cmd (cmd, konektor, hodnota)."""
        if self._pending is None:
            return
        cmd, connector, value, fut = self._pending
        if fut.done() or data.get("cmd") != cmd:
            return
        if cmd != "loadbalance" and _as_int(data.get("c")) != connector:
            return
        if _as_int(data.get("value")) != value:
            return
        res = data.get("res")
        fut.set_result(res if isinstance(res, str) else "?")

    # ─── Příkazy ──────────────────────────────────────────────────────────

    async def command(self, cmd: str, connector: int, value: int) -> str:
        """Poslat příkaz displeji; vrací `res` z last_cmd, `timeout` nebo `offline`."""
        if cmd not in _COMMANDS:
            raise ValueError(f"neznámý příkaz {cmd!r}")
        if not self.started or self._api is None:
            return "offline"
        if cmd == "loadbalance":
            topic, connector = f"{self.prefix}/wallbox/loadbalance/set", 0
        else:
            topic = f"{self.prefix}/wallbox/c{connector}/{cmd}/set"
        value = int(value)
        payload = ("ON" if value else "OFF") if cmd in _ON_OFF else str(value)
        async with self._lock:
            fut = asyncio.get_running_loop().create_future()
            self._pending = (cmd, connector, value, fut)
            try:
                await self._api.async_publish(self.hass, topic, payload, QOS, False)
                return await asyncio.wait_for(fut, BLE_CMD_TIMEOUT)
            except asyncio.TimeoutError:
                _LOGGER.warning("BLE most: na %s=%s nepřišel last_cmd do %.0f s",
                                topic, payload, BLE_CMD_TIMEOUT)
                return "timeout"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("BLE most: publikace %s selhala", topic)
                return "offline"
            finally:
                self._pending = None

    # ─── Vynucení release podle režimu ────────────────────────────────────

    async def set_release_target(self, on: bool) -> bool:
        """Nastavit, jaký `release` má displej mít (True = wallbox uvolněný).

        Je-li odběr spuštěný, hned publikuje; jinak se cíl pošle po `start()`.
        Pak se vynucuje i při každém návratu displeje online a při nesouhlasném
        `release/state`. Vrací True, když se publikovalo.
        """
        self._release_target = on
        if not self.started:
            return False
        return await self._publish_release()

    async def _publish_release(self) -> bool:
        target = self._release_target
        if target is None or self._api is None:
            return False
        payload = "ON" if target else "OFF"
        try:
            await self._api.async_publish(
                self.hass, f"{self.prefix}/release/set", payload, QOS, False)
        except Exception:      # noqa: BLE001
            _LOGGER.warning("MQTT: release/set=%s se nepodařilo poslat", payload,
                            exc_info=True)
            return False
        _LOGGER.info("MQTT: %s/release/set = %s", self.prefix, payload)
        return True

    # ─── Nastavení displeje ───────────────────────────────────────────────

    async def set_display_cfg(self, payload: str) -> bool:
        """Nastavení displeje jako retained `<prefix>/cfg`.

        Je-li odběr spuštěný, hned publikuje; jinak až po `start()`.
        Retained zpráva displeji stačí i po jeho restartu. True = publikováno.
        """
        self._cfg_payload = payload
        if not self.started:
            return False
        return await self._publish_cfg()

    async def _publish_cfg(self) -> bool:
        if self._cfg_payload is None or self._api is None:
            return False
        try:
            await self._api.async_publish(
                self.hass, f"{self.prefix}/cfg", self._cfg_payload, QOS, True)
        except Exception:      # noqa: BLE001
            _LOGGER.warning("MQTT: nastavení displeje se nepodařilo poslat",
                            exc_info=True)
            return False
        _LOGGER.info("MQTT: %s/cfg = %s", self.prefix, self._cfg_payload)
        return True

    def _schedule_release(self, why: str) -> None:
        if self._release_target is None or not self.started:
            return
        _LOGGER.info("MQTT: vynucuji release (%s)", why)
        task = asyncio.get_running_loop().create_task(self._publish_release())
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
