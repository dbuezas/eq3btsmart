"""The encrypted channel against the vectors the firmware's own bthome_crypto.py generates.

tests/sealed_fixture.json is a copy of eq3-custom-fw/webapp/src/device/sealed_fixture.json.
"""
import asyncio
import json
import pathlib
from contextlib import nullcontext
from types import SimpleNamespace

import pytest
from cryptography.exceptions import InvalidTag

from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.sealed import Reassembler, open_reply, seal

FIXTURE = json.loads((pathlib.Path(__file__).parent / "sealed_fixture.json").read_text())
KEY = bytes.fromhex(FIXTURE["key"])
SESSION = bytes.fromhex(FIXTURE["session"])


@pytest.mark.parametrize("case", FIXTURE["inline"], ids=lambda c: c["what"])
def test_inline_command(case):
    assert seal(KEY, SESSION, case["seq"], bytes.fromhex(case["inner"])) == [bytes.fromhex(case["frame"])]


@pytest.mark.parametrize("case", FIXTURE["staged"], ids=lambda c: c["what"])
def test_staged_command(case):
    writes = seal(KEY, SESSION, case["seq"], bytes.fromhex(case["inner"]))
    assert writes == [bytes.fromhex(w) for w in case["writes"]]


@pytest.mark.parametrize("case", FIXTURE["uplink"], ids=lambda c: c["what"])
def test_reply(case):
    plain, counter, more = open_reply(KEY, SESSION, bytes.fromhex(case["frame"]))
    assert (plain.hex(), counter, more) == (case["plain"], case["ctr"], case["more"])


def test_a_wrong_key_does_not_open_a_reply():
    with pytest.raises(InvalidTag):
        open_reply(bytes(16), SESSION, bytes.fromhex(FIXTURE["uplink"][0]["frame"]))


def test_fragments_are_joined():
    reassembler = Reassembler()
    parts = [c for c in FIXTURE["uplink"] if c["what"] in ("first fragment", "last fragment")]
    results = [reassembler.push(*open_reply(KEY, SESSION, bytes.fromhex(c["frame"]))) for c in parts]
    assert results == [None, bytes.fromhex("".join(c["plain"] for c in parts))]


# ---- the connection, against a radio that speaks the encrypted channel ---------------------------

from unittest.mock import patch  # noqa: E402

from cryptography.hazmat.primitives.ciphers.aead import AESCCM  # noqa: E402

from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt import sealed  # noqa: E402
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection import (  # noqa: E402
    PROP_NTFY_UUID,
    PROP_WRITE_UUID,
    BleakConnection,
    CommandRefused,
    EncryptionKeyRefused,
    NoEncryptedChannel,
)
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.sealed import EncryptionKey  # noqa: E402

MAC = "00:1A:22:AA:BB:CC"


class Radio:
    """The 2.0x radio's side of the encrypted channel, holding `key` (None: no key stored)."""

    def __init__(self, key, reply=b"\x02\x01\x09\x2a\x00\x00\x00"):
        self.key, self.reply = key, reply
        self.session = bytes(range(8))
        self.commands = []  # what reached the thermostat, opened
        self.plain_writes = []
        self.before_nonce = []
        self.lastseq = 0  # the radio accepts only a rising seq within one connection
        self.is_connected = True
        self.notify = None
        self.staged = bytearray(16)
        self.up = 0
        self.services = self

    async def disconnect(self):
        self.is_connected = False

    def get_characteristic(self, uuid):
        return uuid  # the radio has both channels

    async def start_notify(self, uuid, handler):
        assert uuid == sealed.ENC_NOTIFY_UUID
        self.notify = handler

    async def write_gatt_char(self, uuid, data, response):
        if uuid == PROP_WRITE_UUID:
            self.plain_writes.append(bytes(data))
            return
        if self.key is None:
            raise Exception("Invalid handle")  # what bleak reports for a refused write
        data = bytes(data)
        if data == sealed.NONCE_REQUEST:
            # The radio's own messages arrive in the clear on the same channel, maybe first.
            for message in self.before_nonce:
                await self.notify(None, bytearray(message))
            return await self.notify(None, bytearray(self.session))
        if data[0] == 0x57:
            off, n = data[1], data[2]
            self.staged[off : off + n] = data[3 : 3 + n]
            return
        seq, mic = data[1] | data[2] << 8, data[3:7]
        n = data[7]
        ct = data[8 : 8 + n] if data[0] == 0x55 else bytes(self.staged[:n])
        nonce = self.session + bytes([seq & 0xFF, seq >> 8, sealed.DIR_DOWN, 0, 0])
        try:
            command = AESCCM(self.key, tag_length=4).decrypt(nonce, ct + mic, None)
        except Exception:
            raise Exception("Invalid handle")
        if seq <= self.lastseq:
            raise Exception("Invalid handle")
        self.lastseq = seq
        self.commands.append(command)
        # The reply, split in two notifications to exercise the reassembly.
        for i, (part, magic) in enumerate(((self.reply[:3], 0x59), (self.reply[3:], 0x55))):
            nonce = self.session + bytes([self.up & 0xFF, self.up >> 8, sealed.DIR_UP, 0, 0])
            sealed_part = AESCCM(self.key, tag_length=4).encrypt(nonce, part, None)
            await self.notify(None, bytearray(bytes([magic, self.up & 0xFF, self.up >> 8]) + sealed_part))
            self.up += 1


