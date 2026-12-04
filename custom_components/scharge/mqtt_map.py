"""Stav wallboxu z JSON zpráv displeje (BLE most) ve tvaru protokolu wallboxu.

Displej publikuje `<prefix>/wallbox/c1`, `…/c2` a `…/dev` (kontrakt v repu
displeje, `docs/mqtt.md`). Tady se z nich skládají stejné objekty, jaké
koordinátor dostává po Wi-Fi (`SynchroData`, `SynchroStatus`, `DeviceData`,
`NWireToDics`) — entity tak rozdíl nepoznají.

Čistý modul bez importů z `homeassistant` (kromě balíčku integrace).
"""
from __future__ import annotations

import json
import re

from .actions import DeviceData, NWireToDics, SynchroData, SynchroStatus

_PREFIX_RE = re.compile(r"^[A-Za-z0-9_-]+(/[A-Za-z0-9_-]+)*$")

# Rozsah nabíjecího proudu (A), který bereme jako platný `cur`.
_CUR_MIN = 6
_CUR_MAX = 32


def parse_json(payload) -> dict | None:
    """JSON objekt z payloadu, jinak None (text, pole, prázdno, rozbité UTF-8…)."""
    if payload is None:
        return None
    if isinstance(payload, (bytes, bytearray)):
        try:
            payload = payload.decode("utf-8")
        except UnicodeDecodeError:
            return None
    if not isinstance(payload, str) or not payload:
        return None
    try:
        data = json.loads(payload)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def valid_prefix(prefix) -> bool:
    """Prefix MQTT témat: 1–64 znaků, úrovně z [A-Za-z0-9_-] oddělené `/`."""
    return (isinstance(prefix, str) and 0 < len(prefix) <= 64
            and _PREFIX_RE.match(prefix) is not None)


def _num(val):
    """Číslo, nebo None (bool není číslo)."""
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    return val


def _str(val):
    return val if isinstance(val, str) else None


def _drop_none(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


class MqttState:
    """Poslední přijaté zprávy displeje → objekty protokolu wallboxu."""

    def __init__(self) -> None:
        self._conn: dict[int, dict] = {}
        self._dev: dict | None = None

    def set_connector(self, n: int, data: dict) -> None:
        if n in (1, 2) and isinstance(data, dict):
            self._conn[n] = data

    def set_device(self, data: dict) -> None:
        if isinstance(data, dict):
            self._dev = data

    def clear(self) -> None:
        self._conn.clear()
        self._dev = None

    def authorized_current(self, n: int) -> int | None:
        """Nastavený proud konektoru (`cur`), je-li celé číslo 6–32 A."""
        cur = self._conn.get(n, {}).get("cur")
        if isinstance(cur, bool) or not isinstance(cur, int):
            return None
        return cur if _CUR_MIN <= cur <= _CUR_MAX else None

    # ─── Sestavení objektů ────────────────────────────────────────────────

    def _telemetry(self, n: int) -> dict:
        c = self._conn.get(n, {})
        return _drop_none({
            "voltage": _num(c.get("u")),
            "current": _num(c.get("i")),
            "power": _num(c.get("p")),          # kW, stejně jako protokol wallboxu
            "electricWork": _num(c.get("e")),
            "chargingTime": _str(c.get("t")),
        })

    def _status(self, n: int) -> dict:
        c = self._conn.get(n, {})
        cur = _num(c.get("cur"))
        return {
            # Klíč vždy přítomen (i s None), jinak by ConnectorStatus doplnil 'idle'.
            "chargeStatus": _str(c.get("st")),
            "connectionStatus": c.get("plug") is True,
            "reserveCurrent": int(cur) if cur is not None else 0,
        }

    def _connector_info(self, n: int) -> dict:
        c = self._conn.get(n, {})
        return {"lockStatus": c.get("lock") is True, "PncStatus": c.get("pnc") is True}

    def build(self):
        """(SynchroData, SynchroStatus, DeviceData, NWireToDics); None = ještě nepřišlo."""
        sd = ss = dd = nw = None
        dev = self._dev or {}
        # Telemetrie jen se skutečnými daty: displej před prvními SynchroData (po startu / obnovení BLE)
        # posílá u/i/p/e/t = null – nuly by HA započítal jako reset energie (total_increasing).
        have_tel = all(_num(self._conn.get(n, {}).get("e")) is not None for n in (1, 2))  # c1/c2 jsou dvě zprávy
        if self._conn and have_tel:
            sd = SynchroData({
                "connectorMain": self._telemetry(1),
                "connectorVice": self._telemetry(2),
                "meterInfo": _drop_none({
                    "voltage": _num(dev.get("mu")),
                    "current": _num(dev.get("mi")),
                    "power": _num(dev.get("mp")),
                }),
            })
        if self._conn:
            ss = SynchroStatus({
                "connectorMain": self._status(1),
                "connectorVice": self._status(2),
            })
        if self._dev is not None:
            dd = DeviceData(_drop_none({
                "sVersion": _str(dev.get("sw")),
                "hVersion": _str(dev.get("hw")),
                "loadbalance": _num(dev.get("lb")),
                "chargeTimes": _num(dev.get("sessions")),
                "totalPower": _num(dev.get("total")),
                "rssi": _num(dev.get("wifi_rssi")),
                "evseType": _str(dev.get("evse")),
                "connectorMain": self._connector_info(1),
                "connectorVice": self._connector_info(2),
            }))
            nw = NWireToDics({
                "NWireExist": dev.get("nwire") is True,
                "NWireClosed": dev.get("nwire_closed") is True,
            })
        return sd, ss, dd, nw
