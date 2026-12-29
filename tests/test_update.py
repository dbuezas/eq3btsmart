"""The firmware update, against a simulated thermostat that follows its bootloader's rules."""
import asyncio
import hashlib
import struct
import time
import zlib
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.exceptions import HomeAssistantError

from custom_components.dbuezas_eq3btsmart import firmware
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt import flash
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection import (
    BleakConnection,
    EncryptionKeyRefused,
)
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.eq3btsmart import Thermostat
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.settings import PROP_NTFY_UUID, PROP_WRITE_UUID

LIB = "custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt"
WAITS = dict(
    SUBSCRIBED=0, KNOCK_GAP=0.02, KNOCKED=0, ANSWER_LIMIT=0.02, FILLER_LIMIT=0.02, SILENCE=0.1,
    RESTART_LIMIT=0.1, RETRY=0.01, VERIFY_LIMIT=0.02,
)


def chunk(body: bytes) -> bytes:
    crc = flash._chunk_crc(b"\0\0" + body)
    return struct.pack(">H", len(body) + 2) + body + struct.pack(">H", crc)


CHUNKS = [chunk(bytes([n]) * 60) for n in range(1, 9)]
RADIO = bytes(range(256)) * 3 + b"end"


class Device:
    """Both chips. lose: numbers of the a1 packets that get lost; mute: numbers of the verdicts that do."""

    def __init__(self):
        self.version, self.radio = 202, (5, 2)
        self.booting = False  # in the bootloader
        self.taken, self.buffer, self.packets = [], b"", 0
        self.lose, self.mute, self.garble = set(), set(), set()
        self.verdicts = self.writes = 0
        self.break_after = False  # the link breaks as it restarts into the new version
        self.break_at = None  # the packet at which the link breaks
        self.stale = self.deaf = 0  # so many reads after the radio's restart, and version requests, fail
        self.new_version, self.new_radio = 203, (5, 3)
        self.ota = None
        self.links = 0
        self.paired = False
        self.pin, self.key = False, True  # it asks for the PIN; it holds the key that Home Assistant has
        self.echo = self.writing = False
        self.pin_refusals = 0  # so many times it does not turn the PIN on
        self.clock_link = None  # the link over which it got the time after the new version started
        self.heard = time.monotonic()

    def connect(self):
        self.links += 1
        return Client(self)

    def verdict(self, code):
        self.verdicts += 1
        return None if self.verdicts in self.mute else bytes([0xA1, code])

    def command(self, client, data):
        if data == b"\x51\x02":  # answered by the Bluetooth chip
            return bytes([0x51, 2, self.key, self.key, 1, 1 | self.pin << 1, 0]) + bytes(6)
        if not self.booting:
            if data == b"\xa0":
                self.booting, self.taken, self.buffer = True, [], b""
                return b"\xa0\x11"
            if data[:2] == b"\x1d\x02":
                if data[2] and self.pin_refusals:
                    self.pin_refusals -= 1
                    return bytes([1, 0x1D, 2, 0xFF]).ljust(15, b"\0")
                self.pin = bool(data[2])
                return bytes([1, 0x1D, 2, data[2]]).ljust(15, b"\0")
            if data[0] == 0x03:
                self.clock_link = self.links if self.version == 203 else None
                return bytes([2, 1, 8, 0, 0, 0, 0, 0, 0, 0, 20, 4, 42, 34, 7])
            if data[0] == 0 and self.deaf:
                self.deaf -= 1
                raise OSError("write refused")
            if data[0] == 0:
                return bytes([1, self.version, 0, 0]) + b"1234567890\0"
            return None
        if data == b"\xa0" and time.monotonic() - self.heard > 0.08:
            self.taken, self.buffer = [], b""  # it gave up the transfer that broke off
        self.heard = time.monotonic()
        if data[0] != 0xA1:
            return b"\xa0\x11" if data == b"\xa0" else None
        self.packets += 1
        if self.packets == self.break_at:
            client.is_connected = False
            raise OSError("link lost")
        if self.packets in self.lose:
            return None
        self.buffer += data[2:]
        size = int.from_bytes(self.buffer[:2], "big") + 2
        if len(self.buffer) < size:
            return b"\xa1\x11"  # the receipt of one packet
        whole, self.buffer = self.buffer[:size], b""
        if self.packets in self.garble or flash._chunk_crc(whole):
            return self.verdict(0x33)
        self.taken.append(whole)
        if len(self.taken) == len(CHUNKS):
            self.booting, self.version = False, self.new_version
            if self.break_after:
                self.break_after = client.is_connected = False
            return self.verdict(0x44)
        return self.verdict(0x22)


