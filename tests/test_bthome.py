"""Run from the repository root: pip install -r requirements_test.txt, then pytest."""
import sys
import time
from datetime import UTC, datetime, timedelta
import asyncio
from unittest.mock import AsyncMock, patch

import custom_components.dbuezas_eq3btsmart  # noqa: F401, before Home Assistant looks for its own
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection import (
    REFUSABLE,
    REFUSAL,
    BleakConnection,
    CommandRefused,
)
import pytest
import voluptuous as vol
from bleak.backends.device import BLEDevice
from home_assistant_bluetooth import BluetoothServiceInfoBleak
from homeassistant.components.bluetooth.api import _get_manager
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

DOMAIN = "dbuezas_eq3btsmart"
MAC = "00:1A:22:AA:BB:CC"
CLIMATE = "climate.trv"
# What a scan of a 2.0x thermostat sends: the status, then its settings (PROTOCOL.md 5.3, 5.6).
SCAN = [0x03, 0x00, 0x16, 0x22, 0x51, 0x5B]
LIB = "custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt"
REQUEST = f"custom_components.{DOMAIN}.python_eq3bt.eq3bt.bleakconnection.BleakConnection.async_make_request"


def numbers(room, target, valve):
    temps = b"".join(b"\x02" + int(t * 100).to_bytes(2, "little") for t in (room, target))
    return b"\x40" + temps + b"\x0c\x49\x0b\x2f" + bytes([valve])


def flags(mode=1, boost=0, unlocked=0, battery=0, window=0):
    return bytes([0x40, 9, mode, 0x0F, boost, 0x15, battery, 0x19, 0, 0x1F, unlocked, 0x2D, window])


class Valve:
    """What the thermostat answers over a connection."""

    target = 20.0
    reachable = True
    gates = []  # events that the next requests wait for, one each
    mode = 0x21  # manual, locked
    ui_state = 4  # running; 0 is the date screen
    away = bytes(4)  # day, year - 2000, half hours, month: read only with the away flag (0x02)

    def __init__(self):
        self.commands = []
        self.version = 0xCB  # 203, the 2.0x firmware; 148 is eQ-3's
        # The 0x16 reply after 01 16, in PROTOCOL.md's order: comfort, eco, offset, window temp and
        # time, boost minutes and percent, screen mask and seconds, contrast, autodetect, descaling.
        self.settings = bytearray([42, 34, 7, 24, 3, 5, 80, 0x0F, 3, 4, 1, 0, 0])
        self.app_info = bytes([1, 0, 5, 3])  # the Bluetooth chip's version, 5.3
        self.release = None  # the newest firmware on GitHub
        self.window_time = 3  # the Window Open Timeout, in 5 minutes
        self.adv_interval = 2
        self.auto_lock = 1  # off; only 2.04 on both chips answers it
        self.access_flags = 0b01  # broadcast on, no PIN gate
        self.name = b"TRV"
        self.key_in_force = False
        self.refuses = False  # it answers 02 80 to the REFUSABLE commands
        self.lose = 0  # so many window commands get lost on their way
        self.refuse = set()  # command ids answered 01 <id> FF
        self.name_result = 0
        self.radio = True  # False: the radio is still eQ-3's and drops 51 and 5B
        self.push_first = False
        self.frame_first = False  # a screen frame comes before the status, as with the screen card open
        self.screen = bytes(range(13))
        # 17 °C until 06:00, 21 °C until 22:00, then 17 °C, every day (day 0 is Saturday).
        self.days = {d: bytes([34, 36, 42, 132] + [34, 144] * 5) for d in range(7)}
        self.schedule_writes = []
        self.screen_mode = None  # the last 23 xx

    async def request(self, connection, value):
        if self.gates:
            await self.gates.pop(0).wait()
        if not self.reachable:
            raise Exception("Device not found")
        value = value() if callable(value) else value
        self.commands.append(bytes(value))
        if self.refuses and value[0] in REFUSABLE:
            connection._callback(bytearray(REFUSAL))
            raise CommandRefused("TRV")
        reply = self.answer(bytes(value))
        if reply is not None:
            if self.push_first:
                # The once-a-second status push ends the request; the answer comes a moment later.
                connection._callback(bytearray(self.status()))
                asyncio.get_running_loop().call_later(0.01, connection._callback, bytearray(reply))
                return
            connection._callback(bytearray(reply))
            return
        if value[0] == 0x30 and self.lose:  # no answer either way
            self.lose -= 1
            return
        if value[0] == 0x30:
            if self.push_first:  # the push from just before the command
                connection._callback(bytearray(self.status()))
            self.mode = self.mode | 0x10 if value[1] else self.mode & ~0x10
        if value[0] == 0x14:
            self.window_time = value[2]
        if value[0] == 0x41 or (value[0] == 0x40 and value[1] & 0x40):
            self.target = (value[1] & 0x3F) / 2
        if self.frame_first:
            connection._callback(bytearray([1, 0x23, *self.screen]))
            asyncio.get_running_loop().call_later(0.01, connection._callback, bytearray(self.status()))
            return
        connection._callback(bytearray(self.status()))

    def status(self):
        return [2, 1, self.mode, 50, self.ui_state, int(self.target * 2), *self.away, 24, self.window_time, 42, 34, 7]

    def answer(self, value):
        """The answers of the commands that do not answer with a status, as the firmware sends them."""
        tagged = lambda *payload: bytes([1, value[0], *payload]).ljust(15, b"\0")  # noqa: E731
        if value[0] == 0x00:
            return bytes([1, self.version, 0, 0]) + b"1234567890" + b"\0"
        if self.version < 200 and value[0] not in (0x03, 0x10, 0x11, 0x13, 0x14, 0x20, 0x40, 0x41, 0x45, 0x80):
            raise TimeoutError  # eQ-3's firmware drops what it does not know
        if value[0] >= 0x15 and value[0] not in (0x20, 0x40, 0x41, 0x45, 0x80) and not self.radio:
            return None  # dropped by eQ-3's radio: only the status push comes
        if value[0] == 0x20:  # a group byte reads one day and echoes the group (PROTOCOL.md 5.2)
            return bytes([0x21, value[1]]) + self.days[{7: 0, 8: 2, 9: 2}.get(value[1], value[1])]
        if value[0] == 0x10:
            self.schedule_writes.append(value[1])
            for d in {7: [0, 1], 8: [2, 3, 4, 5, 6], 9: range(7)}.get(value[1], [value[1]]):
                self.days[d] = bytes(value[2:16])
            return bytes([0x02, 0x02, value[1]])
        if value[0] == 0x23:
            self.screen_mode = value[1]
            return tagged(*self.screen)
        if value[0] == 0x19:
            return tagged(value[1])
        if value[0] == 0x0F:
            return tagged(0)
        setters = {0x0E: (5, 2), 0x15: (7, 2), 0x1A: (9, 1), 0xE0: (10, 1), 0x17: (11, 2)}
        if value[0] in setters and value[0] in self.refuse:
            return tagged(*[0xFF] * setters[value[0]][1])
        if value[0] in setters:
            offset, n = setters[value[0]]
            self.settings[offset : offset + n] = value[1 : 1 + n]
            return tagged()
        if value[0] == 0x16:
            return tagged(*self.settings)
        if value[0] == 0x22:
            self.adv_interval = value[1] or self.adv_interval
            return tagged(self.adv_interval)
        if value[0] == 0x27:
            if self.version < 204 or self.app_info[2:] < bytes([5, 4]):
                return None  # dropped
            if value[1] > 6 or 0x27 in self.refuse:
                return tagged(0xFF)
            self.auto_lock = value[1] or self.auto_lock
            return tagged(self.auto_lock)
        if value[0] == 0x1D and 0x1D in self.refuse:
            return tagged(value[1], 0xFF)
        if value[0] == 0x1D:
            bit = 1 << (value[1] - 1)
            self.access_flags = self.access_flags | bit if value[2] else self.access_flags & ~bit
            return tagged(value[1], value[2])
        if value[0] in (0x1B, 0x1E, 0x1F):
            return tagged(0xFF if value[0] in self.refuse else 0)
        if value == bytes([0x51, 0x02]):
            key = int(self.key_in_force)
            return bytes([0x51, 0x02, key, key, 1, self.access_flags, 0]) + bytes.fromhex(MAC.replace(":", ""))
        if value[0] == 0x5B and value[1] == 0x01 and self.name_result:
            return bytes([0x5B, 0x01, self.name_result, 24]) + self.name
        if value[0] == 0x5B:
            if value[1] == 0x00:
                self.staged = getattr(self, "staged", bytearray(32))
                self.staged[value[2] : value[2] + 8] = value[3:11]
            elif value[1] == 0x01:
                self.name = bytes(getattr(self, "staged", bytearray(32))[: value[2]])
            return bytes([0x5B, value[1], 0, 24]) + self.name
        return None


@pytest.fixture
def valve(enable_custom_integrations, enable_bluetooth):
    valve = Valve()

    async def request(connection, value, deadline=None):
        await valve.request(connection, value)

    async def read(connection, uuid):
        return valve.app_info

    async def newest(coordinator):
        return valve.release

    with (
        patch(REQUEST, request),
        patch.object(BleakConnection, "is_connected", True),
        patch.object(BleakConnection, "async_read", read),
        patch(f"custom_components.{DOMAIN}.firmware.FirmwareCoordinator._async_newest", newest),
    ):
        yield valve


async def advertise(hass):
    """A plain connectable advertisement: Home Assistant now sees the thermostat.

    Named as the 2.0x firmware names it (eQ3-<name>): CC-RT-BLE would also start the discovery of
    Home Assistant's own eq3btsmart.
    """
    _get_manager(hass).scanner_adv_received(
        BluetoothServiceInfoBleak(
            name="eQ3-TRV", address=MAC, rssi=-60, manufacturer_data={}, service_data={},
            service_uuids=[], source="local", device=BLEDevice(MAC, "eQ3-TRV", {}),
            advertisement=None, connectable=True, time=time.monotonic(), tx_power=None,
        )
    )
    await hass.async_block_till_done()


async def broadcast(hass, *payloads, rssi=-60, wait=True):
    for data in payloads:
        _get_manager(hass).scanner_adv_received(
            BluetoothServiceInfoBleak(
                name="CC-RT-BLE", address=MAC, rssi=rssi, manufacturer_data={},
                service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": data},
                service_uuids=[], source="local", device=BLEDevice(MAC, "CC-RT-BLE", {}),
                advertisement=None, connectable=False, time=time.monotonic(), tx_power=None,
            )
        )
        if wait:
            await hass.async_block_till_done()
        else:  # a held request would keep async_block_till_done waiting
            await asyncio.sleep(0.01)