async def connect(hass, radio, key, required=True):
    replies = []
    conn = BleakConnection(
        MAC, "TRV", "AUTO", hass=hass, callback=replies.append,
        encryption_key=lambda: key and EncryptionKey(key, required),
    )
    # Without these it asks Home Assistant about its adapters, and its Bluetooth is not set up here.
    conn._proxy_lock, conn._slot_holders = nullcontext, set

    async def get_connection():
        conn._conn = radio
        return radio

    return conn, replies, patch.object(conn, "async_get_connection", get_connection)


async def test_with_a_key_commands_go_encrypted(hass):
    radio = Radio(KEY)
    conn, replies, connected = await connect(hass, radio, KEY)
    with connected:
        await conn.async_make_request(bytes([0x41, 0x2A]))  # one write
        await conn.async_make_request(bytes([0x10, 0x02]) + bytes(range(12)))  # staged
    conn.shutdown()
    assert radio.commands == [bytes([0x41, 0x2A]), bytes([0x10, 0x02]) + bytes(range(12))]
    assert radio.plain_writes == []
    assert replies == [bytearray(radio.reply)] * 2


async def test_without_a_key_commands_go_plain(hass):
    radio = Radio(KEY)
    conn, replies, connected = await connect(hass, radio, None)
    radio.start_notify = lambda uuid, handler: _plain_notify(radio, handler)
    with connected:
        try:
            await conn.async_make_request(bytes([0x03]))
        except TimeoutError:
            pass  # this fake radio does not answer on the plain channel
    conn.shutdown()
    assert radio.plain_writes == [bytes([0x03])]
    assert radio.commands == []


async def _plain_notify(radio, handler):
    radio.notify = handler


async def test_a_wrong_key_says_so_and_keeps_the_gatt_cache(hass):
    radio = Radio(bytes(range(16)))
    conn, replies, connected = await connect(hass, radio, KEY)
    with (
        connected,
        patch.object(conn, "_async_clear_gatt_cache") as clear_cache,
        pytest.raises(EncryptionKeyRefused, match="holds another key"),
    ):
        await conn.async_make_request(bytes([0x41, 0x2A]))
    conn.shutdown()
    clear_cache.assert_not_called()


async def test_no_key_on_the_thermostat_may_be_a_stale_layout_cleared_once(hass):
    radio = Radio(None)
    conn, replies, connected = await connect(hass, radio, KEY)
    with connected, patch.object(conn, "_async_clear_gatt_cache") as clear_cache:
        for _ in range(3):
            with pytest.raises(NoEncryptedChannel, match="holds no encryption key"):
                await conn.async_make_request(bytes([0x41, 0x2A]))
    conn.shutdown()
    clear_cache.assert_called_once()


@pytest.mark.parametrize("held", [None, bytes(range(16))], ids=["no key on the thermostat", "another key"])
async def test_a_refused_key_from_bthome_falls_back_to_plain(hass, held, caplog):
    radio = Radio(held)
    conn, replies, connected = await connect(hass, radio, KEY, required=False)
    real_start_notify = radio.start_notify

    async def start_notify(uuid, handler):
        if uuid != sealed.ENC_NOTIFY_UUID:
            return  # the plain channel: this fake radio does not answer there
        await real_start_notify(uuid, handler)

    radio.start_notify = start_notify
    with connected, patch("custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection.REQUEST_TIMEOUT", 0.05):
        for _ in range(2):
            with pytest.raises(TimeoutError):
                await conn.async_make_request(bytes([0x41, 0x2A]))
            conn._conn = radio  # the same link again
            conn._plain_for = None  # as on a new link: the key is tried again
    conn.shutdown()
    assert radio.plain_writes == [bytes([0x41, 0x2A])] * 2
    warnings = [r for r in caplog.records if r.levelname == "WARNING" and "without encryption" in r.message]
    assert len(warnings) == 1


@pytest.mark.parametrize("session", [bytes(range(8)), bytes([0x55]) + bytes(range(7))], ids=["nonce", "nonce starting 55"])
async def test_a_clear_message_before_the_nonce_is_not_the_nonce(hass, session):
    radio = Radio(KEY)
    radio.session = session
    radio.before_nonce = [b"\x01\x02", b"\x01\xca" + bytes(13)]
    conn, replies, connected = await connect(hass, radio, KEY)
    with connected:
        await conn.async_make_request(bytes([0x41, 0x2A]))
    conn.shutdown()
    assert radio.commands == [bytes([0x41, 0x2A])]
    assert replies == [bytearray(radio.reply)]


