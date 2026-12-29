"""The settings of the 2.0x firmware (PROTOCOL.md, sections 5.3, 5.5 and 5.6).

Each reply is decoded here into what it says, in the units of the command that sets it, so a value
can be sent straight back. The thermostat chip answers `01 <tag> ...`; the radio answers the
encryption key report (`51 ...`) and the name (`5B ...`) with its own first byte.

Comfort, eco, offset and the open-window values are not taken from `0x16`: the status reply carries
them too, on every firmware, and stays their one source.
"""
from __future__ import annotations

from dataclasses import dataclass

# Handles in linux and BTProxy are off by 1. Using UUIDs instead for consistency
PROP_WRITE_UUID = "3fa4585a-ce4a-3bad-db4b-b8df8179ea09"
PROP_NTFY_UUID = "d0e8434d-cd29-0996-af41-6c90f4e0eb2a"

TAGGED = 0x01  # first byte of the thermostat chip's answer to a 2.0x command

READ_SETTINGS = 0x16
BOOST = 0x0E
SCREEN = 0x15
CONTRAST = 0x1A
DESCALE = 0x17
AUTODETECT = 0xE0
ADV_INTERVAL = 0x22
AUTO_LOCK = 0x27
BLUETOOTH = 0x1D
PIN = 0x1E
UNPAIR = 0x1F
SOUND = 0x1B
KEY = 0x51
NAME = 0x5B

# The idle-screen mask: one bit per screen, and bit 4 chooses what the bar across the top shows.
SCREEN_TARGET = 0x01
SCREEN_ROOM = 0x02
SCREEN_CLOCK = 0x04
SCREEN_VALVE = 0x08
SCREEN_BAR_VALVE = 0x10  # not a screen: a client rewriting the mask must keep it


BLUETOOTH_PIN_GATE = 2  # cmd 0x1D item



@dataclass(frozen=True)
class Settings:
    """The `0x16` reply's 2.0x-only part."""

    boost_minutes: int
    boost_percent: int
    screen_mask: int
    screen_seconds: int
    contrast: int
    window_autodetect: bool
    descale: int
    descale_battery_skip: bool

    @classmethod
    def parse(cls, data: bytes) -> Settings:
        b = data[2:]  # after 01 16; offsets as in PROTOCOL.md 5.3
        return cls(
            boost_minutes=b[5],
            boost_percent=b[6],
            screen_mask=b[7],
            screen_seconds=b[8],
            contrast=b[9],
            window_autodetect=b[10] == 1,
            descale=b[11],
            descale_battery_skip=b[12] == 1,
        )


@dataclass(frozen=True)
class Access:
    """The radio's `51 02` report: the key, and the Bluetooth switches."""

    key_in_force: bool
    broadcast_encrypted: bool
    broadcast_on: bool
    pin_gate_on: bool

    @classmethod
    def parse(cls, data: bytes) -> Access:
        flags = data[5]
        return cls(
            key_in_force=data[2] == 1,
            broadcast_encrypted=data[3] == 1,
            broadcast_on=bool(flags & 1),
            pin_gate_on=bool(flags & 2),
        )


@dataclass(frozen=True)
class Name:
    """The radio's `5B` answer: the advertised name in force and how many UTF-8 bytes fit."""

    name: str
    max_bytes: int
    result: int  # 0 stored, 1 those bytes may not be aired, 2 the store refused

    @classmethod
    def parse(cls, data: bytes) -> Name:
        return cls(name=data[4:].decode("utf-8", "replace"), max_bytes=data[3], result=data[2])


def is_settings_reply(data: bytes) -> bool:
    return is_tagged(data, READ_SETTINGS) and len(data) >= 15


def is_adv_interval_reply(data: bytes) -> bool:
    return is_tagged(data, ADV_INTERVAL) and 1 <= data[2] <= 3


def is_auto_lock_reply(data: bytes) -> bool:
    return is_tagged(data, AUTO_LOCK) and 1 <= data[2] <= 6


def is_access_reply(data: bytes) -> bool:
    return len(data) >= 13 and data[0] == KEY and data[1] in (1, 2)


