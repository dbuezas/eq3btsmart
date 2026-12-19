"""The encrypted channel against the vectors the firmware's own bthome_crypto.py generates.

tests/sealed_fixture.json is a copy of eq3-custom-fw/webapp/src/device/sealed_fixture.json.
"""
import json
import pathlib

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
from pytest_homeassistant_custom_component.common import MockConfigEntry  # noqa: E402

from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt import sealed  # noqa: E402
from custom_components.dbuezas_eq3btsmart.python_eq3bt.eq3bt.bleakconnection import (  # noqa: E402
    PROP_WRITE_UUID,
    BleakConnection,
    EncryptionKeyRefused,
)

MAC = "00:1A:22:AA:BB:CC"


class Radio:
    """The 2.0x radio's side of the encrypted channel, holding `key` (None: no key stored)."""

    def __init__(self, key, reply=b"\x02\x01\x09\x2a\x00\x00\x00"):
        self.key, self.reply = key, reply
        self.session = bytes(range(8))
        self.commands = []  # what reached the thermostat, opened
        self.plain_writes = []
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
        self.commands.append(command)
        # The reply, split in two notifications to exercise the reassembly.
        for i, (part, magic) in enumerate(((self.reply[:3], 0x59), (self.reply[3:], 0x55))):
            nonce = self.session + bytes([self.up & 0xFF, self.up >> 8, sealed.DIR_UP, 0, 0])
            sealed_part = AESCCM(self.key, tag_length=4).encrypt(nonce, part, None)
            await self.notify(None, bytearray(bytes([magic, self.up & 0xFF, self.up >> 8]) + sealed_part))
            self.up += 1


async def connect(hass, radio, bindkey):
    if bindkey:
        MockConfigEntry(domain="bthome", unique_id=MAC, data={"bindkey": bindkey}).add_to_hass(hass)
    replies = []
    conn = BleakConnection(MAC, "TRV", "AUTO", hass=hass, callback=replies.append)

    async def get_connection():
        conn._conn = radio
        return radio

    return conn, replies, patch.object(conn, "async_get_connection", get_connection)


async def test_with_a_bthome_key_commands_go_encrypted(hass):
    radio = Radio(KEY)
    conn, replies, connected = await connect(hass, radio, KEY.hex())
    with connected:
        await conn.async_make_request(bytes([0x41, 0x2A]))  # one write
        await conn.async_make_request(bytes([0x10, 0x02]) + bytes(range(12)))  # staged
    conn.shutdown()
    assert radio.commands == [bytes([0x41, 0x2A]), bytes([0x10, 0x02]) + bytes(range(12))]
    assert radio.plain_writes == []
    assert replies == [bytearray(radio.reply)] * 2


async def test_without_a_bthome_key_commands_go_plain(hass):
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


@pytest.mark.parametrize("held", [None, bytes(range(16))], ids=["no key on the thermostat", "another key"])
async def test_a_refused_key_says_so_and_keeps_the_gatt_cache(hass, held):
    radio = Radio(held)
    conn, replies, connected = await connect(hass, radio, KEY.hex())
    with (
        connected,
        patch.object(conn, "_async_clear_gatt_cache") as clear_cache,
        pytest.raises(EncryptionKeyRefused, match="refused the encryption key"),
    ):
        await conn.async_make_request(bytes([0x41, 0x2A]))
    conn.shutdown()
    clear_cache.assert_not_called()
