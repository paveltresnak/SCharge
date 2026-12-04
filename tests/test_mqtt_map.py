"""Testy mapování JSON displeje (BLE most) na objekty protokolu wallboxu.

Spuštění: tools/test.sh tests.test_mqtt_map
"""
import unittest

from custom_components.scharge.mqtt_map import MqttState, parse_json, valid_prefix

C1 = {"u": 414.6, "i": 15.9, "p": 10.95, "e": 3.25, "t": "0:12:5", "st": "charging",
      "plug": True, "lock": True, "pnc": False, "cur": 16, "chg": "ON"}
DEV = {"lb": 14600, "total": 4229, "sessions": 3, "wifi_rssi": -50, "sw": "S1", "hw": "H1",
       "evse": "EU", "nwire": True, "nwire_closed": False, "mu": 230.1, "mi": 1.5, "mp": 0.3}


# Displej posílá vždy oba konektory; telemetrie se staví, až mají oba číselné `e`.
C2_IDLE = {"e": 0.0, "st": None}


class MqttStateTest(unittest.TestCase):

    def test_konektor(self):
        s = MqttState()
        s.set_connector(1, C1)
        s.set_connector(2, C2_IDLE)
        sd, ss, dd, nw = s.build()
        c = sd.connector_main
        self.assertEqual(c.voltage, 414.6)
        self.assertEqual(c.current, 15.9)
        self.assertEqual(c.power, 10.95)
        self.assertEqual(c.electric_work, 3.25)
        self.assertEqual(c.charging_time, "0:12:5")
        self.assertTrue(ss.connector_main.connection_status)
        self.assertEqual(ss.connector_main.charge_status, "charging")
        self.assertEqual(ss.connector_main.reserve_current, 16)
        self.assertIsNone(ss.connector_vice.charge_status)
        self.assertIsNone(dd)
        self.assertIsNone(nw)

    def test_zarizeni(self):
        s = MqttState()
        s.set_connector(1, C1)
        s.set_connector(2, C2_IDLE)
        s.set_device(DEV)
        sd, ss, dd, nw = s.build()
        self.assertEqual(dd.load_balance, 14600)
        self.assertEqual(dd.total_power, 4229)
        self.assertEqual(dd.charge_times, 3)
        self.assertEqual(dd.rssi, -50)
        self.assertEqual(dd.s_version, "S1")
        self.assertEqual(dd.h_version, "H1")
        self.assertEqual(dd.evse_type, "EU")
        self.assertTrue(dd.connector_main.lock_status)
        self.assertFalse(dd.connector_main.pnc_status)
        self.assertEqual(sd.meter_info.voltage, 230.1)
        self.assertEqual(sd.meter_info.current, 1.5)
        self.assertEqual(sd.meter_info.power, 0.3)
        self.assertTrue(nw.n_wire_exist)
        self.assertFalse(nw.n_wire_closed)

    def test_zarizeni_bez_konektoru(self):
        # Bez auta chodí c1/c2 jen při změně, `dev` á 60 s — zařízení musí jít
        # postavit i bez konektoru.
        s = MqttState()
        s.set_device(DEV)
        sd, ss, dd, nw = s.build()
        self.assertIsNone(sd)
        self.assertIsNone(ss)
        self.assertEqual(dd.load_balance, 14600)
        self.assertTrue(nw.n_wire_exist)

    def test_proud_mimo_session(self):
        s = MqttState()
        s.set_connector(1, {**C1, "cur": None, "st": "idle"})
        _, ss, _, _ = s.build()
        self.assertEqual(ss.connector_main.reserve_current, 0)
        self.assertIsNone(s.authorized_current(1))

    def test_authorized_current(self):
        s = MqttState()
        s.set_connector(1, C1)
        self.assertEqual(s.authorized_current(1), 16)
        s.set_connector(1, {**C1, "cur": 40})
        self.assertIsNone(s.authorized_current(1))
        s.set_connector(1, {**C1, "cur": "x"})
        self.assertIsNone(s.authorized_current(1))
        s.set_connector(1, {**C1, "cur": True})
        self.assertIsNone(s.authorized_current(1))
        self.assertIsNone(s.authorized_current(2))

    def test_neuplny_json(self):
        s = MqttState()
        s.set_connector(1, {"st": None})
        sd, ss, dd, _ = s.build()
        self.assertIsNone(ss.connector_main.charge_status)
        self.assertIsNone(sd)                      # bez telemetrie neznámo, ne nuly
        s.set_device({"lb": None, "sw": None})
        _, _, dd, nw = s.build()
        self.assertEqual(dd.load_balance, 0)
        self.assertFalse(dd.connector_main.lock_status)

    def test_null_telemetrie(self):
        # Displej ≥ 0.3.4 posílá před prvními daty (po startu / obnovení BLE) u/i/p/e/t = null.
        # Telemetrie pak musí být neznámá, ne nuly – jinak total_increasing energie spadne na 0 a HA
        # ji při návratu započítá podruhé.
        s = MqttState()
        bez = {**C1, "u": None, "i": None, "p": None, "e": None, "t": None}
        s.set_connector(1, bez)
        s.set_connector(2, bez)
        sd, ss, _, _ = s.build()
        self.assertIsNone(sd)
        self.assertIsNotNone(ss)
        s.set_connector(1, C1)
        self.assertIsNone(s.build()[0])            # konektor 2 ještě bez dat
        s.set_connector(2, C2_IDLE)
        sd, _, _, _ = s.build()
        self.assertEqual(sd.connector_main.electric_work, 3.25)

    def test_null_po_zpravach(self):
        # Reálné pořadí: c1 a c2 jsou dvě zprávy a build() běží po každé. Auto na konektoru 2 (12,3 kWh):
        # energie konektoru 2 nesmí nikdy ukázat 0.0 (reset total_increasing), jen hodnotu nebo neznámo.
        s = MqttState()
        c2 = {**C1, "e": 12.3}
        s.set_connector(1, {**C1, "e": 0.0})
        s.set_connector(2, c2)
        bez = {"u": None, "i": None, "p": None, "e": None, "t": None, "st": "charging", "plug": True}
        for n, data in ((1, {**C1, **bez}), (2, {**c2, **bez}), (1, {**C1, "e": 0.0}), (2, c2)):
            s.set_connector(n, data)
            sd = s.build()[0]
            if sd is not None:
                self.assertEqual(sd.connector_vice.electric_work, 12.3)

    def test_skutecne_zpravy_z_provozu(self):
        # Ověřené zprávy z provozu 2026-12-01 (p v kW, bez auta).
        s = MqttState()
        s.set_connector(1, {"u": 416.2, "i": 0.00, "p": 0.00, "e": 0.000, "t": "0:0:0",
                            "st": "idle", "plug": False, "lock": False, "pnc": True,
                            "cur": None, "chg": "OFF"})
        s.set_connector(2, C2_IDLE)
        s.set_device({"lb": 14600, "total": 62951, "sessions": 63, "wifi_rssi": -55,
                      "sw": "E3P3_H_1.1.1_R5190", "hw": "E3P3_V1.00", "evse": "EU",
                      "nwire": True, "nwire_closed": False, "mu": 0.0, "mi": 0.00, "mp": 0.0})
        sd, ss, dd, nw = s.build()
        self.assertEqual(sd.connector_main.voltage, 416.2)
        self.assertEqual(ss.connector_main.charge_status, "idle")
        self.assertFalse(ss.connector_main.connection_status)
        self.assertTrue(dd.connector_main.pnc_status)
        self.assertEqual(dd.total_power, 62951)
        self.assertEqual(dd.s_version, "E3P3_H_1.1.1_R5190")

    def test_clear(self):
        s = MqttState()
        s.set_connector(1, C1)
        s.set_device(DEV)
        s.clear()
        self.assertEqual(s.build(), (None, None, None, None))


class HelpersTest(unittest.TestCase):

    def test_parse_json(self):
        self.assertEqual(parse_json('{"a":1}'), {"a": 1})
        self.assertEqual(parse_json(b'{"a":1}'), {"a": 1})
        for bad in ("online", "[1]", "", None, b"\xff", "1", "null"):
            self.assertIsNone(parse_json(bad), bad)

    def test_valid_prefix(self):
        for ok in ("wallboxdisplej", "dum/wallbox", "a-b_c/D9"):
            self.assertTrue(valid_prefix(ok), ok)
        for bad in ("", "a/", "/a", "a+b", "a/#", "a b", "a//b", "x" * 65, None):
            self.assertFalse(valid_prefix(bad), bad)
        self.assertTrue(valid_prefix("x" * 64))


if __name__ == "__main__":
    unittest.main()