async def setup(hass, domain, **kwargs):
    if domain == DOMAIN:
        await advertise(hass)
        kwargs.setdefault("minor_version", 2)  # options of this version
    entry = MockConfigEntry(domain=domain, unique_id=MAC, **kwargs)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


async def setup_trv(hass, bthome=True, **options):
    if bthome:
        await setup(hass, "bthome")
        await broadcast(hass, numbers(11, 20, 50), flags())
    return await setup(hass, DOMAIN, title="TRV", data={"name": "TRV", "mac": MAC}, options=options)


async def call(hass, service, **data):
    await hass.services.async_call("climate", service, {"entity_id": CLIMATE, **data}, blocking=True)
    await hass.async_block_till_done()


def bthome_entity(hass, domain, key):
    return er.async_get(hass).async_get_entity_id(domain, "bthome", f"{MAC}-{key}")


async def test_follows_bthome_without_connecting(hass, valve):
    await setup_trv(hass)
    commands = len(valve.commands)
    await broadcast(hass, numbers(11.5, 18, 0), flags(mode=0, boost=1, unlocked=1))
    state = hass.states.get(CLIMATE)
    assert state.state == "auto"
    assert state.attributes["temperature"] == 18
    assert state.attributes["current_temperature"] == 11.5
    assert state.attributes["hvac_action"] == "idle"
    assert state.attributes["preset_mode"] == "boost"
    assert hass.states.get("lock.trv_locked").state == "unlocked"
    await broadcast(hass, flags(mode=2))
    assert hass.states.get("switch.trv_away").state == "on"
    assert len(valve.commands) == commands, [c.hex() for c in valve.commands]


async def test_command_is_not_undone_by_an_old_broadcast(hass, valve):
    await setup_trv(hass)
    await call(hass, "set_temperature", temperature=21)
    await broadcast(hass, numbers(12, 20, 50), flags())
    assert hass.states.get(CLIMATE).attributes["temperature"] == 21
    await broadcast(hass, numbers(12, 21, 50), numbers(12, 23, 50))
    assert hass.states.get(CLIMATE).attributes["temperature"] == 23


async def fail_off(hass, valve):
    await setup_trv(hass)
    valve.reachable = False
    with pytest.raises(Exception, match="Device not found"):
        await call(hass, "set_hvac_mode", hvac_mode="off")


async def after_two_minutes(hass):
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=2, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)


async def test_failed_off_shows_the_reported_target_and_is_not_retried(hass, valve):
    await fail_off(hass, valve)
    assert hass.states.get(CLIMATE).attributes["temperature"] == 20
    valve.reachable = True
    commands = len(valve.commands)
    await after_two_minutes(hass)
    await hass.data["climate"].get_entity(CLIMATE).async_scan()
    await hass.async_block_till_done()
    assert [c[0] for c in valve.commands[commands:]] == SCAN  # only the reads
    assert valve.target == 20


async def test_new_command_replaces_the_failed_off(hass, valve):
    await fail_off(hass, valve)
    valve.reachable = True
    await call(hass, "set_temperature", temperature=21)
    await after_two_minutes(hass)
    assert valve.target == 21


async def test_off_that_arrived_without_an_answer(hass, valve):
    await setup_trv(hass)
    await broadcast(hass, numbers(12, 4.5, 0))
    assert hass.states.get(CLIMATE).state == "off"


async def test_every_entity_follows_the_availability(hass, valve):
    entry = await setup_trv(hass)
    manager = _get_manager(hass)
    for lost in list(manager._unavailable_callbacks[MAC]):
        lost(manager.async_last_service_info(MAC, False))
    await hass.async_block_till_done()
    entities = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    available = {
        e.entity_id for e in entities if hass.states.get(e.entity_id).state != "unavailable"
    }
    # What connects to the thermostat, or describes it, stays usable.
    assert available == {
        "button.trv_fetch_schedule",
        "sensor.trv_firmware_version",
        "sensor.trv_serial",
        "update.trv_firmware",
    }
    await broadcast(hass, numbers(12, 19, 50))
    assert hass.states.get(CLIMATE).attributes["temperature"] == 19


