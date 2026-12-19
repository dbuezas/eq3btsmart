"""The thermostat's screen, live, for the screen card: a websocket subscription, and its buttons.

The 2.0x firmware sends the screen whenever it changes while a lease runs (`23 01`, 10 seconds;
PROTOCOL.md 5.5). One ScreenMirror per thermostat holds the lease while at least one card watches:
the renewals also keep the link open, and the last card to leave ends it (`23 02`), after which the
link closes as after any request. A lease keeps the thermostat awake, so it pauses after IDLE without
a press (a wall tablet left on the card), until a card wakes it.

The one thing that decides is `wanted` (watchers, and not paused). Every event (a watcher comes or
goes, a press, a wake) calls `_reconcile`, which starts the renewal loop or lets it end. The loop
looks at `wanted` again before each renewal, never at a copy taken earlier.
"""
from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable

import voluptuous as vol

from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import config_validation as cv, entity_registry as er

from .const import DOMAIN
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

_LOGGER = logging.getLogger(__name__)

RENEW = 4.0  # seconds; the lease lasts 10, so one lost renewal is survived
IDLE = 10 * 60  # seconds without a press (or a new card) before the mirror pauses
MIRRORS = f"{DOMAIN}_screens"


class ScreenMirror:
    def __init__(self, hass: HomeAssistant, entry: ConfigEntry, thermostat: Thermostat) -> None:
        self._hass = hass
        self._entry = entry
        self.thermostat = thermostat
        self._watchers: dict[int, Callable[[dict], None]] = {}
        self._next_id = 0
        self._last_activity = time.monotonic()
        self.paused = False
        self.live: bool | None = None  # the last renewal was answered; None before the first
        self._task: asyncio.Task | None = None
        self._changed = asyncio.Event()
        self._closed = False
        entry.async_on_unload(thermostat.register_screen_callback(lambda _: self._publish()))
        entry.async_on_unload(self._close)

    @property
    def wanted(self) -> bool:
        return bool(self._watchers) and not self.paused and not self._closed

    def state(self) -> dict:
        """What a card shows: the whole of it in every message, so a card keeps no other copy."""
        screen = self.thermostat.screen
        return {"segments": screen.hex() if screen else None, "live": self.live, "paused": self.paused}

    @callback
    def watch(self, send: Callable[[dict], None]) -> Callable[[], None]:
        self._next_id += 1
        key = self._next_id
        self._watchers[key] = send
        self.touch()
        send(self.state())

        @callback
        def unwatch() -> None:
            self._watchers.pop(key, None)
            self._reconcile()

        return unwatch

    @callback
    def touch(self) -> None:
        """Someone is using it: a new card, a press, or a wake. Ends a pause."""
        self._last_activity = time.monotonic()
        if self.paused:
            self.paused = False
            self._publish()
        self._reconcile()

    @callback
    def _publish(self) -> None:
        state = self.state()
        for send in list(self._watchers.values()):
            send(state)

    @callback
    def _reconcile(self) -> None:
        if self.wanted and self._task is None:
            # A new run: not answered yet, whatever the last run ended on. Said before the task
            # starts, so no card is told "connected" by the state a past run left.
            self.live = None
            self._publish()
            self._task = self._entry.async_create_background_task(
                self._hass, self._run(), f"{DOMAIN} screen {self.thermostat.name}"
            )
        self._changed.set()  # a running loop looks at `wanted` again now

    async def _run(self) -> None:
        try:
            while self.wanted:
                if time.monotonic() - self._last_activity > IDLE:
                    self.paused = True
                    self._publish()
                    break
                try:
                    await self.thermostat.async_screen_lease()
                    self.live = True
                except Exception as ex:  # noqa: BLE001
                    _LOGGER.debug("[%s] screen lease not answered: %s", self.thermostat.name, ex)
                    self.live = False
                self._publish()
                self._changed.clear()
                try:
                    await asyncio.wait_for(self._changed.wait(), RENEW)
                except TimeoutError:
                    pass
            if not self._closed:
                await self.thermostat.async_screen_cancel()
        except Exception as ex:  # noqa: BLE001
            _LOGGER.debug("[%s] screen cancel not sent: %s", self.thermostat.name, ex)
        finally:
            self._task = None
            if self.wanted:  # a card came back while the lease was being ended
                self._reconcile()

    @callback
    def _close(self) -> None:
        self._closed = True
        self._changed.set()
        for send in list(self._watchers.values()):
            send({"closed": True})
        self._watchers.clear()


@callback
def async_setup_screen(hass: HomeAssistant, entry: ConfigEntry, thermostat: Thermostat) -> None:
    mirrors = hass.data.setdefault(MIRRORS, {})
    mirrors[entry.entry_id] = ScreenMirror(hass, entry, thermostat)

    @callback
    def forget() -> None:
        mirrors.pop(entry.entry_id, None)

    entry.async_on_unload(forget)


@callback
def async_register_screen_api(hass: HomeAssistant) -> None:
    websocket_api.async_register_command(hass, ws_subscribe)
    websocket_api.async_register_command(hass, ws_press)
    websocket_api.async_register_command(hass, ws_wake)


def _mirror(hass: HomeAssistant, connection, msg) -> ScreenMirror | None:
    entity = er.async_get(hass).async_get(msg["entity_id"])
    mirror = entity and entity.platform == DOMAIN and hass.data.get(MIRRORS, {}).get(entity.config_entry_id)
    if not mirror:
        connection.send_error(msg["id"], "not_found", f"{msg['entity_id']} is not an eQ-3 thermostat of {DOMAIN}")
        return None
    if mirror.thermostat.custom_firmware is False:
        connection.send_error(msg["id"], "not_supported", "The screen needs the 2.0x firmware")
        return None
    return mirror


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/screen/subscribe", vol.Required("entity_id"): cv.entity_id}
)
@callback
def ws_subscribe(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if not (mirror := _mirror(hass, connection, msg)):
        return
    connection.send_result(msg["id"])
    connection.subscriptions[msg["id"]] = mirror.watch(
        lambda state: connection.send_message(websocket_api.event_message(msg["id"], state))
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/screen/press",
        vol.Required("entity_id"): cv.entity_id,
        # A button, a wheel detent, or the child-lock grip (PROTOCOL.md 5.8).
        vol.Required("what"): vol.In([1, 2, 3, 4, 5, 0x86]),
        vol.Optional("hold", default=0): vol.All(int, vol.Range(0, 4)),
    }
)
@websocket_api.async_response
async def ws_press(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if not (mirror := _mirror(hass, connection, msg)):
        return
    hold = 0 if msg["what"] in (4, 5) else msg["hold"]  # a wheel detent has no long form
    mirror.touch()
    try:
        await mirror.thermostat.async_press(msg["what"], hold)
    except Exception as ex:  # noqa: BLE001
        connection.send_error(msg["id"], "not_answered", f"The thermostat did not answer: {ex}")
        return
    connection.send_result(msg["id"])


@websocket_api.websocket_command(
    {vol.Required("type"): f"{DOMAIN}/screen/wake", vol.Required("entity_id"): cv.entity_id}
)
@callback
def ws_wake(hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict) -> None:
    if not (mirror := _mirror(hass, connection, msg)):
        return
    mirror.touch()
    connection.send_result(msg["id"])