class Client:
    def __init__(self, device):
        self.device, self.is_connected, self.notify = device, True, {}

    async def start_notify(self, uuid, callback):
        if self.device.pin and not self.device.paired and uuid == PROP_NTFY_UUID:
            raise OSError("Insufficient authentication")
        self.notify[uuid] = callback

    async def disconnect(self):
        self.is_connected = False

    async def read_gatt_char(self, uuid):
        assert uuid == flash.APP_INFO
        if self.device.stale and self.device.links > 1:
            self.device.stale -= 1
            raise OSError("Invalid handle")
        return bytes([1, 0, *self.device.radio])

    async def answer_late(self, reply):
        """The verdict comes after the chunk is stored, and its last copy comes late."""
        self.device.writing = True
        await asyncio.sleep(0.01)
        self.device.writing = False
        for wait in 0, 0.002:
            self.notify[flash.PROP_NTFY_UUID](None, reply)
            await asyncio.sleep(wait)
        self.notify[flash.PROP_NTFY_UUID](None, reply)

    async def write_gatt_char(self, uuid, data, response):
        device = self.device
        if not self.is_connected:
            raise OSError("not connected")
        if uuid == PROP_WRITE_UUID:
            if device.pin and not device.paired:
                raise OSError("Insufficient authentication")
            assert len(data) <= 16
            if device.echo:
                await asyncio.sleep(0.002)  # about 30 ms on a real one, and 3 ms until the last copy
            if device.writing:
                return  # lost: it stores the chunk before
            if (reply := device.command(self, bytes(data))) is not None:
                if device.echo and reply[:1] == b"\xa1" and reply[1] != 0x11:
                    asyncio.ensure_future(self.answer_late(bytearray(reply)))
                    return
                deliver = self.notify[flash.PROP_NTFY_UUID]
                if answered := deliver(SimpleNamespace(uuid=PROP_NTFY_UUID), bytearray(reply)):
                    await answered
        elif uuid == flash.OTA_DATA:
            device.ota += data
        else:
            if data[0] == flash.OTA_PREPARE:
                assert not device.booting and data == struct.pack("<BH", 1, len(RADIO))
                device.ota = b""
            if data[0] == flash.OTA_VERIFY:
                assert data == struct.pack("<BI", 3, zlib.crc32(RADIO)) and device.ota == RADIO
                device.radio = device.new_radio
                self.is_connected = False
                raise OSError("it restarts")
            self.notify[uuid](None, bytearray([0]))


@pytest.fixture
def quick(monkeypatch):
    for name, seconds in WAITS.items():
        monkeypatch.setattr(flash, name, seconds)
    monkeypatch.setattr(f"{LIB}.eq3btsmart.RADIO_RESTART", 0)
    monkeypatch.setattr(f"{LIB}.eq3btsmart.UPDATE_RETRY", 0)


@pytest.fixture
async def update(hass, quick, monkeypatch):
    device = Device()

    async def connect(connection, deadline):
        if not connection._conn or not connection._conn.is_connected:
            connection._conn = device.connect()
        return connection._conn

    async def send_sealed(connection, conn, key, value):
        if not device.key:
            raise EncryptionKeyRefused("another key")
        if (reply := device.command(conn, bytes(value))) is not None:
            connection._received(bytearray(reply))

    monkeypatch.setattr(f"{LIB}.eq3btsmart.STEP_RETRY", 0)
    monkeypatch.setattr(f"{LIB}.eq3btsmart.REPLY_TIMEOUT", 0.05)
    monkeypatch.setattr(f"{LIB}.bleakconnection.REQUEST_TIMEOUT", 0.05)
    with (
        patch.object(BleakConnection, "_async_connect", connect),
        patch.object(BleakConnection, "_async_send_sealed", send_sealed),
        patch.object(BleakConnection, "_scanner_devices", lambda self: [True]),
        patch.object(BleakConnection, "_slot_holders", lambda self: set()),
    ):
        thermostat = Thermostat("00:1A:22:AA:BB:CC", "TRV", "AUTO", hass)
        thermostat.progress, notes = [], {}

        async def install(pin_owed=False):
            thermostat.progress.clear()
            await thermostat.async_install_firmware(
                b"".join(CHUNKS), 203, RADIO, "5.3", thermostat.progress.append, notes.__setitem__, pin_owed
            )

        yield SimpleNamespace(device=device, thermostat=thermostat, install=install, notes=notes)
        thermostat.shutdown()