async def test_disabled_and_renamed_bthome_sensors(hass, valve):
    entry = await setup_trv(hass)
    registry = er.async_get(hass)
    issue = (DOMAIN, f"bthome_disabled_{entry.entry_id}")
    target = bthome_entity(hass, "sensor", "temperature_2")
    assert issue not in ir.async_get(hass).issues
    commands = len(valve.commands)
    registry.async_update_entity(target, disabled_by=er.RegistryEntryDisabler.USER)
    await hass.async_block_till_done()
    assert issue in ir.async_get(hass).issues
    assert hass.states.get(CLIMATE).attributes["temperature"] == 20

    registry.async_update_entity(target, disabled_by=None, new_entity_id="sensor.renamed")
    await hass.config_entries.async_reload(hass.config_entries.async_entries("bthome")[0].entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert issue not in ir.async_get(hass).issues
    await broadcast(hass, numbers(12, 19, 50))
    assert hass.states.get(CLIMATE).attributes["temperature"] == 19
    assert len(valve.commands) == commands, [c.hex() for c in valve.commands]


async def test_bthome_set_up_later(hass, valve):
    await setup_trv(hass, bthome=False)
    await setup(hass, "bthome")
    await broadcast(hass, numbers(12, 19, 50), flags(boost=1))
    assert hass.states.get(CLIMATE).attributes["temperature"] == 19
    assert hass.states.get("switch.trv_boost").state == "on"
    assert hass.states.get("sensor.trv_valve").state == "50"


async def test_disabled_entities_of_the_thermostat(hass, valve, caplog):
    entry = await setup_trv(hass)
    er.async_get(hass).async_update_entity(
        "sensor.trv_valve", disabled_by=er.RegistryEntryDisabler.USER
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    caplog.clear()
    await broadcast(hass, numbers(12, 19, 50))
    assert hass.states.get(CLIMATE).attributes["temperature"] == 19
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


async def test_stock_firmware_has_no_bthome(hass, valve):
    await setup_trv(hass, bthome=False)
    assert hass.states.get(CLIMATE).state == "heat"
    assert not ir.async_get(hass).issues


async def test_signal_strength_from_the_last_advertisement(hass, valve):
    await setup_trv(hass, conf_debug_mode=True)
    await broadcast(hass, numbers(12, 20, 50), rssi=-71)
    await after_two_minutes(hass)
    assert hass.states.get("sensor.trv_signal_strength").state == "-71"


async def test_failed_temperature_raises_and_is_not_retried(hass, valve):
    # Stock firmware: the next read is the next poll, which must not send the old target back.
    await setup_trv(hass, bthome=False)
    climate = hass.data["climate"].get_entity(CLIMATE)
    await climate.async_scan()
    valve.reachable = False
    with pytest.raises(Exception, match="Device not found"):
        await call(hass, "set_temperature", temperature=23)
    assert hass.states.get(CLIMATE).attributes["temperature"] == 20
    valve.reachable, valve.target = True, 22  # changed on the wheel meanwhile
    await climate.async_scan()
    await hass.async_block_till_done()
    assert valve.target == 22
    assert hass.states.get(CLIMATE).attributes["temperature"] == 22


def schedule_frame(day, *pairs):
    """`10 <day> <temp×2, minutes÷10> × 7`, as PROTOCOL.md writes it."""
    return bytes([0x10, day] + [b for temp, until in pairs for b in (int(temp * 2), until // 10)])


async def set_schedule(hass, **data):
    await hass.services.async_call(
        DOMAIN, "set_schedule", {"entity_id": "button.trv_fetch_schedule", "days": ["mon"], **data},
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_schedule_fills_the_day_with_its_last_period(hass, valve):
    await setup_trv(hass)
    await set_schedule(
        hass, target_temp_0=17, next_change_at_0="06:00", target_temp_1=21, next_change_at_1="09:00",
        target_temp_2=18,
    )
    assert valve.commands[-1] == schedule_frame(2, (17, 360), (21, 540), *[(18, 1440)] * 5)


async def test_schedule_with_all_six_switch_points(hass, valve):
    await setup_trv(hass)
    times = ["06:00", "09:00", "12:00", "17:00", "23:30", "23:50"]
    data = {f"next_change_at_{i}": t for i, t in enumerate(times)}
    data.update({f"target_temp_{i}": 15 + i for i in range(7)})
    await set_schedule(hass, **data)
    assert valve.commands[-1] == schedule_frame(
        2, (15, 360), (16, 540), (17, 720), (18, 1020), (19, 1410), (20, 1430), (21, 1440)
    )


async def test_schedule_for_all_entities_skips_the_fetch_button(hass, valve):
    # A call aimed at a device already skips "Fetch", a diagnostic entity; "all" does not.
    await setup_trv(hass, conf_debug_mode=True)
    assert hass.states.get("button.trv_fetch")
    await hass.services.async_call(
        DOMAIN, "set_schedule", {"entity_id": "all", "days": ["mon"], "target_temp_0": 17},
        blocking=True,
    )
    assert valve.commands[-1] == schedule_frame(2, *[(17, 1440)] * 7)


async def test_away_until_has_the_time_too(hass, valve):
    await setup_trv(hass, bthome=False)
    valve.mode, valve.away = 0x22, bytes([24, 26, 2 * 18 + 1, 12])  # 2026-12-24 18:30
    await hass.data["climate"].get_entity(CLIMATE).async_scan()
    await hass.async_block_till_done()
    expected = datetime(2026, 12, 24, 18, 30).astimezone()
    assert hass.states.get("sensor.trv_away_until").state == expected.astimezone(UTC).isoformat()


async def test_a_mac_typed_in_lower_case(hass, valve):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"name": "TRV", "mac": MAC.lower()}
    )
    assert result["data"]["mac"] == MAC
    await advertise(hass)  # lets the first read finish


async def test_an_unknown_mode_is_not_off(hass, valve):
    # Target heard, mode not yet, and no read: unknown is not "off".
    await setup(hass, "bthome")
    await broadcast(hass, numbers(11, 20, 50))
    valve.reachable = False
    await setup(hass, DOMAIN, title="TRV", data={"name": "TRV", "mac": MAC}, options={})
    assert hass.states.get(CLIMATE).state == "unknown"
    assert hass.states.get(CLIMATE).attributes.get("hvac_action") is None
    await broadcast(hass, flags(mode=0))
    assert hass.states.get(CLIMATE).state == "auto"


async def test_failed_temperature_after_a_failed_off_shows_the_reported_target(hass, valve):
    await fail_off(hass, valve)
    with pytest.raises(Exception, match="Device not found"):
        await call(hass, "set_temperature", temperature=23)
    assert hass.states.get(CLIMATE).attributes["temperature"] == 20
    # The off was replaced by the newer request: it is not retried.
    valve.reachable = True
    commands = len(valve.commands)
    await after_two_minutes(hass)
    assert len(valve.commands) == commands, [c.hex() for c in valve.commands]
    assert valve.target == 20


async def test_current_temperature_from_an_external_sensor(hass, valve):
    hass.states.async_set("sensor.room", "19.5")
    await setup_trv(hass, conf_external_temp_sensor="sensor.room")
    assert hass.states.get(CLIMATE).attributes["current_temperature"] == 19.5
    hass.states.async_set("sensor.room", "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).attributes["current_temperature"] is None


async def test_firmware_version_on_the_device(hass, valve, caplog):
    # Also with the Firmware Version sensor disabled, as an owner may do.
    er.async_get(hass).async_get_or_create(
        "sensor", DOMAIN, "00:1a:22:0e:bf:7e_Firmware Version".replace("00:1a:22:0e:bf:7e", MAC.lower()),
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    entry = await setup_trv(hass, bthome=False)
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [d.sw_version for d in device] == ["203"]
    assert "deprecated" not in caplog.text


async def test_a_failed_request_is_tried_once(hass):
    conn = BleakConnection(MAC, "TRV", "AUTO", hass=hass, callback=None)
    tries = []

    async def unreachable():
        tries.append(1)
        raise Exception("Device not found")

    with patch.object(conn, "async_get_connection", unreachable):
        with pytest.raises(Exception, match="Device not found"):
            await conn.async_make_request(bytes([0x03]))
    assert len(tries) == 1
    conn.shutdown()


async def test_a_chosen_adapter_also_connects_with_retries(hass):
    """With a fixed adapter, the connection goes through establish_connection too."""
    module = "custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection"
    device = BLEDevice(MAC, "CC-RT-BLE", {"props": {"Adapter": "/org/bluez/hci1"}})
    seen = type("Seen", (), {"ble_device": device, "advertisement": type("A", (), {"rssi": -60})()})()
    calls = []

    async def establish(client_class, device, **kwargs):
        calls.append((client_class, device))
        raise Exception("no link")

    conn = BleakConnection(MAC, "TRV", "/org/bluez/hci1", hass=hass, callback=None)
    with (
        patch(f"{module}.bluetooth.async_scanner_devices_by_address", return_value=[seen]),
        patch(f"{module}.establish_connection", establish),
        pytest.raises(Exception, match="no link"),
    ):
        await conn.async_get_connection()
    wrapped = sys.modules[module].BleakClient
    assert calls == [(wrapped.__bases__[0], device)]  # the plain client, not Home Assistant's


async def test_the_link_closes_after_a_few_idle_seconds(hass):
    conn = BleakConnection(MAC, "TRV", "AUTO", hass=hass, callback=None)
    link = type("Link", (), {"is_connected": True})()
    link.disconnect = AsyncMock(side_effect=lambda: setattr(link, "is_connected", False))

    async def connect():
        conn._conn = link
        return link

    with patch.object(conn, "async_get_connection", connect):
        await conn.async_make_request("ONLY CONNECT")
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=4))
    await hass.async_block_till_done()
    assert link.is_connected
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
    await hass.async_block_till_done()
    assert not link.is_connected


async def test_the_saved_gatt_layout_is_not_used(hass):
    module = "custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection"
    options = {}

    async def establish(client_class, device, **kwargs):
        options.update(kwargs)
        raise Exception("no link")

    conn = BleakConnection(MAC, "TRV", "AUTO", hass=hass, callback=None)
    with (
        patch(f"{module}.bluetooth.async_ble_device_from_address", return_value=BLEDevice(MAC, "TRV", {})),
        patch(f"{module}.establish_connection", establish),
        pytest.raises(Exception, match="no link"),
    ):
        await conn.async_get_connection()
    assert options["use_services_cache"] is False


async def test_the_first_read_waits_until_the_thermostat_is_seen(hass, valve):
    entry = MockConfigEntry(domain=DOMAIN, unique_id=MAC, title="TRV", data={"name": "TRV", "mac": MAC})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert valve.commands == []
    await advertise(hass)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert {c[0] for c in valve.commands} == {0x00, *SCAN}  # serial, status and settings


async def test_an_older_request_does_not_bring_back_its_target(hass, valve):
    await setup_trv(hass)
    first, second = asyncio.Event(), asyncio.Event()
    valve.gates = [first, second]

    def set_to(temperature):  # without waiting for every task, as the second one is held
        return asyncio.create_task(hass.services.async_call(
            "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": temperature}, blocking=True
        ))

    to_21, to_22 = set_to(21), set_to(22)
    await asyncio.sleep(0.01)
    try:
        first.set()
        await to_21
        await broadcast(hass, numbers(11, 21, 50), wait=False)
        assert hass.states.get(CLIMATE).attributes["temperature"] == 22
    finally:
        second.set()  # never leaves the second request held
        await to_22
    assert valve.target == 22


async def test_a_request_while_the_idle_disconnect_waits_keeps_the_link(hass):
    conn = BleakConnection(MAC, "TRV", "AUTO", hass=hass, callback=None)
    link = type("Link", (), {"is_connected": True})()
    link.disconnect = AsyncMock(side_effect=lambda: setattr(link, "is_connected", False))

    async def connect():
        conn._conn = link
        return link

    with patch.object(conn, "async_get_connection", connect):
        await conn.async_make_request("ONLY CONNECT")
        await conn._lock.acquire()  # a request is running when the timer fires
        async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=6))
        await asyncio.sleep(0.01)
        conn._cancel_idle()  # what that request does when it starts and ends
        conn._arm_idle()
        conn._lock.release()
        await hass.async_block_till_done()
        assert link.is_connected
    conn.shutdown()


@pytest.mark.parametrize(
    ("choice", "sensor_kept"), [("ENTITY", True), ("ROOM", False), ("UI", False)]
)
async def test_old_options_are_dropped(hass, valve, choice, sensor_kept):
    old = {
        "scan_interval": 10.0,
        "conf_current_temp_selector": choice,
        "conf_target_temp_selector": "TARGET",
        "conf_stay_connected": False,
        "conf_external_temp_sensor": "sensor.room",
        "conf_adapter": "AUTO",
    }
    entry = await setup(hass, DOMAIN, title="TRV", data={"name": "TRV", "mac": MAC}, options=old, minor_version=1)
    assert entry.minor_version == 2
    kept = {"conf_adapter": "AUTO"} | ({"conf_external_temp_sensor": "sensor.room"} if sensor_kept else {})
    assert dict(entry.options) == kept


async def test_without_bthome_it_is_read_every_ten_minutes(hass, valve):
    await setup_trv(hass, bthome=False)
    assert hass.states.get(CLIMATE).attributes["current_temperature"] == 20  # the target, as in core
    valve.target = 22  # changed on the thermostat
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(CLIMATE).attributes["temperature"] == 22


async def test_with_bthome_it_is_read_once_a_day(hass, valve):
    await setup_trv(hass)
    # The first read can end before the first broadcast reaches the thermostat object: one more read
    # in 10 minutes, then once a day.
    await broadcast(hass, flags())
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    commands = len(valve.commands)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(hours=23))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(valve.commands) == commands
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(days=1, minutes=11))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert [c[0] for c in valve.commands[commands:]] == SCAN


async def test_preset_none_ends_boost_and_away(hass, valve):
    """A scene sets the preset it saw, often "none" (#104)."""
    await setup_trv(hass)
    assert "none" in hass.states.get(CLIMATE).attributes["preset_modes"]
    await broadcast(hass, flags(mode=0, boost=1))
    commands = len(valve.commands)
    await call(hass, "set_preset_mode", preset_mode="none")
    assert [c[0] for c in valve.commands[commands:]] == [0x45]  # boost off
    assert valve.commands[-1] == bytes([0x45, 0x00])


async def test_an_open_window_and_a_low_battery_do_not_hide_the_preset(hass, valve):
    """They are not presets, and hid a running boost. They have their own binary sensors."""
    await setup_trv(hass)
    for sent, preset in ({"mode": 0, "boost": 1}, "boost"), ({"mode": 2}, "away"):
        await broadcast(hass, flags(window=1, battery=1, **sent))
        attributes = hass.states.get(CLIMATE).attributes
        assert attributes["preset_mode"] == preset
        assert attributes["preset_mode"] in attributes["preset_modes"]
        assert hass.states.get("binary_sensor.trv_window_open").state == "on"
        assert hass.states.get("binary_sensor.trv_battery").state == "on"


async def test_the_window_temperature_is_not_a_preset(hass, valve):
    """Set equal to the eco temperature, it must not read as eco."""
    await setup_trv(hass)
    eco = float(hass.states.get("number.trv_eco").state)
    await broadcast(hass, numbers(20, eco, 0), flags())
    assert hass.states.get(CLIMATE).attributes["preset_mode"] == "eco"
    await broadcast(hass, flags(window=1))
    assert hass.states.get(CLIMATE).attributes["preset_mode"] == "none"


async def test_turn_off_and_on(hass, valve):
    """Home Assistant asks for TURN_ON and TURN_OFF when there is an "off" mode (#109)."""
    await setup_trv(hass)
    await call(hass, "turn_off")
    assert valve.target == 4.5
    commands = len(valve.commands)
    await call(hass, "turn_on")
    assert [c[0] for c in valve.commands[commands:]] == [0x40]  # mode auto
    assert valve.commands[-1] == bytes([0x40, 0x00])


# ---- the encryption key ---------------------------------------------------------------------------

from cryptography.hazmat.primitives.ciphers.aead import AESCCM  # noqa: E402

from custom_components.dbuezas_eq3btsmart.bthome import encryption_key  # noqa: E402

KEY = "101112131415161718191a1b1c1d1e1f"


def sealed_broadcast(key, *payloads, counter=1):
    """The 2.0x firmware's encrypted broadcast: 41 | ciphertext | counter (4 LE) | MIC (4)."""
    plain = b"".join(p[1:] for p in payloads)  # without each payload's device-info byte
    ctr = counter.to_bytes(4, "little")
    nonce = bytes.fromhex(MAC.replace(":", "")) + b"\xd2\xfc\x41" + ctr
    sealed = AESCCM(bytes.fromhex(key), tag_length=4).encrypt(nonce, plain, None)
    return b"\x41" + sealed[:-4] + ctr + sealed[-4:]


def bthome_flows(hass):
    return hass.config_entries.flow.async_progress_by_handler("bthome")


async def change_options(hass, entry, **options):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    return await hass.config_entries.options.async_configure(
        flow["flow_id"], {"conf_adapter": "AUTO", "conf_debug_mode": False, **options}
    )


async def test_the_key_in_the_options_is_cleaned_and_checked(hass, valve):
    entry = await setup_trv(hass, bthome=False)
    result = await change_options(hass, entry, conf_encryption_key="1011 1213 1415 1617 18191A1B1C1D1E1F")
    assert entry.options["conf_encryption_key"] == KEY
    result = await change_options(hass, entry, conf_encryption_key="1234")
    assert result["errors"] == {"conf_encryption_key": "invalid_encryption_key"}
    await change_options(hass, entry, conf_encryption_key="")
    assert "conf_encryption_key" not in entry.options


