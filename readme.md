[!["Buy Me A Coffee"](https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png)](https://www.buymeacoffee.com/dbuezas)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)

# eQ-3 Bluetooth Smart Thermostat

A Home Assistant integration for the eQ-3 Bluetooth Smart radiator thermostats (CC-RT-BLE-EQ). It
works over any Bluetooth adapter or ESPHome Bluetooth proxy, with eQ-3's own firmware or with my
[2.0x firmware](https://github.com/dbuezas/eq3-custom-fw).

With the 2.0x firmware the thermostat broadcasts its state over BTHome, so a change made on the
thermostat shows at once, with no connection and less battery use. It also gives the thermostat's
screen on a dashboard, its settings, its buttons as events, and text on its screen.

[Home Assistant Forum Post](https://community.home-assistant.io/t/eq3-bt-smart-thermostat-working-with-v-2022-7/476620)

## Installation

1. Click [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dbuezas&category=integration&repository=eq3btsmart)
   (or in HACS: `⋮` > `Custom repositories`, add this repository's URL as an Integration), then `Download`.
2. Restart Home Assistant.

Without HACS: unzip `dbuezas_eq3btsmart.zip` from a [release](https://github.com/dbuezas/eq3btsmart/releases)
into `/config/custom_components/dbuezas_eq3btsmart`, and restart Home Assistant.

## What you get

| | eQ-3 firmware | 2.0x firmware |
|---|:-:|:-:|
| Climate entity: target, modes, presets (boost, comfort, eco, away), turn on and off | ✓ | ✓ |
| Comfort, eco, offset, window open and away temperatures, child lock | ✓ | ✓ |
| [Schedule card](#the-schedule-card), and the `set_schedule` action | ✓ | ✓ |
| State | read every 10 minutes | live, from the BTHome broadcast |
| Room temperature | — (an external sensor can be set) | ✓ |
| Valve, window open, low battery | ✓ | ✓ |
| Battery voltage, "Link in use" | | ✓ |
| [Screen card](#the-screen-card): the screen, live, with its buttons | | ✓ |
| [Settings on the device page](#settings-and-events) | | ✓ |
| [Buttons and wheel as events](#settings-and-events), for automations | | ✓ |
| Open and close the window from an automation, with the "Window Manual Open" switch | | from 2.03 |
| [Firmware updates](#firmware-updates) | | ✓ |
| [Text on the screen](#actions) | | ✓ |
| [Encrypted commands with no pairing PIN](#the-encryption-key) | | ✓ |

## Adding a thermostat

Home Assistant finds the thermostats by itself: they show under `Settings` > `Devices & services` as
discovered. Or click `+ Add integration` and search for `dbuezas_eq3btsmart`.

**With the 2.0x firmware,** also set up Home Assistant's **BTHome** integration for the thermostat
(it is discovered too). This integration takes the state from BTHome's sensors and puts it on the
thermostat's own device. If one of those sensors is disabled, a repair asks you to enable it.

The options of each thermostat (`Configure`):

- **Bluetooth adapter:** a specific adapter or proxy, or only local ones.
- **External temperature sensor:** shown as the current temperature instead of the thermostat's own.
- **Encryption key** (2.0x firmware): see [below](#the-encryption-key).

Pairing with eQ-3's firmware: see [python-eq3bt](https://github.com/rytilahti/python-eq3bt#pairing).

### The encryption key

With the 2.0x firmware, one key encrypts the thermostat's broadcast and its commands. Nobody in
range can then read or change what it sends, and Home Assistant needs no pairing PIN.

1. Open the [web app](https://dbuezas.github.io/eq3-custom-fw/), connect to the thermostat, and go
   to `Install` > `Encryption key`. Press `Generate a random key` (or type your own: 32 hex
   digits), set it, and copy it. The thermostat never tells the key back, so keep a copy.
2. In Home Assistant, open the thermostat's `Configure` and paste the key in `Encryption key`.
3. BTHome now asks for the key of this thermostat, because its broadcast is encrypted. This
   integration answers for you: there is nothing to type there.
4. Optional, so that nobody else can connect: set a PIN with the `set_pairing_pin` action, then
   turn on `Ask for a pairing PIN` on the device page. Home Assistant keeps working, with the key.
   Without the PIN, anyone in range can still replace the key with their own.

Spaces and capitals in the key are fine. If the key in the options is not the one on the
thermostat, the commands fail and the log says so.

## The cards

Both cards come with the integration: there is nothing else to install. Add them from the card
picker ("eQ-3 thermostat screen" and "eQ-3 thermostat schedule"), or in YAML. Without `entity`, a
card has its own thermostat picker; with it, the card stays on that thermostat.

Opening a card never connects to the thermostat: a dashboard costs no battery until you press a
button on it.

### The screen card

<img src="https://raw.githubusercontent.com/dbuezas/eq3btsmart/main/images/screen-card.png" width="420" alt="The screen card: the thermostat's screen, live, with its buttons">

```yaml
type: custom:eq3-screen-card
entity: climate.living_thermostat  # optional
```

The thermostat's screen, live, with its buttons (2.0x firmware). Press **Connect** to watch it. Tap
a button to press it, hold it for a long press, or hold MODE and COMFORT together for the child
lock. A screen left with no press for 10 minutes pauses, to save the battery.

### The schedule card

<img src="https://raw.githubusercontent.com/dbuezas/eq3btsmart/main/images/schedule-card.png" width="360" alt="The schedule card: the weekly schedule, to see and edit">

```yaml
type: custom:eq3-schedule-card
entity: climate.living_thermostat  # optional
```

The weekly schedule of the Auto mode, to see and edit. Each day is a bar from 0 to 24 h, coloured
by temperature. It works with eQ-3's firmware too.

- It opens on the week Home Assistant last read or saved; **Read** loads it again from the thermostat.
- Tap a day to change its periods, add or remove switch points, or copy it to other days.
- Nothing is sent until **Save to the thermostat**. The button says "No changes" when there is nothing to save.
- **Presets** are whole weeks saved by name, shared by all thermostats: read one thermostat's week,
  save it as a preset, pick another thermostat, tap the preset, and save.

## Settings and events

With the 2.0x firmware, the thermostat's device page also has the firmware's settings, the same as
in its web app, and the buttons and the wheel as event entities, for automations.

<p>
  <img src="https://raw.githubusercontent.com/dbuezas/eq3btsmart/main/images/configuration.png" width="300" alt="The 2.0x firmware's settings on the device page">
  <img src="https://raw.githubusercontent.com/dbuezas/eq3btsmart/main/images/sensors-events.png" width="300" alt="Sensors and events of a thermostat on the 2.0x firmware">
</p>

- **Settings:** boost duration and valve opening, display contrast, idle screens and how long each
  shows, the top bar, descaling, broadcast interval, automatic child lock (from 2.04), ask for
  a pairing PIN, and the Bluetooth name. **Find me** plays a short tune on the valve motor.
- **Open window:** see [below](#open-window).
- **Events:** Boost, Mode and Comfort button (`press`, `long_press`, `hold_press`) and Wheel
  (`rotate_left`, `rotate_right`, with its `steps`).

### Open window

While a window is open, the thermostat heats only to the Window Open Temperature.

- **Window Auto-Detect:** the thermostat detects an open window by itself, from a fast temperature drop.
- **Window Manual Open:** opens and closes the window from Home Assistant, for example with an external
  window sensor. It also shows a window that the thermostat detected, and turning it off closes that one too.
  It needs firmware 2.03 or newer.
- **Window Open Timeout:** the thermostat closes the window after this time, however it was opened. At 0,
  a window opened with the switch stays open until the switch is turned off, and the automatic
  detection does not work.

With an external window sensor, use an automation like the one below, and set the timeout to 30 minutes
or so. Avoid 0: if the command that closes the window does not arrive, the room stays cold until someone
notices. With a timeout, the thermostat goes back to heating by itself, also if the window is still open.

```yaml
mode: queued  # else a window closed while the thermostat is still being told that it opened is missed
triggers:
  - trigger: state
    entity_id: binary_sensor.living_window
    to: ["on", "off"]
  - trigger: state  # it may have missed a change while it was out of reach
    entity_id: switch.living_thermostat_window_manual_open
    from: unavailable
conditions:
  - "{{ states('binary_sensor.living_window') in ['on', 'off'] }}"
actions:
  - action: switch.turn_{{ states('binary_sensor.living_window') }}
    target:
      entity_id: switch.living_thermostat_window_manual_open
```

### Firmware updates

Home Assistant shows when there is a new version of the 2.0x firmware, and installs it on both chips of the
thermostat. It looks for it twice a day in the
[releases of eq3-custom-fw](https://github.com/dbuezas/eq3-custom-fw/releases).

- An update takes some minutes, and other commands fail meanwhile. Afterwards the integration sets the clock,
  and the thermostat measures the valve before it heats again.
- Several thermostats are updated at once, as many as there are free Bluetooth connections.
- If it breaks off, it starts again by itself, up to 3 tries in all. If that does not help, leave the batteries in and
  install again. The display may show `UPD` until then, and the thermostat does not heat.
- If "Ask for a pairing PIN" is on, it is turned off for the update and on again at the end. If that fails,
  a repair says so.
- To change from eQ-3's firmware to the 2.0x one, or back, use the
  [web page](https://dbuezas.github.io/eq3-custom-fw/).

## Actions

Aim them at a thermostat's device (or an area), not at an entity.

| Action | What it does |
|---|---|
| `dbuezas_eq3btsmart.set_schedule` | Writes the schedule of one or more days. |
| `dbuezas_eq3btsmart.set_away_until` | Away (vacation) mode until a date and time, at a temperature. |
| `dbuezas_eq3btsmart.show_text` | Up to 9 characters on the screen, for some seconds or until cleared (2.0x firmware). |
| `dbuezas_eq3btsmart.clear_text` | Puts the normal screen back. |
| `dbuezas_eq3btsmart.set_pairing_pin` | Sets the six-digit PIN a phone must enter to pair (2.0x firmware). The "Ask for a pairing PIN" switch turns it on, and needs the encryption key in the options. |
| `dbuezas_eq3btsmart.unpair_all` | Forgets every paired phone (2.0x firmware). |

```yaml
action: dbuezas_eq3btsmart.show_text
target:
  device_id: <the thermostat's device>
data:
  message: Hello
  duration: 10
```

The screen has seven segments per character: up to 4 characters stay still, longer ones scroll.
Some letters are drawn with a near shape (M as m, X as H, V as U), and the action refuses the ones it
cannot draw.

## How it talks to the thermostat

- **2.0x firmware:** the state comes from the BTHome broadcast. The thermostat is read once a day as
  a fallback. If it loses its clock, as after a battery change, it gets the time about 5 minutes later.
- **eQ-3's firmware:** there is no broadcast, so the thermostat is read every 10 minutes.
- A thermostat has only one Bluetooth link. The integration holds it only for a request and closes it
  5 s after the last one, so a burst of changes shares one connection. Home Assistant's Bluetooth
  stack retries a failed connection.
- A new target shows at once in Home Assistant, while the connection is made.

## Upgrading from version 6

These are gone, and dropped from existing entries: the scan interval option, the choices for what
to show as current and target temperature, "Keep bluetooth connection open", and the Retries entity.
See the [7.0.0 release notes](https://github.com/dbuezas/eq3btsmart/releases/tag/v7.0.0) for every change.

## Previous art

This is based on [python-eq3bt](https://github.com/rytilahti/python-eq3bt) and on
[Home Assistant's own eq3btsmart](https://github.com/home-assistant/core/tree/dev/homeassistant/components/eq3btsmart).
The changes went too deep for pull requests there, so it is a self-contained custom component.
Support for Bluetooth proxies thanks to @ignisf.
