# Decisions

Dated decisions with the alternative rejected and why.

## 2026-12-07: PW1 sensors are not subscribed to cloud push

Since 2026-10-02 (95c3b4c) each PW1 subscribed to
`prd/app_subscriptions/<device id>` so a push could trigger a refresh. On the
live system Phyn's MQTT broker accepts the connection, then closes it about
50 ms after the PW1 subscriptions are sent, every time. aiophyn reconnects at
once, so the client looped about once a second, the Phyn Plus push feed never
arrived (Water Flowing stayed unknown) and the coordinator reloaded the entry
every ten minutes. With only the Phyn Plus topic subscribed (test build, live,
2026-12-07) the session stayed up with no drops or reloads and push values
returned. PW1 state now comes from the REST poll only, which is what upstream
has always done; leak alerts can take up to one poll interval to show.
Rejected: keeping the subscription behind an option, because one PW1 topic
takes down push for every device on the account.

## 2026-12-07: Upstream fixes ported through upstream/main 14ba007

The fork's code has diverged from jordanruthe/homeassistant-phyn, so each
fix was ported by hand rather than cherry-picked.

- Ported 31b88ce: the MQTT client ID reads the instance ID through
  `instance_id.async_get`, because `hass.data["core.uuid"]` can be missing
  at startup.
- Ported cd8aad0: while the full REST fetch is skipped and the device reads
  offline, `online_status` alone is re-read every poll. It lives in the base
  device rather than only the Phyn Plus, so every model shares one path.
- Ported from 10e4409: one bounded, non-raising MQTT teardown for setup
  failure and unload. Skipped its consumption comment, which the fork
  already covers.
- Ported from 10e4409 and 9d08a3d: `aiophyn==2026.11.1`, the newest release
  and the one upstream targets. The pin stays exact. Sign-in transport
  errors now arrive wrapped in `RequestError`, so `_is_unreachable` checks
  the wrapper's cause for botocore errors and timeouts too. aiophyn dropped
  its `pycognito<2023` pin, so the test install no longer needs
  `--no-deps`, and CI reads the aiophyn requirement from `manifest.json`
  (keeping it out of `requirements_test.txt`, where Dependabot would bump
  the test copy alone).
- Ported from 9d08a3d: the in-place MQTT reconnect (`ensure_connected()`)
  after two down cycles, ahead of the reload at ten. The fork had only
  the reload.
- Skipped from 9d08a3d: version, `hacs.json` and CI changes (the fork has
  its own release automation and harness), the `translation_key` change
  (an entity naming change rather than a fix, which needs its own review
  against the fork's `strings.json`), and its test files, which target
  upstream's layout.

Rejected: merging upstream/main, which would conflict throughout the
fork's own `push.py`, `jnap.py` and `devices/` layout.

## 2026-12-07: Manifest categories and connectivity

`categories` is `water.meters_leak_detection`: the Phyn Plus and Phyn Classic
report water use and raise leak alerts (the Phyn Plus also closes its
shutoff valve), and the PW1 is a water sensor. `connectivity` lists every way the integration
reaches the devices, as the connectivity docs ask: `cloud` for the Phyn REST
API and its MQTT push feed, which run on Phyn's cloud, and `network` for the
optional local JNAP access to a Phyn Plus on the LAN, found through the
manifest's DHCP matcher or entered by hand. Rejected: `mqtt`, because the push
feed is Phyn's own cloud broker rather than a broker the user runs (core's
`lg_thinq`, also push over a vendor broker, lists only `cloud`), and `cloud`
alone, which would hide the local path from the Marketplace connectivity
filter.

## 2026-12-07: The HACS action runs without ignored checks

The Marketplace catalog refuses ignored checks (contributors docs,
`marketplace/reference/validation.md`). The integration ships
`brand/icon.png`, the repository has topics, and its license is read through
the GitHub API whichever branch runs the action, so `topics` and the
feature-branch `license` skip are gone. Rejected: keeping them, which the
catalog would not accept.

## 2026-12-07: The README install section is for GitHub only

From Home Assistant 2026.12 the Marketplace leaves out README text between
`<!-- ha-marketplace:exclude-start -->` and
`<!-- ha-marketplace:exclude-end -->`, and on the Marketplace page users
already have an install button. The install section is wrapped in those
markers and now gives the Marketplace path through the `marketplace_repository`
My link. The HACS steps are gone: the floor is 2026.12.0, and Home Assistant
blocks the HACS custom integration from 2026.11. This README is the fork's
own (local access, actions, blueprints, and diagnostics sections that
upstream does not have), so it gets the markers. Rejected: keeping the HACS
steps, which no supported Home Assistant can follow.