def assert_done(update):
    device = update.device
    assert device.taken == CHUNKS and (device.version, device.radio) == (203, (5, 3))
    assert update.thermostat.firmware_version == "203" and update.thermostat.radio_version == "5.3"
    assert update.thermostat.progress[-1] == 100 and not update.notes.get("update_broke_off")
    assert device.clock_link == device.links  # it does not heat without the time
    assert not update.thermostat._conn._updating and not update.thermostat._conn.is_connected


async def test_both_chips_are_updated(update, caplog):
    await update.install()
    assert_done(update)
    assert update.thermostat.progress == sorted(update.thermostat.progress)
    assert "came too early" not in caplog.text
    assert update.device.links == 3 and "pin_off" not in update.notes  # asks for the PIN; sends; the second to read which image the Bluetooth chip runs


async def test_the_automatic_child_lock_is_read_after_the_update_that_brings_it(update):
    device, thermostat = update.device, update.thermostat
    device.new_version, device.new_radio = 204, (5, 4)
    command = device.command

    def newer(client, data):
        if data == b"\x27\x00" and device.version == 204 and device.radio == (5, 4):
            return bytes([1, 0x27, 1]).ljust(15, b"\0")
        return command(client, data)

    device.command = newer
    assert not thermostat.has_auto_lock
    await thermostat.async_install_firmware(
        b"".join(CHUNKS), 204, RADIO, "5.4", lambda done: None, lambda *a: None, False
    )
    assert thermostat.has_auto_lock and thermostat.auto_lock == 1


# Without the first packet of a part, which has its length, the bootloader waits for another amount.
FIRST = range(6, 41, 5)


@pytest.mark.parametrize("lost", [n for n in range(1, 41) if n not in FIRST])
async def test_one_lost_packet_does_not_stop_it(update, lost):
    update.device.lose = {lost}
    await update.install()
    assert_done(update)


@pytest.mark.parametrize("lost", range(1, 8))
async def test_one_lost_answer_does_not_stop_it(update, lost):
    update.device.mute = {lost}
    await update.install()
    assert_done(update)


@pytest.mark.parametrize("lost", [{"lose": {n}} for n in FIRST] + [{"mute": {8}}], ids=str)
async def test_what_cannot_be_recovered_is_tried_again(update, lost, caplog):
    for what, numbers in lost.items():
        setattr(update.device, what, numbers)
    await update.install()
    assert "trying the update again" in caplog.text
    assert_done(update)
    if "mute" in lost:
        assert update.device.packets < 60  # it had taken the image: not sent twice


async def test_after_three_tries_it_says_what_to_do(update):
    with patch.object(flash.MainProcessor, "async_flash", side_effect=OSError("gone")) as sent:
        with pytest.raises(HomeAssistantError, match="Do not remove the batteries, and install again"):
            await update.install()
    assert sent.call_count == 3 and update.device.clock_link is None
    assert "update_broke_off" not in update.notes  # it was never in update mode: it heats
    await update.install()
    assert_done(update)


@pytest.fixture
def key(update):
    update.device.pin = True
    update.thermostat._conn._encryption_key = lambda: SimpleNamespace(key=b"k", required=True)


@pytest.mark.parametrize("refusals", [0, 4])
async def test_the_pin_is_off_only_during_the_update(update, key, refusals):
    update.device.pin_refusals = refusals
    await update.install()
    assert_done(update)
    assert update.device.pin and update.thermostat.access.pin_gate_on and update.notes["pin_off"] is False


async def test_the_pin_comes_back_for_a_paired_adapter_too(update):
    """No key anywhere: Home Assistant gets in by its pairing, before and after."""
    device = update.device
    device.pin, device.key, device.paired = True, False, True
    await update.install()
    assert_done(update)
    assert device.pin and update.notes["pin_off"] is False