async def test_a_key_change_on_an_open_link_keeps_the_session(hass):
    radio = Radio(KEY)
    key = [KEY]
    replies = []
    conn = BleakConnection(
        MAC, "TRV", "AUTO", hass=hass, callback=replies.append,
        encryption_key=lambda: EncryptionKey(key[0], True),
    )
    nonce_requests = []
    write = radio.write_gatt_char

    async def counting_write(uuid, data, response):
        if bytes(data) == sealed.NONCE_REQUEST:
            nonce_requests.append(1)
        await write(uuid, data, response)

    radio.write_gatt_char = counting_write

    conn._proxy_lock, conn._slot_holders = nullcontext, set  # as in connect()

    async def get_connection():
        conn._conn = radio
        return radio

    with patch.object(conn, "async_get_connection", get_connection):
        await conn.async_make_request(bytes([0x41, 0x2A]))
        key[0] = radio.key = bytes(range(16))  # changed on the thermostat and in the options
        await conn.async_make_request(bytes([0x41, 0x2B]))
    conn.shutdown()
    assert nonce_requests == [1]
    assert radio.commands == [bytes([0x41, 0x2A]), bytes([0x41, 0x2B])]


# ---- a refused command (#163) ----------------------------------------------------------------------

STATUS, REFUSAL = b"\x02\x01\x09\x2a\x04\x2e\x00", b"\x02\x80\x00\x00"
SET_TARGET = b"\x41\x2e"


class Answers(Radio):
    """Gives these answers, one to each command. Also over the plain channel, when it holds no key."""

    def __init__(self, key, *answers):
        super().__init__(key)
        self.answers = list(answers)

    async def start_notify(self, uuid, handler):
        self.notify = handler

    async def write_gatt_char(self, uuid, data, response):
        if data != sealed.NONCE_REQUEST:
            self.reply = self.answers.pop(0)
        await super().write_gatt_char(uuid, data, response)
        if uuid == PROP_WRITE_UUID:
            await self.notify(SimpleNamespace(uuid=PROP_NTFY_UUID), bytearray(self.reply))

    @property
    def sent(self):
        return self.commands + self.plain_writes


@pytest.mark.parametrize("key", [KEY, None])
async def test_a_refused_command_is_sent_twice_and_raises(hass, key):
    radio = Answers(key, REFUSAL, REFUSAL, STATUS)
    conn, _, patched = await connect(hass, radio, key)
    with patched:
        with pytest.raises(CommandRefused, match="TRV: the thermostat refused the command"):
            await conn.async_make_request(SET_TARGET)
        assert radio.sent == [SET_TARGET] * 2
        assert radio.is_connected  # the link is fine
        await conn.async_make_request(SET_TARGET)  # accepted now
    conn.shutdown()


async def test_a_damaged_command_is_sent_again_before_any_other(hass):
    radio = Answers(None, REFUSAL, STATUS, STATUS)
    conn, _, patched = await connect(hass, radio, None)
    newer = b"\x41\x30"
    with patched:
        await asyncio.gather(conn.async_make_request(SET_TARGET), conn.async_make_request(newer))
    assert radio.sent == [SET_TARGET, SET_TARGET, newer]
    conn.shutdown()


async def test_an_unknown_command_gets_the_same_answer_and_is_not_refused(hass):
    radio = Answers(None, REFUSAL)
    conn, _, patched = await connect(hass, radio, None)
    with patched:
        await conn.async_make_request(b"\x16")
    assert radio.sent == [b"\x16"]
    conn.shutdown()


# ---- a stale GATT layout (#164) --------------------------------------------------------------------

# What an ESPHome proxy (ESP32-C3) answered with the layout of eQ-3's radio saved, for a thermostat
# updated to the 2.02 radio. eQ-3's radio has the notify descriptor at 1072, that one does not.
INVALID_HANDLE = "Bluetooth GATT Error address=00:1A:22:AA:BB:CC handle=1072 error=1 description=Invalid handle"


@pytest.mark.parametrize("key", [None, KEY], ids=["no key", "the key of BTHome"])
async def test_a_stale_layout_fails_one_request_and_heals(hass, key, caplog):
    saved, failed = {"stale": True}, []

    class Link(Answers):
        """A connection through the proxy, which gives its saved layout until told to clear it."""

        def __init__(self):
            super().__init__(key, STATUS)
            self.stale = saved["stale"]

        def get_characteristic(self, uuid):
            return None if self.stale and uuid == sealed.ENC_WRITE_UUID else uuid

        async def start_notify(self, uuid, handler):
            if self.stale:
                raise Exception(INVALID_HANDLE)
            await super().start_notify(uuid, handler)

        async def clear_cache(self):
            assert self.is_connected  # the proxy clears its copy only while connected
            saved["stale"] = False
            return True

    conn, replies, _ = await connect(hass, None, key, required=False)
    conn._missing_channel_cleared = True  # on eQ-3's radio, before the update

    async def get_connection():
        conn._conn = Link()
        return conn._conn

    with patch.object(conn, "async_get_connection", get_connection):
        for _ in range(3):
            try:
                await conn.async_make_request(SET_TARGET)
            except Exception as ex:  # noqa: BLE001
                failed.append(str(ex))
            await conn._async_drop_link()  # each request on its own connection
    conn.shutdown()
    assert failed == [INVALID_HANDLE]
    assert replies == [STATUS] * 2
    assert caplog.text.count("may be stale; cleared it (True)") == 1