async def test_the_key_comes_from_the_options_else_from_bthome(hass, valve):
    await setup(hass, "bthome", data={"bindkey": "ff" * 16})
    entry = await setup_trv(hass, bthome=False)
    assert encryption_key(hass, entry) == (bytes.fromhex("ff" * 16), False)
    await change_options(hass, entry, conf_encryption_key=KEY)
    assert encryption_key(hass, entry) == (bytes.fromhex(KEY), True)


async def test_bthome_gets_the_key_when_it_finds_the_thermostat(hass, valve):
    entry = await setup_trv(hass, bthome=False, conf_encryption_key=KEY)
    await broadcast(hass, sealed_broadcast(KEY, numbers(11, 20, 50)))
    await hass.async_block_till_done(wait_background_tasks=True)
    bthome = hass.config_entries.async_entry_for_domain_unique_id("bthome", MAC)
    assert bthome is not None and bthome.data == {"bindkey": KEY}
    assert bthome_flows(hass) == []
    assert entry.options["conf_encryption_key"] == KEY


async def test_bthome_gets_the_key_when_its_own_stops_working(hass, valve):
    bthome = await setup(hass, "bthome", data={"bindkey": "ff" * 16})
    await setup_trv(hass, bthome=False, conf_encryption_key=KEY)
    await broadcast(hass, sealed_broadcast(KEY, numbers(11, 20, 50)))  # BTHome starts a reauth
    await hass.async_block_till_done(wait_background_tasks=True)
    assert bthome.data == {"bindkey": KEY}
    assert bthome_flows(hass) == []


async def test_a_key_bthome_cannot_use_is_reported_once(hass, valve, caplog):
    await setup_trv(hass, bthome=False, conf_encryption_key="ff" * 16)
    await broadcast(hass, sealed_broadcast(KEY, numbers(11, 20, 50)))
    await broadcast(hass, sealed_broadcast(KEY, numbers(11, 20, 50), counter=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.config_entries.async_entry_for_domain_unique_id("bthome", MAC) is None
    assert [f["step_id"] for f in bthome_flows(hass)] == ["get_encryption_key"]  # left to a person
    assert caplog.text.count("not the key the thermostat has") == 1


# ---- the 2.0x firmware's settings -----------------------------------------------------------------

from homeassistant.exceptions import HomeAssistantError, ServiceValidationError  # noqa: E402


def state(hass, entity_id):
    return hass.states.get(entity_id).state


async def set_entity(hass, domain, service, entity_id, **data):
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    await hass.async_block_till_done()


def sent_after(valve, count):
    return [c.hex() for c in valve.commands[count:]]


async def test_the_settings_are_read_and_shown(hass, valve):
    await setup_trv(hass)
    assert state(hass, "number.trv_boost_duration") == "5"
    assert state(hass, "number.trv_boost_valve_opening") == "80"
    assert state(hass, "number.trv_display_contrast") == "4"
    assert state(hass, "number.trv_idle_screen_rotation") == "3"
    assert state(hass, "select.trv_descaling") == "Every week"
    assert state(hass, "select.trv_top_bar") == "Schedule"
    assert state(hass, "select.trv_broadcast_interval") == "1 s"
    for screen in ("target", "room_temperature", "clock", "valve"):
        assert state(hass, f"switch.trv_idle_screen_{screen}") == "on"
    assert state(hass, "switch.trv_window_auto_detect") == "on"
    assert state(hass, "switch.trv_skip_descaling_on_low_battery") == "off"
    assert state(hass, "switch.trv_ask_for_a_pairing_pin") == "off"
    assert state(hass, "text.trv_bluetooth_name") == "TRV"
    entity = er.async_get(hass).async_get("number.trv_display_contrast")
    assert entity.entity_category == er.EntityCategory.CONFIG


async def test_eq3_firmware_gets_no_settings_and_is_not_asked(hass, valve):
    valve.version = 148
    await setup_trv(hass, bthome=False)
    assert hass.states.get("number.trv_display_contrast") is None
    assert hass.states.get("button.trv_find_me") is None
    assert {c[0] for c in valve.commands} == {0x00, 0x03}


async def test_a_padded_answer_is_not_taken_for_the_version(hass, valve):
    await setup_trv(hass)
    await set_entity(hass, "number", "set_value", "number.trv_display_contrast", value=6)
    thermostat = hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))]
    assert thermostat.firmware_version == "203"  # 01 1A 00 00 ... is an answer, not a version


async def test_changing_one_value_of_a_pair_keeps_the_other(hass, valve):
    await setup_trv(hass)
    count = len(valve.commands)
    await set_entity(hass, "number", "set_value", "number.trv_boost_duration", value=10)
    assert sent_after(valve, count) == ["16", "0e0a50", "16"]  # read, 80 % kept, read back
    assert state(hass, "number.trv_boost_duration") == "10"
    count = len(valve.commands)
    await set_entity(hass, "select", "select_option", "select.trv_descaling", option="Never")
    assert sent_after(valve, count) == ["16", "170300", "16"]
    assert state(hass, "select.trv_descaling") == "Never"


async def test_the_idle_screens_and_the_top_bar_share_one_mask(hass, valve):
    await setup_trv(hass)
    await set_entity(hass, "select", "select_option", "select.trv_top_bar", option="Valve")
    assert valve.settings[7] == 0x1F
    await set_entity(hass, "switch", "turn_off", "switch.trv_idle_screen_clock")
    assert valve.settings[7] == 0x1B  # the bar bit is kept
    assert state(hass, "select.trv_top_bar") == "Valve"
    assert state(hass, "switch.trv_idle_screen_clock") == "off"


async def test_the_broadcast_interval(hass, valve):
    await setup_trv(hass)
    count = len(valve.commands)
    await set_entity(hass, "select", "select_option", "select.trv_broadcast_interval", option="2 s")
    assert sent_after(valve, count) == ["2203"]
    assert state(hass, "select.trv_broadcast_interval") == "2 s"


AUTO_LOCK = "select.trv_automatic_child_lock"


async def test_the_automatic_child_lock(hass, valve):
    valve.version, valve.app_info = 204, bytes([1, 0, 5, 4])
    await setup_trv(hass)
    assert state(hass, AUTO_LOCK) == "Off"
    count = len(valve.commands)
    for choice, option in enumerate(["Off", "10 s", "30 s", "60 s", "5 min", "1 hour"], 1):
        await set_entity(hass, "select", "select_option", AUTO_LOCK, option=option)
        assert valve.auto_lock == choice
        assert state(hass, AUTO_LOCK) == option
    assert sent_after(valve, count) == [f"270{choice}" for choice in range(1, 7)]
    valve.refuse = {0x27}
    with pytest.raises(HomeAssistantError, match="refused"):
        await set_entity(hass, "select", "select_option", AUTO_LOCK, option="Off")
    assert state(hass, AUTO_LOCK) == "1 hour"


@pytest.mark.parametrize(("version", "radio"), [(203, (5, 3)), (204, (5, 3)), (203, (5, 4))])
async def test_no_automatic_child_lock_before_2_04_on_both_chips(hass, valve, version, radio):
    valve.version, valve.app_info = version, bytes([1, 0, *radio])
    await setup_trv(hass)
    assert hass.states.get(AUTO_LOCK) is None
    assert 0x27 not in {c[0] for c in valve.commands}
    assert state(hass, "select.trv_broadcast_interval") == "1 s"


async def test_the_automatic_child_lock_goes_with_a_downgrade(hass, valve):
    valve.version, valve.app_info = 204, bytes([1, 0, 5, 10])  # 5.10 is newer than 5.4
    await setup_trv(hass)
    assert state(hass, AUTO_LOCK) == "Off"
    valve.version, valve.app_info = 203, bytes([1, 0, 5, 3])
    await hass.data["climate"].get_entity(CLIMATE).async_scan()
    await hass.async_block_till_done()
    assert state(hass, AUTO_LOCK) == "unavailable"


async def test_the_pin_gate_needs_the_encryption_key(hass, valve):
    entry = await setup_trv(hass)
    count = len(valve.commands)
    with pytest.raises(HomeAssistantError, match="encryption key"):
        await set_entity(hass, "switch", "turn_on", "switch.trv_ask_for_a_pairing_pin")
    assert len(valve.commands) == count
    valve.key_in_force = True
    hass.config_entries.async_update_entry(entry, options={**entry.options, "conf_encryption_key": "ab" * 16})
    await hass.async_block_till_done(wait_background_tasks=True)
    count = len(valve.commands)
    await set_entity(hass, "switch", "turn_on", "switch.trv_ask_for_a_pairing_pin")
    assert sent_after(valve, count) == ["5102", "1d0201", "5102"]  # asks whether a key is in force
    assert state(hass, "switch.trv_ask_for_a_pairing_pin") == "on"


async def test_the_bluetooth_name(hass, valve):
    await setup_trv(hass)
    count = len(valve.commands)
    await set_entity(hass, "text", "set_value", "text.trv_bluetooth_name", value="Living room")
    raw = b"Living room".ljust(16, b"\0")
    assert sent_after(valve, count) == [
        (b"\x5b\x00\x00" + raw[:8]).hex(), (b"\x5b\x00\x08" + raw[8:]).hex(), "5b010ba5"
    ]
    assert state(hass, "text.trv_bluetooth_name") == "Living room"
    with pytest.raises(HomeAssistantError, match="24 bytes"):
        await set_entity(hass, "text", "set_value", "text.trv_bluetooth_name", value="é" * 13)


async def test_find_me_plays_the_trill(hass, valve):
    await setup_trv(hass)
    count = len(valve.commands)
    await set_entity(hass, "button", "press", "button.trv_find_me")
    assert sent_after(valve, count) == ["1b01"]


async def test_pairing_pin_and_unpair_actions(hass, valve):
    entry = await setup_trv(hass)
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    count = len(valve.commands)
    await hass.services.async_call(DOMAIN, "set_pairing_pin", {"device_id": device.id, "pin": "123456"}, blocking=True)
    await hass.services.async_call(DOMAIN, "unpair_all", {"device_id": device.id}, blocking=True)
    assert sent_after(valve, count) == ["1e123456", "1fa5"]
    with pytest.raises(Exception):
        await hass.services.async_call(DOMAIN, "set_pairing_pin", {"device_id": device.id, "pin": "12a456"}, blocking=True)


async def test_the_actions_refuse_eq3_firmware(hass, valve):
    valve.version = 148
    entry = await setup_trv(hass, bthome=False)
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    with pytest.raises(ServiceValidationError, match="not on the 2.0x firmware"):
        await hass.services.async_call(DOMAIN, "unpair_all", {"device_id": device.id}, blocking=True)