async def test_a_pin_that_does_not_come_back_is_told(update, key):
    update.device.pin_refusals = 99
    await update.install()
    assert_done(update)  # it heats
    assert not update.device.pin and not update.thermostat.access.pin_gate_on and update.notes["pin_off"]
    assert update.device.pin_refusals == 99 - 5


async def test_the_pin_does_not_lock_home_assistant_out(update, key):
    async def flash_radio(*args):
        update.device.key, update.device.radio = False, (5, 3)

    with patch.object(flash, "async_flash_radio", flash_radio):
        with pytest.raises(HomeAssistantError, match="its clock could not be set"):  # nor anything else
            await update.install()
    assert not update.device.pin and update.notes["pin_off"]


async def test_a_lost_answer_does_not_leave_the_pin_off(update, key):
    command, lost = update.device.command, []

    def lose_one(client, data):
        reply = command(client, data)
        if data == b"\x1d\x02\x00" and not lost:
            return lost.append(True)
        return reply

    update.device.command = lose_one
    await update.install()
    assert lost and update.device.pin
    assert_done(update)


async def test_the_pin_is_turned_on_later_if_it_cannot_connect_at_the_end(update, key):
    tries = []

    async def no_link(thermostat, what, step, times=None):
        tries.append(what)
        return False if what == "connect" else await original(thermostat, what, step, times)

    original = Thermostat._async_try
    update.device.new_radio = (5, 2)  # so that the update fails with no link left open
    with patch.object(Thermostat, "_async_try", no_link), pytest.raises(HomeAssistantError):
        await update.install()
    assert "connect" in tries and update.notes["pin_off"] and not update.device.pin
    await update.thermostat.async_turn_pin_back_on()
    assert update.device.pin


async def test_updates_run_at_once_and_one_that_restarts_keeps_its_place(hass, quick, monkeypatch):
    """Two slots, four thermostats: the end of an update is never behind the start of another."""
    monkeypatch.setattr(f"{LIB}.bleakconnection.SLOT_RETRY", 0)
    monkeypatch.setattr(f"{LIB}.eq3btsmart.REPLY_TIMEOUT", 0.05)
    devices, linked, events, most = {}, {}, [], 0

    def open_links():
        return {name for name, client in linked.items() if client.is_connected}

    async def wait_for_slot(connection):
        while len(open_links() - {connection._name}) >= 2:
            await asyncio.sleep(0)

    async def connect(connection, deadline):
        nonlocal most
        if not connection._conn or not connection._conn.is_connected:
            await wait_for_slot(connection)
            connection._conn = linked[connection._name] = devices[connection._name].connect()
            events.append(connection._name)
            most = max(most, len(open_links()))
        return connection._conn

    with (
        patch.object(BleakConnection, "_async_connect", connect),
        patch.object(BleakConnection, "_async_wait_for_slot", wait_for_slot),
        patch.object(BleakConnection, "_scanner_devices", lambda self: [True]),
    ):
        thermostats = []
        for n in range(4):
            devices[f"T{n}"] = Device()
            thermostats.append(Thermostat(f"00:1A:22:AA:BB:C{n}", f"T{n}", "AUTO", hass))
        async with asyncio.timeout(20):
            await asyncio.gather(*(
                t.async_install_firmware(
                    b"".join(CHUNKS), 203, RADIO, "5.3", lambda done: None, lambda *a: None, False
                )
                for t in thermostats
            ))
        for t in thermostats:
            t.shutdown()
    assert all((d.version, d.radio) == (203, (5, 3)) and d.clock_link for d in devices.values())
    assert most == 2
    ended = {name: max(i for i, e in enumerate(events) if e == name) for name in devices}
    begun = {name: events.index(name) for name in devices}
    first, second, third, fourth = sorted(begun, key=begun.get)
    assert min(ended[first], ended[second]) < begun[third] < begun[fourth]


async def test_a_thermostat_that_waits_for_its_turn_takes_commands(update):
    async with update.thermostat._conn.async_turn_to_update():  # another one starts
        task = asyncio.ensure_future(update.install())
        await asyncio.sleep(0.02)
        assert not update.thermostat.updating
        await update.thermostat.async_update()
    await task
    assert_done(update)


