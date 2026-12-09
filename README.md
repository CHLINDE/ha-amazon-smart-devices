# Amazon Smart Devices for Home Assistant

A Home Assistant custom integration for Amazon's own smart-home hardware:

| Device | Home Assistant entity |
| --- | --- |
| Amazon Smart Plug | `switch` (on/off) |
| Amazon Smart Thermostat | `climate` (mode, temperature, fan) |

## Why

Home Assistant's built-in Alexa integrations expose Echo devices, not the smart
plugs and thermostats Amazon sells. Those only show up in the Alexa app, so
they cannot be used in HA dashboards, automations or scenes. This integration
signs in to your Amazon account, finds them, and makes them regular HA
entities.

## How it works

- You sign in with your Amazon account (password plus one-time code). Your
  password is used for the sign-in only and is not stored.
- It uses the same library as the core `alexa_devices` integration
  ([`aioamazondevices`](https://pypi.org/project/aioamazondevices/)), but owns a
  separate authenticated session and cookie jar. It uses Alexa's private Smart
  Home GraphQL API.
- Beta 3 experimentally uses HTTP/2 push invalidations to trigger validated
  cloud state refreshes. The 60-second polling fallback remains enabled.
  Updates may still lag because of Amazon caching or request coalescing.
- Commands update HA immediately and are corrected by the next poll.

## Install and configure (isolated beta testing only)

**Not a production release.** Use a separate Home Assistant installation with
Home Assistant 2026.10 or later (development tests use 2026.12.0). Make a
backup before installing. The integration requires the exact reviewed
`aioamazondevices==18.0.4+chlinde.beta3` build and checks its source identity
before submitting credentials. The normal public PyPI release is not a
substitute for the reviewed beta.

1. Obtain the matching beta integration ZIP and wheel once they have been
   published together. Do not mix releases. Use the reviewed release package,
   whose manifest points to the exact wheel; the source checkout alone is not
   a standalone HACS installation.
2. Install the custom integration on the isolated test system and restart HA.
3. Go to Settings > Devices & services > Add integration > Amazon Smart Devices.
4. Enter the email address and password of the Amazon account used in Alexa.
5. Enter the one-time code from the authenticator app or Amazon's message.
   Two-Step Verification must be enabled. Approve-on-phone and interactive
   captcha challenges are not supported.

Only credentials are requested; there are no additional configuration options.
The password is not stored in the config entry. Tokens and cookies are retained
for authenticated requests and must be treated as sensitive. Never share them
or unredacted HA backups. A new login must use the same Amazon account.

## Supported devices and updates

Only Amazon Smart Plug and Amazon Smart Thermostat endpoints recognized by the
integration are supported. Other Alexa-compatible devices, Echo devices and
third-party plugs are not automatically supported. The practical beta test used
an Amazon Smart Plug; thermostat behavior is covered by automated tests, not
an exhaustive hardware or regional compatibility test.

Push notifications trigger validated cloud state requests rather than directly
applying remote event payloads. Normal polling remains active every 60 seconds.
Device discovery is retried when the six-hour discovery interval elapses.
Commands may appear immediately in HA through optimistic state updates; the
next successful cloud refresh reconciles them. Network failures, caching and
coalescing can delay updates. When push is unavailable, polling continues.

## Automation examples

Replace the entity ID with the actual entity from your installation.

```yaml
alias: Turn off Amazon plug at night
triggers:
  - trigger: time
    at: "23:00:00"
actions:
  - action: switch.turn_off
    target:
      entity_id: switch.amazon_smart_plug
```

```yaml
alias: Set thermostat comfort temperature
triggers:
  - trigger: time
    at: "06:30:00"
actions:
  - action: climate.set_temperature
    target:
      entity_id: climate.amazon_smart_thermostat
    data:
      temperature: 21
```

The thermostat example assumes a Celsius HA configuration and a compatible
heating or cooling mode. Use device-supported temperatures and modes.

## Troubleshooting

| Problem | What to do |
| --- | --- |
| Library mismatch | Install the matching reviewed wheel and integration release. Never disable the identity check. |
| Password or code rejected | Confirm the account, enable two-step verification and try a fresh code. |
| Captcha or approval prompt | Complete the challenge in an Amazon browser session on the same network, then retry. Some account challenges remain unsupported. |
| No supported devices | Confirm the device is registered to the same account in Alexa. The local discovery tool reports only aggregate counts. |
| Device unavailable | Check connectivity and Amazon service status. Polling retries automatically. Reauthenticate only when HA asks you to. |
| Delayed changes | Allow the polling fallback to run; Amazon caching may delay state changes even after a successful command. |

Use HA's integration diagnostics where available. Enable debug logging only
while reproducing a problem. Review every diagnostic and log before sharing;
other HA integrations or the core may include private data. Do not share
credentials, tokens, cookies, device identifiers or `.storage` contents.

## Removal

Remove the integration entry in Settings > Devices & services. This stops its
polling and push processing and removes the entry's configuration. If manually
installed, remove its `custom_components/amazon_smart_devices` directory after
removing the entry, or use the package manager's removal function. Restart HA.
Removing HA's integration does not deregister the physical device from Alexa.
If retiring the test account/session, review Amazon's account/device security
settings and revoke obsolete authorizations as appropriate. Existing backups
can still contain sensitive authentication data.

## Thermostat

- **Modes:** Heat, Cool, Auto and Off. In Auto there are two setpoints: a low
  (heat) and a high (cool). Auto is shown as "Auto" but is HA's Heat/Cool mode
  underneath, because that is the mode HA's UI draws two setpoints for.
- **Temperature:** target setpoint with the limits the thermostat reports
  (heating and cooling ranges differ).
- **Fan:** On, Auto and Circulate.
- **Action:** heating, cooling, idle or off, from the equipment stages.
- **Remembered setpoints:** Alexa has a single target shared by Heat and Cool.
  The integration remembers the value each mode last had and puts it back when
  you switch modes, so changing Heat to 72 does not change what Cool returns
  to. The values survive HA restarts.

### Not supported

- **Vacation mode:** Amazon's API does not expose it. Build it as an HA scene
  or automation (for example heat 80, cool 65).
- **Schedules:** use HA automations rather than Alexa's thermostat schedules.

## Development

```
# Separate development environment only. The adjacent library checkout must
# be at commit 51028f239de0cf261d4b33e8ebf212fc9e9ef5f1.
uv venv --python 3.14.10
uv pip install --python .venv/bin/python -r requirements_test.txt ../aioamazondevices
uv pip check --python .venv/bin/python
.venv/bin/python -m coverage run --branch --source=custom_components/amazon_smart_devices -m pytest --disable-socket --allow-unix-socket
.venv/bin/python -m coverage report --fail-under=100
.venv/bin/python -m mypy --config-file pyproject.toml --no-incremental
.venv/bin/ruff check . && .venv/bin/ruff format --check .
```

Diagnostics use a limited schema rather than exporting raw Alexa responses.
Review any diagnostic data before sharing. Password references are cleared after
credential submission where supported; Python does not guarantee memory erasure.
Tokens, cookies and device keys remain sensitive in HA config entries/backups.

The local discovery CLI (`.venv/bin/python scripts/discover.py`) prompts for
credentials without echo and reports aggregate counts only. No raw export or
persistent token cache is created. Existing `out/login-data.json` files from
older versions remain sensitive; remove them locally if no longer needed.

CI requires the repository variable `HARDENED_LIBRARY_REPOSITORY` to name an
accessible repository containing the reviewed commit. It never substitutes the
public same-version library. Hosted CI cannot pass until that commit is available.
Automatic release is disabled unless `HARDENED_RELEASE_READY` is explicitly set
to `true` after a distributable dependency and live compatibility are verified.

See [QUALITY_SCALE.md](QUALITY_SCALE.md) for the internal quality assessment and outstanding evidence.

## Disclaimer

This is unofficial and not affiliated with Amazon. It relies on Alexa's
private web API, which Amazon can change at any time.

## Releases and contributing

Releases are automatic. Pull requests are squash-merged and the PR title must
be a [conventional commit](https://www.conventionalcommits.org/) (`feat:`,
`fix:`, `chore:` ...); a check enforces it. After the checks pass on `main`, a
workflow picks the next version from those titles (`feat` = minor, `fix` or
`perf` = patch, `!` or `BREAKING CHANGE` = major, anything else = no release),
tags it and publishes a GitHub release. The version is written into
`manifest.json` inside the release zip only, so the one in the repo is a
placeholder.
