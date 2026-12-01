"""Testy režimů připojení koordinátoru: Wi-Fi přímo / BLE most / Vypnuto.

Select „Připojení wallboxu“ je jediný zdroj pravdy: integrace vždy vynucuje
`release` displeje (wifi a off → ON, ble → OFF) a podle režimu pouští nebo
zastavuje WS server + UDP broadcast.

Spuštění: tools/test.sh tests.test_connection
"""
import asyncio
import unittest
from unittest import mock

from homeassistant.exceptions import HomeAssistantError

from custom_components.scharge import coordinator as coord_mod
from tests.fakes import FakeLink

C1 = {"u": 414.6, "i": 15.9, "p": 10.95, "e": 3.25, "t": "0:12:5", "st": "charging",
      "plug": True, "lock": True, "pnc": False, "cur": 12, "chg": "ON"}


def _coord(mode="wifi", last="wifi"):
    hass = mock.Mock()
    entry = mock.Mock(data={"serial": "X"}, options={})
    hass.config_entries.async_get_entry.return_value = entry
    # Úlohy na pozadí opravdu spustit (ve smyčce testu).
    hass.async_create_background_task.side_effect = (
        lambda coro, name=None, **kw: asyncio.ensure_future(coro))
    c = coord_mod.SchargeCoordinator(hass, "entry1", "X", mode=mode,
                                     last_active_mode=last)
    c._start_ws_server = mock.AsyncMock()
    c._stop_ws_server = mock.AsyncMock()
    c._stop_broadcast_task = mock.AsyncMock()
    c._start_broadcast_task = mock.Mock()
    c._start_watchdog_task = mock.Mock()
    c._notify_entities = mock.Mock()
    c._mqtt = FakeLink()
    return c, hass, entry


async def _settle():
    for _ in range(3):
        await asyncio.sleep(0)


class StartTest(unittest.TestCase):

    def test_start_wifi(self):
        c, _, _ = _coord("wifi")

        async def go():
            await c.async_start()
            await _settle()
        asyncio.run(go())
        c._start_ws_server.assert_awaited()
        c._start_broadcast_task.assert_called()
        self.assertTrue(c.bridge_enabled)
        self.assertEqual(c._mqtt.releases, [True])     # displej pustí BLE

    def test_start_wifi_bez_mqtt(self):
        c, _, _ = _coord("wifi")
        c._mqtt.available = False

        async def go():
            await c.async_start()
            await _settle()
        asyncio.run(go())
        c._start_ws_server.assert_awaited()
        self.assertEqual(c._mqtt.releases, [])

    def test_start_ble_neotevre_port(self):
        c, _, _ = _coord("ble")
        asyncio.run(c.async_start())
        c._start_ws_server.assert_not_awaited()
        c._start_broadcast_task.assert_not_called()
        c._start_watchdog_task.assert_called()
        self.assertTrue(c._mqtt.started)
        self.assertFalse(c.bridge_enabled)
        self.assertEqual(c._mqtt.releases, [False])    # vynutit BLE i po restartu

    def test_start_ble_bez_mqtt(self):
        c, _, _ = _coord("ble")
        c._mqtt.available = False
        asyncio.run(c.async_start())                   # jen chyba do logu
        self.assertEqual(c.mode, "ble")
        c._start_ws_server.assert_not_awaited()
        self.assertFalse(c.connected)

    def test_start_off(self):
        c, _, _ = _coord("off", "ble")

        async def go():
            await c.async_start()
            await _settle()
        asyncio.run(go())
        c._start_ws_server.assert_not_awaited()
        c._start_broadcast_task.assert_not_called()
        self.assertFalse(c.bridge_enabled)
        self.assertEqual(c._mqtt.releases, [True])
        self.assertEqual(c.last_active_mode, "ble")

    def test_stop_zastavi_mqtt(self):
        c, _, _ = _coord("ble")
        asyncio.run(c.async_start())
        asyncio.run(c.async_stop())
        self.assertFalse(c._mqtt.started)