async def test_the_other_value_of_a_pair_is_read_fresh(hass, valve):
    await setup_trv(hass)
    valve.settings[8] = 7  # the rotation, changed in the web app since the last read
    await set_entity(hass, "switch", "turn_off", "switch.trv_idle_screen_clock")
    assert valve.settings[7:9] == bytearray([0x0B, 7])


async def test_a_key_only_bthome_has_does_not_allow_the_pin_gate(hass, valve):
    valve.key_in_force = True
    await setup(hass, "bthome", data={"bindkey": "ab" * 16})
    await setup_trv(hass, bthome=False)
    with pytest.raises(HomeAssistantError, match="encryption key"):
        await set_entity(hass, "switch", "turn_on", "switch.trv_ask_for_a_pairing_pin")


async def test_refusals_are_reported(hass, valve):
    entry = await setup_trv(hass)
    valve.name_result = 1
    with pytest.raises(HomeAssistantError, match="may not be aired"):
        await set_entity(hass, "text", "set_value", "text.trv_bluetooth_name", value="X")
    valve.refuse = {0x1E}
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    with pytest.raises(HomeAssistantError, match="refused"):
        await hass.services.async_call(DOMAIN, "set_pairing_pin", {"device_id": device.id, "pin": "123456"}, blocking=True)


async def test_a_failed_settings_read_does_not_hide_the_thermostat(hass, valve):
    await setup_trv(hass, bthome=False)
    original = valve.answer

    def no_settings(value):
        if value[0] == 0x16:
            raise TimeoutError
        return original(value)

    valve.answer = no_settings
    await hass.data["climate"].get_entity(CLIMATE).async_scan()
    await hass.async_block_till_done()
    assert state(hass, CLIMATE) != "unavailable"


async def test_a_stock_radio_is_asked_three_times(hass, valve, monkeypatch):
    monkeypatch.setattr(f"{LIB}.eq3btsmart.REPLY_TIMEOUT", 0.05)
    valve.radio = False
    await setup_trv(hass, bthome=False)
    for _ in range(4):
        await hass.data["climate"].get_entity(CLIMATE).async_scan()
        await hass.async_block_till_done()
    assert [c[0] for c in valve.commands].count(0x16) == 3  # then left alone for a day
    assert {0x22, 0x51, 0x5B} & {c[0] for c in valve.commands} == set()
    assert state(hass, CLIMATE) != "unavailable"
    assert hass.data["climate"].get_entity(CLIMATE)._thermostat.config_read  # back to daily scans


async def test_a_status_push_ahead_of_the_answer_is_not_the_answer(hass, valve):
    entry = await setup_trv(hass)
    valve.push_first = True
    valve.settings[7:9] = bytearray([0x09, 7])  # the valve screen and 7 s, set in the web app
    await set_entity(hass, "switch", "turn_on", "switch.trv_idle_screen_clock")
    assert valve.settings[7:9] == bytearray([0x0D, 7])  # both kept
    valve.refuse = {0x1F}
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    with pytest.raises(HomeAssistantError, match="refused"):
        await hass.services.async_call(DOMAIN, "unpair_all", {"device_id": device.id}, blocking=True)


async def test_two_changes_at_once_both_stay(hass, valve):
    await setup_trv(hass)
    valve.push_first = True  # answers come late, so the two calls overlap
    valve.settings[7] = 0x03
    await asyncio.gather(
        set_entity(hass, "switch", "turn_on", "switch.trv_idle_screen_clock"),
        set_entity(hass, "switch", "turn_on", "switch.trv_idle_screen_valve"),
    )
    assert valve.settings[7] == 0x0F


async def test_a_refused_setting_is_reported(hass, valve):
    await setup_trv(hass)
    valve.refuse = {0x17}
    with pytest.raises(HomeAssistantError, match="refused"):
        await set_entity(hass, "select", "select_option", "select.trv_descaling", option="Never")
    assert state(hass, "select.trv_descaling") == "Every week"


async def test_a_dropped_link_does_not_silence_the_radio(hass, valve):
    original = valve.answer

    def dropped(value):
        if value[0] == 0x51:
            raise Exception("Device not found")
        return original(value)

    valve.answer = dropped
    await setup_trv(hass, bthome=False)
    assert state(hass, "text.trv_bluetooth_name") == "unavailable"
    valve.answer = original
    await hass.data["climate"].get_entity(CLIMATE).async_scan()
    await hass.async_block_till_done()
    assert state(hass, "text.trv_bluetooth_name") == "TRV"  # asked again on the next scan


async def test_with_bthome_a_failed_settings_read_is_tried_again_soon(hass, valve):
    original = valve.answer

    def broken(value):
        if value[0] == 0x22:
            raise Exception("GATT Protocol Error: Unlikely Error")
        return original(value)

    valve.answer = broken
    await setup_trv(hass)
    await broadcast(hass, flags())
    assert state(hass, "select.trv_broadcast_interval") == "unavailable"
    valve.answer = original
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=20, seconds=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, "select.trv_broadcast_interval") == "1 s"


async def test_a_refused_pin_gate_is_reported(hass, valve):
    entry = await setup_trv(hass)
    valve.key_in_force = True
    hass.config_entries.async_update_entry(entry, options={**entry.options, "conf_encryption_key": "ab" * 16})
    await hass.async_block_till_done(wait_background_tasks=True)
    valve.refuse = {0x1D}
    with pytest.raises(HomeAssistantError, match="refused"):
        await set_entity(hass, "switch", "turn_on", "switch.trv_ask_for_a_pairing_pin")


async def test_set_away_until_on_a_device_with_setting_switches(hass, valve):
    entry = await setup_trv(hass)
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)[0]
    await hass.services.async_call(
        DOMAIN, "set_away_until",
        {"device_id": device.id, "away_until": "2030-01-01 12:00", "temperature": 12}, blocking=True,
    )


# ---- what only the broadcast carries --------------------------------------------------------------


async def test_battery_voltage_and_link_in_use_from_the_broadcast(hass, valve):
    await setup_trv(hass)
    assert state(hass, "sensor.trv_battery_voltage") == "2.889"
    assert state(hass, "binary_sensor.trv_link_in_use") == "off"
    await broadcast(hass, flags()[:8] + b"\x01" + flags()[9:])
    assert state(hass, "binary_sensor.trv_link_in_use") == "on"
    # The status read does not take the voltage away (it is not in the status).
    await hass.data["climate"].get_entity(CLIMATE).async_scan()
    await hass.async_block_till_done()
    assert state(hass, "sensor.trv_battery_voltage") == "2.889"


async def test_a_2_00_radio_gets_no_link_in_use(hass, valve):
    await setup(hass, "bthome")
    await broadcast(hass, numbers(11, 20, 50), bytes([0x40, 9, 1, 0x0F, 0, 0x15, 0, 0x1F, 0, 0x2D, 0]))
    await setup(hass, DOMAIN, title="TRV", data={"name": "TRV", "mac": MAC})
    assert hass.states.get("binary_sensor.trv_link_in_use") is None
    assert state(hass, "sensor.trv_battery_voltage") == "2.889"


async def test_the_buttons_and_the_wheel(hass, valve):
    await setup_trv(hass)
    # Set C: packet id, the centre, left and right buttons, then the wheel (PROTOCOL.md 3).
    await broadcast(hass, bytes([0x40, 0x00, 7, 0x3A, 0, 0x3A, 4, 0x3A, 0, 0x3C, 0, 0]))
    assert hass.states.get("event.trv_mode_button").attributes["event_type"] == "long_press"
    assert state(hass, "event.trv_boost_button") == "unknown"
    await broadcast(hass, bytes([0x40, 0x00, 8, 0x3A, 0, 0x3A, 0, 0x3A, 0, 0x3C, 2, 3]))
    wheel = hass.states.get("event.trv_wheel")
    assert (wheel.attributes["event_type"], wheel.attributes["steps"]) == ("rotate_right", 3)
    await broadcast(hass, bytes([0x40, 0x00, 9, 0x3A, 1, 0x3A, 0, 0x3A, 0, 0x3C, 0, 0]))
    assert hass.states.get("event.trv_boost_button").attributes["event_type"] == "press"


async def test_eq3_firmware_gets_no_broadcast_entities(hass, valve):
    valve.version = 148
    await setup_trv(hass, bthome=False)
    assert hass.states.get("sensor.trv_battery_voltage") is None
    assert hass.states.get("event.trv_boost_button") is None


async def test_broadcast_entities_do_not_wait_for_a_connection(hass, valve):
    valve.reachable = False  # a phone holds the link
    await setup_trv(hass)
    assert state(hass, "sensor.trv_battery_voltage") == "2.889"
    await broadcast(hass, bytes([0x40, 0x00, 7, 0x3A, 1, 0x3A, 0, 0x3A, 0, 0x3C, 0, 0]))
    assert hass.states.get("event.trv_boost_button").attributes["event_type"] == "press"


# ---- the screen card ------------------------------------------------------------------------------

SCREEN = f"custom_components.{DOMAIN}.screen"


async def watch(hass, hass_ws_client, entity_id=CLIMATE):
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/screen/subscribe", "entity_id": entity_id})
    result = await client.receive_json()
    return client, result


async def next_state(client):
    msg = await asyncio.wait_for(client.receive_json(), 5)
    assert msg["type"] == "event", msg
    return msg["event"]


async def test_the_screen_is_sent_while_a_card_watches(hass, valve, hass_ws_client, monkeypatch):
    monkeypatch.setattr(f"{SCREEN}.RENEW", 0.05)
    await setup_trv(hass)
    client, result = await watch(hass, hass_ws_client)
    assert result["success"]
    state = await next_state(client)
    while not state["live"]:
        state = await next_state(client)
    assert state == {"segments": bytes(range(13)).hex(), "live": True, "paused": False}
    # A push between renewals reaches the card too, and only the screen's watchers.
    thermostat = hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))]
    thermostat._conn._callback(bytearray(b"\x01\x23" + bytes([0xFF] * 13)))
    while (state := await next_state(client))["segments"] != "ff" * 13:
        pass
    await asyncio.sleep(0.2)
    renewals = [c for c in valve.commands if c == bytes([0x23, 0x01])]
    assert len(renewals) >= 3  # renewed, so the lease and the link stay up
    # The last card leaves: the lease is ended at once.
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": result["id"]})
    await asyncio.sleep(0.2)
    assert valve.commands[-1] == bytes([0x23, 0x02])
    count = len(valve.commands)
    await asyncio.sleep(0.2)
    assert len(valve.commands) == count  # nothing more is sent


