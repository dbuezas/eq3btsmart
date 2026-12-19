"""The encrypted command channel of the 2.0x firmware (PROTOCOL.md, section 6).

A port of the web app's `sealed.ts`, which ports the firmware's own `bthome_crypto.py`; the tests check
it against the vectors that file generates. The key is the BTHome encryption key: one key encrypts
the broadcast and opens this channel, and it lets a client in without pairing, even when the
thermostat demands a pairing PIN.

    downlink, inline (1..8 bytes)    55 | seq(2 LE) | mic(4) | len | ct
    downlink, staged (9..16 bytes)   57 | off | n | ct[n] ...  then  58 | seq(2 LE) | mic(4) | len
    uplink                           55 | ctr(2 LE) | ct | mic(4)   last or only fragment
                                     59 | ctr(2 LE) | ct | mic(4)   more to follow

AES-CCM, 4-byte tag, no associated data. The 13-byte nonce is the session nonce (8 bytes, asked for
once per connection with `56`), the counter (2 bytes LE), the direction (0 down, 1 up) and two zeros.
"""
from __future__ import annotations

from typing import NamedTuple

from cryptography.hazmat.primitives.ciphers.aead import AESCCM

ENC_WRITE_UUID = "2e3fa1b0-5a55-4c0d-9e11-0b130a1c0001"
ENC_NOTIFY_UUID = "2e3fa1b0-5a55-4c0d-9e11-0b130a1c0002"

NONCE_REQUEST = bytes([0x56])
NONCE_LEN = 8
MAGIC_ENC = 0x55
MAGIC_ENC_FRAG = 0x59
MIC_LEN = 4
INLINE_MAX = 8  # a 16-byte write carries 8 bytes of command; its header takes the other 8
COMMAND_MAX = 16
STAGE_MAX = 13  # a staging write is 57 | off | n and up to this many bytes
DIR_DOWN = 0x00
DIR_UP = 0x01


class EncryptionKey(NamedTuple):
    key: bytes
    # True: entered in this integration, so a refused key fails the command. False: only BTHome has
    # it, and a refused key falls back to the plain channel.
    required: bool


def _nonce(session: bytes, counter: int, direction: int) -> bytes:
    return session + bytes([counter & 0xFF, (counter >> 8) & 0xFF, direction, 0, 0])


def seal(key: bytes, session: bytes, seq: int, command: bytes) -> list[bytes]:
    """The writes that carry one command: one inline write, or staging writes and a commit."""
    if not 0 < len(command) <= COMMAND_MAX:
        raise ValueError(f"a command is 1..{COMMAND_MAX} bytes, not {len(command)}")
    sealed = AESCCM(key, tag_length=MIC_LEN).encrypt(_nonce(session, seq, DIR_DOWN), command, None)
    ct, mic = sealed[:-MIC_LEN], sealed[-MIC_LEN:]
    head = bytes([seq & 0xFF, (seq >> 8) & 0xFF]) + mic
    if len(ct) <= INLINE_MAX:
        return [bytes([MAGIC_ENC]) + head + bytes([len(ct)]) + ct]
    writes = [
        bytes([0x57, off, len(ct[off : off + STAGE_MAX])]) + ct[off : off + STAGE_MAX]
        for off in range(0, len(ct), STAGE_MAX)
    ]
    return [*writes, bytes([0x58]) + head + bytes([len(ct)])]


def is_sealed(raw: bytes) -> bool:
    """A sealed reply, as opposed to the radio's own messages, which arrive in the clear."""
    return len(raw) >= 3 + MIC_LEN and raw[0] in (MAGIC_ENC, MAGIC_ENC_FRAG)


def open_reply(key: bytes, session: bytes, raw: bytes) -> tuple[bytes, int, bool]:
    """(plaintext, counter, more to follow). Raises cryptography's InvalidTag for a wrong key."""
    counter = raw[1] | (raw[2] << 8)
    body = raw[3:]
    plain = AESCCM(key, tag_length=MIC_LEN).decrypt(_nonce(session, counter, DIR_UP), body, None)
    return plain, counter, raw[0] == MAGIC_ENC_FRAG


class Reassembler:
    """Joins the fragments of one reply. One per connection.

    A fragment is continued only by the very next counter. A complete frame is delivered whatever
    its counter says: the first reply of a connection need not be counter 0 (see sealed.ts).
    """

    def __init__(self) -> None:
        self._buf: bytes | None = None
        self._ctr: int | None = None

    def push(self, data: bytes, counter: int, more: bool) -> bytes | None:
        if self._buf is not None and counter != ((self._ctr or 0) + 1) & 0xFFFF:
            self._buf = None
        if more:
            self._buf = (self._buf or b"") + data
            self._ctr = counter
            return None
        whole = (self._buf or b"") + data
        self._buf = self._ctr = None
        return whole

    def reset(self) -> None:
        self._buf = self._ctr = None