def is_name_reply(data: bytes, sub: int | None = None) -> bool:
    return len(data) >= 4 and data[0] == NAME and (sub is None or data[1] == sub)


def is_tagged(data: bytes, tag: int) -> bool:
    """`01 <tag> ...`, the answer to a 2.0x command.

    The info reply (`01 <version> 00 00 <serial>`) starts with 01 too, and is as long. The tags read
    here (0x16, 0x22, 0x27) are never a firmware version (105 to 148 on eQ-3's, 200 and up on 2.0x), so
    the second byte alone tells them apart.
    """
    return len(data) >= 3 and data[0] == TAGGED and data[1] == tag


# ---- the commands ---------------------------------------------------------------------------------


def set_boost(minutes: int, percent: int) -> bytes:
    return bytes([BOOST, minutes, percent])


def set_screen(mask: int, seconds: int) -> bytes:
    return bytes([SCREEN, mask, seconds])


def set_contrast(level: int) -> bytes:
    return bytes([CONTRAST, level])


def set_descale(every: int, battery_skip: bool) -> bytes:
    """every: 0 every week, 1 every 4 weeks, 2 every 8 weeks, 3 never."""
    return bytes([DESCALE, every, int(battery_skip)])


def set_autodetect(on: bool) -> bytes:
    return bytes([AUTODETECT, int(on)])


def set_adv_interval(choice: int) -> bytes:
    """1 about 0.5 s, 2 about 1 s, 3 about 2 s; 0 only reads it."""
    return bytes([ADV_INTERVAL, choice])


def set_auto_lock(choice: int) -> bytes:
    """1 off, 2 after 10 s, 3 30 s, 4 60 s, 5 5 min, 6 1 hour without a touch; 0 only reads it."""
    return bytes([AUTO_LOCK, choice])


def set_bluetooth(item: int, on: bool) -> bytes:
    return bytes([BLUETOOTH, item, int(on)])


def set_pin(pin: str) -> bytes:
    """Six digits, packed BCD, most significant pair first; 000000 forgets the stored PIN."""
    if len(pin) != 6 or not pin.isdigit():
        raise ValueError("the pairing PIN is six digits")
    return bytes([PIN, *(int(pin[i]) << 4 | int(pin[i + 1]) for i in range(0, 6, 2))])


REFUSED = 0xFF  # 01 <tag> FF: the thermostat refused the command
UNPAIR_ALL = bytes([UNPAIR, 0xA5])  # A5 is a guard byte; a bare 1F is refused
READ_KEY = bytes([KEY, 0x02])
READ_NAME = bytes([NAME, 0x02])


def play_sound(sound: int) -> bytes:
    """0 a blip, 1 a trill (about a second), 2 a fanfare, 3 a scale."""
    return bytes([SOUND, sound])


def set_name(name: str) -> list[bytes]:
    """Stage the name 8 bytes at a time, then apply it with its length; "" goes back to CC-RT-BLE."""
    raw = name.encode("utf-8")
    writes = [
        bytes([NAME, 0x00, off]) + raw[off : off + 8].ljust(8, b"\0")
        for off in range(0, len(raw), 8)
    ]
    return [*writes, bytes([NAME, 0x01, len(raw), 0xA5])]


# ---- the screen mirror and the buttons (PROTOCOL.md 5.5, 5.8) --------------------------------------

SCREEN_MIRROR = 0x23
SCREEN_ONCE, SCREEN_LEASE, SCREEN_CANCEL = 0, 1, 2  # 23 01 sends every change for 10 s: renew it
SCREEN_BYTES = 13
PRESS = 0x19
# cmd 0x19 codes: the buttons, a wheel detent, or 0x80 | bits for several buttons held at once
# (bit 0 BOOST, 1 MODE, 2 COMFORT). Hold is in half-seconds, 1..20; 0 is a tap.
PRESS_BOOST, PRESS_MODE, PRESS_COMFORT, WHEEL_RIGHT, WHEEL_LEFT = 1, 2, 3, 4, 5
PRESS_LOCK_GRIP = 0x86  # MODE + COMFORT, the child-lock gesture


