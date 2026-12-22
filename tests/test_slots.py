"""Several thermostats that share the few connection slots of one Bluetooth proxy (issue #155)."""
import asyncio
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.helpers import issue_registry as ir
from bleak.backends.device import BLEDevice
from bleak.exc import BleakError

from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt import BackendException
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection import BleakConnection
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.eq3btsmart import Mode, Thermostat

MODULE = "custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection"


class Proxy:
    """An ESPHome proxy as Home Assistant's client sees it. bleak_retry_connector is the real one."""

    def __init__(self, slots):
        self.slots = slots
        self.links = {}  # client: address
        self.most = self.connects = self.attempts = 0
        self.sees = True
        self.counts = True  # it reports its slots
        self.error = None  # the thermostat's own failure, whatever the slots

    def get_allocations(self):
        if not self.counts:
            return None
        return SimpleNamespace(
            slots=self.slots, free=self.slots - len(self.links), allocated=list(self.links.values())
        )

    def scanners(self, hass, address, connectable):
        return [SimpleNamespace(scanner=self)] if self.sees else []

    def client(self):
        proxy = self

        class Client:
            is_connected = False

            def __init__(self, device, **kwargs):
                self.address = device.address

            async def connect(self, **kwargs):
                proxy.attempts += 1
                if len(proxy.links) >= proxy.slots or not proxy.sees:
                    raise BleakError("No backend with an available connection slot that can reach address")
                await asyncio.sleep(0.01)  # on its way to the proxy: others may take the last slot
                if proxy.error:
                    raise BleakError(proxy.error)
                if len(proxy.links) >= proxy.slots:
                    raise BleakError("Disconnected")
                proxy.links[self] = self.address
                proxy.connects += 1
                proxy.most = max(proxy.most, len(proxy.links))
                self.is_connected = True

            async def disconnect(self):
                proxy.links.pop(self, None)
                self.is_connected = False

        return Client


@pytest.fixture
def proxy():
    proxy = Proxy(slots=3)
    with (
        patch(f"{MODULE}.bluetooth.async_scanner_devices_by_address", proxy.scanners),
        patch(
            f"{MODULE}.bluetooth.async_ble_device_from_address",
            lambda hass, mac, connectable: BLEDevice(mac, "TRV", {}),
        ),
        patch(f"{MODULE}.BleakClient", proxy.client()),
        patch("bleak_retry_connector.calculate_backoff_time", return_value=0.01),
        patch(f"{MODULE}.IDLE_DISCONNECT_SLOT_WANTED", 0.1),
        patch(f"{MODULE}.SLOT_RETRY", 0.05),
    ):
        yield proxy


@pytest.fixture
def thermostats(hass, proxy):
    conns = [
        BleakConnection(f"00:1A:22:00:00:0{i}", f"TRV{i}", "AUTO", hass=hass, callback=None) for i in range(5)
    ]
    yield conns
    for conn in conns:
        conn._cancel_idle()


async def test_five_thermostats_share_three_slots(proxy, thermostats):
    start = time.monotonic()
    await asyncio.gather(*(conn.async_make_request("ONLY CONNECT") for conn in thermostats))
    assert proxy.connects == 5
    assert proxy.most == 3
    assert time.monotonic() - start < 3  # the idle links did not keep their slots for the 5 seconds


async def test_a_late_request_gets_the_slot_of_an_idle_link(proxy, thermostats):
    for conn in thermostats[:3]:
        await conn.async_make_request("ONLY CONNECT")
    await asyncio.sleep(0.3)
    assert len(proxy.links) == 3  # nobody waits: the links stay
    start = time.monotonic()
    await thermostats[3].async_make_request("ONLY CONNECT")
    assert time.monotonic() - start < 3


async def test_a_burst_keeps_its_link_while_another_waits(proxy, thermostats):
    proxy.slots = 1

    async def burst():
        for _ in range(4):
            await thermostats[0].async_make_request("ONLY CONNECT")
            await asyncio.sleep(0.02)

    first = asyncio.create_task(burst())
    await asyncio.sleep(0.03)
    await thermostats[1].async_make_request("ONLY CONNECT")
    await first
    assert proxy.connects == 2


@pytest.mark.parametrize("error", ["ESP_GATT_CONN_TIMEOUT", "Disconnected during connect setup"])
async def test_a_thermostat_that_does_not_answer_fails_at_once(proxy, thermostats, error):
    proxy.error = error
    with pytest.raises(BleakError, match=error):
        await thermostats[0].async_make_request("ONLY CONNECT")
    assert proxy.attempts == 2  # bleak_retry_connector's own


async def test_a_thermostat_out_of_range_is_not_waited_for(proxy, thermostats):
    """Home Assistant words it as a missing slot too."""
    proxy.sees = False
    with pytest.raises(BleakError):
        await asyncio.wait_for(thermostats[0].async_make_request("ONLY CONNECT"), 3)


