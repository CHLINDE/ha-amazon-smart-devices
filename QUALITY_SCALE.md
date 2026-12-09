# Integration quality assessment (internal)

This custom integration uses Home Assistant's Integration Quality Scale as a
review checklist, not as a claim of an officially awarded tier. The previous
beta audit recorded 54 rules; this assessment uses those rule identifiers.
See https://developers.home-assistant.io/docs/core/integration-quality-scale/
for the upstream standard. Final hosted CI and upstream review are pending.

## Evidence available before this change set

- Beta 3 library commit `51028f239de0cf261d4b33e8ebf212fc9e9ef5f1`:
  1,188 tests, 100% measured statement and branch coverage, mypy and Ruff pass.
- Beta 3 integration tree `f87f914e88c36d2bff2c9212513b77dc8a2bef25`:
  665 tests against the verified beta 3 wheel, 100% measured statements and
  branches, eight type-checking exclusions, strict mypy and Ruff pass.
- The 30 library Python source hashes match the committed source and wheel.
- Final regression for subsequent changes is required before release.

## Rule checklist

Reviewed means the existing implementation or previous audit supplies evidence,
not official approval. Candidate exceptions need upstream confirmation. Pending
items must not be reported as completed.

| Tier | Rule IDs | Assessment |
| --- | --- | --- |
| Bronze | appropriate-polling, common-modules, entity-event-setup, entity-unique-id, has-entity-name, runtime-data, test-before-configure, test-before-setup, unique-config-entry | Reviewed in code/tests |
| Bronze | config-flow, config-flow-test-coverage | Full measured flow coverage; user-facing texts updated; recovery/unique-ID paths still need final audit |
| Bronze | docs-high-level-description, docs-installation-instructions, docs-removal-instructions | README updated; final release instructions depend on published matching packages |
| Bronze | action-setup, docs-actions, docs-conditions, docs-triggers | Candidate exceptions: no custom actions, conditions or triggers; native HA actions remain supported |
| Bronze | brands | Pending: official or custom-integration branding verification |
| Bronze | dependency-transparency | Pending: reviewed dependency is a local beta; upstream distribution and hosted CI not yet available |
| Silver | action-exceptions, config-entry-unloading, entity-unavailable, integration-owner, parallel-updates, reauthentication-flow | Reviewed; invalid thermostat command now uses a validation error |
| Silver | log-when-unavailable, test-coverage | Tested on beta 3; permanent CI coverage gate added, hosted run pending |
| Silver | docs-installation-parameters | README and field descriptions updated |
| Silver | docs-configuration-parameters | Candidate exception: no configurable options beyond credentials |
| Gold | devices, diagnostics, dynamic-devices, entity-device-class, stale-devices | Existing code and tests reviewed; final practical verification remains appropriate |
| Gold | docs-data-update, docs-examples, docs-known-limitations, docs-supported-devices, docs-supported-functions, docs-troubleshooting, docs-use-cases | README updated; compatibility limited to recognized devices |
| Gold | exception-translations | Setup, config-flow and stale-entry messages translated; legacy fixed English exception placeholders remain |
| Gold | discovery, discovery-update-info, entity-category, entity-disabled-by-default, entity-translations, icon-translations, reconfiguration-flow | Candidate exceptions: account-based integration, primary entities only, standard icons, no separate options |
| Gold | repair-issues | Pending decision: library mismatch is now a translated setup/form error, no standalone repair flow; no repair for transient outages |
| Platinum | async-dependency, strict-typing | Async library, strict mypy passed on beta 3; final checks pending |
| Platinum | inject-websession | Blocked for HTTP/2: tested HA 2026.12 helper replaces direct aclose and auto_cleanup=False does not register cleanup. Keep owned isolated HTTPX client; do not bypass HA wrappers or use shared cookies. Aiohttp session is already injected. |

## Release gates and limitations

Do not disable the reviewed-library identity guard or install a substitute
library to obtain a passing quality check. Keep cloud_polling while the optional
push fallback is in place unless a separate manifest review supports a change.
Do not enable automatic releases until a distributable dependency is verified.
Token refresh logs contain static messages only; live refresh, persistence and
server-side refresh-token rotation are distinct evidence items. Remaining
malformed directives must be investigated without exporting raw cloud payloads.
A separate Core security report is not evidence of an Amazon library leak.
