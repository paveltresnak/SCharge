"""S-charge Wallbox integration for Home Assistant."""
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant

from .const import (
    CONF_BROADCAST_ADDR,
    CONF_BROADCAST_PORT,
    CONF_CONNECTION,
    CONF_CONNECTION_LAST,
    CONF_MQTT_PREFIX,
    CONF_SERIAL,
    CONF_WS_PORT,
    CONNECTION_MODES,
    DEFAULT_BROADCAST_ADDR,
    DEFAULT_BROADCAST_PORT,
    DEFAULT_MQTT_PREFIX,
    DEFAULT_WS_PORT,
    DOMAIN,
    MODE_BLE,
    MODE_WIFI,
)
from .coordinator import SchargeCoordinator
from .mqtt_map import valid_prefix

_LOGGER = logging.getLogger(__name__)

PLATFORMS: list[str] = ["sensor", "binary_sensor", "number", "button", "switch", "select", "time"]


def entry_settings(options) -> tuple[str, str, str]:
    """(režim, poslední aktivní režim, prefix MQTT) z entry.options.

    Po upgradu (nic uloženo) i při poškozené hodnotě platí dnešní chování:
    Wi-Fi a výchozí prefix. Poslední aktivní režim nikdy není `off`.
    """
    options = options or {}
    mode = options.get(CONF_CONNECTION)
    if mode not in CONNECTION_MODES:
        mode = MODE_WIFI
    last = options.get(CONF_CONNECTION_LAST)
    if last not in (MODE_WIFI, MODE_BLE):
        last = MODE_WIFI
    prefix = options.get(CONF_MQTT_PREFIX)
    if not valid_prefix(prefix):
        prefix = DEFAULT_MQTT_PREFIX
    return mode, last, prefix


def needs_reload(options, coordinator: SchargeCoordinator) -> bool:
    """Reload jen při změně prefixu MQTT (ne při změně režimu ani naučené IP)."""
    return entry_settings(options)[2] != coordinator.mqtt_prefix


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up SCharge from a config entry."""
    _LOGGER.info("Setting up scharge entry %s", entry.entry_id)

    mode, last_active_mode, mqtt_prefix = entry_settings(entry.options)
    coordinator = SchargeCoordinator(
        hass=hass,
        entry_id=entry.entry_id,
        serial=entry.data[CONF_SERIAL],
        host=entry.data.get(CONF_HOST),
        ws_port=entry.data.get(CONF_WS_PORT, DEFAULT_WS_PORT),
        broadcast_addr=entry.data.get(CONF_BROADCAST_ADDR, DEFAULT_BROADCAST_ADDR),
        broadcast_port=entry.data.get(CONF_BROADCAST_PORT, DEFAULT_BROADCAST_PORT),
        mode=mode,
        last_active_mode=last_active_mode,
        mqtt_prefix=mqtt_prefix,
    )

    await coordinator.async_start()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = coordinator

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Změna nastavení: reload jen když se změnil prefix MQTT témat displeje."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if coordinator is not None and needs_reload(entry.options, coordinator):
        _LOGGER.info("Prefix MQTT se změnil → znovu načítám integraci")
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        coordinator: SchargeCoordinator = hass.data[DOMAIN].pop(entry.entry_id)
        await coordinator.async_stop()
    return unload_ok