async def test_slots_that_never_get_free(proxy, thermostats):
    proxy.slots = 1
    proxy.links["a lock that stays connected"] = "AA"
    with patch(f"{MODULE}.SLOT_TIMEOUT", 0.3), pytest.raises(BackendException, match="no free Bluetooth"):
        await thermostats[0].async_make_request("ONLY CONNECT")
    assert proxy.attempts == 0  # nothing to try while the proxy says it is full


async def test_a_request_that_waited_behind_another_does_not_wait_again(proxy, thermostats):
    proxy.slots = 1
    proxy.links["a lock that stays connected"] = "AA"
    start = time.monotonic()
    with patch(f"{MODULE}.SLOT_TIMEOUT", 0.5):
        results = await asyncio.gather(
            *(thermostats[0].async_make_request("ONLY CONNECT") for _ in range(4)), return_exceptions=True
        )
    assert all(isinstance(r, BackendException) for r in results)
    assert time.monotonic() - start < 1.5


@pytest.mark.parametrize("counts", [True, False])
async def test_a_dropped_link_fails_soon(proxy, thermostats, counts):
    proxy.counts = counts
    proxy.error = "Disconnected"
    with pytest.raises(BleakError, match="Disconnected"):
        await asyncio.wait_for(thermostats[0].async_make_request("ONLY CONNECT"), 3)


async def test_an_open_link_does_not_hurry_the_others(proxy, thermostats):
    """All the slots are taken, but nobody waits for one."""
    for conn in thermostats[:3]:
        await conn.async_make_request("ONLY CONNECT")
    await thermostats[0].async_make_request("ONLY CONNECT")
    await asyncio.sleep(0.3)
    assert len(proxy.links) == 3


async def test_a_link_in_use_stays_while_another_waits(proxy, thermostats):
    """An answer or the live screen is expected on it."""
    proxy.slots = 1
    in_use = True
    thermostats[0]._in_use = lambda: in_use
    await thermostats[0].async_make_request("ONLY CONNECT")
    waiting = asyncio.create_task(thermostats[1].async_make_request("ONLY CONNECT"))
    await asyncio.sleep(0.4)
    assert thermostats[0]._conn.is_connected and not waiting.done()
    in_use = False
    thermostats[0].rearm_idle()
    await asyncio.wait_for(waiting, 2)


async def test_unloaded_while_it_waits(proxy, thermostats):
    proxy.slots = 1
    proxy.links["a lock"] = "AA"
    waiting = asyncio.create_task(thermostats[0].async_make_request("ONLY CONNECT"))
    await asyncio.sleep(0.03)
    thermostats[0].shutdown()
    proxy.links.clear()
    with pytest.raises(Exception, match="shutdown"):
        await asyncio.wait_for(waiting, 2)
    assert not proxy.links


async def test_the_command_is_made_after_the_wait(proxy, thermostats):
    """The clock of a status request must not be as old as the wait for a slot."""
    proxy.slots = 1
    proxy.links["a lock"] = "AA"
    made = []

    def command():
        made.append(time.monotonic())
        return "ONLY CONNECT"

    waiting = asyncio.create_task(thermostats[0].async_make_request(command))
    await asyncio.sleep(0.2)
    assert not made
    proxy.links.clear()
    await asyncio.wait_for(waiting, 2)
    assert len(made) == 1


@pytest.fixture
def thermostat(hass, proxy):
    thermostat = Thermostat("TRV", "00:1A:22:00:00:09", "AUTO", hass)
    yield thermostat
    thermostat._conn._cancel_idle()


async def test_queued_settings_share_one_wait(proxy, thermostat):
    proxy.slots = 1
    proxy.links["a lock"] = "AA"
    start = time.monotonic()
    with patch(f"{MODULE}.SLOT_TIMEOUT", 0.5):
        results = await asyncio.gather(
            *(thermostat.async_read_config() for _ in range(4)), return_exceptions=True
        )
    assert all(isinstance(r, BackendException) for r in results)
    assert time.monotonic() - start < 1.5


async def test_manual_takes_the_target_at_the_time_of_sending(thermostat):
    sent = []

    async def request(value, deadline=None):
        with patch.object(Thermostat, "target_temperature", 22):  # an earlier command arrived
            sent.append(value() if callable(value) else value)

    with (
        patch.object(Thermostat, "target_temperature", 20),
        patch.object(thermostat._conn, "async_make_request", request),
    ):
        await thermostat.async_set_mode(Mode.Manual)
    assert sent == [bytes([0x40, 0x40 | 44])]


@pytest.mark.parametrize("version, reported", [("2026.10.4", True), ("2025.9.0", False)])
async def test_home_assistant_stops_telling_its_slots(hass, proxy, thermostats, version, reported):
    """Requests still work; a repair asks to report it, unless Home Assistant is too old to have it."""
    proxy.get_allocations = None
    with patch(f"{MODULE}.HA_VERSION", version):
        await thermostats[0].async_make_request("ONLY CONNECT")
    assert proxy.connects == 1
    issue = ir.async_get(hass).async_get_issue("dbuezas_eq3btsmart", "no_slot_counts")
    assert (issue is not None) == reported