async def test_the_wait_for_a_turn_ends_when_nothing_moves(update, monkeypatch):
    lib = f"{LIB}.bleakconnection"
    monkeypatch.setattr(f"{lib}.TURN_LIMIT", 0.1)
    monkeypatch.setattr(f"{lib}.SLOT_RETRY", 0.01)

    async def never(connection):
        await asyncio.sleep(9)

    with patch.object(BleakConnection, "_async_wait_for_slot", never):
        async with asyncio.timeout(2):
            with pytest.raises(HomeAssistantError, match="Nothing was changed"):
                await update.install()
    assert update.device.links == 0 and not update.thermostat.updating
    await update.install()
    assert_done(update)


async def test_an_unload_ends_the_wait_for_a_turn(update, monkeypatch):
    monkeypatch.setattr(f"{LIB}.bleakconnection.SLOT_RETRY", 0.01)
    async with update.thermostat._conn.async_turn_to_update():
        task = asyncio.ensure_future(update.install())
        await asyncio.sleep(0.02)
        async with asyncio.timeout(1):
            await update.thermostat.async_wait_for_update()
        update.thermostat.shutdown()
    with pytest.raises(Exception, match="shutdown"):
        await task
    assert update.device.links == 0


async def test_a_transfer_that_breaks_off_is_noted(update):
    with patch.object(flash.MainProcessor, "_send_all", side_effect=OSError("gone")):
        with pytest.raises(HomeAssistantError):
            await update.install()
    assert update.notes["update_broke_off"]


async def test_the_next_install_turns_the_pin_on_that_the_last_one_left_off(update, key):
    update.device.pin, update.device.booting = False, True
    await asyncio.sleep(0.1)
    await update.install(pin_owed=True)
    assert_done(update)
    assert update.device.pin


async def test_a_clock_that_is_not_set_is_told(update):
    command = update.device.command
    update.device.command = lambda client, data: None if data[0] == 0x03 else command(client, data)
    with pytest.raises(HomeAssistantError, match="does not heat yet"):
        await update.install()


async def test_the_pin_comes_back_after_a_failed_update(update, key):
    with patch.object(flash.MainProcessor, "async_flash", side_effect=OSError("gone")):
        with pytest.raises(HomeAssistantError):
            await update.install()
    assert update.device.pin


async def test_a_pin_without_a_key_stops_it_before_it_starts(update):
    update.device.pin = True
    with pytest.raises(HomeAssistantError, match="PIN"):
        await update.install()
    assert update.device.packets == 0 and not update.device.booting and not update.notes


async def test_a_link_lost_as_it_restarts_does_not_send_the_image_twice(update):
    update.device.break_after = True
    await update.install()
    assert_done(update)
    assert update.device.packets == 40


@pytest.mark.parametrize("damaged", [{15}, {15, 20}, {15, 20, 30, 35}])
async def test_a_damaged_part_is_sent_again(update, damaged, caplog):
    update.device.garble = damaged
    await update.install()
    assert_done(update)
    assert "trying the update again" not in caplog.text


async def test_a_part_refused_three_times_starts_the_update_again(update, caplog):
    update.device.garble = {15, 20, 25}
    await update.install()
    assert_done(update)
    assert "refused 3 times at part 3" in caplog.text


async def test_answers_that_come_again_do_not_confuse_it(update, caplog, monkeypatch):
    update.device.echo = True
    monkeypatch.setattr(flash, "ANSWER_LIMIT", 0.1)
    await update.install()
    assert_done(update)
    assert "trying the update again" not in caplog.text
    assert [r.levelname for r in caplog.records if "came too early" in r.message].count("WARNING") == 1


async def test_it_waits_until_the_thermostat_is_seen_again(update, monkeypatch):
    monkeypatch.setattr(f"{LIB}.bleakconnection.SLOT_RETRY", 0)
    looks = []
    with patch.object(BleakConnection, "_scanner_devices", lambda self: looks.append(1) or len(looks) % 4 == 0):
        await update.install()
    assert len(looks) >= 4
    assert_done(update)


async def test_a_broken_link_is_tried_again(update):
    update.device.break_at = 17
    with patch.object(flash.MainProcessor, "async_version", autospec=True, side_effect=flash.MainProcessor.async_version) as asked:
        await update.install()
    assert asked.call_count == 1  # not in update mode, where it does not answer
    assert_done(update)


async def test_the_bluetooth_chip_waits_for_the_new_version(update):
    update.device.new_version = 202
    with pytest.raises(HomeAssistantError, match="did not start the new version"):
        await update.install()
    assert update.device.ota is None


