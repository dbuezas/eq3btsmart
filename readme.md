[!["Buy Me A Coffee"](https://www.buymeacoffee.com/assets/img/custom_images/orange_img.png)](https://www.buymeacoffee.com/dbuezas)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)

# EQ3 Bluetooth Smart Thermostat

A modernized temporary replacement for the native Home Assistant component.

[Home Assistant Forum Post](https://community.home-assistant.io/t/eq3-bt-smart-thermostat-working-with-v-2022-7/476620)

## Installation

> **Version 7 is in beta.** It is made for thermostats on my
> [2.0x firmware](https://github.com/dbuezas/eq3-custom-fw), which broadcast their state over
> BTHome, and it still works with the stock firmware. It is published as a pre-release, so HACS
> does not install it by default: `HACS` > `dbuezas_eq3btsmart` > `⋮` > `Redownload`, turn on
> `Show beta versions`, pick the newest `7.0.0-beta` version, then restart Home Assistant.
> Some options and entities of version 6 are gone (see below).

### Option 1: [HACS](https://hacs.xyz/) Link

1. Click [![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=dbuezas&category=integration&repository=eq3btsmart)
2. Restart Home Assistant

### Option 2: [HACS](https://hacs.xyz/)

1. Or `HACS` > `Integrations` > `⋮` > `Custom Repositories`
2. `Repository`: paste the url of this repo
3. `Category`: Integration
4. Click `Add`
5. Close `Custom Repositories` modal
6. Click `+ EXPLORE & DOWNLOAD REPOSITORIES`
7. Search for `dbuezas_eq3btsmart`
8. Click `Download`
9. Restart _Home Assistant_

### Option 3: Manual copy

1. Download `dbuezas_eq3btsmart.zip` from a [release](https://github.com/dbuezas/eq3btsmart/releases) and unzip it into `/config/custom_components/dbuezas_eq3btsmart` in your Home Assistant instance
2. Restart _Home Assistant_

## Adding devices

1. Go to `Settings` > `Integrations`
2. Either wait for automatic discovery,

<img width="290" alt="image" src="https://user-images.githubusercontent.com/777196/204042747-633106fb-f63c-439a-9dea-802df341e45d.png">​

<img width="290" alt="image" src="https://user-images.githubusercontent.com/777196/204042753-6d08d4b2-d220-4d9b-9fd9-35ca57b5acc9.png">​

or click `+ ADD INTEGRATION` and search for `dbuezas_eq3btsmart`

<img width="290" alt="image" src="https://user-images.githubusercontent.com/777196/204042799-548a382f-6220-4d9f-a8e8-748ecc0de105.png">

3. Addition will succeed immediately, so give the entity some minutes to connect to the thermostat

### Pairing issues

See here https://github.com/rytilahti/python-eq3bt#pairing

### Device entities

<img width="685" alt="image" src="https://user-images.githubusercontent.com/777196/202929567-04d769f4-8f43-4032-9036-446ad447512b.png">

### Setting schedules

The internal schedules of the Auto mode can be set via a service.
Use *Devices* or *Areas* as target, not entities.

<img width="445" alt="image" src="https://user-images.githubusercontent.com/777196/204042126-b0e434cb-eceb-487b-bf0c-7ce178904622.png">

### Viewing schedules

There is a button to fetch the schedules from the thermostats. These are shown as attributes of that button.

<img width="385" alt="image" src="https://user-images.githubusercontent.com/777196/204042508-2d95e613-76f3-4b14-b6e4-944de487a9ed.png">

### Setting Vacation Mode / Away Mode

There is a service to set up Away mode (vacation) with an end date/time, and target temperature.

Use *Devices* or *Areas* as target, not entities.


<img width="445" alt="image" src="https://user-images.githubusercontent.com/777196/222268603-a312f691-2174-43c0-a14e-0790f19db929.png">

To easily set all thermostats to away you can combine it with an input timedate helper and a script and add them to lovelace like this:

<img width="445" alt="image" src="https://user-images.githubusercontent.com/777196/222269450-fef3a62c-70f0-4184-92ac-c1dc939753be.png">


### Device options

Most notably, you can select a specific bluetooth adapter, or limit to local ones.

<img width="420" alt="image" src="https://user-images.githubusercontent.com/777196/208250665-9cead674-6ea3-4260-aa3f-a3237196934b.png">

### Differences with the original component:

- [x] It works in HA version > 2022.7
- [x] Support for BTProxy thanks to @ignisf (make sure you configure `active: true` in the BTProxy).
- [x] Supports auto discovery
- [x] Supports adding via config flow (UI)
- [x] Fixes setting operation mode
- [x] Allows to turn off by setting temp to 4.5°
- ~~[x] Push instead of Pull. It updates on bluetooth advertisement instead of polling every x minutes (seems to generate less unsuccessful tries)~~
- [x] Fully uses asyncio (less resource intensive)
- [x] A new target shows at once in Home Assistant, while the connection is made.
- [x] Service to fetch heating schedules and serial inside the thermostat
- [x] Only one concurrent request per thermostat
- [x] Service to set the heating schedules
- ~~[ ] Support for installing via yaml~~
- ~~[ ] Support pairing while adding entity~~
- [x] All features of the thermostat are exposed as entities
- [x] The Bluetooth adapter is configurable.

### Version 7

- With the 2.0x firmware, the state comes from the thermostat's BTHome broadcast (install the
  BTHome integration and enable its sensors for the thermostat). A change made on the thermostat
  shows at once, with no connection. The thermostat is read once a day as a fallback.
- With the stock firmware, there is no broadcast: the thermostat is read every 10 minutes.
- Current temperature: the external sensor if one is set in the options; else the room
  temperature from BTHome; else (stock firmware) the target the thermostat reports, as in
  Home Assistant's own eq3btsmart.
- A command is tried once: Home Assistant's Bluetooth stack already retries the connection.
- Encrypted connection, with no pairing PIN: when the thermostat has an encryption key (set with
  the web app of the 2.0x firmware), enter the same key in this integration's options. Every
  command then goes over the firmware's encrypted channel: nobody in range can read or change what
  it sends, and the thermostat can still demand a pairing PIN from everyone else. When BTHome asks
  for the key of this thermostat (when it finds it, or when its key stops working), this
  integration answers for you. A key entered only in BTHome is used too. With no key, commands go
  as before. If the key in the options is not the one on the thermostat, the commands fail and
  the log says so. A key that only BTHome has and the thermostat refuses is skipped, with a
  warning: commands then go without encryption, as before.
- **The schedule card**: the weekly schedule, to see and edit, on any dashboard. It comes with the
  integration too ("eQ-3 thermostat schedule" in the card picker), and works on eQ-3's firmware as
  well:

  ```yaml
  type: custom:eq3-schedule-card
  entity: climate.living_thermostat
  ```

  Opening the card does not connect to the thermostat: it shows the week Home Assistant last read
  or saved. "Read from the thermostat" loads it again over Bluetooth.

  Presets are whole weeks saved by name in Home Assistant, shared by all thermostats: read one
  thermostat's week, "Save as preset", pick another thermostat, tap the preset, and Save.

  Both cards can leave out `entity`: then they have a thermostat picker of their own. With
  `entity`, the card stays on that thermostat.

  Each day is a bar from 0 to 24 h, coloured by temperature. Tap a day to edit its periods, add or
  remove switch points (up to 7 periods a day), or copy it to other days. Nothing is sent until
  "Save to the thermostat"; then the week is written in as few commands as it allows and read back.
  The thermostat follows a new schedule from its next switch point.
- **The screen card**: the thermostat's screen, live, with its buttons, on any dashboard. It comes
  with the integration; add it from the card picker ("eQ-3 thermostat screen"), or in YAML:

  ```yaml
  type: custom:eq3-screen-card
  entity: climate.living_thermostat
  ```

  Opening the card does not connect to the thermostat: press "Connect" to watch the screen. The
  card shows whether it is connected. While it watches, the integration keeps the link to the
  thermostat open and the thermostat sends each change of its screen. "Disconnect", or leaving the
  page, stops it. A screen left
  open with no press for 10 minutes pauses, to save the battery: tap it to watch again. Tap a
  button to press it; hold it for a long press, or hold MODE and COMFORT together for the child
  lock. Needs the 2.0x firmware.
- From the BTHome broadcast, the 2.0x firmware also gives: the battery voltage; "Link in use"
  (some client holds the thermostat's only link, so another cannot connect; from 2.01 on); and
  the buttons and the wheel as event entities (Boost, Mode and Comfort button, Wheel), with
  BTHome's event types (`press`, `long_press`, `hold_press`, `rotate_left`, `rotate_right` and its
  `steps`), for automations.
- The settings of the 2.0x firmware are on the device page, in its Configuration card: boost
  duration and valve opening, display contrast, which idle screens show and how long each, what the
  top bar shows, descaling, window auto-detect, broadcast interval, asking for a pairing PIN, and
  the Bluetooth name. A "Find me" button plays a short tune on the valve motor. They are read with
  the status (once a day with BTHome), and read back after each change. Thermostats on eQ-3's
  firmware do not get them. Two actions: `dbuezas_eq3btsmart.set_pairing_pin` and
  `dbuezas_eq3btsmart.unpair_all`. The pairing PIN can be turned on only with an encryption key in
  the options: without one, the PIN would lock this integration out.
- Text on the thermostat's screen (2.0x firmware): the action `dbuezas_eq3btsmart.show_text` writes
  up to 9 characters for a number of seconds, or until `dbuezas_eq3btsmart.clear_text`. Up to 4
  characters stay still; longer ones scroll. Seven segments cannot draw every letter: some are
  drawn with a near shape (M as m, X as H, V as U), and the action refuses those it cannot draw.

  ```yaml
  action: dbuezas_eq3btsmart.show_text
  target:
    device_id: <the thermostat's device>
  data:
    message: Hello
    duration: 10
  ```
- The link closes 5 s after the last request, so a burst of changes shares one connection.
- Removed options: scan interval, what to show as current and target temperature, keep the
  connection open. Removed entity: Retries. They are dropped from existing entries.

### Previous Art

This is heavily based on https://github.com/rytilahti/python-eq3bt and https://github.com/home-assistant/core/tree/dev/homeassistant/components/eq3btsmart and it should ideally be two PRs instead.
Unfortunately, the changes go too deep and remove support for the CLI and other backends.
Therefore, here's a self contained custom component instead.