async def test_the_screen_pauses_when_nobody_presses(hass, valve, hass_ws_client, monkeypatch):
    monkeypatch.setattr(f"{SCREEN}.RENEW", 0.05)
    monkeypatch.setattr(f"{SCREEN}.IDLE", 0.3)
    await setup_trv(hass)
    client, _ = await watch(hass, hass_ws_client)
    while not (await next_state(client))["paused"]:
        pass
    await asyncio.sleep(0.1)
    assert valve.commands[-1] == bytes([0x23, 0x02])
    await client.send_json_auto_id({"type": f"{DOMAIN}/screen/wake", "entity_id": CLIMATE})
    while (state := await next_state(client))["paused"] or not state["live"]:
        pass
    assert valve.commands[-1] == bytes([0x23, 0x01])


async def test_the_buttons(hass, valve, hass_ws_client):
    await setup_trv(hass)
    client = await hass_ws_client(hass)
    for what, hold in ((2, 4), (0x86, 4), (1, 4), (4, 0)):
        await client.send_json_auto_id(
            {"type": f"{DOMAIN}/screen/press", "entity_id": CLIMATE, "what": what, "hold": hold}
        )
        assert (await client.receive_json())["success"]
    presses = [c.hex() for c in valve.commands if c[0] == 0x19]
    assert presses == ["190204", "198604", "190104", "190400"]  # a wheel detent is always a tap
    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/screen/press", "entity_id": CLIMATE, "what": 0x81, "hold": 0}
    )
    assert not (await client.receive_json())["success"]


async def test_the_screen_needs_the_2_0x_firmware(hass, valve, hass_ws_client):
    valve.version = 148
    await setup_trv(hass, bthome=False)
    _, result = await watch(hass, hass_ws_client)
    assert result["error"]["code"] == "not_supported"
    _, result = await watch(hass, hass_ws_client, "sensor.trv_valve")
    assert result["error"]["code"] == "not_supported"
    _, result = await watch(hass, hass_ws_client, "climate.nothing")
    assert result["error"]["code"] == "not_found"


async def test_the_card_is_unknown_to_the_screen_of_eq3_firmware(hass, valve):
    """The library: a screen frame is not taken for the version answer, and wakes no entity."""
    await setup_trv(hass)
    thermostat = hass.data[DOMAIN][next(iter(hass.data[DOMAIN]))]
    updates = []
    thermostat.register_update_callback(lambda: updates.append(1))
    thermostat._conn._callback(bytearray(b"\x01\x23\x00\x00" + b"1" * 11))
    assert thermostat.firmware_version == "203"
    assert thermostat.screen == b"\x00\x00" + b"1" * 11
    assert updates == []


# ---- the schedule card ----------------------------------------------------------------------------

DAY = [{"temp": 17.0, "until": "06:00"}, {"temp": 21.0, "until": "22:00"}, {"temp": 17.0, "until": "24:00"}]


async def schedule(hass, hass_ws_client, command, **data):
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/schedule/{command}", "entity_id": CLIMATE, **data})
    return await client.receive_json()


@pytest.mark.parametrize("version", [0xCA, 148])
async def test_the_week_is_read_day_by_day(hass, valve, hass_ws_client, version):
    valve.version = version  # eQ-3's firmware has the same schedule commands
    valve.days[2] = bytes([40, 144] * 7)  # Monday: 20 °C all day
    await setup_trv(hass, bthome=version == 0xCA)
    result = await schedule(hass, hass_ws_client, "refresh")
    assert result["success"], result
    week = result["result"]["week"]
    assert week["mon"] == [{"temp": 20.0, "until": "24:00"}]
    assert week["sat"] == week["sun"] == week["fri"] == DAY
    assert [c[1] for c in valve.commands if c[0] == 0x20] == [0, 1, 2, 3, 4, 5, 6]


async def test_a_week_is_written_in_as_few_writes_as_it_allows(hass, valve, hass_ws_client):
    await setup_trv(hass)
    weekday = [{"temp": 18.5, "until": "07:30"}, {"temp": 16.0, "until": "24:00"}]
    week = {d: weekday for d in ("mon", "tue", "wed", "thu", "fri")} | {"sat": DAY, "sun": DAY}
    result = await schedule(hass, hass_ws_client, "set", week=week)
    assert result["success"], result
    assert valve.schedule_writes == [7, 8]  # the weekend, then the weekdays
    assert valve.days[3] == bytes([37, 45, 32, 144] + [32, 144] * 5)  # the last period fills the slots
    assert result["result"]["week"] == week  # read back from the thermostat
    valve.schedule_writes.clear()
    result = await schedule(hass, hass_ws_client, "set", week={d: DAY for d in week} | {"wed": weekday})
    assert valve.schedule_writes == [7, 2, 3, 4, 5, 6]


@pytest.mark.parametrize(
    "day, error",
    [
        ([{"temp": 17, "until": "06:00"}], "only it, runs until 24:00"),
        ([{"temp": 17, "until": "06:05"}, {"temp": 17, "until": "24:00"}], "10-minute grid"),
        ([{"temp": 17, "until": "08:00"}, {"temp": 17, "until": "07:00"}, {"temp": 17, "until": "24:00"}], "go up"),
        ([{"temp": 17.3, "until": "24:00"}], "steps of 0.5"),
        ([{"temp": 17, "until": "24:00"}] * 8, "1 to 7 periods"),
    ],
)
async def test_a_week_the_thermostat_cannot_store_is_refused(hass, valve, hass_ws_client, day, error):
    await setup_trv(hass)
    result = await schedule(hass, hass_ws_client, "set", week={d: DAY for d in DAYS_} | {"tue": day})
    assert not result["success"] and error in result["error"]["message"]
    assert valve.schedule_writes == []


DAYS_ = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")


async def test_a_malformed_stored_day_is_read_settled(hass, valve, hass_ws_client):
    await setup_trv(hass)
    # Thursday: 20:00, then a time that goes back; Friday: six pairs and buffer junk (0xFF, past 24:00).
    valve.days[5] = bytes([34, 120, 42, 114] + [34, 144] * 5)
    valve.days[6] = bytes([34, 36, 42, 132] + [34, 144] * 4 + [0xFF, 0xFF])
    valve.days[2] = bytes([34, 36, 42, 132, 34, 140, 0xFF, 0xFF, 0, 0, 0, 0, 0, 0])
    result = await schedule(hass, hass_ws_client, "refresh")
    week = result["result"]["week"]
    assert week["thu"] == [{"temp": 17.0, "until": "20:00"}, {"temp": 21.0, "until": "24:00"}]
    assert week["fri"] == DAY
    assert week["mon"][-1] == {"temp": 17.0, "until": "24:00"}
    # ...so the week, as read, can be saved back.
    result = await schedule(hass, hass_ws_client, "set", week=week)
    assert result["success"], result


async def test_opening_the_schedule_card_does_not_connect(hass, valve, hass_ws_client):
    await setup_trv(hass)
    sent = len(valve.commands)
    result = await schedule(hass, hass_ws_client, "get")
    assert result["result"] == {"week": None, "read_at": None}
    assert len(valve.commands) == sent  # nothing went to the thermostat
    await schedule(hass, hass_ws_client, "refresh")
    sent = len(valve.commands)
    result = await schedule(hass, hass_ws_client, "get")
    assert result["result"]["week"]["mon"] == DAY and result["result"]["read_at"]
    assert len(valve.commands) == sent
    # A saved week is what is shown next time.
    flat = [{"temp": 19.0, "until": "24:00"}]
    await schedule(hass, hass_ws_client, "set", week={d: flat for d in DAYS_})
    result = await schedule(hass, hass_ws_client, "get")
    assert result["result"]["week"]["sun"] == flat


async def test_the_card_shows_changes_made_by_the_action_and_the_fetch_button(hass, valve, hass_ws_client):
    # One week as last seen, whichever path read or wrote it.
    await setup_trv(hass)
    await hass.services.async_call("button", "press", {"entity_id": "button.trv_fetch_schedule"}, blocking=True)
    assert (await schedule(hass, hass_ws_client, "get"))["result"]["week"]["mon"] == DAY
    await hass.services.async_call(
        DOMAIN,
        "set_schedule",
        {"entity_id": "button.trv_fetch_schedule", "days": ["tue"], "target_temp_0": 19},
        blocking=True,
    )
    week = (await schedule(hass, hass_ws_client, "get"))["result"]["week"]
    assert week["tue"] == [{"temp": 19.0, "until": "24:00"}] and week["mon"] == DAY


async def test_watching_again_starts_as_not_answered_yet(hass, valve, hass_ws_client, monkeypatch):
    monkeypatch.setattr(f"{SCREEN}.RENEW", 0.05)
    await setup_trv(hass)
    client, _ = await watch(hass, hass_ws_client)
    while not (await next_state(client))["live"]:
        pass
    await client.send_json_auto_id({"type": "unsubscribe_events", "subscription": 1})
    await asyncio.sleep(0.3)  # the run ends, having been answered
    valve.reachable = False
    client, _ = await watch(hass, hass_ws_client)
    states = [await next_state(client) for _ in range(2)]
    assert states[0]["live"] is None  # not "connected" from the run before
    assert all(s["live"] is not True for s in states)


async def test_a_partial_read_keeps_the_time_of_the_last_full_read(hass, valve, hass_ws_client):
    await setup_trv(hass)
    await schedule(hass, hass_ws_client, "refresh")
    first = (await schedule(hass, hass_ws_client, "get"))["result"]["read_at"]
    await hass.services.async_call(
        DOMAIN, "set_schedule", {"entity_id": "button.trv_fetch_schedule", "days": ["tue"], "target_temp_0": 19},
        blocking=True,
    )
    result = (await schedule(hass, hass_ws_client, "get"))["result"]
    assert result["read_at"] == first and result["week"]["tue"] == [{"temp": 19.0, "until": "24:00"}]


async def test_days_written_before_a_failure_are_kept(hass, valve, hass_ws_client, monkeypatch):
    monkeypatch.setattr(f"{LIB}.eq3btsmart.REPLY_TIMEOUT", 0.2)
    await setup_trv(hass)
    await schedule(hass, hass_ws_client, "refresh")
    original = valve.answer

    def out_of_range_after_the_weekend(value):
        if value[0] == 0x10 and value[1] != 7 or value[0] == 0x20:
            raise TimeoutError
        return original(value)

    valve.answer = out_of_range_after_the_weekend
    weekend = [{"temp": 22.0, "until": "24:00"}]
    week = {d: DAY for d in DAYS_} | {"sat": weekend, "sun": weekend, "wed": weekend}
    result = await schedule(hass, hass_ws_client, "set", week=week)
    assert not result["success"]
    seen = (await schedule(hass, hass_ws_client, "get"))["result"]["week"]
    assert seen["sat"] == seen["sun"] == weekend  # written and acknowledged
    assert seen["wed"] == DAY  # never stored


