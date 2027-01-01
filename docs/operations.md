# Operations

Runtime behavior of the coordinator and troubleshooting notes.

## Alert polling and initial-fetch seeding

`PhynDataUpdateCoordinator._async_update_data` fetches the latest alerts per
home on every poll (`custom_components/phyn/update_coordinator.py`). The
fetch limit differs between the first poll and subsequent polls:

- First poll: limit 50. This seeds `_seen_alert_ids` with existing alert
  history so that alerts that already existed before Home Assistant started
  are never replayed as new events on the Alert event entity.
- Subsequent polls: limit 20. Any alert created in the last poll interval
  (60 seconds) will be at the top of the most-recent list, so a small limit
  is sufficient once the seed is in place.

## Update cycle and transient errors

Each poll fetches the alert summary and every home's latest alerts
concurrently, then updates all devices concurrently, each within
`DEVICE_UPDATE_TIMEOUT` (20 seconds). Devices raise aiophyn errors as they
are; the coordinator is the one place that classifies them:

- A login the sign-in service rejected (`is_login_rejected`) starts the
  reauth flow. Core stops polling at that point until someone signs in again.
- Any other `AuthenticationError` is transient. aiophyn raises it when the
  API refuses a request (401/403) twice with a login it renewed in between,
  and when the sign-in service answers with something like throttling. The
  login is good, so a prompt could not help, and stopping polling would freeze
  every cloud sensor over one refusal. Setup retries on it too.
- `RequestError` and timeouts are transient. Devices that succeeded keep
  their fresh state, and `UpdateFailed` is raised only after
  `STATE_FETCH_FAILURE_THRESHOLD` (3) failed polls in a row.
- Token refresh failures that never reached the sign-in service (no
  connection, a dropped connection, or a timeout) are transient too. Since
  aiophyn 2026.11.1 they arrive as `RequestError` wrapping the botocore
  error, or wrapping a `TimeoutError` when a sign-in call passes aiophyn's
  30-second bound.
- Anything else is re-raised as unexpected.

When the threshold is reached and the Phyn cloud gave no answer (a timeout,
or a connection that could not be made or was dropped), the coordinator
raises `UpdateFailedUnreachable` (core 2026.12), which core logs once at info
level. An HTTP error status, an unusable reply, or a TLS failure (certificate
verification included) means the cloud answered, so it stays `UpdateFailed`
and is logged at error level. aiophyn wraps aiohttp and botocore errors in
`RequestError`, so the coordinator checks that wrapper's direct cause: a
timeout, an aiohttp `ClientConnectionError` other than `ClientSSLError`, or a
botocore `ConnectionError` or `HTTPClientError` other than its `SSLError` is
no answer. A TLS error
after the handshake arrives as a `ClientOSError` and counts as a dropped
connection. When devices fail differently in one poll, a failure where the
cloud answered is reported over one where it did not.

Before this, devices converted `RequestError` to `UpdateFailed` themselves,
so the threshold never applied and one cloud error made every entity
unavailable. A failing device also stopped the devices after it from
updating.

Slow-moving data is refreshed on wall-clock cadences, so they hold at any
polling interval: auto shutoff and preferences every
`SETTINGS_REFRESH_INTERVAL` (5 minutes; this integration writes them
optimistically, so the refresh only picks up changes made in the Phyn app),
leak (health) tests every `HEALTH_TEST_REFRESH_INTERVAL` (10 minutes) and
firmware every `FIRMWARE_REFRESH_INTERVAL` (1 hour). A failed fetch is
retried on the next poll.

## REST state freshness

MQTT pushes and local polling stamp `last_updated`, which normally lets the
REST state call be skipped. Only REST carries `fw_version`, `online_status`
and `serial_number`, so on a busy push feed or with local polling those went
stale indefinitely (an installed firmware update kept showing as pending).
REST state is now also fetched whenever the last REST fetch is older than
`CLOUD_STATE_MAX_AGE` (10 minutes).

`online_status` cannot wait that long: a poll that caught the device between
two cloud sessions read it offline, and with pushes flowing that read stuck
for up to `CLOUD_STATE_MAX_AGE`. So while the full fetch is skipped and the
device reads offline, every poll re-reads REST state and takes only
`online_status` from it, since the rest of that payload can be older than the
live push values. The partial read does not reset the max-age clock, and a
failed re-read is logged at debug level and tried again next poll (an
authentication failure still propagates). This lives in the base device, so
every model gets it, though in practice only the Phyn Plus skips the full
fetch.

On a Phyn Plus the REST request runs outside the state lock, so pushes and
local polls no longer wait behind a cloud round trip. If one of them writes
while the request is in flight, its keys (`REALTIME_STATE_KEYS`) are newer
and are kept over the REST payload's.

## Realtime entity writes

Pushes arrive every few seconds while water flows, and local polling runs
every 10 seconds. Instead of rewriting all ~28 entities each time, a Phyn
Plus writes only entities whose `realtime_keys` (the device state keys they
read) actually changed value. A local-polling recovery or failure writes
every entity, because availability changes. The coordinator still writes
every entity on each cloud poll, so a missed dependency is stale for at most
one poll interval.

## Alert de-duplication memory

