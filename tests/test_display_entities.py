"""Testy config entit nastavení displeje (switch / number / time).

Spuštění: tools/test.sh tests.test_display_entities
"""
import asyncio
import datetime as dt
import unittest
from types import SimpleNamespace
from unittest import mock

from homeassistant.helpers.entity import EntityCategory

from custom_components.scharge import display_entities as de
from custom_components.scharge.display_cfg import DisplayConfig


class _Coord:
    serial = "TESTSN0000000001"
    connected = False
    device_data = None

    def __init__(self):
        self.display_cfg = DisplayConfig()
        self.calls = []
        self.restored = []

    def update_display_cfg(self, **kw):
        self.calls.append(kw)
        for k, v in kw.items():
            setattr(self.display_cfg, k, v)

    def restore_display_cfg(self, key, value):
        self.restored.append({key: value})
        setattr(self.display_cfg, key, value)


def _all(c):
    ents = de.display_entities(c)
    for e in ents:
        e.async_write_ha_state = lambda: None
    return {e.cfg_key: e for e in ents}


def _restore(entity, state):
    last = None if state is None else SimpleNamespace(state=state)
    entity.async_get_last_state = mock.AsyncMock(return_value=last)
    with mock.patch("custom_components.scharge.entity.SchargeEntity.async_added_to_hass",
                    new=mock.AsyncMock()):
        asyncio.run(entity.async_added_to_hass())


class EntitiesTest(unittest.TestCase):

    def setUp(self):
        self.c = _Coord()
        self.e = _all(self.c)

    def test_nine_config_entities(self):
        self.assertEqual(set(self.e), DisplayConfig.keys())
        for k, e in self.e.items():
            self.assertEqual(e.entity_category, EntityCategory.CONFIG)
            self.assertTrue(e.available)
            self.assertEqual(e.unique_id, f"TESTSN0000000001_display_{k}")
            self.assertEqual(e.translation_key, f"display_{k}")

    def test_number_limits(self):
        want = {"lock_min": (1, 60, 1), "hold_s": (0.5, 5, 0.5), "bl_on": (10, 100, 1),
                "dim_s": (10, 600, 1), "bl_dim": (5, 100, 1)}
        for k, (lo, hi, st) in want.items():
            e = self.e[k]
            self.assertEqual((e.native_min_value, e.native_max_value, e.native_step), (lo, hi, st), k)

    def test_number_set(self):
        asyncio.run(self.e["lock_min"].async_set_native_value(5.0))
        asyncio.run(self.e["hold_s"].async_set_native_value(1.5))
        self.assertEqual(self.c.calls, [{"lock_min": 5}, {"hold_s": 1.5}])
        self.assertIsInstance(self.c.calls[0]["lock_min"], int)
        self.assertEqual(self.e["lock_min"].native_value, 5)

    def test_switch_set(self):
        asyncio.run(self.e["lock"].async_turn_off())
        asyncio.run(self.e["night"].async_turn_on())
        self.assertEqual(self.c.calls, [{"lock": False}, {"night": True}])
        self.assertFalse(self.e["lock"].is_on)

    def test_time_set(self):
        asyncio.run(self.e["off_from"].async_set_value(dt.time(23, 30)))
        self.assertEqual(self.c.calls, [{"off_from": "23:30"}])
        self.assertEqual(self.e["off_from"].native_value, dt.time(23, 30))

    def test_defaults_shown(self):
        self.assertTrue(self.e["night"].is_on)
        self.assertEqual(self.e["bl_dim"].native_value, 30)
        self.assertEqual(self.e["off_to"].native_value, dt.time(6, 0))

    def test_restore_values(self):
        _restore(self.e["dim_s"], "120.0")
        _restore(self.e["lock"], "off")
        _restore(self.e["off_to"], "05:15:00")
        self.assertEqual(self.c.restored, [{"dim_s": 120}, {"lock": False}, {"off_to": "05:15"}])

    def test_restore_missing_publishes_default(self):
        for st in (None, "unknown", "unavailable", "abc", "999"):
            self.c.restored.clear()
            _restore(self.e["bl_on"], st)
            self.assertEqual(self.c.restored, [{"bl_on": 100}], st)
        self.c.restored.clear()
        _restore(self.e["off_from"], "nonsense")
        self.assertEqual(self.c.restored, [{"off_from": "22:00"}])


if __name__ == "__main__":
    unittest.main()