async def presets(hass, hass_ws_client, command, **data):
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/schedule/{command}", **data})
    return await client.receive_json()


async def test_presets_are_shared_and_never_use_bluetooth(hass, valve, hass_ws_client):
    await setup_trv(hass)
    sent = len(valve.commands)
    assert (await presets(hass, hass_ws_client, "presets"))["result"] == {"presets": []}
    week = {d: DAY for d in DAYS_}
    result = await presets(hass, hass_ws_client, "preset_save", name=" Winter ", week=week)
    assert result["result"]["presets"] == [{"name": "Winter", "week": week}]
    flat = {d: [{"temp": 19.0, "until": "24:00"}] for d in DAYS_}
    await presets(hass, hass_ws_client, "preset_save", name="Winter", week=flat)  # same name: replaced
    await presets(hass, hass_ws_client, "preset_save", name="away", week=week)
    names = [p["name"] for p in (await presets(hass, hass_ws_client, "presets"))["result"]["presets"]]
    assert names == ["away", "Winter"]
    bad = await presets(hass, hass_ws_client, "preset_save", name="bad", week=week | {"mon": [{"temp": 19, "until": "07:00"}]})
    assert not bad["success"] and "mon:" in bad["error"]["message"]
    result = await presets(hass, hass_ws_client, "preset_delete", name="away")
    assert result["result"]["presets"] == [{"name": "Winter", "week": flat}]
    assert len(valve.commands) == sent


async def test_text_on_the_screen(hass, valve):
    await setup_trv(hass)
    device = next(iter(dr.async_entries_for_config_entry(dr.async_get(hass), next(iter(hass.data[DOMAIN])))))
    show = lambda **data: hass.services.async_call(  # noqa: E731
        DOMAIN, "show_text", {"device_id": device.id, **data}, blocking=True
    )
    await show(message="Hi")  # right-aligned, 10 s
    assert valve.commands[-1] == bytes([0x0F, 255, 255, 17, 18] + [255] * 5 + [20, 0, 0, 0, 0, 0])
    await show(message="Hello 20", until_cleared=True, scroll_speed=2)  # scrolls, from the first letter
    assert valve.commands[-1] == bytes([0x0F, 17, 14, 21, 21, 24, 255, 2, 0, 255, 0xFF, 0xC0, 0, 0, 0, 0])
    await hass.services.async_call(DOMAIN, "clear_text", {"device_id": device.id}, blocking=True)
    assert valve.commands[-1] == bytes([0x0F] + [255] * 9 + [0] * 6)
    sent = len(valve.commands)
    with pytest.raises(ServiceValidationError, match="cannot draw '!'"):
        await show(message="Hi!")
    with pytest.raises(vol.Invalid):
        await show(message="0123456789")
    assert len(valve.commands) == sent


# ---- a lost clock (#160) ---------------------------------------------------------------------------

# Packets of a real 2.0x thermostat: on its date screen, with its state, and with the broadcast off.
NO_CLOCK = bytes.fromhex("02010511074670b75bffa64a1390904f654251133e09096551332d44657634")
STATE = bytes.fromhex("0201051016d2fc4009000f00150019001f012d00")
SWITCHED_OFF = bytes.fromhex("02010509096551332d44657634")
NAME_ONLY = bytes.fromhex("09096551332d44657634")


