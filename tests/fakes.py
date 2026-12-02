"""Testovací náhrady: MQTT integrace HA a MqttLink."""
from __future__ import annotations

from types import SimpleNamespace

from custom_components.scharge.mqtt_map import MqttState


class FakeMqtt:
    """Místo modulu `homeassistant.components.mqtt` (jen to, co MqttLink volá)."""

    def __init__(self, ready: bool = True) -> None:
        self.ready = ready
        self.subs: dict = {}
        self.published: list[tuple] = []

    async def async_wait_for_mqtt_client(self, hass) -> bool:
        return self.ready

    async def async_subscribe(self, hass, topic, msg_callback, qos=0, encoding="utf-8"):
        self.subs[topic] = msg_callback

        def unsubscribe():
            self.subs.pop(topic, None)
        return unsubscribe

    async def async_publish(self, hass, topic, payload, qos=0, retain=False, encoding="utf-8"):
        self.published.append((topic, payload, qos, retain))

    def fire(self, topic, payload, retain=False) -> None:
        cb = self.subs.get(topic)
        if cb is not None:
            cb(SimpleNamespace(topic=topic, payload=payload, retain=retain))


class FakeLink:
    """Místo MqttLink v testech koordinátoru."""

    def __init__(self) -> None:
        self.available = True
        self.started = False
        self.online = False
        self.last_rx = None
        self.state = MqttState()
        self.res = "ok"
        self.release_target = None
        self.releases: list[bool] = []
        self.commands: list[tuple] = []
        self.refreshed = 0
        self.cleared = 0
        self.cfgs: list[str] = []

    async def start(self) -> bool:
        if not self.available:
            return False
        if not self.started:
            self.started = True
            if self.release_target is not None:
                self.releases.append(self.release_target)
        return True

    async def set_display_cfg(self, payload: str) -> bool:
        self.cfgs.append(payload)
        return True

    def stop(self) -> None:
        self.started = False
        self.online = False

    def refresh(self) -> None:
        self.refreshed += 1

    def clear_data(self) -> None:
        self.cleared += 1
        self.state.clear()

    async def command(self, cmd, connector, value) -> str:
        self.commands.append((cmd, connector, value))
        return self.res

    async def set_release_target(self, on: bool) -> bool:
        self.release_target = on
        if not self.started:
            return False
        self.releases.append(on)
        return True
