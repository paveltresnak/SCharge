"""Testy MqttLink: odběr témat displeje, dostupnost, příkazy, vynucení release.

Spuštění: tools/test.sh tests.test_mqtt_link
"""
import asyncio
import json
import unittest
from unittest import mock

from custom_components.scharge import mqtt_link
from custom_components.scharge.const import BLE_STALE
from tests.fakes import FakeMqtt

C1 = json.dumps({"u": 414.6, "i": 15.9, "p": 10.95, "e": 3.25, "t": "0:12:5",
                 "st": "charging", "plug": True, "lock": True, "pnc": False,
                 "cur": 16, "chg": "ON"})
TOPICS = {"wb/status", "wb/release/state", "wb/wallbox/avail", "wb/wallbox/c1",
          "wb/wallbox/c2", "wb/wallbox/dev", "wb/wallbox/last_cmd"}


class MqttLinkTest(unittest.TestCase):

    def setUp(self):
        self.fake = FakeMqtt()
        p = mock.patch.object(mqtt_link, "_mqtt_api", return_value=self.fake)
        self.api = p.start()
        self.addCleanup(p.stop)
        self.changes = 0

        def on_change():
            self.changes += 1
        self.link = mqtt_link.MqttLink(mock.Mock(), "wb", on_change)

    def run_async(self, coro):
        return asyncio.run(coro)

    def _online(self):
        self.fake.fire("wb/status", "online")
        self.fake.fire("wb/wallbox/avail", "online")
        self.fake.fire("wb/wallbox/c1", C1)

    # ─── Start / odběr ────────────────────────────────────────────────────

    def test_start_odebira_temata(self):
        self.assertTrue(self.run_async(self.link.start()))
        self.assertTrue(self.link.started)
        self.assertEqual(set(self.fake.subs), TOPICS)

    def test_start_dvakrat_bez_ucinku(self):
        async def go():
            await self.link.start()
            self.fake.subs.clear()
            return await self.link.start()
        self.assertTrue(self.run_async(go()))
        self.assertEqual(self.fake.subs, {})

    def test_start_bez_mqtt(self):
        self.api.return_value = None
        self.assertFalse(self.run_async(self.link.start()))
        self.assertFalse(self.link.started)
        self.api.return_value = self.fake
        self.fake.ready = False
        self.assertFalse(self.run_async(self.link.start()))
        self.assertFalse(self.link.started)
        self.assertEqual(self.fake.subs, {})

    # ─── Dostupnost ───────────────────────────────────────────────────────

    def test_online_az_s_daty(self):
        self.run_async(self.link.start())
        self.fake.fire("wb/status", "online")
        self.fake.fire("wb/wallbox/avail", "online")
        self.assertFalse(self.link.online)
        self.fake.fire("wb/wallbox/c1", C1)
        self.assertTrue(self.link.online)
        self.assertGreaterEqual(self.changes, 3)

    def test_avail_offline(self):
        self.run_async(self.link.start())
        self._online()
        self.fake.fire("wb/wallbox/avail", "offline")
        self.assertFalse(self.link.online)

    def test_status_offline(self):
        self.run_async(self.link.start())
        self._online()
        self.fake.fire("wb/status", "offline")
        self.assertFalse(self.link.online)

    def test_stara_data_jsou_offline(self):
        self.run_async(self.link.start())
        self._online()
        self.assertTrue(self.link.online)
        before = self.changes
        later = mqtt_link.time.time() + BLE_STALE + 1
        with mock.patch.object(mqtt_link.time, "time", return_value=later):
            self.link.refresh()
            self.assertFalse(self.link.online)
            self.assertEqual(self.changes, before + 1)
            self.link.refresh()
            self.assertEqual(self.changes, before + 1)

    def test_periodicky_avail_drzi_online_bez_aut(self):
        # Bez auta chodí c1/c2 jen při změně; displej ale posílá avail i dev
        # á 60 s. Ty musí stačit, aby entity nepadaly do unavailable.
        t0 = mqtt_link.time.time()
        self.run_async(self.link.start())
        self._online()
        with mock.patch.object(mqtt_link.time, "time", return_value=t0 + 60):
            self.fake.fire("wb/wallbox/avail", "online")
        with mock.patch.object(mqtt_link.time, "time", return_value=t0 + 120):
            self.fake.fire("wb/wallbox/dev", json.dumps({"lb": 14600}))
        with mock.patch.object(mqtt_link.time, "time", return_value=t0 + 125):
            self.link.refresh()
            self.assertTrue(self.link.online)

    def test_dev_staci_k_online(self):
        self.run_async(self.link.start())
        self.fake.fire("wb/status", "online")
        self.fake.fire("wb/wallbox/avail", "online")
        self.fake.fire("wb/wallbox/dev", json.dumps({"lb": 14600}))
        self.assertTrue(self.link.online)

    def test_retained_avail_neomladi(self):
        self.run_async(self.link.start())
        self.fake.fire("wb/status", "online", retain=True)
        self.fake.fire("wb/wallbox/avail", "online", retain=True)
        self.assertIsNone(self.link.last_rx)

    def test_retained_data_se_ignoruji(self):
        self.run_async(self.link.start())
        self.fake.fire("wb/wallbox/c1", C1, retain=True)
        self.assertIsNone(self.link.last_rx)
        self.assertIsNone(self.link.state.build()[0])

    def test_spatny_json_nevadi(self):
        self.run_async(self.link.start())
        self.fake.fire("wb/wallbox/c1", "xx")
        self.fake.fire("wb/wallbox/last_cmd", "xx")
        self.fake.fire("wb/wallbox/dev", "[1]")
        self.assertIsNone(self.link.last_rx)
        self.assertEqual(self.link.state.build(), (None, None, None, None))

    # ─── Příkazy ──────────────────────────────────────────────────────────

    def _command(self, cmd, c, value, replies):
        async def go():
            await self.link.start()
            task = asyncio.ensure_future(self.link.command(cmd, c, value))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            for r in replies:
                self.fake.fire("wb/wallbox/last_cmd", json.dumps(r))
            return await task
        return self.run_async(go())

    def test_prikaz_ok(self):
        res = self._command("current", 1, 12,
                            [{"cmd": "current", "c": 1, "value": 12, "res": "ok"}])
        self.assertEqual(res, "ok")
        self.assertEqual(self.fake.published[-1], ("wb/wallbox/c1/current/set", "12", 1, False))

    def test_prikaz_temata(self):
        cases = [
            (("charging", 2, 0), ("wb/wallbox/c2/charging/set", "OFF", 1, False), 0),
            (("lock", 1, 1), ("wb/wallbox/c1/lock/set", "ON", 1, False), 1),
            (("pnc", 1, 0), ("wb/wallbox/c1/pnc/set", "OFF", 1, False), 0),
            (("loadbalance", 0, 6000), ("wb/wallbox/loadbalance/set", "6000", 1, False), 6000),
        ]
        for (cmd, c, value), expected, echo in cases:
            self.fake.published.clear()
            res = self._command(cmd, c, value,
                                [{"cmd": cmd, "c": c, "value": echo, "res": "ok"}])
            self.assertEqual(res, "ok", cmd)
            self.assertEqual(self.fake.published[-1], expected)

    def test_prikaz_odmitnut(self):
        res = self._command("current", 1, 12,
                            [{"cmd": "current", "c": 1, "value": 12, "res": "rejected"}])
        self.assertEqual(res, "rejected")

    def test_cizi_last_cmd_nepotvrdi(self):
        with mock.patch.object(mqtt_link, "BLE_CMD_TIMEOUT", 0.05):
            res = self._command("current", 1, 12, [
                {"cmd": "current", "c": 2, "value": 12, "res": "ok"},
                {"cmd": "lock", "c": 1, "value": 1, "res": "ok"},
                {"cmd": "current", "c": 1, "value": 10, "res": "ok"},
            ])
        self.assertEqual(res, "timeout")

    def test_retained_last_cmd_nepotvrdi(self):
        async def go():
            await self.link.start()
            task = asyncio.ensure_future(self.link.command("current", 1, 12))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.fake.fire("wb/wallbox/last_cmd",
                           json.dumps({"cmd": "current", "c": 1, "value": 12, "res": "ok"}),
                           retain=True)
            return await task
        with mock.patch.object(mqtt_link, "BLE_CMD_TIMEOUT", 0.05):
            self.assertEqual(self.run_async(go()), "timeout")

    def test_prikaz_timeout(self):
        with mock.patch.object(mqtt_link, "BLE_CMD_TIMEOUT", 0.05):
            res = self._command("current", 1, 12, [])
        self.assertEqual(res, "timeout")

    def test_prikaz_bez_startu(self):
        res = self.run_async(self.link.command("current", 1, 12))
        self.assertEqual(res, "offline")
        self.assertEqual(self.fake.published, [])

    def test_stop_dokonci_cekajici_prikaz(self):
        async def go():
            await self.link.start()
            task = asyncio.ensure_future(self.link.command("current", 1, 12))
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.link.stop()
            return await task
        self.assertEqual(self.run_async(go()), "offline")

    def test_stop(self):
        self.run_async(self.link.start())
        self._online()
        self.link.stop()
        self.assertEqual(self.fake.subs, {})
        self.assertFalse(self.link.online)
        self.assertFalse(self.link.started)
        self.assertIsNone(self.link.last_rx)
        self.assertEqual(self.link.state.build(), (None, None, None, None))

    def test_clear_data_necha_odber(self):
        # Při návratu do BLE nesmí zůstat data z minulé BLE session.
        self.run_async(self.link.start())
        self._online()
        self.link.clear_data()
        self.assertFalse(self.link.online)
        self.assertEqual(self.link.state.build(), (None, None, None, None))
        self.assertTrue(self.link.started)
        self.assertEqual(set(self.fake.subs), TOPICS)
        self.fake.fire("wb/wallbox/c1", C1)
        self.assertTrue(self.link.online)      # status/avail zůstaly

    # ─── Vynucení release podle režimu (zdroj pravdy = select v SCharge) ──

    def _releases(self):
        return [p for p in self.fake.published if p[0] == "wb/release/set"]

    def test_release_cil_se_posle_po_startu(self):
        async def go():
            await self.link.set_release_target(True)     # ještě nestartováno
            self.assertEqual(self._releases(), [])
            await self.link.start()
        self.run_async(go())
        self.assertEqual(self._releases(), [("wb/release/set", "ON", 1, False)])

    def test_release_zmena_cile(self):
        async def go():
            await self.link.start()
            self.assertEqual(self._releases(), [])        # bez cíle nic
            return await self.link.set_release_target(False)
        self.assertTrue(self.run_async(go()))
        self.assertEqual(self._releases(), [("wb/release/set", "OFF", 1, False)])

    def test_displej_online_znovu_vynuti(self):
        async def go():
            await self.link.set_release_target(True)
            await self.link.start()
            self.fake.fire("wb/status", "online", retain=True)   # retained po odběru
            await asyncio.sleep(0)
            self.assertEqual(len(self._releases()), 1)           # už poslal start()
            self.fake.fire("wb/status", "offline")               # LWT
            self.fake.fire("wb/status", "online")                # displej zpět
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.run_async(go())
        self.assertEqual(self._releases(), [("wb/release/set", "ON", 1, False)] * 2)

    def test_release_state_nesouhlasi_oprava(self):
        async def go():
            await self.link.set_release_target(False)
            await self.link.start()
            self.fake.fire("wb/release/state", "ON", retain=True)
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            self.fake.fire("wb/release/state", "OFF")
            await asyncio.sleep(0)
            await asyncio.sleep(0)
        self.run_async(go())
        self.assertEqual(self._releases(), [("wb/release/set", "OFF", 1, False)] * 2)

    def test_release_state_bez_cile_nic(self):
        async def go():
            await self.link.start()
            self.fake.fire("wb/release/state", "ON")
            self.fake.fire("wb/status", "online")
            await asyncio.sleep(0)
        self.run_async(go())
        self.assertEqual(self._releases(), [])

    def test_release_bez_mqtt(self):
        self.api.return_value = None
        self.assertFalse(self.run_async(self.link.set_release_target(True)))
        self.assertEqual(self.fake.published, [])


if __name__ == "__main__":
    unittest.main()