async def hear(hass, raw, minute):
    """One packet, `minute` minutes from now. As Home Assistant does, it carries the old BTHome data."""
    _get_manager(hass).scanner_adv_received(
        BluetoothServiceInfoBleak(
            name="eQ3-TRV", address=MAC, rssi=-60, manufacturer_data={},
            service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": flags()},
            service_uuids=[], source="local", device=BLEDevice(MAC, "eQ3-TRV", {}), advertisement=None,
            connectable=True, time=time.monotonic() + minute * 60, tx_power=None, raw=raw,
        )
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def times_sent(hass, valve, *packets):
    """The minutes at which the time was sent, for (minute, packet) pairs."""
    sent = []
    for minute, raw in packets:
        before = len(valve.commands)
        await hear(hass, raw, minute)
        new = [c[0] for c in valve.commands[before:]]
        assert set(new) <= {0x03}  # only the time, not the settings
        sent += [minute] * len(new)
    return sent


async def test_a_thermostat_that_lost_its_clock_gets_the_time(hass, valve):
    await setup_trv(hass)
    packets = [(0, STATE)] + [(m, NO_CLOCK) for m in range(1, 60)]
    assert await times_sent(hass, valve, *packets) == [6, 16, 26]  # three tries, then the daily read


async def test_its_state_again_ends_the_tries(hass, valve):
    await setup_trv(hass)
    packets = [(1, NO_CLOCK), (3, NO_CLOCK), (6, NO_CLOCK), (7, STATE), (8, NO_CLOCK), (12, NO_CLOCK), (13, NO_CLOCK)]
    assert await times_sent(hass, valve, *packets) == [6, 13]


@pytest.mark.parametrize("between", [[], [(m, SWITCHED_OFF) for m in range(30, 60)]])
async def test_a_second_battery_change_waits_the_five_minutes_too(hass, valve, between):
    """With its broadcast off, no BTHome data tells that the first one is over."""
    await setup_trv(hass)
    first = [(m, NO_CLOCK) for m in range(1, 30)]
    second = [(m, NO_CLOCK) for m in range(60, 70)]
    assert await times_sent(hass, valve, *first, *between, *second) == [6, 16, 26, 65]


@pytest.mark.parametrize("raw", [SWITCHED_OFF, NAME_ONLY, STATE, None])
async def test_what_is_not_a_lost_clock(hass, valve, raw):
    await setup_trv(hass)
    assert await times_sent(hass, valve, *[(m, raw) for m in range(60)]) == []


async def test_a_short_gap_after_an_update_is_not_a_lost_clock(hass, valve):
    await setup_trv(hass)
    assert await times_sent(hass, valve, (0, STATE), (1, NO_CLOCK), (4, NO_CLOCK), (5, STATE), (9, NO_CLOCK)) == []


async def test_the_name_between_two_packets_changes_nothing(hass, valve):
    await setup_trv(hass)
    assert await times_sent(hass, valve, (1, NO_CLOCK), (2, NO_CLOCK), (3, NAME_ONLY), (6, NO_CLOCK)) == [6]


async def test_without_bthome_the_ten_minute_read_gives_the_time(hass, valve):
    valve.version = 148
    await setup_trv(hass, bthome=False)
    assert await times_sent(hass, valve, *[(m, NO_CLOCK) for m in range(60)]) == []


async def test_out_of_reach_with_a_lost_clock_is_tried_again(hass, valve, caplog):
    await setup_trv(hass)
    valve.reachable = False
    assert await times_sent(hass, valve, (1, NO_CLOCK), (3, NO_CLOCK), (6, NO_CLOCK)) == []
    assert "sending the time failed" in caplog.text
    valve.reachable = True
    assert await times_sent(hass, valve, (10, NO_CLOCK), (14, NO_CLOCK), (16, NO_CLOCK)) == [16]


async def test_an_older_home_assistant_has_no_such_callback(hass, valve, monkeypatch):
    from homeassistant.components import bluetooth

    monkeypatch.delattr(bluetooth, "async_register_advertisement_callback")
    await setup_trv(hass)
    assert hass.states.get(CLIMATE).state == "heat"


async def test_a_status_from_the_date_screen_keeps_the_last_values(hass, valve, caplog):
    """Its answer to the time still says ui state 0 (#163)."""
    await setup_trv(hass, bthome=False)
    valve.ui_state, valve.target = 0, 0
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(CLIMATE).attributes["temperature"] == 20
    assert "Error" not in caplog.text
    valve.ui_state, valve.target = 4, 22
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=20, seconds=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.states.get(CLIMATE).attributes["temperature"] == 22


# ---- a refused command (#163) ----------------------------------------------------------------------

REFUSED = "refused the command"


@pytest.mark.parametrize(("domain", "service", "data"), [
    ("climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 23}),
    ("climate", "set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "auto"}),
    ("climate", "set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "heat"}),
    ("climate", "set_hvac_mode", {"entity_id": CLIMATE, "hvac_mode": "off"}),
    ("climate", "set_preset_mode", {"entity_id": CLIMATE, "preset_mode": "eco"}),
    ("climate", "set_preset_mode", {"entity_id": CLIMATE, "preset_mode": "comfort"}),
    ("climate", "set_preset_mode", {"entity_id": CLIMATE, "preset_mode": "boost"}),
    ("lock", "unlock", {"entity_id": "lock.trv_locked"}),
    ("switch", "turn_on", {"entity_id": "switch.trv_away"}),
    ("switch", "turn_on", {"entity_id": "switch.trv_window_manual_open"}),
    ("number", "set_value", {"entity_id": "number.trv_comfort", "value": 22}),
    ("number", "set_value", {"entity_id": "number.trv_offset", "value": 1}),
    ("number", "set_value", {"entity_id": "number.trv_window_open_temperature", "value": 10}),
    ("switch", "turn_off", {"entity_id": "switch.trv_window_auto_detect"}),
    (DOMAIN, "set_schedule", {"entity_id": "button.trv_fetch_schedule", "days": ["mon"], "target_temp_0": 17}),
])
async def test_a_refused_command_is_an_error(hass, valve, domain, service, data):
    await setup_trv(hass)
    valve.refuses = True
    with pytest.raises(HomeAssistantError, match=REFUSED):
        await hass.services.async_call(domain, service, data, blocking=True)
    await hass.async_block_till_done()
    state = hass.states.get(CLIMATE)
    assert (state.state, state.attributes["temperature"]) == ("heat", 20)  # as before


async def test_the_schedule_card_says_that_the_week_was_refused(hass, valve, hass_ws_client):
    await setup_trv(hass)
    valve.refuses = True
    client = await hass_ws_client(hass)
    day = [{"temp": 17, "until": "24:00"}]
    await client.send_json_auto_id({
        "type": f"{DOMAIN}/schedule/set", "entity_id": CLIMATE,
        "week": {name: day for name in ("sat", "sun", "mon", "tue", "wed", "thu", "fri")},
    })
    error = (await client.receive_json())["error"]
    assert error["code"] == "refused" and REFUSED in error["message"]


async def test_the_valve_has_long_term_statistics(hass, valve):
    """On eQ-3's firmware nothing else keeps its history (#161)."""
    await setup_trv(hass, bthome=False)
    state = hass.states.get("sensor.trv_valve")
    assert state.state == "50"
    assert state.attributes["state_class"] == "measurement"
    assert state.attributes["unit_of_measurement"] == "%"


async def test_window_manual_open_opens_and_closes_the_window(hass, valve):
    """For an external window sensor (#172)."""
    await setup_trv(hass)
    window = "switch.trv_window_manual_open"
    for service, command, state in ("turn_on", b"\x30\x01", "on"), ("turn_off", b"\x30\x00", "off"):
        sent = len(valve.commands)
        await hass.services.async_call("switch", service, {"entity_id": window}, blocking=True)
        await hass.async_block_till_done()
        assert valve.commands[sent:] == [command]
        assert hass.states.get(window).state == state
        assert hass.states.get("binary_sensor.trv_window_open").state == state
    await broadcast(hass, flags(window=1))  # detected by the thermostat itself
    assert hass.states.get(window).state == "on"
    await broadcast(hass, flags())  # its own timeout
    assert hass.states.get(window).state == "off"


async def test_a_lost_window_command_is_an_error(hass, valve, monkeypatch):
    monkeypatch.setattr("custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.eq3btsmart.REPLY_TIMEOUT", 0.05)
    await setup_trv(hass)
    window = "switch.trv_window_manual_open"
    valve.lose = 1
    with pytest.raises(HomeAssistantError, match="TRV: no answer to command 30"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": window}, blocking=True)
    assert hass.states.get(window).state == "off"


@pytest.mark.parametrize("before", ["push_first", "frame_first"])
async def test_the_window_command_waits_for_its_own_answer(hass, valve, before):
    """Not for a status push with the old state, nor for a frame of the screen card."""
    await setup_trv(hass)
    setattr(valve, before, True)
    window = "switch.trv_window_manual_open"
    await hass.services.async_call("switch", "turn_on", {"entity_id": window}, blocking=True)
    assert hass.states.get(window).state == "on"


@pytest.mark.parametrize("version", [148, 202])
async def test_no_window_manual_open_before_203(hass, valve, version):
    valve.version = version
    await setup_trv(hass, bthome=version >= 200)
    assert hass.states.get("switch.trv_boost") is not None
    assert (hass.states.get("switch.trv_window_auto_detect") is not None) == (version >= 200)
    assert hass.states.get("switch.trv_window_manual_open") is None


async def test_window_auto_detect_needs_a_timeout(hass, valve):
    """With the timeout at 0 the firmware never detects a window, whatever the setting says."""
    await setup_trv(hass)
    detect, timeout = "switch.trv_window_auto_detect", "number.trv_window_open_timeout"

    async def set_timeout(minutes):
        data = {"entity_id": timeout, "value": minutes}
        await hass.services.async_call("number", "set_value", data, blocking=True)
        await hass.async_block_till_done()

    assert hass.states.get(detect).state == "on"
    await set_timeout(0)
    assert hass.states.get(detect).state == "off"
    with pytest.raises(HomeAssistantError, match="Set the timeout first"):
        await hass.services.async_call("switch", "turn_on", {"entity_id": detect}, blocking=True)
    await set_timeout(15)
    assert hass.states.get(detect).state == "on"  # the setting itself was never changed
    valve.settings[10] = 0
    valve.window_time = 0
    await hass.services.async_call("number", "set_value", {"entity_id": timeout, "value": 10}, blocking=True)
    await hass.services.async_call("switch", "turn_on", {"entity_id": detect}, blocking=True)
    await hass.async_block_till_done()
    assert hass.states.get(detect).state == "on" and valve.settings[10] == 1


async def test_no_two_entities_share_a_name(hass, valve):
    await setup_trv(hass, conf_debug_mode=True)
    await broadcast(hass, flags())
    entities = [e for e in er.async_get(hass).entities.values() if e.platform == DOMAIN]
    names = [e.original_name for e in entities]
    assert sorted(names, key=str) == sorted(set(names), key=str)


@pytest.mark.parametrize(("domain", "old", "new"), [
    ("number", "Away", "Away Temperature"),
    ("number", "Window Open", "Window Open Temperature"),
    ("switch", "Window auto-detect", "Window Auto-Detect"),
])
async def test_a_renamed_entity_keeps_its_ids(hass, valve, domain, old, new):
    """An installation from before the rename: same unique id, same entity id (#162)."""
    registry = er.async_get(hass)
    unique_id = f"{MAC.lower()}_{old}"
    before = registry.async_get_or_create(domain, DOMAIN, unique_id, suggested_object_id="mine", original_name=old)
    await setup_trv(hass)
    after = registry.async_get(before.entity_id)
    assert (after.entity_id, after.unique_id, after.original_name) == (f"{domain}.mine", unique_id, new)
    assert hass.states.get(f"{domain}.mine").state != "unavailable"


# ---- the firmware update --------------------------------------------------------------------------

UPDATE = "update.trv_firmware"


def newest_firmware():
    from custom_components.dbuezas_eq3btsmart.firmware import Image, Release

    return Release("2.03", "https://x", "notes", Image("m", "", 1, 203), Image("r", "", 1, "5.3"))


@pytest.mark.parametrize(("version", "radio", "state", "installed"), [
    (202, 2, "on", "2.02"),
    (203, 3, "off", "2.03"),
    (203, 2, "on", "2.03 (Bluetooth chip not updated)"),
    (204, 4, "off", "2.04"),  # a development build
])
async def test_the_firmware_update_is_offered(hass, valve, version, radio, state, installed):
    valve.release, valve.version, valve.app_info = newest_firmware(), version, bytes([1, 0, 5, radio])
    await setup_trv(hass)
    shown = hass.states.get(UPDATE)
    assert (shown.state, shown.attributes["installed_version"], shown.attributes["latest_version"]) == (
        state, installed, "2.03"
    )


async def test_the_firmware_update_is_not_offered_on_eq3s_firmware(hass, valve):
    valve.release, valve.version = newest_firmware(), 148
    await setup_trv(hass, bthome=False)
    assert hass.states.get(UPDATE) is None


async def test_the_firmware_update_ends_when_eq3s_firmware_is_put_back(hass, valve):
    valve.release, valve.version = newest_firmware(), 202
    entry = await setup_trv(hass)
    assert state(hass, UPDATE) == "on"
    valve.version = 148
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, UPDATE) == "unknown"
    valve.reachable = False  # after a restart only the saved version is known
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert state(hass, UPDATE) == "unknown"
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call("update", "install", {"entity_id": UPDATE}, blocking=True)


async def test_a_thermostat_left_in_update_mode_can_be_updated_after_a_restart(hass, valve):
    valve.release, valve.version = newest_firmware(), 202
    entry = await setup_trv(hass)
    valve.reachable = False
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(UPDATE).state == "on"
    assert hass.states.get(UPDATE).attributes["installed_version"] == "2.02"


async def test_added_on_the_date_screen_is_read_again_soon(hass, valve):
    """The status on the date screen is not used; without this the presets are missing for a day."""
    valve.ui_state = 0
    await setup_trv(hass)
    await broadcast(hass, flags())
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, "number.trv_comfort") == "unknown"
    valve.ui_state = 4
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=20, seconds=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert state(hass, "number.trv_comfort") == "21.0"


async def test_a_pin_left_off_shows_until_it_is_on(hass, valve):
    valve.release, valve.version = newest_firmware(), 202
    entry = await setup_trv(hass)
    issues = lambda: [i for d, i in ir.async_get(hass).issues if i.startswith(("pin_off", "update_"))]  # noqa: E731

    async def install(thermostat, *args):
        assert args[-1] is False
        args[-2]("pin_off", True)
        args[-2]("update_broke_off", True)
        thermostat._last_read_ok = False

    with (
        patch(f"{LIB}.eq3btsmart.Thermostat.async_install_firmware", install),
        patch(f"custom_components.{DOMAIN}.update.async_download"),
    ):
        await hass.services.async_call("update", "install", {"entity_id": UPDATE}, blocking=True)
    assert len(issues()) == 2
    valve.access_flags |= 0b10
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not issues()


@pytest.mark.parametrize("options", [{"conf_encryption_key": KEY}, {}], ids=["key", "paired"])
async def test_a_pin_left_off_is_turned_on_later(hass, valve, options):
    valve.release, valve.version = newest_firmware(), 203
    await setup_trv(hass, **options)
    entity = hass.data["update"].get_entity(UPDATE)
    entity._note("pin_off", True)
    valve.reachable = False
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=10, seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert entity._noted("pin_off")
    valve.reachable, valve.key_in_force = True, bool(options)
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(minutes=20, seconds=2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert not entity._noted("pin_off") and valve.access_flags & 0b10


async def test_ending_the_script_does_not_end_the_update(hass, valve):
    """The transfer goes on: cut short, it leaves a thermostat that does not heat."""
    valve.release, valve.version = newest_firmware(), 202
    await setup_trv(hass)
    begun, go_on, done = asyncio.Event(), asyncio.Event(), []

    async def install(*args):
        begun.set()
        await go_on.wait()
        done.append(True)

    with (
        patch(f"{LIB}.eq3btsmart.Thermostat.async_install_firmware", install),
        patch(f"custom_components.{DOMAIN}.update.async_download"),
    ):
        call = hass.async_create_task(
            hass.services.async_call("update", "install", {"entity_id": UPDATE}, blocking=True)
        )
        await begun.wait()
        call.cancel()
        go_on.set()
        await hass.async_block_till_done()
    assert done and hass.states.get(UPDATE).attributes["in_progress"] is False


@pytest.mark.parametrize("works", [True, False])
async def test_installing_the_firmware(hass, valve, works):
    valve.release, valve.version = newest_firmware(), 202
    await setup_trv(hass)
    seen = []

    async def install(thermostat, main, main_version, radio, radio_version, progress, note, pin_owed):
        assert (main, main_version, radio, radio_version) == (b"m", 203, b"r", "5.3")
        waiting = hass.states.get(UPDATE).attributes
        assert (waiting["in_progress"], waiting["update_percentage"]) == (True, None)
        progress(40.7)
        seen.append(hass.states.get(UPDATE).attributes)
        valve.version = 203
        thermostat.handle_notification(bytearray(valve.answer(b"\x00")))
        if not works:
            valve.app_info = bytes([1, 0, 4, 6])
            thermostat.radio_version = "4.6"
            raise HomeAssistantError("it stopped")

    async def download(hass, image):
        return image.url.encode()

    with (
        patch(f"{LIB}.eq3btsmart.Thermostat.async_install_firmware", install),
        patch(f"custom_components.{DOMAIN}.update.async_download", download),
    ):
        call = hass.services.async_call("update", "install", {"entity_id": UPDATE}, blocking=True)
        if works:
            await call
        else:
            with pytest.raises(HomeAssistantError, match="it stopped"):
                await call
    await hass.async_block_till_done()
    assert (seen[0]["in_progress"], seen[0]["update_percentage"]) == (True, 40)
    state = hass.states.get(UPDATE)
    assert (state.state, state.attributes["in_progress"]) == ("off" if works else "on", False)
    if works:
        assert hass.states.get("switch.trv_window_manual_open") is not None  # new in 2.03, with no restart
