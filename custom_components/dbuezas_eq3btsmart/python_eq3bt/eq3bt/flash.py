"""Send a firmware image to each of the thermostat's two chips, over an open Bluetooth link.

The same steps and times as recovery-tools/flash.py of dbuezas/eq3-custom-fw, which explains them.
Always the main processor (STM8) first: the Bluetooth chip relays its transfer, and restarts after its
own. A chunk may be sent again only after a refusal, so a missing answer is cleared up first (_settle).
"""
from __future__ import annotations

import asyncio
import logging
import struct
import time
import zlib
from collections.abc import Callable

from homeassistant.exceptions import HomeAssistantError

from .settings import PROP_NTFY_UUID, PROP_WRITE_UUID

_LOGGER = logging.getLogger(__name__)

OTA_CONTROL = "e3dd50bf-f7a7-4e99-838e-570a086c666b"
OTA_DATA = "92e86c7a-d961-4091-b74f-2409e72efe36"
OTA_OK, OTA_PREPARE, OTA_DOWNLOAD, OTA_VERIFY = 0, 1, 2, 3
APP_INFO = "347f7608-2e2d-47eb-913b-75d4edc4de3b"  # which image the Bluetooth chip runs

STEP_LIMIT = 10.0  # seconds for one Bluetooth operation
SUBSCRIBED = 1.0  # after switching notifications on
KNOCK_GAP, KNOCKS, KNOCKED = 4.0, 15, 2.0  # entering update mode; the last: for answers to earlier knocks
ANSWER_LIMIT = 3.0
FILLER_LIMIT = 0.5
REFUSALS = 3  # of one chunk, damaged on its way: then the whole update starts again
SETTLES = 3  # in a row, without one chunk taken in between
SILENCE = 35.0  # after it the bootloader gives up a transfer that broke off
BEGINNINGS = 3  # times it may ask for the first chunk again
RETRY = 1.0
RESTART_LIMIT = 90.0  # the main processor moves the valve motor before it answers
VERIFY_LIMIT = 30.0
PACKET = 14
OTA_PACKET = 20

ENTERED = b"\xa0"
TAKEN, REFUSED, COMPLETE = b"\xa1\x22", b"\xa1\x33", b"\xa1\x44"
RECEIPT = b"\xa1\x11"  # of one packet, from the Bluetooth chip

KEEP_BATTERIES = (
    "Do not remove the batteries, and install again. The display may stay on UPD until then: the "
    "thermostat does not heat, but it still takes an update"
)

Progress = Callable[[float], None]  # from 0 to 1


class FlashError(HomeAssistantError):
    """The update stopped. The message says what the owner should do."""


class LockedOut(FlashError):
    """It asks for the pairing PIN: trying again does not help."""


async def _bounded(step, advice: str):
    try:
        async with asyncio.timeout(STEP_LIMIT):
            return await step
    except TimeoutError as err:
        raise FlashError(advice) from err


def parse_chunks(image: bytes) -> list[bytes]:
    """The chunks the bootloader expects: a length of 2 bytes, then that many."""
    chunks, i = [], 0
    while i + 2 <= len(image):
        n = int.from_bytes(image[i : i + 2], "big") + 2
        if n > len(image) - i:
            break
        chunks.append(image[i : i + n])
        i += n
    return chunks


def _chunk_crc(chunk: bytes) -> int:
    """The bootloader's check, over all but the length. 0 is a chunk it takes."""
    crc = 0xFFFF
    for b in chunk[2:]:
        crc ^= b << 8
        for _ in range(8):
            crc = (crc << 1 ^ 0x8005 if crc & 0x8000 else crc << 1) & 0xFFFF
    return crc


def _packets(chunk: bytes) -> list[bytes]:
    return [chunk[i : i + PACKET].ljust(PACKET, b"\0") for i in range(0, len(chunk), PACKET)]


def _filler_for(chunk: bytes) -> bytes:
    """A packet that completes a chunk with lost packets, so that the bootloader is sure to refuse it.

    Its check has only 16 bits, and a wrong chunk that passes leaves the bootloader hanging.
    """
    packets = _packets(chunk)
    need = len(packets)
    left = [packets[:k] for k in range(1, need)] + [packets[:k] + packets[k + 1 :] for k in range(1, need)]
    for salt in range(256):
        filler = (need * PACKET - 2).to_bytes(2, "big") + bytes([salt]) * 12
        done = [b"".join(p + [filler] * (need - len(p)))[: len(chunk)] for p in left]
        if all(_chunk_crc(c) for c in (*done, filler * need)):
            return filler
    raise FlashError("No packet can recover this chunk")


