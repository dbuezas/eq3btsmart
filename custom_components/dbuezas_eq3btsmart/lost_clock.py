"""Give the time to a 2.0x thermostat that lost its clock, as after a battery change.

Until it gets the time, the thermostat waits on its date screen and sends eQ-3's own advertisement
instead of the BTHome one. The BTHome sensors do not show it: Home Assistant adds the service data
heard before to every later advertisement, so they stay available with their last values. Only the
raw packet tells.
"""
import logging

from homeassistant.components import bluetooth
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback

from .const import DOMAIN
from .python_eq3bt.eq3bt.eq3btsmart import Thermostat

_LOGGER = logging.getLogger(__name__)

BTHOME_DATA = bytes.fromhex("16d2fc")  # the header of BTHome's service data
# The service UUID in eQ-3's advertisement. With its broadcast switched off, a 2.0x thermostat sends
# neither this nor BTHome data, so that is not taken for a lost clock.
EQ3_UUID = bytes.fromhex("074670b75bffa64a1390904f654251133e")

# The time starts the valve adaptation, so leave some to mount the thermostat after a battery change.
FIRST_TRY = 5 * 60
NEXT_TRY = 10 * 60
# Then only the daily read: a thermostat that has its clock but starts into a fault screen (F1 to F3)
# may look the same, and the time does not help it.
TRIES = 3


@callback
def async_watch_lost_clock(hass: HomeAssistant, entry: ConfigEntry, thermostat: Thermostat) -> None:
    if not hasattr(bluetooth, "async_register_advertisement_callback"):
        return  # an older Home Assistant: the daily read gives the time
    due = None  # when to send the time; None while the thermostat broadcasts its state
    tries = 0
    last = 0.0  # when eQ-3's packet was last heard

    async def send_time() -> None:
        _LOGGER.info("[%s] it lost its clock: sending the time", thermostat.name)
        try:
            await thermostat.async_update()
        except Exception as ex:  # noqa: BLE001
            _LOGGER.warning("[%s] it lost its clock, and sending the time failed: %s", thermostat.name, ex)

    @callback
    def on_advertisement(info: bluetooth.BluetoothServiceInfoBleak) -> None:
        nonlocal due, tries, last
        raw = info.raw or b""  # None from a scanner that does not give the packet
        if BTHOME_DATA in raw:
            due, tries = None, 0
        elif EQ3_UUID not in raw or thermostat.advertising is None:
            return  # says nothing, or no BTHome: then it is read, and gets the time, every 10 minutes
        elif due is None or info.time - last > FIRST_TRY:  # after a silence it may be a new battery change
            due, tries = info.time + FIRST_TRY, 0
        elif info.time >= due and tries < TRIES:
            due, tries = info.time + NEXT_TRY, tries + 1
            entry.async_create_background_task(hass, send_time(), f"{DOMAIN} time for {thermostat.mac}")
        last = info.time

    entry.async_on_unload(
        bluetooth.async_register_advertisement_callback(hass, on_advertisement, thermostat.mac.upper())
    )