def is_screen_reply(data: bytes) -> bool:
    """`01 23` + the 13 segment bytes: the answer to 23 00/01, and every push of a lease."""
    return is_tagged(data, SCREEN_MIRROR) and len(data) >= 2 + SCREEN_BYTES


def screen(mode: int) -> bytes:
    return bytes([SCREEN_MIRROR, mode])


def press(what: int, hold: int = 0) -> bytes:
    return bytes([PRESS, what, hold])


# ---- text on the screen: cmd 0x0F (PROTOCOL.md 5.5) -------------------------------------------------
TEXT = 0x0F
TEXT_CELLS = 4  # shown at once; a longer message scrolls
TEXT_FIELD = 9  # characters a message can have
TEXT_BLANK = 255
TEXT_HOLD_FOREVER = 0xFF  # half-seconds otherwise; 0 cancels now
TEXT_MAX_SECONDS = 127
# Seconds per scroll step -> bits 15:14 of the icon mask.
TEXT_SCROLL = {1.0: 0b00, 0.5: 0b01, 1.5: 0b10, 2.0: 0b11}
# Character -> glyph, and letters drawn with the other case's shape. A copy of GLYPHS and ALIASES in
# the 2.0x firmware's webapp/src/device/lcd_tables.ts, which is generated out of the firmware image.
GLYPHS = {
    "0": 0, "1": 1, "2": 2, "3": 3, "4": 4, "5": 5, "6": 6, "7": 7, "8": 8, "9": 9, "A": 10, "b": 11,
    "C": 12, "d": 13, "E": 14, "F": 15, "G": 16, "H": 17, "I": 18, "J": 19, "K": 20, "L": 21, "m": 22,
    "n": 23, "O": 24, "P": 25, "q": 26, "r": 27, "S": 28, "t": 29, "U": 30, "u": 31, "y": 34, "Z": 35,
    "W": 32, " ": 255, "-": 36, "_": 255,
}  # fmt: skip
ALIASES = {
    "a": "A", "B": "b", "c": "C", "D": "d", "e": "E", "f": "F", "g": "G", "h": "H", "i": "I", "j": "J",
    "k": "K", "l": "L", "M": "m", "N": "n", "o": "O", "p": "P", "Q": "q", "R": "r", "s": "S", "T": "t",
    "V": "U", "v": "u", "Y": "y", "w": "W", "X": "H", "x": "H", "z": "Z",
}  # fmt: skip


def show_text(message: str, seconds: float | None, scroll: float = 1.0) -> bytes:
    """Paint a message: up to 9 characters, for `seconds` (None: until cleared).

    Up to four characters are right-aligned; longer ones scroll, from the first letter. Characters
    the seven segments cannot draw are refused, not swapped for another letter.
    """
    if len(message) > TEXT_FIELD:
        raise ValueError(f"the screen takes up to {TEXT_FIELD} characters")
    bad = sorted({c for c in message if c not in GLYPHS and c not in ALIASES})
    if bad:
        raise ValueError(f"the screen cannot draw {' '.join(repr(c) for c in bad)}")
    glyphs = [GLYPHS[c if c in GLYPHS else ALIASES[c]] for c in message]
    if len(glyphs) <= TEXT_CELLS:
        glyphs = [TEXT_BLANK] * (TEXT_CELLS - len(glyphs)) + glyphs
    glyphs += [TEXT_BLANK] * (TEXT_FIELD - len(glyphs))
    if seconds is None:
        hold = TEXT_HOLD_FOREVER
    elif 0.5 <= seconds <= TEXT_MAX_SECONDS:
        hold = round(seconds * 2)
    else:
        raise ValueError(f"a message is shown for 0.5 to {TEXT_MAX_SECONDS} seconds")
    # All 15 argument bytes go every time: the relay buffer keeps what the last command left there.
    # The icon and bar masks are 0, so the message owns the whole panel.
    return bytes([TEXT, *glyphs, hold, TEXT_SCROLL[scroll] << 6, 0, 0, 0, 0])


CLEAR_TEXT = bytes([TEXT, *[TEXT_BLANK] * TEXT_FIELD, 0, 0, 0, 0, 0, 0])  # a hold of 0 cancels now
