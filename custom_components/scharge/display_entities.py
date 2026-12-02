"""Config entity nastavení displeje u wallboxu (zámek, podsvícení, noční vypnutí).

Zdroj pravdy je HA: hodnoty se obnovují z posledního stavu (RestoreEntity)
a každá změna jde přes `coordinator.update_display_cfg` → retained `<prefix>/cfg`.
Entity jsou vždy dostupné — nastavení jde změnit i bez spojení s displejem.
"""
from __future__ import annotations

import datetime as dt

from homeassistant.components.number import NumberEntity, NumberMode
from homeassistant.components.switch import SwitchEntity
from homeassistant.components.time import TimeEntity
from homeassistant.const import PERCENTAGE, UnitOfTime
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.restore_state import RestoreEntity

from .display_cfg import LIMITS, DisplayConfig
from .entity import SchargeEntity

_DEFAULT = DisplayConfig()


class _DisplayCfgEntity(SchargeEntity, RestoreEntity):
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, key: str, icon: str) -> None:
        super().__init__(coordinator)
        self.cfg_key = key
        self._attr_translation_key = f"display_{key}"
        self._attr_unique_id = f"{coordinator.serial}_display_{key}"
        self._attr_icon = icon

    @property
    def available(self) -> bool:
        return True

    @property
    def _value(self):
        return getattr(self.coordinator.display_cfg, self.cfg_key)

    def _set(self, value) -> None:
        self.coordinator.update_display_cfg(**{self.cfg_key: value})
        self.async_write_ha_state()

    def _from_state(self, state: str):
        """Hodnota z uloženého stavu, nebo None (neplatný/neznámý)."""
        raise NotImplementedError

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last = await self.async_get_last_state()
        value = self._from_state(last.state) if last is not None else None
        if value is None:
            value = getattr(_DEFAULT, self.cfg_key)
        # i výchozí hodnota se pošle — displej tak dostane úplné nastavení
        self.coordinator.update_display_cfg(**{self.cfg_key: value})


class DisplayCfgSwitch(_DisplayCfgEntity, SwitchEntity):

    @property
    def is_on(self) -> bool:
        return bool(self._value)

    async def async_turn_on(self, **kwargs) -> None:
        self._set(True)

    async def async_turn_off(self, **kwargs) -> None:
        self._set(False)

    def _from_state(self, state: str):
        return {"on": True, "off": False}.get(state)


class DisplayCfgNumber(_DisplayCfgEntity, NumberEntity):
    _attr_mode = NumberMode.BOX

    def __init__(self, coordinator, key: str, icon: str, unit: str) -> None:
        super().__init__(coordinator, key, icon)
        lo, hi, step = LIMITS[key]
        self._attr_native_min_value = lo
        self._attr_native_max_value = hi
        self._attr_native_step = step
        self._attr_native_unit_of_measurement = unit
        self._is_int = float(step).is_integer()

    @property
    def native_value(self):
        return self._value

    def _coerce(self, value: float):
        return int(round(value)) if self._is_int else float(value)

    async def async_set_native_value(self, value: float) -> None:
        self._set(self._coerce(value))

    def _from_state(self, state: str):
        try:
            v = float(state)
        except (TypeError, ValueError):
            return None
        if not self.native_min_value <= v <= self.native_max_value:
            return None
        return self._coerce(v)


def _parse_hhmm(text: str) -> dt.time | None:
    try:
        parts = [int(p) for p in str(text).split(":")]
        return dt.time(parts[0], parts[1]) if len(parts) in (2, 3) else None
    except (ValueError, IndexError):
        return None


class DisplayCfgTime(_DisplayCfgEntity, TimeEntity):

    @property
    def native_value(self) -> dt.time | None:
        return _parse_hhmm(self._value)

    async def async_set_value(self, value: dt.time) -> None:
        self._set(value.strftime("%H:%M"))

    def _from_state(self, state: str):
        t = _parse_hhmm(state)
        return t.strftime("%H:%M") if t else None


def display_entities(coordinator) -> list[_DisplayCfgEntity]:
    """Všech 9 entit (pořadí = pořadí v UI)."""
    return [
        DisplayCfgSwitch(coordinator, "lock", "mdi:lock-clock"),
        DisplayCfgNumber(coordinator, "lock_min", "mdi:timer-lock-outline", UnitOfTime.MINUTES),
        DisplayCfgNumber(coordinator, "hold_s", "mdi:gesture-tap-hold", UnitOfTime.SECONDS),
        DisplayCfgNumber(coordinator, "bl_on", "mdi:brightness-7", PERCENTAGE),
        DisplayCfgNumber(coordinator, "dim_s", "mdi:timer-sand", UnitOfTime.SECONDS),
        DisplayCfgNumber(coordinator, "bl_dim", "mdi:brightness-4", PERCENTAGE),
        DisplayCfgSwitch(coordinator, "night", "mdi:weather-night"),
        DisplayCfgTime(coordinator, "off_from", "mdi:clock-start"),
        DisplayCfgTime(coordinator, "off_to", "mdi:clock-end"),
    ]


def entities_of(coordinator, cls) -> list[_DisplayCfgEntity]:
    return [e for e in display_entities(coordinator) if isinstance(e, cls)]
