# Contributing

## Issues

For a problem with a connection or a command, add the integration version, the Home Assistant version, whether the
thermostat has eQ-3's firmware or the [2.0x firmware](https://github.com/dbuezas/eq3-custom-fw), and how it is reached
(USB dongle, built-in adapter or ESPHome proxy). A log with debug on helps most. Run this action, then repeat what fails:

```yaml
action: logger.set_level
data:
  custom_components.dbuezas_eq3btsmart: debug
  bleak_retry_connector: debug
  habluetooth: debug
  bleak_esphome: debug
```

A bug of the 2.0x firmware belongs in [its own repository](https://github.com/dbuezas/eq3-custom-fw/issues). The
integration does not work around it.

## Tests

They need Python 3.14, but no thermostat.

```sh
python3.14 -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/pytest
```

GitHub runs them on every pull request.

## Pull requests

- One subject per pull request, against `main`. It is merged as one commit (squash).
- A fix comes with a test that fails without it.
- Say what you tested on a real thermostat, and what only in the tests.
- Do not change the version in `manifest.json`. That publishes a release.
- Use Home Assistant's documented API. If something else is needed, the integration must keep working without it.
- A text that users see goes in `translations/en.json`. Other languages are welcome, but not required.

## Releases

I make them, when there is something worth an update, not after each pull request.

1. Choose the number by [semver](https://semver.org). Fixes only raise the patch (7.0.**1**), a new feature raises the
   minor (7.**1**.0), and a change that breaks existing setups raises the major (**8**.0.0). A version with a `-`, such as
   `7.1.0-beta.1`, is published as a pre-release.
2. Change `version` in `custom_components/dbuezas_eq3btsmart/manifest.json` in a pull request. It may be the one with the
   change itself.
3. Merge it to `main`. The [Release workflow](.github/workflows/release.yml) runs the tests, creates the tag and publishes
   the release with the zip that HACS installs. If it fails, run it again in Actions. Never create a tag or a release by
   hand.
4. Replace the generated notes with ones for users. Say what changes for them, not how the code changed, with the numbers
   of the issue and the pull request, and end with the link to the full changelog.