class MainProcessor:
    """The STM8, through the plain command channel: a packet does not fit in an encrypted write."""

    def __init__(self, client, name: str) -> None:
        self._client = client
        self._name = name
        self._frames: asyncio.Queue[bytes] = asyncio.Queue()
        self._told = False  # of an answer that came too early
        self.may_have_it = False  # the last chunk was sent, so it may restart into the new version

    async def async_listen(self) -> None:
        def received(_handle, data) -> None:
            _LOGGER.debug("[%s] update: received %s", self._name, bytes(data).hex())
            self._frames.put_nowait(bytes(data))

        pin = (
            f"{self._name} does not let Home Assistant read its answers: it probably asks for its pairing "
            "PIN. Turn the PIN off or pair it, and install again"
        )
        try:
            await _bounded(self._client.start_notify(PROP_NTFY_UUID, received), pin)
        except FlashError:
            raise
        except Exception as err:  # noqa: BLE001
            if not self._client.is_connected:
                raise
            raise FlashError(f"{pin} ({err!r})") from err
        await asyncio.sleep(SUBSCRIBED)

    async def async_flash(self, image: bytes, progress: Progress, begun: Callable[[], None]) -> None:
        """Return once the bootloader took the whole image; the restart and the version come after.

        begun(): it is in update mode, and does not heat until it has the whole image.
        """
        self._chunks = parse_chunks(image)
        try:
            if not await self._knock():
                raise FlashError(f"{self._name} did not enter update mode. Nothing was changed")
            begun()
            if not await self._send_all(progress):
                _LOGGER.debug("[%s] still busy with an update that broke off", self._name)
                await asyncio.sleep(SILENCE)
                if not await self._knock() or not await self._send_all(progress):
                    self._stuck("it does not take the first part")
        except FlashError:
            raise
        except Exception as err:  # noqa: BLE001  one write, or the link
            raise FlashError(f"{self._name}: the update broke off ({err!r}). {KEEP_BATTERIES}") from err

    async def async_version(self) -> bytes | None:
        """The restarted firmware's answer to 00, or None. The other chip must wait for it.

        On its start the main processor announces itself to the Bluetooth chip, and that announcement in
        the middle of the other transfer spoils it.
        """
        # 01 <version> 00 00 <serial>: a setting's answer is as long, but has no two zeros.
        accept = lambda d: len(d) >= 15 and d[0] == 1 and d[2:4] == b"\0\0"  # noqa: E731
        end = time.monotonic() + RESTART_LIMIT
        while time.monotonic() < end:
            try:
                await self._write(b"\x00")
            except Exception as err:  # noqa: BLE001  one write while it restarts, or the link
                if not self._client.is_connected:
                    raise
                _LOGGER.debug("[%s] update: not answering yet: %r", self._name, err)
                await asyncio.sleep(RETRY)
                continue
            if answer := await self._answer(2.0, accept):
                return answer
        return None

    def _stuck(self, why: str):
        raise FlashError(f"{self._name}: the update stopped, {why}. {KEEP_BATTERIES}")

    async def _write(self, data: bytes) -> None:
        await _bounded(
            self._client.write_gatt_char(PROP_WRITE_UUID, data, response=True),
            f"{self._name}: the connection stalled. {KEEP_BATTERIES}",
        )

    async def _answer(self, limit: float, accept) -> bytes | None:
        """The next frame that accept knows, within limit seconds in all; the others are skipped."""
        try:
            async with asyncio.timeout(limit):
                while not accept(frame := await self._frames.get()):
                    pass
                return frame
        except TimeoutError:
            return None

    async def _verdict(self, limit: float) -> bytes | None:
        # Not a1 11: that is the Bluetooth chip's receipt for one packet.
        return await self._answer(limit, lambda d: d[:1] == ENTERED or d[:2] in (TAKEN, REFUSED, COMPLETE))

    def _forget_frames(self) -> None:
        while not self._frames.empty():
            self._frames.get_nowait()

    def _ignore_early(self) -> None:
        """The answer to a chunk comes after its last packet: one that is here before is not for it.

        After a link that broke, BlueZ gives each answer once more for every link before, and a copy may
        be late.
        """
        early = []
        while not self._frames.empty():
            if (frame := self._frames.get_nowait())[:2] != RECEIPT:
                early.append(frame.hex())
        if early:
            # Each chunk may have some: a warning for the first only.
            _LOGGER.log(
                logging.DEBUG if self._told else logging.WARNING,
                "[%s] update: ignored an answer that came too early, probably a copy after a reconnection: %s",
                self._name,
                ", ".join(early),
            )
            self._told = True

    async def _knock(self) -> bool:
        for _ in range(KNOCKS):
            self._forget_frames()
            await self._write(ENTERED)
            if await self._answer(KNOCK_GAP, lambda d: d[:1] == ENTERED):
                await asyncio.sleep(KNOCKED)
                return True
        return False

    async def _send(self, chunk: bytes) -> tuple[bytes | None, int]:
        """The answer to a chunk or None, and how many of its packets were handed over."""
        packets = _packets(chunk)
        for sent, packet in enumerate(packets):
            if sent == len(packets) - 1:
                self._ignore_early()
            try:
                await self._write(bytes([0xA1, sent]) + packet)
            except FlashError:
                raise
            except Exception as err:  # noqa: BLE001  one write, or the link
                if not self._client.is_connected:
                    raise
                _LOGGER.debug("[%s] update: write refused: %r", self._name, err)
                return None, sent
        return await self._verdict(ANSWER_LIMIT), len(packets)

    async def _settle(self, index: int, sent: int) -> int | None:
        """The chunk to go on with after something was lost in this one; None if it cannot go on.

        The bootloader counts bytes. Fillers stand in for the missing packets until it refuses the
        chunk; had it taken the chunk, they make up a new one, and their number tells which it was.
        """
        need = len(_packets(self._chunks[index]))
        filler = _filler_for(self._chunks[index])
        taken, fillers, reply = False, 0, None
        while True:
            if reply is None:
                if fillers == need:
                    return None
                await self._write(bytes([0xA1, fillers]) + filler)
                fillers += 1
                reply = await self._verdict(FILLER_LIMIT if fillers < need else ANSWER_LIMIT)
            elif reply[:1] == ENTERED:
                return 0
            elif reply[:2] == COMPLETE:
                last = index == len(self._chunks) - 1 and sent == need
                return len(self._chunks) if last else None
            elif reply[:2] == REFUSED:
                return index + (taken or (fillers == need and sent == need))
            else:  # the late answer, so the fillers belong to a new chunk
                taken, fillers, reply = True, 0, None

    async def _send_all(self, progress: Progress) -> bool:
        """False if it did not even take the first chunk: busy with a transfer that broke off."""
        chunks = self._chunks
        index, refused, settles, begun = 0, 0, 0, 0
        while index < len(chunks):
            self.may_have_it = index == len(chunks) - 1
            where = f"at part {index + 1} of {len(chunks)}"
            reply, sent = await self._send(chunks[index])
            if index == 0 and not begun and (reply is None or reply[:2] in (REFUSED, COMPLETE)):
                return False
            if reply is None:
                settles += 1
                at = await self._settle(index, sent) if settles <= SETTLES else None
                if at is None:
                    self._stuck(f"no answer {where}")
                _LOGGER.debug("[%s] update: no answer %s, going on from %d", self._name, where, at + 1)
                settles = settles if at <= index else 0
                begun += at == 0 < index
                index, refused = at, 0
            elif reply[:1] == ENTERED:
                begun += 1
                index, refused = 0, 0
            elif reply[:2] == REFUSED:
                refused += 1
                if refused == REFUSALS:
                    self._stuck(f"refused {refused} times {where}")
            elif reply[:2] == COMPLETE:
                if index < len(chunks) - 1:
                    self._stuck(f"the thermostat restarted {where}")
                break
            else:
                index, refused, settles = index + 1, 0, 0
                progress(index / len(chunks))
            if begun >= BEGINNINGS:
                self._stuck("the thermostat started over too often")
        return True