async def test_only_the_missing_chip_is_updated_again(update):
    update.device.new_radio = (5, 2)
    with pytest.raises(HomeAssistantError, match="still runs 5.2. Install again"):
        await update.install()
    packets, update.device.new_radio = update.device.packets, (5, 3)
    await update.install()
    assert update.device.packets == packets
    assert_done(update)


async def test_a_refused_write_during_the_restart_does_not_stop_it(update):
    update.device.deaf = 2
    await update.install()
    assert_done(update)


async def test_a_saved_layout_of_the_old_bluetooth_chip_is_cleared(update):
    update.device.stale = 1
    with patch.object(BleakConnection, "_async_clear_gatt_cache") as cleared:
        await update.install()
    assert cleared.call_count == 1
    assert_done(update)


async def test_half_an_update_is_known(update):
    """From eQ-3's firmware, whose Bluetooth chip's version was not read before."""
    with patch.object(flash, "async_flash_radio", side_effect=OSError("gone")):
        with pytest.raises(HomeAssistantError, match="the update stopped.*install again"):
            await update.install()
    assert (update.thermostat.firmware_version, update.thermostat.radio_version) == ("203", "5.2")
    assert update.device.clock_link  # the main processor is new: it heats again


async def test_an_unload_waits_for_the_update(update):
    task = asyncio.ensure_future(update.install())
    while not update.thermostat.updating:
        await asyncio.sleep(0)
    await update.thermostat.async_wait_for_update()
    assert_done(update)
    await task


async def test_an_unload_does_not_wait_for_other_commands(update):
    async with update.thermostat._exchange:
        async with asyncio.timeout(1):
            await update.thermostat.async_wait_for_update()


async def test_other_commands_fail_at_once_meanwhile(update):
    entered = asyncio.Event()
    update.thermostat.progress = SimpleNamespace(append=lambda done: entered.set(), clear=lambda: None)
    with patch.object(flash, "ANSWER_LIMIT", 0.3):
        update.device.mute = {2}
        task = asyncio.ensure_future(update.install())
        await entered.wait()
        for call in update.thermostat.async_update(), update.thermostat.async_change_settings(contrast=3):
            with pytest.raises(HomeAssistantError, match="being updated"):
                await call
        await task


# ---- the files ------------------------------------------------------------------------------------


@pytest.mark.parametrize("damaged", [False, True])
async def test_a_download_is_checked(hass, damaged):
    main = b"".join(CHUNKS)
    text = main.hex().encode()
    image = firmware.Image("https://x/stm8-2.03.enc", hashlib.sha256(text).hexdigest(), len(main), 203)

    async def get(hass, url):
        async def read():
            return text[:-2] if damaged else text

        return SimpleNamespace(read=read)

    with patch.object(firmware, "_get", get):
        if damaged:
            with pytest.raises(HomeAssistantError, match="damaged"):
                await firmware.async_download(hass, image)
        else:
            assert await firmware.async_download(hass, image) == main


async def test_the_newest_release_is_read(hass):
    info = {
        "version": "2.03",
        "stm8": {"file": "stm8-2.03.enc", "bytes": 3, "sha256": "aa", "expect": 203},
        "radio": {"file": "radio-2.03.bin", "bytes": 4, "sha256": "bb", "expect": "5.3"},
    }
    release = {
        "html_url": "https://x/v2.03", "body": "notes",
        "assets": [
            {"name": n, "browser_download_url": f"https://x/{n}"}
            for n in ("firmware.json", "stm8-2.03.enc", "radio-2.03.bin")
        ],
    }

    async def get(hass, url):
        async def json(**kwargs):
            return info if url == "https://x/firmware.json" else release

        return SimpleNamespace(json=json)

    with patch.object(firmware, "_get", get):
        coordinator = firmware.FirmwareCoordinator(hass)
        await coordinator.async_refresh()
        assert coordinator.data == firmware.Release(
            "2.03", "https://x/v2.03", "notes",
            firmware.Image("https://x/stm8-2.03.enc", "aa", 3, 203),
            firmware.Image("https://x/radio-2.03.bin", "bb", 4, "5.3"),
        )
        assert coordinator.update_interval == firmware.INTERVAL
        release["assets"] = []
        await coordinator.async_refresh()
        assert coordinator.update_interval == firmware.RETRY
        assert not coordinator.last_update_success and coordinator.data.version == "2.03"
