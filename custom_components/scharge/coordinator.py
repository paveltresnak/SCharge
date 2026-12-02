"""
ScargeCoordinator — srdce integrace.

Běží jako background task v HA eventloop:
- WebSocket SERVER na konfigurovatelném portu (wallbox se k nám připojuje jako client)
- UDP broadcast loop na port 3050 (discovery trigger)
- Auto-ACK příchozích mt=5 zpráv
- Dispatch stavu entitám přes async_dispatcher_send

Režimy připojení (select „Připojení wallboxu“, uložené v entry.options):
- `wifi` — výše popsaný WS server + UDP broadcast (dnešní chování),
- `ble`  — WS server ani broadcast neběží (port uvolněný); data i příkazy jdou
  přes MQTT displeje ESP32-S3, který s wallboxem mluví po BLE (`MqttLink`),
- `off`  — nic neběží, wallbox je volný pro mobilní aplikaci.
Select je jediný zdroj pravdy i pro displej: integrace vždy vynucuje jeho
`release` (wifi/off → `ON` = displej pustí BLE, ble → `OFF`) — při startu,
při změně režimu, při návratu displeje online a při nesouhlasném
`release/state`. Bez integrace MQTT se v režimu wifi/off prostě nic neposílá.

Podporované TX příkazy (volané z entity):
- send_loadbalance(value_watts)
- send_electronic_lock(connector_id, purpose)
- send_pnc_set(connector_id, purpose)
- send_authorize(connector_id, purpose, current)
V režimu `ble` se posílají přes MQTT a výsledek je `res` z `last_cmd` displeje.
"""
import asyncio
import json
import logging
import socket
import time

import websockets

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_send

from .const import (
    ACK_TIMEOUT,
    DISPLAY_CFG_DEBOUNCE,
    DISPLAY_CFG_RESTORE_TIMEOUT,
    CONF_CONNECTION,
    CONF_CONNECTION_LAST,
    CONF_HOST,
    CONNECTION_MODES,
    DEFAULT_MQTT_PREFIX,
    MODE_BLE,
    MODE_OFF,
    MODE_WIFI,
    WATCHDOG_COOLDOWN,
    WATCHDOG_INTERVAL,
    WATCHDOG_STALE,
    DEFAULT_BROADCAST_ADDR,
    DEFAULT_BROADCAST_INTERVAL,
    DEFAULT_BROADCAST_PORT,
    DEFAULT_WS_PORT,
    DOMAIN,
    SIGNAL_UPDATE,
    WS_SUBPROTOCOL,
)
from .display_cfg import DisplayConfig
from .mqtt_link import MqttLink
from .protocol import Message, ProtocolState, chunk_message
from .actions import (
    DeviceData,
    SynchroData,
    SynchroStatus,
    NWireToDics,
    decode_payload,
    make_authorize,
    make_electronic_lock,
    make_load_balance,
    make_pnc_set,
)

_LOGGER = logging.getLogger(__name__)

# Pole payloadu, která stojí za to mít v logu u odmítnutého příkazu.
_LOG_FIELDS = ("purpose", "connectorId", "current", "value")


def _describe(msg) -> str:
    """'Authorize' -> 'Authorize(purpose=Stop, connectorId=2, current=6)'.

    Samotné msg.action je pro diagnostiku k ničemu — Authorize Start i Stop
    vypadají v logu stejně.
    """
    p = msg.payload if isinstance(msg.payload, dict) else {}
    bits = [f"{k}={p[k]}" for k in _LOG_FIELDS if k in p]
    return f"{msg.action}({', '.join(bits)})" if bits else str(msg.action)


