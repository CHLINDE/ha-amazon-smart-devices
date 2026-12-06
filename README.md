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
- It uses the same authenticated session as the core `alexa_devices`
  integration (the [`aioamazondevices`](https://pypi.org/project/aioamazondevices/)
  library) and talks to Alexa's Smart Home GraphQL API, the one the Alexa web
  app uses.
- Beta 2 experimentally uses HTTP/2 push invalidations to trigger validated
  cloud state refreshes. The 60-second polling fallback remains enabled.
  Updates may still lag because of Amazon caching or request coalescing.
- Commands update HA immediately and are corrected by the next poll.

## Install

**Development security branch: not ready for HACS or production installation.**
The reviewed beta library has the distinct local version `18.0.4+chlinde.beta2`.
Use the matching GitHub wheel and integration release ZIP for isolated testing.
The integration refuses to authenticate unless the reviewed source matches.
Do not replace Home Assistant's shared library in a production installation.

1. Copy `custom_components/amazon_smart_devices` into your HA
   `config/custom_components/` folder (or add this repository to HACS as a
   custom repository).
2. Restart Home Assistant.
3. Settings > Devices & services > Add integration > **Amazon Smart Devices**.
4. Sign in with your Amazon account and enter the one-time code.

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
# be at commit 369b1d855fe27f8f40bca72d7aecb5d1ec0704b0.
uv venv --python 3.14.10
uv pip install --python .venv/bin/python -r requirements_test.txt ../aioamazondevices
uv pip check --python .venv/bin/python
.venv/bin/python -m pytest --disable-socket --allow-unix-socket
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
