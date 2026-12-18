"""Run from the repository root: pip install -r requirements_test.txt, then pytest."""
import sys
import time
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import custom_components.dbuezas_eq3btsmart  # noqa: F401, before Home Assistant looks for its own
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection import BleakConnection
import pytest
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
REQUEST = f"custom_components.{DOMAIN}.python_eq3bt.eq3bt.bleakconnection.BleakConnection.async_make_request"


def numbers(room, target, valve):
    temps = b"".join(b"\x02" + int(t * 100).to_bytes(2, "little") for t in (room, target))
    return b"\x40" + temps + b"\x0c\x49\x0b\x2f" + bytes([valve])


def flags(mode=1, boost=0, unlocked=0):
    return bytes([0x40, 9, mode, 0x0F, boost, 0x15, 0, 0x19, 0, 0x1F, unlocked, 0x2D, 0])


class Valve:
    """What the thermostat answers over a connection."""

    target = 20.0
    reachable = True
    mode = 0x21  # manual, locked
    away = bytes(4)  # day, year - 2000, half hours, month: read only with the away flag (0x02)

    def __init__(self):
        self.commands = []

    async def request(self, connection, value):
        if not self.reachable:
            raise Exception("Device not found")
        self.commands.append(bytes(value))
        if value[0] == 0x00:
            connection._callback(bytearray(b"\x01\xca\0\0" + b"1234567890" + b"\0"))
            return
        if value[0] == 0x41 or (value[0] == 0x40 and value[1] & 0x40):
            self.target = (value[1] & 0x3F) / 2
        status = [2, 1, self.mode, 50, 4, int(self.target * 2), *self.away, 24, 3, 42, 34, 7]
        connection._callback(bytearray(status))


@pytest.fixture
def valve(enable_custom_integrations, enable_bluetooth):
    valve = Valve()

    async def request(connection, value, retries=14):
        await valve.request(connection, value)

    with patch(REQUEST, request):
        yield valve


async def broadcast(hass, *payloads, rssi=-60):
    for data in payloads:
        _get_manager(hass).scanner_adv_received(
            BluetoothServiceInfoBleak(
                name="CC-RT-BLE", address=MAC, rssi=rssi, manufacturer_data={},
                service_data={"0000fcd2-0000-1000-8000-00805f9b34fb": data},
                service_uuids=[], source="local", device=BLEDevice(MAC, "CC-RT-BLE", {}),
                advertisement=None, connectable=False, time=time.monotonic(), tx_power=None,
            )
        )
        await hass.async_block_till_done()


async def setup(hass, domain, **kwargs):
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
    assert len(valve.commands) == commands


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
    assert [c[0] for c in valve.commands[commands:]] == [0x03]  # only the read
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
    assert len(valve.commands) == commands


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
    assert len(valve.commands) == commands
    assert valve.target == 20


async def test_current_temperature_from_an_external_sensor(hass, valve):
    hass.states.async_set("sensor.room", "19.5")
    await setup_trv(hass, conf_external_temp_sensor="sensor.room")
    assert hass.states.get(CLIMATE).attributes["current_temperature"] == 19.5
    hass.states.async_set("sensor.room", "unavailable")
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).attributes["current_temperature"] is None


async def test_firmware_version_on_the_device(hass, valve, caplog):
    entry = await setup_trv(hass, bthome=False)
    device = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert [d.sw_version for d in device] == ["202"]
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