class SchargeCoordinator:
    """Drží stav jednoho wallboxu, provozuje WS server + UDP broadcast."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        serial: str,
        host: str | None = None,
        ws_port: int = DEFAULT_WS_PORT,
        broadcast_addr: str = DEFAULT_BROADCAST_ADDR,
        broadcast_port: int = DEFAULT_BROADCAST_PORT,
        broadcast_interval: float = DEFAULT_BROADCAST_INTERVAL,
        mode: str = MODE_WIFI,
        last_active_mode: str = MODE_WIFI,
        mqtt_prefix: str = DEFAULT_MQTT_PREFIX,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.serial = serial
        self.host = host           # IP wallboxu — informativně + unicast UDP fallback
        self.ws_port = ws_port
        self.broadcast_addr = broadcast_addr
        self.broadcast_port = broadcast_port
        self.broadcast_interval = broadcast_interval

        self.signal_update = SIGNAL_UPDATE.format(entry_id=entry_id)

        # Aktuální stav (naplněný z wallbox telemetrie)
        self.device_data: DeviceData | None = None
        self.synchro_status: SynchroStatus | None = None
        self.synchro_data: SynchroData | None = None
        self.nwire: NWireToDics | None = None
        self.connected: bool = False        # WS session up?
        self.last_heartbeat: float | None = None
        self.last_update: float | None = None

        # Výsledky LoadBalance ACK — aby entity věděla že command prošel
        self.last_loadbalance_set: int | None = None

        # Poslední wallboxem POTVRZENÝ nabíjecí proud per konektor {1: 16, 2: 6}.
        # Používá switch nabíjení, aby při Start/Stop poslal smysluplný proud.
        self.last_authorized_current: dict[int, int] = {}

        # Poslední viděný chargeStatus per konektor — kvůli logování přechodů.
        # Slovník chargeStatus není zdokumentovaný; známe 'idle' a 'charging',
        # ale existují i mezistavy (kabel zapojený, session ukončená autem na
        # jeho limitu SoC). Právě v nich wallbox odmítá Authorize, takže když
        # uživatel hlásí „nejde to", je tohle první věc, kterou chceme vidět.
        self._last_charge_status: dict[int, str] = {}

        # Běžící WS client connection (k odeslání commandů)
        self._ws = None

        # Rozpracované příkazy čekající na ACK: uniqueId -> Future[bool].
        # Wallbox odpovídá na náš mt=5 ACKem mt=6 s payloadem {"result": bool}.
        self._pending_acks: dict[str, asyncio.Future] = {}

        # Background tasks
        self._ws_server = None
        self._ws_server_task: asyncio.Task | None = None
        self._broadcast_task: asyncio.Task | None = None
        self._watchdog_task: asyncio.Task | None = None

        # Kdy watchdog naposledy zasáhl (monotonic) — proti zacyklení.
        self._last_recycle: float | None = None

        # Bridge enabled — když False, HA drží krok stranou a nechá wallbox
        # mobilní aplikaci: UDP broadcast zastaven, aktivní WS zavřen A WS
        # server zastaven (port uvolněn).
        #
        # Port se MUSÍ uvolnit: wallbox si pamatuje poslední endpoint a dobývá
        # se tam bez ohledu na broadcast. Když server dál poslouchá, HA spojení
        # přijímá a neobsluhuje → desítky spojení ve FIN_WAIT1 a mrtvý link,
        # dokud nevyprší TCP timeouty (~3 min). S uvolněným portem dostane
        # wallbox RST, přestane hromadit a poslechne další broadcast (~20 s).
        self._bridge_enabled: bool = True

        # ProtocolState pro správu uniqueId a state tracking
        self._proto = ProtocolState(charge_box_sn=serial, user_id="1")

        # Režim připojení (wifi / ble / off) a poslední režim jiný než off
        # (kam se vrací „Můstek HA“ = on).
        self._mode = mode if mode in CONNECTION_MODES else MODE_WIFI
        self._last_active_mode = (last_active_mode
                                  if last_active_mode in (MODE_WIFI, MODE_BLE)
                                  else MODE_WIFI)
        if self._mode != MODE_OFF:
            self._last_active_mode = self._mode

        # BLE most přes MQTT displeje. Běží (je-li MQTT) ve všech režimech:
        # data bere koordinátor jen v `ble`, ale `release` displeje se vynucuje
        # vždy.
        self.mqtt_prefix = mqtt_prefix
        self._mqtt = MqttLink(hass, mqtt_prefix, self._on_mqtt_change)

        # Nastavení displeje (config entity → retained <prefix>/cfg). Entity se
        # po startu HA obnovují jedna po druhé — debounce z nich udělá jednu zprávu.
        self.display_cfg = DisplayConfig()
        self._cfg_timer: asyncio.TimerHandle | None = None
        self._cfg_restored: set[str] = set()
        self._cfg_task: asyncio.Task | None = None

    # ─── Lifecycle ─────────────────────────────────────────────────────────────

    async def async_start(self) -> None:
        """Spustit transport podle uloženého režimu a vynutit `release` displeje.

        wifi → WS server + UDP broadcast, displej `release ON` (až bude MQTT);
        ble  → WS ani broadcast se nespustí (port volný), MQTT + `release OFF`;
        off  → nic se nespouští, displej `release ON`.
        """
        _LOGGER.info("Starting SchargeCoordinator (SN=%s), režim %s",
                     self.serial, self._mode)
        if self._mode == MODE_WIFI:
            await self._start_ws_server()
            # UDP broadcast loop (jen pokud je bridge zapnutý)
            if self._bridge_enabled:
                self._start_broadcast_task()
        else:
            self._bridge_enabled = False

        await self._mqtt.set_release_target(self._mode != MODE_BLE)
        if self._mode == MODE_BLE:
            if not await self._mqtt.start():
                _LOGGER.error(
                    "Režim BLE most, ale integrace MQTT není k dispozici — entity "
                    "zůstanou nedostupné. Nastav integraci MQTT, nebo přepni "
                    "„Připojení wallboxu“ na Wi-Fi přímo.")
        else:
            # Bez MQTT (nebo než naběhne) se release prostě neposílá; start na
            # pozadí, ať čekání na MQTT klienta nebrzdí start integrace.
            self._start_mqtt_background()

        # Watchdog — běží pořád, sám si hlídá režim a stav bridge
        self._start_watchdog_task()

    def _start_mqtt_background(self) -> None:
        if not self._mqtt.started:
            self.hass.async_create_background_task(
                self._mqtt.start(), name=f"{DOMAIN}_mqtt_{self.entry_id}")

    async def _start_ws_server(self) -> None:
        """Internal: nastartovat WS server (obsadit port), pokud neběží."""
        if self._ws_server is not None:
            return
        self._ws_server = await websockets.serve(
            self._handle_connection,
            "0.0.0.0",
            self.ws_port,
            subprotocols=[WS_SUBPROTOCOL],
            ping_interval=None,   # wallbox nepodporuje WS ping
            ping_timeout=None,
            # Wallbox na close frame neodpovídá, takže každé zavření čekalo
            # výchozích 10 s a _stop_ws_server (timeout 3 s) pokaždé hlásil
            # „close timeout". 2 s stačí: když neodpoví hned, neodpoví vůbec.
            close_timeout=2,
        )
        _LOGGER.info("WS server listening on 0.0.0.0:%d", self.ws_port)

    async def _stop_ws_server(self) -> None:
        """Internal: zastavit WS server a UVOLNIT port.

        Wallbox neposílá graceful close → wait_closed() by čekal donekonečna,
        proto timeout.
        """
        if self._ws_server is None:
            return
        self._ws_server.close()
        try:
            await asyncio.wait_for(self._ws_server.wait_closed(), timeout=3)
        except asyncio.TimeoutError:
            _LOGGER.warning("WS server close timeout — forcing down")
        self._ws_server = None
        _LOGGER.info("WS server stopped, port %d released", self.ws_port)

    # ─── Watchdog mrtvého linku ────────────────────────────────────────────────

    def _start_watchdog_task(self) -> None:
        if self._watchdog_task is None or self._watchdog_task.done():
            self._watchdog_task = self.hass.async_create_background_task(
                self._watchdog_loop(),
                name=f"{DOMAIN}_watchdog_{self.entry_id}",
            )

    async def _stop_watchdog_task(self) -> None:
        if self._watchdog_task and not self._watchdog_task.done():
            self._watchdog_task.cancel()
            try:
                await self._watchdog_task
            except asyncio.CancelledError:
                pass
        self._watchdog_task = None

    async def _watchdog_loop(self) -> None:
        """Hlídá TICHÝ link: TCP drží, ale wallbox přestal posílat data.

        Bez tohohle se HA tváří `connected=True` a servíruje zastaralé hodnoty
        klidně hodiny — pozorováno naživo 2026-07-16: 101 minut mrtvo, auto
        celou dobu nabíjelo a regulační automatika jela na starých číslech.
        Ani jeden signál to nenaznačil, protože z pohledu TCP bylo vše v pořádku.
        """
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            try:
                if not self._mqtt.started:
                    # MQTT mohlo naběhnout až po nás → dohnat odběr a release.
                    await self._mqtt.start()
                if self._mode == MODE_BLE:
                    self._mqtt.refresh()  # stárnutí dat displeje; WS se nehlídá
                    continue
                if not self._bridge_enabled:
                    continue          # uživatel chce mít wallbox uvolněný pro mobil
                if self._ws is None or self.last_update is None:
                    continue          # bez session není co hlídat — řeší broadcast
                age = time.time() - self.last_update
                if age < WATCHDOG_STALE:
                    continue
                now = time.monotonic()
                if self._last_recycle is not None and now - self._last_recycle < WATCHDOG_COOLDOWN:
                    continue          # nedávno jsme zasáhli, dej tomu čas
                _LOGGER.warning(
                    "Wallbox mlčí %.0f s, ale TCP session drží → mrtvý link. "
                    "Restartuji WS server (uvolním port %d), wallbox se vrátí "
                    "po dalším broadcastu.", age, self.ws_port)
                self._last_recycle = now
                await self._restart_link()
            except asyncio.CancelledError:
                raise
            except Exception:
                _LOGGER.exception("Watchdog selhal — pokračuji dál")

    async def _restart_link(self) -> None:
        """Uvolnit port a postavit server znovu — BEZ sáhnutí na bridge switch.

        Přesně ten postup, který na mrtvý link zabírá (ověřeno: návrat do ~40 s).
        Samotné zavření WS session nestačí: wallbox si pamatuje endpoint a
        připojil by se zpět na pořád poslouchající server. Port musí zmizet,
        aby dostal RST a poslechl broadcast.

        `_bridge_enabled` schválně neměníme — je to interní zotavení, ne
        uživatelův záměr, takže switch „Můstek HA" nemá blikat.
        """
        await self._stop_broadcast_task()
        if self._ws is not None:
            # Link je mrtvý, slušné zavření by jen čekalo na odpověď, která
            # nepřijde. Utnout TCP rovnou — jinak spojení visí v serveru až do
            # TCP timeoutu a zdržuje i jeho zastavení.
            self._abort(self._ws)
            self._ws = None
        await self._stop_ws_server()
        self._fail_pending_acks("link recycled by watchdog")
        self.connected = False
        self._notify_entities()

        await asyncio.sleep(2)        # ať se port opravdu uvolní

        await self._start_ws_server()
        self._start_broadcast_task()
        _LOGGER.info("Link restartován, čekám na návrat wallboxu")

    @staticmethod
    def _abort(websocket) -> None:
        """Okamžitě zavřít TCP spojení bez WS close handshaku."""
        transport = getattr(websocket, "transport", None)
        if transport is not None:
            transport.abort()

    # ─── Bridge enable/disable (pro sdílení wallboxu s mobilní app) ─────────

    @property
    def bridge_enabled(self) -> bool:
        """Běží Wi-Fi transport (WS server + broadcast)?"""
        return self._bridge_enabled

    # ─── Režim připojení ───────────────────────────────────────────────────

    @property
    def mode(self) -> str:
        return self._mode

    @property
    def last_active_mode(self) -> str:
        """Poslední režim jiný než `off` — kam se vrací „Můstek HA“ = on."""
        return self._last_active_mode

    async def async_set_mode(self, mode: str) -> None:
        """Přepnout režim připojení (select „Připojení wallboxu“).

        Pořadí je důležité: Wi-Fi a BLE wallboxu se vylučují. Do BLE se nejdřív
        uvolní port 41515 a teprve pak displej dostane `release OFF`; z BLE na
        Wi-Fi nejdřív `release ON` (displej pustí BLE) a pak se zabere port.
        BLE bez MQTT → HomeAssistantError a nic se nezmění.
        """
        if mode not in CONNECTION_MODES:
            raise ValueError(f"neznámý režim připojení {mode!r}")
        old = self._mode
        if mode == old:
            if mode == MODE_BLE and not self._mqtt.started:
                await self._start_ble_or_raise()
                self._on_mqtt_change()
            return

        if mode == MODE_BLE:
            await self._start_ble_or_raise()

        _LOGGER.info("Připojení wallboxu: %s → %s", old, mode)
        # Opustit starý režim
        if old == MODE_WIFI:
            await self.pause_bridge()
        # Vstoupit do nového
        if mode == MODE_WIFI:
            await self._mqtt.set_release_target(True)
            await self.resume_bridge()
        elif mode == MODE_BLE:
            self._mqtt.clear_data()       # žádná data z minulé BLE session
            await self._mqtt.set_release_target(False)
        else:
            await self._mqtt.set_release_target(True)
        if mode != MODE_BLE:
            self._start_mqtt_background()  # release dorazí, až bude MQTT

        self._mode = mode
        if mode != MODE_OFF:
            self._last_active_mode = mode

        self.device_data = None
        self.synchro_status = None
        self.synchro_data = None
        self.nwire = None
        self.connected = False

        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is not None:
            self.hass.config_entries.async_update_entry(entry, options={
                **entry.options,
                CONF_CONNECTION: self._mode,
                CONF_CONNECTION_LAST: self._last_active_mode,
            })
        self._notify_entities()

    async def _start_ble_or_raise(self) -> None:
        if not await self._mqtt.start():
            raise HomeAssistantError(
                "BLE most potřebuje integraci MQTT (a displej připojený k brokeru). "
                "Integrace MQTT není nastavená nebo nedostupná — připojení wallboxu "
                "zůstává beze změny.")

    def _on_mqtt_change(self) -> None:
        """Změna stavu z MQTT displeje — platí jen v režimu `ble`."""
        if self._mode != MODE_BLE:
            return
        self.connected = self._mqtt.online
        (self.synchro_data, self.synchro_status,
         self.device_data, self.nwire) = self._mqtt.state.build()
        self.last_update = self._mqtt.last_rx
        self._log_status_transitions()
        for cid in (1, 2):
            cur = self._mqtt.state.authorized_current(cid)
            if cur is not None:
                self.last_authorized_current[cid] = cur
        self._notify_entities()

    def _start_broadcast_task(self) -> None:
        """Internal: spustit broadcast task, pokud neběží."""
        if self._broadcast_task is None or self._broadcast_task.done():
            self._broadcast_task = self.hass.async_create_background_task(
                self._broadcast_loop(),
                name=f"{DOMAIN}_broadcast_{self.entry_id}",
            )

    async def _stop_broadcast_task(self) -> None:
        """Internal: zastavit broadcast task, pokud běží."""
        if self._broadcast_task and not self._broadcast_task.done():
            self._broadcast_task.cancel()
            try:
                await self._broadcast_task
            except asyncio.CancelledError:
                pass
        self._broadcast_task = None

    async def pause_bridge(self) -> None:
        """Uvolnit wallbox pro mobilní aplikaci.

        Zastaví UDP broadcast, zavře aktivní WS a ZASTAVÍ WS SERVER (uvolní port).

        Uvolnění portu je nutné, ne kosmetika: wallbox si pamatuje poslední
        endpoint a připojuje se tam bez ohledu na to, kdo broadcastuje. Když
        server dál poslouchá, HA jeho spojení přijímá, ale neobsluhuje →
        hromadí se desítky spojení ve FIN_WAIT1 a link je mrtvý, dokud
        nevyprší TCP timeouty (~3 min). To postihlo i samotný toggle
        pause→resume. S uvolněným portem dostane wallbox RST a poslechne
        další broadcast (mobilní app, nebo náš po resume_bridge).
        """
        if not self._bridge_enabled:
            return
        _LOGGER.info("Bridge paused — releasing wallbox for mobile app")
        self._bridge_enabled = False
        await self._stop_broadcast_task()
        if self._ws is not None:
            try:
                await asyncio.wait_for(self._ws.close(), timeout=2)
            except (asyncio.TimeoutError, Exception) as e:
                _LOGGER.debug("WS close timed out during bridge pause: %s", e)
            self._ws = None
        await self._stop_ws_server()
        self._fail_pending_acks("bridge paused")
        self.connected = False
        self._notify_entities()

    async def resume_bridge(self) -> None:
        """Obnovit HA ↔ wallbox spojení po pause_bridge().

        Nastartuje WS server zpět (zabere port) a obnoví broadcast. Wallbox se
        typicky vrátí do ~20 s.
        """
        if self._bridge_enabled:
            return
        _LOGGER.info("Bridge resumed — restarting WS server + UDP broadcast discovery")
        self._bridge_enabled = True
        await self._start_ws_server()
        self._start_broadcast_task()
        # WS connect nás najde sám přes další broadcast cyklus (3 s)
        self._notify_entities()

    # ─── Nastavení displeje ─────────────────────────────────────────────────────

    def update_display_cfg(self, **changes) -> None:
        """Změnit pole nastavení displeje; publikace za DISPLAY_CFG_DEBOUNCE s."""
        self._set_display_cfg(changes)
        self._schedule_display_cfg(DISPLAY_CFG_DEBOUNCE)

    def restore_display_cfg(self, key: str, value) -> None:
        """Hodnota obnovená entitou po startu.

        Publikuje se, až se obnoví všechny entity (pak s debounce), aby displej
        nedostal zprávu s výchozími hodnotami entit, které ještě nenaběhly;
        nejpozději po DISPLAY_CFG_RESTORE_TIMEOUT s od první obnovy.
        """
        self._set_display_cfg({key: value})
        self._cfg_restored.add(key)
        if self._cfg_restored >= DisplayConfig.keys():
            self._schedule_display_cfg(DISPLAY_CFG_DEBOUNCE)
        elif self._cfg_timer is None:
            self._schedule_display_cfg(DISPLAY_CFG_RESTORE_TIMEOUT)

    def _set_display_cfg(self, changes: dict) -> None:
        unknown = set(changes) - DisplayConfig.keys()
        if unknown:
            raise KeyError(f"neznámé nastavení displeje: {sorted(unknown)}")
        for k, v in changes.items():
            setattr(self.display_cfg, k, v)

    def _schedule_display_cfg(self, delay: float) -> None:
        if self._cfg_timer is not None:
            self._cfg_timer.cancel()
        self._cfg_timer = asyncio.get_running_loop().call_later(
            delay, self._publish_display_cfg)

    def _publish_display_cfg(self) -> None:
        self._cfg_timer = None
        self._cfg_task = asyncio.get_running_loop().create_task(
            self._mqtt.set_display_cfg(self.display_cfg.payload()))

    async def async_stop(self) -> None:
        """Zastavit vše. Must not block indefinitely — wallbox often doesn't
        close WS gracefully, so we use timeouts."""
        _LOGGER.info("Stopping SchargeCoordinator")
        # 0. Watchdog první — ať nezasahuje během teardownu
        await self._stop_watchdog_task()
        # 1. Cancel UDP broadcast first
        await self._stop_broadcast_task()
        # 2. Close active WS connection (unblocks wait_closed below)
        if self._ws is not None:
            try:
                await asyncio.wait_for(self._ws.close(), timeout=2)
            except (asyncio.TimeoutError, Exception) as e:
                _LOGGER.debug("WS close timed out/failed: %s", e)
            self._ws = None
        # 3. Close WS server with timeout
        await self._stop_ws_server()
        self._fail_pending_acks("coordinator stopped")
        if self._cfg_timer is not None:
            self._cfg_timer.cancel()
            self._cfg_timer = None
        self._mqtt.stop()
        self.connected = False
        self._notify_entities()

    # ─── UDP broadcast ─────────────────────────────────────────────────────────

    async def _broadcast_loop(self) -> None:
        """Periodický UDP broadcast pro wallbox discovery."""
        # Bind na source port 3050 — KRITICKÉ, jinak wallbox ignoruje
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        udp.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            udp.bind(("0.0.0.0", self.broadcast_port))
        except OSError as e:
            _LOGGER.error("Cannot bind UDP port %d: %s — discovery nebude fungovat",
                          self.broadcast_port, e)
            udp.close()
            return

        _LOGGER.info("UDP broadcast bound to port %d, interval %.1fs",
                     self.broadcast_port, self.broadcast_interval)

        try:
            while True:
                # Zjistit vlastní IP (adresa v LAN, kam má wallbox připojit)
                my_ip = self._get_lan_ip()
                payload = {
                    "messageTypeId": "5",
                    "uniqueId": str(int(time.time() * 1000)),
                    "action": "UDPHandShake",
                    "payload": {
                        "label": "APP",
                        "chargeBoxSN": self.serial,
                        "iPAddress": f"{my_ip}:{self.ws_port}",
                    },
                }
                msg = json.dumps(payload, separators=(",", ":")).encode()
                # Broadcast
                try:
                    udp.sendto(msg, (self.broadcast_addr, self.broadcast_port))
                except Exception as e:
                    _LOGGER.warning("UDP broadcast send failed: %s", e)
                # Unicast na IP wallboxu (fallback pro sítě, kde broadcast nefunguje)
                if self.host:
                    try:
                        udp.sendto(msg, (self.host, self.broadcast_port))
                    except Exception as e:
                        _LOGGER.debug("UDP unicast send failed: %s", e)
                await asyncio.sleep(self.broadcast_interval)
        except asyncio.CancelledError:
            _LOGGER.info("UDP broadcast loop cancelled")
            raise
        finally:
            udp.close()

    @staticmethod
    def _get_lan_ip() -> str:
        """Získat IP adresu pro LAN (kam má wallbox připojit zpět)."""
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
        except Exception:
            return "127.0.0.1"
        finally:
            s.close()

    # ─── WebSocket handler ─────────────────────────────────────────────────────

    async def _handle_connection(self, websocket) -> None:
        """Nová WS session z wallboxu."""
        try:
            path = websocket.request.path
        except Exception:
            path = "?"
        peer = getattr(websocket, "remote_address", "?")
        _LOGGER.info("WS connect from %s path=%s subprotocol=%s",
                     peer, path, websocket.subprotocol)

        # Pokud už máme aktivní session, starou zahodíme — a utneme, protože
        # wallbox ji sám nezavře a visela by v serveru až do TCP timeoutu.
        # DEBUG úroveň — reconnect je normální chování wallboxu.
        if self._ws is not None and self._ws is not websocket:
            _LOGGER.debug("Overwriting existing WS session (normal reconnect)")
            self._abort(self._ws)

        self._ws = websocket
        self.connected = True
        # Nové spojení je samo o sobě známka života. Bez tohohle by watchdog
        # počítal stáří od poslední zprávy STARÉ session a mohl by čerstvě
        # připojený wallbox shodit dřív, než stihne cokoli poslat.
        self.last_update = time.time()
        self._learn_host(peer)
        self._notify_entities()

        try:
            async for raw in websocket:
                if not isinstance(raw, str):
                    _LOGGER.debug("Binary frame ignored (%d B)", len(raw))
                    continue
                await self._handle_message(raw)
        except websockets.exceptions.ConnectionClosed as e:
            _LOGGER.info("WS closed: %s", e)
        except Exception as e:
            _LOGGER.exception("WS handler error: %s", e)
        finally:
            if self._ws is websocket:
                self._ws = None
                self.connected = False
                # Nenech příkazy viset do timeoutu — odpověď už nepřijde.
                self._fail_pending_acks("WS session closed")
                self._notify_entities()

    def _learn_host(self, peer) -> None:
        """Převzít IP wallboxu z příchozího WS spojení.

        IP zadaná při instalaci slouží jen pro unicast UDP (záloha, když
        broadcast neprojde). Wallbox ji ale dostává z DHCP a může se změnit —
        pak by unicast chodil na cizí adresu a nikdo by si toho nevšiml, dokud
        nepřestane fungovat broadcast. Skutečnou adresu známe z WS spojení,
        tak ji uložíme i do nastavení integrace.
        """
        ip = peer[0] if isinstance(peer, tuple) and peer else None
        if not ip or ip == self.host:
            return
        _LOGGER.info("Wallbox se připojil z %s (v nastavení %s) — aktualizuji IP",
                     ip, self.host)
        self.host = ip
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is not None:
            self.hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_HOST: ip})

    async def _handle_message(self, raw: str) -> None:
        """Zpracovat jednu přijatou JSON zprávu."""
        try:
            msg = Message.from_json(raw)
        except (ValueError, json.JSONDecodeError) as e:
            _LOGGER.warning("Malformed message: %s", e)
            return

        self.last_update = time.time()

        if msg.is_ack:
            _LOGGER.debug("ACK received for uniqueId=%s payload=%s",
                          msg.unique_id, msg.payload)
            fut = self._pending_acks.pop(msg.unique_id, None)
            if fut is not None and not fut.done():
                # Wallbox vrací {"chargeBoxSN": ..., "result": true/false}.
                # Chybějící "result" bereme jako úspěch — starší firmware ho
                # nemusí posílat a dřív jsme ACK stejně nečetli.
                result = True
                if isinstance(msg.payload, dict) and "result" in msg.payload:
                    result = bool(msg.payload["result"])
                fut.set_result(result)
            return

        if not msg.is_request:
            return

        # Auto-ACK každý mt=5 request
        ack = Message(
            message_type_id="6",
            unique_id=msg.unique_id,
            payload={"chargeBoxSN": self.serial},
        )
        try:
            await self._send_message(ack)
        except Exception as e:
            _LOGGER.warning("Failed to send ACK: %s", e)

        # Dispatch podle action
        action = msg.action
        payload = decode_payload(msg)

        if action == "Heartbeat":
            self.last_heartbeat = time.time()
        elif action == "DeviceData" and payload is not None:
            self.device_data = payload
        elif action == "SynchroStatus" and payload is not None:
            self.synchro_status = payload
            self._log_status_transitions()
        elif action == "SynchroData" and payload is not None:
            self.synchro_data = payload
        elif action == "NWireToDics" and payload is not None:
            self.nwire = payload
        else:
            _LOGGER.debug("Unhandled action: %s", action)

        self._notify_entities()

    # ─── Stav konektorů ────────────────────────────────────────────────────────

    def connector_attr(self, connector_id: int, attr: str):
        """Pole konektoru (1/2) ze SynchroStatus, fallback DeviceData.

        Wire protokol používá connectorMain/connectorVice; v UI čísla 1/2.
        """
        if connector_id == 1:
            ss = self.synchro_status.connector_main if self.synchro_status else None
            dd = self.device_data.connector_main if self.device_data else None
        else:
            ss = self.synchro_status.connector_vice if self.synchro_status else None
            dd = self.device_data.connector_vice if self.device_data else None
        for src in (ss, dd):
            if src is not None and hasattr(src, attr):
                return getattr(src, attr)
        return None

    def connector_status(self, connector_id: int) -> str | None:
        """Aktuální chargeStatus konektoru (1/2): idle / wait / charging."""
        return self.connector_attr(connector_id, "charge_status")

    def _log_status_transitions(self) -> None:
        """Zaloguj KAŽDOU změnu chargeStatus na INFO.

        Slovník chargeStatus není zdokumentovaný a wallbox odmítá Authorize
        právě v neznámých mezistavech. Bez tohohle logu se z hlášení „nejde to"
        nedá zjistit, v jakém stavu konektor byl — a stav se do té doby nikde
        nezaznamenával.
        """
        for cid in (1, 2):
            st = self.connector_status(cid)
            if st is None:
                continue
            prev = self._last_charge_status.get(cid)
            if prev != st:
                self._last_charge_status[cid] = st
                _LOGGER.info("Konektor %d: chargeStatus %s → %s", cid, prev or "?", st)

    # ─── TX helpers (volané z entity) ──────────────────────────────────────────

    async def _send_message(self, msg: Message) -> bool:
        """Odeslat zprávu přes aktuální WS. Vrátí True, když odešla.

        POZOR: nečeká na ACK — sem patří jen naše odpovědi (mt=6) na požadavky
        wallboxu. Pro příkazy (mt=5) použij _send_and_wait, jinak se neuvidí,
        že je wallbox odmítl.
        """
        if self._ws is None:
            _LOGGER.warning("No active WS session, can't send %s", msg)
            return False
        try:
            await self._ws.send(msg.to_json())
            return True
        except Exception as e:
            _LOGGER.error("send failed: %s", e)
            return False

    def _fail_pending_acks(self, reason: str) -> None:
        """Dokončit všechny čekající ACK futures jako neúspěch (link padl)."""
        for uid, fut in list(self._pending_acks.items()):
            if not fut.done():
                _LOGGER.debug("Pending ACK uid=%s failed: %s", uid, reason)
                fut.set_result(False)
        self._pending_acks.clear()

    async def _send_and_wait(self, msg: Message, timeout: float = ACK_TIMEOUT) -> bool:
        """Odeslat příkaz (mt=5) a počkat na ACK wallboxu.

        Vrací skutečné potvrzení z pole `result` v ACK, ne jen „bajty odešly".
        Wallbox odpovídá typicky do ~0,3 s; `result: False` vrací např. když na
        konektoru není auto/session.
        """
        fut: asyncio.Future = self.hass.loop.create_future()
        self._pending_acks[msg.unique_id] = fut
        if not await self._send_message(msg):
            self._pending_acks.pop(msg.unique_id, None)
            return False
        try:
            result = await asyncio.wait_for(fut, timeout=timeout)
        except asyncio.TimeoutError:
            _LOGGER.warning("Bez ACK do %.1f s (uid=%s, action=%s) — beru jako neúspěch",
                            timeout, msg.unique_id, msg.action)
            return False
        finally:
            self._pending_acks.pop(msg.unique_id, None)
        if not result:
            _LOGGER.warning("Wallbox ODMÍTL %s (result=false, uid=%s) — nic neudělal. "
                            "Stav konektorů: %s. Wallbox příkaz přijme jen ve stavu, kdy "
                            "dává smysl (Stop když session běží, Start když ji lze založit).",
                            _describe(msg), msg.unique_id, self.status_summary())
        return result

    def status_summary(self) -> str:
        """'k1=idle, k2=charging' — kontext do hlášky o odmítnutí."""
        bits = [f"k{cid}={self.connector_status(cid) or '?'}" for cid in (1, 2)]
        return ", ".join(bits)

    async def _ble_command(self, cmd: str, connector: int, value: int) -> bool:
        """Příkaz přes displej (režim ble). True jen pro `res == "ok"`."""
        _LOGGER.info("TX BLE %s(c=%d, %d)", cmd, connector, value)
        res = await self._mqtt.command(cmd, connector, value)
        if res != "ok":
            _LOGGER.warning("Příkaz přes BLE most %s(c=%d, %d) neprošel: res=%s. "
                            "Stav konektorů: %s.", cmd, connector, value, res,
                            self.status_summary())
        return res == "ok"

    async def send_loadbalance(self, watts: int) -> bool:
        """Poslat LoadBalance příkaz. Vrací potvrzení wallboxu."""
        if self._mode == MODE_BLE:
            ok = await self._ble_command("loadbalance", 0, watts)
            if ok:
                self.last_loadbalance_set = watts
            return ok
        msg = make_load_balance(self._proto, watts)
        _LOGGER.info("TX LoadBalance(%d W) uid=%s", watts, msg.unique_id)
        ok = await self._send_and_wait(msg)
        if ok:
            self.last_loadbalance_set = watts
        return ok

    async def send_authorize(self, connector_id: int, purpose: str, current: int) -> bool:
        """Start/Stop charging session at given current (A). Vrací potvrzení wallboxu.

        Calling Start during active charging re-authorizes the session with a new
        current limit — this is how we throttle per-connector amperage for
        PV-driven modulation (more granular than building-level LoadBalance).
        """
        if self._mode == MODE_BLE:
            if purpose == "Start":
                # Stejně jako po Wi-Fi: Authorize Start s proudem (zakládá session).
                ok = await self._ble_command("current", connector_id, current)
            elif purpose == "Stop":
                ok = await self._ble_command("charging", connector_id, 0)
            else:
                raise ValueError("purpose must be 'Start' or 'Stop'")
            if ok:
                self.last_authorized_current[connector_id] = current
            return ok
        msg = make_authorize(self._proto, connector_id, purpose, current)
        _LOGGER.info("TX Authorize(c=%d, %s, %d A) uid=%s",
                     connector_id, purpose, current, msg.unique_id)
        ok = await self._send_and_wait(msg)
        if ok:
            self.last_authorized_current[connector_id] = current
        return ok

    async def send_electronic_lock(self, connector_id: int, purpose: str) -> bool:
        """Lock/unlock electronic latch na konektoru. Vrací potvrzení wallboxu."""
        if self._mode == MODE_BLE:
            if purpose not in ("lock", "unlock"):
                raise ValueError("purpose must be 'lock' or 'unlock'")
            return await self._ble_command("lock", connector_id,
                                           1 if purpose == "lock" else 0)
        msg = make_electronic_lock(self._proto, connector_id, purpose)
        _LOGGER.info("TX ElectronicLock(c=%d, %s) uid=%s",
                     connector_id, purpose, msg.unique_id)
        return await self._send_and_wait(msg)

    async def send_pnc_set(self, connector_id: int, purpose: str) -> bool:
        """Open/close Plug-and-Charge. Vrací potvrzení wallboxu."""
        if self._mode == MODE_BLE:
            if purpose not in ("open", "close"):
                raise ValueError("purpose must be 'open' or 'close'")
            return await self._ble_command("pnc", connector_id,
                                           1 if purpose == "open" else 0)
        msg = make_pnc_set(self._proto, connector_id, purpose)
        _LOGGER.info("TX PnCSet(c=%d, %s) uid=%s",
                     connector_id, purpose, msg.unique_id)
        return await self._send_and_wait(msg)

    # ─── Notifikace entit ─────────────────────────────────────────────────────

    def _notify_entities(self) -> None:
        """Oznámit všem entitám, že se stav změnil."""
        async_dispatcher_send(self.hass, self.signal_update)