class SetModeTest(unittest.TestCase):

    def test_wifi_na_ble(self):
        c, hass, entry = _coord("wifi")
        order = []
        c._stop_ws_server.side_effect = lambda: order.append(list(c._mqtt.releases))
        asyncio.run(c.async_set_mode("ble"))
        c._stop_ws_server.assert_awaited()
        self.assertEqual(order, [[]])                  # nejdřív uvolnit port, pak OFF
        self.assertTrue(c._mqtt.started)
        self.assertEqual(c._mqtt.releases, [False])
        self.assertEqual(c._mqtt.cleared, 1)
        self.assertEqual(c.mode, "ble")
        self.assertFalse(c.bridge_enabled)
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, options={"connection": "ble", "connection_last": "ble"})
        self.assertIsNone(c.synchro_status)
        c._notify_entities.assert_called()

    def test_ble_na_off_uvolni_displej(self):
        c, hass, entry = _coord("ble", "ble")
        asyncio.run(c.async_start())
        asyncio.run(c.async_set_mode("off"))
        self.assertEqual(c._mqtt.releases, [False, True])
        self.assertTrue(c._mqtt.started)               # odběr dál kvůli vynucení
        self.assertEqual(c.mode, "off")
        self.assertEqual(c.last_active_mode, "ble")
        c._start_ws_server.assert_not_awaited()
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, options={"connection": "off", "connection_last": "ble"})

    def test_off_na_ble(self):
        c, _, _ = _coord("off", "ble")
        asyncio.run(c.async_set_mode("ble"))
        self.assertEqual(c._mqtt.releases, [False])
        c._start_ws_server.assert_not_awaited()

    def test_ble_na_wifi(self):
        c, _, _ = _coord("ble", "ble")
        asyncio.run(c.async_start())
        order = []
        c._start_ws_server.side_effect = lambda: order.append(list(c._mqtt.releases))
        asyncio.run(c.async_set_mode("wifi"))
        self.assertEqual(order, [[False, True]])       # nejdřív pustit BLE, pak WS
        c._start_broadcast_task.assert_called()
        self.assertTrue(c.bridge_enabled)
        self.assertEqual(c.mode, "wifi")

    def test_wifi_na_off(self):
        c, hass, entry = _coord("wifi")

        async def go():
            await c.async_set_mode("off")
            await _settle()
        asyncio.run(go())
        c._stop_ws_server.assert_awaited()
        self.assertFalse(c.bridge_enabled)
        self.assertEqual(c._mqtt.releases, [True])
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, options={"connection": "off", "connection_last": "wifi"})

    def test_wifi_na_off_bez_mqtt(self):
        c, _, _ = _coord("wifi")
        c._mqtt.available = False

        async def go():
            await c.async_set_mode("off")
            await _settle()
        asyncio.run(go())
        self.assertEqual(c.mode, "off")
        self.assertEqual(c._mqtt.releases, [])
        self.assertEqual(c._mqtt.commands, [])

    def test_ble_bez_mqtt_necha_wifi(self):
        c, hass, _ = _coord("wifi")
        c._mqtt.available = False
        with self.assertRaises(HomeAssistantError):
            asyncio.run(c.async_set_mode("ble"))
        self.assertEqual(c.mode, "wifi")
        self.assertTrue(c.bridge_enabled)
        c._stop_ws_server.assert_not_awaited()
        hass.config_entries.async_update_entry.assert_not_called()

    def test_stejny_rezim_nic(self):
        c, hass, _ = _coord("wifi")
        asyncio.run(c.async_set_mode("wifi"))
        hass.config_entries.async_update_entry.assert_not_called()
        c._stop_ws_server.assert_not_awaited()

    def test_ble_znovu_zkusi_start(self):
        c, _, _ = _coord("ble", "ble")
        c._mqtt.available = False
        asyncio.run(c.async_start())
        c._mqtt.available = True
        asyncio.run(c.async_set_mode("ble"))
        self.assertTrue(c._mqtt.started)
        self.assertEqual(c._mqtt.releases, [False])

    def test_neznamy_rezim(self):
        c, _, _ = _coord("wifi")
        with self.assertRaises(ValueError):
            asyncio.run(c.async_set_mode("bluetooth"))

    def test_ostatni_options_zustanou(self):
        c, hass, entry = _coord("wifi")
        entry.options = {"mqtt_prefix": "dum/wb"}
        asyncio.run(c.async_set_mode("ble"))
        hass.config_entries.async_update_entry.assert_called_once_with(
            entry, options={"mqtt_prefix": "dum/wb", "connection": "ble",
                            "connection_last": "ble"})