`_seen_alert_ids` is insertion-ordered and capped at `SEEN_ALERT_IDS_MAX`
(500) per device. IDs still in the alert window (at most 50) are refreshed
every poll, so only IDs that have aged out are evicted and nothing is
replayed.

## MQTT reconnect fallback

The Phyn Plus's realtime state arrives over the cloud MQTT feed. If MQTT
stays disconnected while the REST API remains reachable, the coordinator
counts consecutive down cycles and recovers in two tiers:

1. At `MQTT_DOWN_RECONNECT_THRESHOLD` (2 cycles) it calls aiophyn's
   `ensure_connected()`, which starts a reconnect loop in place unless one is
   already running or the client was disconnected on purpose. This costs a
   fresh connection and re-subscribe, with no entity churn.
2. At `MQTT_DOWN_RELOAD_THRESHOLD` (10 cycles) it reloads the config entry
   to rebuild the MQTT client from scratch as a last resort.

The reload threshold is intentionally high (about 10 minutes at 60-second
poll intervals) because aiophyn's own reconnect loop, and the in-place
reconnect, are expected to recover the connection well before it fires. A
full config entry reload is disruptive (it tears down and rebuilds all
entities), so it is reserved for the case where reconnecting has actually
stalled. The reload resets the cycle count, so a failed reload is followed by
another in-place reconnect before the next reload.

When this path triggers, the coordinator logs the aiophyn MQTT client's
private reconnect state-machine attributes (`connect_task`, `reconnect_evt`,
`disconnect_evt`) for diagnostics, read with `getattr` because they are not
part of aiophyn's public API and may not exist in every version.

## Push subscriptions

aiophyn's `connect()` returns when the socket opens, before the broker's
CONNACK, and paho drops a subscribe sent in that window without an error.
Before 2026.11.1, aiophyn recorded a topic in `mqtt.topics` only when its
SUBACK arrived and re-subscribed only those topics on reconnect (2026.11.1
records it when the subscribe is sent), so an early subscribe was lost
for the life of the client: diagnostics showed `subscribed_topics: 0` and one
pending ack per device, and every push-only sensor (Water Flowing, Total
Water Usage, Last Realtime Update) stayed `unknown`.

`push.py` fixes this without patching aiophyn. Setup waits up to 10 seconds
for the CONNACK, every device topic goes into `mqtt.topics` up front so each
reconnect carries it, and the coordinator resends any wanted topic that is
still only a pending ack after two polls. The MQTT down watchdog now keys on
the wanted topics instead of `mqtt.topics`, which was empty in this failure.

## Offline grace and availability

The Phyn cloud flips a device offline on every Wi-Fi drop. On a weak signal
(the field case was -85 dBm) that is about ten 12-minute outages a day, and
each one took every entity unavailable. `PhynDevice.available` now stays true
until the device has been offline for `OFFLINE_GRACE` (20 minutes), measured
from the `online_status` timestamp. The Online sensor reports the raw state
(`PhynDevice.online`) and the valve goes unavailable immediately, because a
stale valve state is misleading.

When cloud polling is failing or has stopped, entities go unavailable unless
a live feed still carries what they read: each entity's `realtime_keys` is
checked against the device's `live_keys` (MQTT push while connected, local
polling while healthy). Without this a water sensor kept reading dry with
nothing polling it. Three entities are exempt. Online and the PW1 Low Battery
Alert never go unavailable, and the Alert event must accept an alert found by
the recovery poll, which is written before that poll counts as a success.
Automations on leak sensors should therefore accept `unavailable` to `on` as
well as `off` to `on`, as the Water Leak Response blueprint does.

## Current flow rate fallback

Without push data, the flow rate falls back to the REST `flow.mean`, which
summarizes a past window. A mean older than `FLOW_MEAN_MAX_AGE` (10 minutes)
reads as 0 so the sensor does not report hour-old flow as current. The
assumption that no fresh window means no flow is unverified against Phyn
documentation.

## Water sensor battery state

`PhynWaterSensorDevice.battery_state` is `dead`, `low` or `normal`. A PW1 that
is offline or silent longer than the `dead_after_hours` option (default 72)
is dead, since it stops reporting when the battery is too weak to run.
Otherwise the measured level is compared with the `low_battery_threshold`
option (default 10%). The Phyn cloud battery alert is used only when no level
is known, because it stays ongoing after a battery is replaced. The Low
Battery Alert entity never goes unavailable and exposes `battery_state` as
an attribute for the battery blueprints.

## Network MAC connections

Since core 2026.8 a device belongs to one config entry, so a Phyn device and
the UniFi client for the same hardware stay separate devices. Core lists
them as linked devices (`config/device_registry/list_linked_devices`) when
they share a connection, so each Phyn device presents its MAC as a
`CONNECTION_NETWORK_MAC` connection via `PhynDevice.mac_addresses`.

The Phyn device id is the MAC without separators. On a PW1 water sensor it
is the Wi-Fi MAC UniFi sees. On a Phyn Plus the Wi-Fi radio is the device id
plus one (for example id `AABBCC000084`, UniFi client `aa:bb:cc:00:00:85`),
so both addresses are presented. Core merges new connections into the
existing device on the next setup.

DHCP discovery sees only the Wi-Fi MAC, so it cannot match a Phyn Plus by
that address. It asks the device for its id over the local API and matches on
the answer. A device that does not answer or gives no id is dropped without a
card.
