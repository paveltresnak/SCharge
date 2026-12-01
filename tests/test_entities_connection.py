"""Testy selectu „Připojení wallboxu“, přepínače „Můstek HA“ a nastavení z options.

Spuštění: tools/test.sh tests.test_entities_connection
"""
import asyncio
import unittest
from unittest import mock

from custom_components import scharge as init_mod
from custom_components.scharge import select as select_mod
from custom_components.scharge import switch as sw_mod


class _FakeCoordinator:
    serial = "TESTSN0000000001"

    def __init__(self, mode="wifi", last="wifi", prefix="wallboxdisplej"):
        self.mode = mode
        self.last_active_mode = last
        self.mqtt_prefix = prefix
        self.connected = False
        self.device_data = None
        self.async_set_mode = mock.AsyncMock()


def _no_hass(entity):
    entity.async_write_ha_state = lambda: None
    return entity


class SelectTest(unittest.TestCase):

    def test_select_ukazuje_rezim(self):
        s = select_mod.SchargeConnectionSelect(_FakeCoordinator("ble", "ble"))
        self.assertEqual(s.current_option, "ble")
        self.assertEqual(s.options, ["wifi", "ble", "off"])
        self.assertTrue(s.available)
        self.assertEqual(s.unique_id, "TESTSN0000000001_connection")
        self.assertEqual(s.translation_key, "connection")

    def test_select_prepina(self):
        c = _FakeCoordinator()
        s = _no_hass(select_mod.SchargeConnectionSelect(c))
        asyncio.run(s.async_select_option("off"))
        c.async_set_mode.assert_awaited_once_with("off")


class BridgeSwitchTest(unittest.TestCase):

    def test_mustek_vypnout(self):
        for mode, on in (("wifi", True), ("ble", True), ("off", False)):
            self.assertEqual(sw_mod.SchargeBridgeSwitch(_FakeCoordinator(mode)).is_on, on, mode)
        c = _FakeCoordinator("wifi")
        s = _no_hass(sw_mod.SchargeBridgeSwitch(c))
        asyncio.run(s.async_turn_off())
        c.async_set_mode.assert_awaited_once_with("off")
        self.assertEqual(s.unique_id, "TESTSN0000000001_bridge")

    def test_mustek_zapnout_vrati_posledni(self):
        c = _FakeCoordinator("off", "ble")
        s = _no_hass(sw_mod.SchargeBridgeSwitch(c))
        asyncio.run(s.async_turn_on())
        c.async_set_mode.assert_awaited_once_with("ble")


class EntrySettingsTest(unittest.TestCase):

    def test_nastaveni_po_upgradu(self):
        self.assertEqual(init_mod.entry_settings({}), ("wifi", "wifi", "wallboxdisplej"))

    def test_nastaveni_ulozene(self):
        self.assertEqual(
            init_mod.entry_settings({"connection": "off", "connection_last": "ble",
                                     "mqtt_prefix": "dum/wb"}),
            ("off", "ble", "dum/wb"))

    def test_nastaveni_poskozene(self):
        self.assertEqual(
            init_mod.entry_settings({"connection": "x", "connection_last": "off",
                                     "mqtt_prefix": ""}),
            ("wifi", "wifi", "wallboxdisplej"))

    def test_nastaveni_none(self):
        self.assertEqual(init_mod.entry_settings(None), ("wifi", "wifi", "wallboxdisplej"))


class ReloadTest(unittest.TestCase):

    def test_reload_jen_pri_zmene_prefixu(self):
        c = _FakeCoordinator(prefix="wallboxdisplej")
        self.assertFalse(init_mod.needs_reload({"connection": "ble"}, c))
        self.assertFalse(init_mod.needs_reload({"mqtt_prefix": "wallboxdisplej"}, c))
        self.assertTrue(init_mod.needs_reload({"mqtt_prefix": "dum/wb"}, c))


class OptionsFlowTest(unittest.TestCase):

    def _flow(self, options):
        from custom_components.scharge import config_flow as cf
        entry = mock.Mock(options=options)
        flow = cf.SchargeOptionsFlow()
        flow.hass = mock.Mock()
        flow.hass.config_entries.async_get_known_entry.return_value = entry
        flow.handler = "entry1"
        return flow

    def test_formular_s_vychozim_prefixem(self):
        res = asyncio.run(self._flow({}).async_step_init())
        self.assertEqual(res["type"], "form")
        self.assertEqual(res["step_id"], "init")

    def test_ulozeni_zachova_rezim(self):
        flow = self._flow({"connection": "ble", "connection_last": "ble"})
        res = asyncio.run(flow.async_step_init({"mqtt_prefix": " dum/wb "}))
        self.assertEqual(res["type"], "create_entry")
        self.assertEqual(res["data"], {"connection": "ble", "connection_last": "ble",
                                       "mqtt_prefix": "dum/wb"})

    def test_spatny_prefix(self):
        res = asyncio.run(self._flow({}).async_step_init({"mqtt_prefix": "a/#"}))
        self.assertEqual(res["type"], "form")
        self.assertEqual(res["errors"], {"mqtt_prefix": "invalid_prefix"})

    def test_config_flow_nabizi_options(self):
        from custom_components.scharge import config_flow as cf
        self.assertIsInstance(cf.SchargeConfigFlow.async_get_options_flow(mock.Mock()),
                              cf.SchargeOptionsFlow)


class PlatformsTest(unittest.TestCase):

    def test_select_platforma(self):
        self.assertIn("select", init_mod.PLATFORMS)


if __name__ == "__main__":
    unittest.main()