class BleCommandsTest(unittest.TestCase):

    def test_prikazy_v_ble(self):
        c, _, _ = _coord("ble", "ble")
        m = c._mqtt
        self.assertTrue(asyncio.run(c.send_authorize(1, "Start", 12)))
        self.assertEqual(m.commands[-1], ("current", 1, 12))
        self.assertEqual(c.last_authorized_current[1], 12)
        asyncio.run(c.send_authorize(1, "Stop", 12))
        self.assertEqual(m.commands[-1], ("charging", 1, 0))
        asyncio.run(c.send_electronic_lock(2, "lock"))
        self.assertEqual(m.commands[-1], ("lock", 2, 1))
        asyncio.run(c.send_electronic_lock(2, "unlock"))
        self.assertEqual(m.commands[-1], ("lock", 2, 0))
        asyncio.run(c.send_pnc_set(1, "open"))
        self.assertEqual(m.commands[-1], ("pnc", 1, 1))
        asyncio.run(c.send_pnc_set(1, "close"))
        self.assertEqual(m.commands[-1], ("pnc", 1, 0))
        self.assertTrue(asyncio.run(c.send_loadbalance(6000)))
        self.assertEqual(m.commands[-1], ("loadbalance", 0, 6000))
        self.assertEqual(c.last_loadbalance_set, 6000)

    def test_odmitnuty_prikaz_v_ble(self):
        c, _, _ = _coord("ble", "ble")
        c._mqtt.res = "rejected"
        self.assertFalse(asyncio.run(c.send_authorize(1, "Start", 8)))
        self.assertEqual(c.last_authorized_current, {})
        self.assertFalse(asyncio.run(c.send_loadbalance(6000)))
        self.assertIsNone(c.last_loadbalance_set)

    def test_prikaz_ve_wifi_nejde_pres_mqtt(self):
        c, _, _ = _coord("wifi")
        self.assertFalse(asyncio.run(c.send_loadbalance(6000)))   # bez WS session
        self.assertEqual(c._mqtt.commands, [])

    def test_prikaz_ve_vypnuto_nic(self):
        c, _, _ = _coord("off")
        self.assertFalse(asyncio.run(c.send_loadbalance(6000)))
        self.assertEqual(c._mqtt.commands, [])


class MqttChangeTest(unittest.TestCase):

    def test_zmena_z_mqtt(self):
        c, _, _ = _coord("ble", "ble")
        c._mqtt.state.set_connector(1, C1)
        c._mqtt.online = True
        c._mqtt.last_rx = 123.0
        c._on_mqtt_change()
        self.assertTrue(c.connected)
        self.assertEqual(c.connector_status(1), "charging")
        self.assertEqual(c.last_authorized_current[1], 12)
        self.assertEqual(c.last_update, 123.0)
        c._notify_entities.assert_called()

    def test_zmena_z_mqtt_mimo_ble(self):
        c, _, _ = _coord("wifi")
        c.connected = True
        c._mqtt.state.set_connector(1, C1)
        c._mqtt.online = False
        c._on_mqtt_change()
        self.assertTrue(c.connected)
        self.assertIsNone(c.synchro_status)

    def test_watchdog_v_ble_jen_refresh(self):
        c, _, _ = _coord("ble", "ble")
        c._mqtt.started = True
        c._restart_link = mock.AsyncMock()

        async def go():
            with mock.patch.object(coord_mod, "WATCHDOG_INTERVAL", 0):
                t = asyncio.ensure_future(c._watchdog_loop())
                await _settle()
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        asyncio.run(go())
        self.assertGreaterEqual(c._mqtt.refreshed, 1)
        c._restart_link.assert_not_awaited()

    def test_watchdog_dostartuje_mqtt(self):
        # MQTT naběhlo až po SCharge → watchdog odběr (a vynucení release) dohoní.
        c, _, _ = _coord("wifi")
        c._mqtt.release_target = True

        async def go():
            with mock.patch.object(coord_mod, "WATCHDOG_INTERVAL", 0):
                t = asyncio.ensure_future(c._watchdog_loop())
                await _settle()
                t.cancel()
                try:
                    await t
                except asyncio.CancelledError:
                    pass
        asyncio.run(go())
        self.assertTrue(c._mqtt.started)
        self.assertEqual(c._mqtt.releases, [True])


if __name__ == "__main__":
    unittest.main()