async def async_flash_radio(client, name: str, image: bytes, progress: Progress) -> None:
    """Send the Bluetooth chip's image. Only the version read afterwards tells whether it took it."""
    again = (
        f"{name}: the update of its Bluetooth chip stopped. It still runs the old version: install again. "
        "The heating works meanwhile"
    )
    status: asyncio.Queue[int] = asyncio.Queue()

    async def ask(payload: bytes, limit: float = STEP_LIMIT) -> int | None:
        await _bounded(client.write_gatt_char(OTA_CONTROL, payload, response=True), again)
        try:
            async with asyncio.timeout(limit):
                return await status.get()
        except TimeoutError:
            return None

    try:
        await _bounded(client.start_notify(OTA_CONTROL, lambda _, data: status.put_nowait(data[0])), again)
        await asyncio.sleep(SUBSCRIBED)
        for command in struct.pack("<BH", OTA_PREPARE, len(image)), bytes([OTA_DOWNLOAD]):
            if (answer := await ask(command)) != OTA_OK:
                raise FlashError(f"{again} (status {answer})")
        for offset in range(0, len(image), OTA_PACKET):
            packet = image[offset : offset + OTA_PACKET]
            await _bounded(client.write_gatt_char(OTA_DATA, packet, response=True), again)
            progress((offset + len(packet)) / len(image))
    except FlashError:
        raise
    except Exception as err:  # noqa: BLE001
        raise FlashError(f"{again} ({err!r})") from err
    try:
        answer = await ask(struct.pack("<BI", OTA_VERIFY, zlib.crc32(image)), VERIFY_LIMIT)
    except Exception as err:  # noqa: BLE001  it restarts into the new image, which ends the link
        _LOGGER.debug("[%s] update: the link ended at the check: %r", name, err)
        return
    if answer not in (OTA_OK, None):
        raise FlashError(f"{again} (status {answer})")