## 2026-12-07: Minimum Home Assistant is 2026.12.0, tests run on pytest-homeassistant

The community `pytest-homeassistant-custom-component` harness stopped at
0.13.375, which is built from core 2026.10.4, so it cannot test any later
core. Core now publishes its own harness, `pytest-homeassistant`, from
`packages/pytest-homeassistant` with the same version number as core, and each
release pins `homeassistant` to that version. The suite now runs on
`pytest-homeassistant` 2026.12.0, so core 2026.12.0 is the only version the
tests prove, and `hacs.json` follows it under the 2026-10-08 rule below. The
harness pins `pytest` and `pytest-asyncio` itself, so `requirements_test.txt`
no longer lists them or a separate `homeassistant` pin. It needs Python
3.14.2 or later, and CI fails unless the installed `homeassistant` and
`pytest-homeassistant` equal the pin. Dependabot groups the two packages
because neither can move alone. Rejected: keeping the community harness,
which cannot test current core, and installing both packages, which the
harness README forbids because they supply the same fixtures.

## 2026-10-08: Minimum Home Assistant is 2026.10.0, schemas use probatio

Core 2026.10 types flow, service and websocket schemas as probatio, so the
voluptuous schemas failed mypy (developer blog 2026-09-30, "Probatio is our
validation engine"). The integration now imports `probatio` directly, as core
does; runtime behavior is unchanged because core has validated with probatio
since 2026.9. The suite runs on core 2026.10.0 and `hacs.json` follows the
tested core. Mixing core's probatio markers (`cv.TARGET_SERVICE_FIELDS`) with
voluptuous markers in one service schema also left mypy unable to infer the
dict key type; one library resolves that. Rejected: aliasing `probatio as vol`,
which core's lint config bans.

## 2026-09-04: runtime objects live on `entry.runtime_data`

The client and coordinator moved from `hass.data[DOMAIN]` into a
`PhynRuntimeData` dataclass on the config entry (`PhynConfigEntry`). Platforms,
the options flow, diagnostics, and services read them from the entry, and the
services helper finds the loaded entry through
`hass.config_entries.async_loaded_entries`. Rejected: keeping the module-level
dictionary, which the manifest's claimed platinum quality scale forbids
(`runtime-data` rule) and which could not distinguish entries. The integration
still runs one primary entry per account; redundant entries remove themselves.

## 2026-09-04: the options flow no longer stores the entry itself

`PhynOptionsFlow.__init__` took and stored the config entry; the base class
provides `config_entry`, and explicit storage is the deprecated pattern
(`docs/core/integration/options_flow.md`). Rejected: keeping the private copy.

## 2026-09-04: `aiophyn` is pinned exactly

`aiophyn==2026.6.4` replaces the `>=` floor so installs are reproducible. The
test install still passes `--no-deps` because the library's own `pycognito`
pin conflicts with `hass-nabucasa`; see `docs/operations.md`. (Superseded
2026-12-07: aiophyn 2026.11.1 no longer has that pin.)

## 2026-09-04: percentage units use `UnitOfRatio.PERCENTAGE`

The bare `PERCENTAGE` constant as a unit is deprecated since core 2026.7
(developer blog 2026-06-30).

## 2026-09-04: minimum Home Assistant is 2026.9.0

The suite runs on `pytest-homeassistant-custom-component` 0.13.363, which pins
core 2026.9.0; that is the only version the tests prove. Rejected: keeping the
2026.6.4 floor.

## 2026-09-04: DHCP discovery logs a shortened identifier, not the host

CodeQL flagged two discovery log lines (`py/clear-text-logging-sensitive-data`)
that printed the device MAC and its LAN address. Neither is a secret on its
own, but debug logs are pasted into issues, and a MAC plus address pair
identifies a household device. The lines now log no device identifier at
all (the info line names the account entry instead); the address is still
stored on the entry where the integration needs it. A shortened identifier
was tried first and still flagged, because CodeQL treats anything derived
from the discovery MAC as private data. Rejected: dismissing the alert, because the
log-sharing case is the realistic one.

## 2026-09-04: The platinum quality scale claim is dropped

`manifest.json` carried `quality_scale: platinum` inherited from upstream with
no `quality_scale.yaml` ledger behind it. The claim is removed rather than
backed by a ledger written in a hurry; the rules this fork demonstrably meets
(runtime data, reauth and reconfigure flows, diagnostics, translations) are
listed in `docs/design.md`, and a ledger can be added when the remaining
rules are audited one by one. Rejected: keeping an unverified claim, which
contradicts the house rule of never asserting what has not been checked.

