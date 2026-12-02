"""Testy nastavení displeje: JSON pro <prefix>/cfg, retained publikace, debounce.

Spuštění: tools/test.sh tests.test_display_cfg
"""
import asyncio
import unittest
from unittest import mock

from custom_components.scharge import coordinator as coord_mod
from custom_components.scharge import mqtt_link
from custom_components.scharge.display_cfg import DisplayConfig
from tests.fakes import FakeLink, FakeMqtt

DEFAULT_JSON = ('{"v":1,"lock":true,"lock_min":1,"hold_s":2.0,"bl_on":100,"dim_s":30,'
                '"bl_dim":30,"night":true,"off_from":"22:00","off_to":"06:00"}')


class PayloadTest(unittest.TestCase):

    def test_payload_defaults(self):
        self.assertEqual(DisplayConfig().payload(), DEFAULT_JSON)

    def test_payload_changed(self):
        c = DisplayConfig(lock=False, lock_min=5, hold_s=1.5, off_from="23:30")
        p = c.payload()
        self.assertIn('"lock":false', p)
        self.assertIn('"lock_min":5', p)
        self.assertIn('"hold_s":1.5', p)
        self.assertIn('"off_from":"23:30"', p)


class LinkTest(unittest.TestCase):

    def setUp(self):
        self.fake = FakeMqtt()
        p = mock.patch.object(mqtt_link, "_mqtt_api", return_value=self.fake)
        p.start()
        self.addCleanup(p.stop)
        self.link = mqtt_link.MqttLink(mock.Mock(), "wb", lambda: None)

    def _cfg(self):
        return [x for x in self.fake.published if x[0] == "wb/cfg"]

    def test_publish_retained(self):
        async def go():
            await self.link.start()
            return await self.link.set_display_cfg(DEFAULT_JSON)
        self.assertTrue(asyncio.run(go()))
        self.assertEqual(self._cfg(), [("wb/cfg", DEFAULT_JSON, 1, True)])

    def test_publish_on_start(self):
        async def go():
            self.assertFalse(await self.link.set_display_cfg(DEFAULT_JSON))
            self.assertEqual(self._cfg(), [])
            await self.link.start()
        asyncio.run(go())
        self.assertEqual(self._cfg(), [("wb/cfg", DEFAULT_JSON, 1, True)])


def _coord():
    hass = mock.Mock()
    hass.config_entries.async_get_entry.return_value = mock.Mock(data={"serial": "X"}, options={})
    c = coord_mod.SchargeCoordinator(hass, "entry1", "X", mode="ble", last_active_mode="ble")
    c._mqtt = FakeLink()
    return c


class DebounceTest(unittest.TestCase):

    def test_debounce(self):
        c = _coord()

        async def go():
            with mock.patch.object(coord_mod, "DISPLAY_CFG_DEBOUNCE", 0.05):
                for i in range(9):
                    c.update_display_cfg(bl_on=10 + i)
                    await asyncio.sleep(0.01)
                c.update_display_cfg(night=False)
                await asyncio.sleep(0.15)
        asyncio.run(go())
        self.assertEqual(len(c._mqtt.cfgs), 1)
        self.assertIn('"bl_on":18', c._mqtt.cfgs[0])
        self.assertIn('"night":false', c._mqtt.cfgs[0])
        self.assertEqual(c.display_cfg.bl_on, 18)

    def test_restore_waits_for_all(self):
        c = _coord()
        keys = sorted(DisplayConfig.keys())

        async def go():
            with mock.patch.object(coord_mod, "DISPLAY_CFG_DEBOUNCE", 0.02),                  mock.patch.object(coord_mod, "DISPLAY_CFG_RESTORE_TIMEOUT", 5):
                for k in keys[:-1]:
                    c.restore_display_cfg(k, getattr(DisplayConfig(), k))
                c.restore_display_cfg("off_from", "23:00")
                await asyncio.sleep(0.1)
                self.assertEqual(c._mqtt.cfgs, [])          # chybí jedna entita
                c.restore_display_cfg(keys[-1], getattr(DisplayConfig(), keys[-1]))
                await asyncio.sleep(0.1)
        asyncio.run(go())
        self.assertEqual(len(c._mqtt.cfgs), 1)
        self.assertIn('"off_from":"23:00"', c._mqtt.cfgs[0])

    def test_restore_fallback_timeout(self):
        c = _coord()

        async def go():
            with mock.patch.object(coord_mod, "DISPLAY_CFG_DEBOUNCE", 0.02),                  mock.patch.object(coord_mod, "DISPLAY_CFG_RESTORE_TIMEOUT", 0.1):
                c.restore_display_cfg("bl_on", 50)          # ostatní entity vypnuté v registru
                await asyncio.sleep(0.05)
                self.assertEqual(c._mqtt.cfgs, [])
                await asyncio.sleep(0.1)
        asyncio.run(go())
        self.assertEqual(len(c._mqtt.cfgs), 1)
        self.assertIn('"bl_on":50', c._mqtt.cfgs[0])

    def test_unknown_key(self):
        c = _coord()
        with self.assertRaises(KeyError):
            c.update_display_cfg(nonsense=1)


if __name__ == "__main__":
    unittest.main()
