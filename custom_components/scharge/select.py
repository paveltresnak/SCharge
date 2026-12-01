"""Select „Připojení wallboxu“: Wi-Fi přímo / BLE most (displej) / Vypnuto.

Jediný zdroj pravdy o tom, kudy HA s wallboxem mluví. Volby pro automatizace
jsou klíče `wifi` / `ble` / `off` (texty jen v překladech). Chyba při volbě
BLE bez integrace MQTT (HomeAssistantError) projde až k uživateli.
"""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CONNECTION_MODES, DOMAIN
from .coordinator import SchargeCoordinator
from .entity import SchargeEntity

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: SchargeCoordinator = hass.data[DOMAIN][entry.entry_id]
    async_add_entities([SchargeConnectionSelect(coordinator)])


class SchargeConnectionSelect(SchargeEntity, SelectEntity):
    """Režim připojení wallboxu."""

    _attr_has_entity_name = True
    _attr_translation_key = "connection"
    _attr_icon = "mdi:connection"
    _attr_entity_category = EntityCategory.CONFIG
    _attr_options = list(CONNECTION_MODES)

    def __init__(self, coordinator: SchargeCoordinator) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{coordinator.serial}_connection"

    @property
    def available(self) -> bool:
        # Vždy dostupný — i bez spojení s wallboxem musí jít režim přepnout.
        return True

    @property
    def current_option(self) -> str | None:
        return self.coordinator.mode

    async def async_select_option(self, option: str) -> None:
        _LOGGER.info("Připojení wallboxu → %s", option)
        await self.coordinator.async_set_mode(option)
        self.async_write_ha_state()
