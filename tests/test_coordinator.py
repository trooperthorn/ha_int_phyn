"""Tests for the coordinator's update cycle: error handling and concurrency.

Requires the Home Assistant test harness and aiophyn; skipped otherwise.
"""
import asyncio
import logging
import ssl
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("pytest_homeassistant")
pytest.importorskip("aiophyn")

sys.path.insert(0, str(Path(__file__).parent.parent))

from aiohttp import (  # noqa: E402
    ClientConnectorCertificateError,
    ClientConnectorError,
    ClientConnectorSSLError,
    ClientOSError,
    ClientResponseError,
    ServerDisconnectedError,
)
from aiophyn.errors import AuthenticationError, RequestError  # noqa: E402
from botocore.exceptions import ClientError, EndpointConnectionError  # noqa: E402
from botocore.exceptions import SSLError as BotocoreSSLError  # noqa: E402
from homeassistant.exceptions import ConfigEntryAuthFailed  # noqa: E402
from homeassistant.helpers.update_coordinator import (  # noqa: E402
    UpdateFailed,
    UpdateFailedUnreachable,
)
from pytest_homeassistant.common import MockConfigEntry  # noqa: E402

from custom_components.phyn.const import DOMAIN  # noqa: E402
from custom_components.phyn.update_coordinator import (  # noqa: E402
    MQTT_DOWN_RECONNECT_THRESHOLD,
    MQTT_DOWN_RELOAD_THRESHOLD,
    STATE_FETCH_FAILURE_THRESHOLD,
    PhynDataUpdateCoordinator,
)


def make_api() -> MagicMock:
    api = MagicMock()
    api.username = "user@example.com"
    api.alert.get_active_summary = AsyncMock(return_value={})
    api.alert.get_latest = AsyncMock(return_value=[])
    api.mqtt.is_connected.return_value = True
    api.mqtt.pending_acks = {}
    return api


def make_fake_device(device_id: str, home_id: str = "home1", **update_kwargs) -> MagicMock:
    device = MagicMock()
    device.id = device_id
    device.home_id = home_id
    device.ALERT_EVENT_TYPES = ["leak"]
    device.async_update_data = AsyncMock(**update_kwargs)
    return device


def make_coordinator(hass, *devices) -> PhynDataUpdateCoordinator:
    entry = MockConfigEntry(domain=DOMAIN, data={}, options={})
    entry.add_to_hass(hass)
    coordinator = PhynDataUpdateCoordinator(hass, make_api(), entry)
    coordinator._devices.extend(devices)
    return coordinator


async def test_transient_request_error_tolerated_until_threshold(hass):
    """A device RequestError only surfaces after the configured threshold."""
    device = make_fake_device("aa", side_effect=RequestError("boom"))
    coordinator = make_coordinator(hass, device)

    for _ in range(STATE_FETCH_FAILURE_THRESHOLD - 1):
        await coordinator._async_update_data()
    with pytest.raises(UpdateFailed):
        await coordinator._async_update_data()


async def test_success_resets_failure_count(hass):
    device = make_fake_device("aa", side_effect=[RequestError("boom"), None, RequestError("boom")])
    coordinator = make_coordinator(hass, device)

    await coordinator._async_update_data()
    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 0
    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 1


async def test_timeout_counts_as_transient(hass):
    device = make_fake_device("aa", side_effect=TimeoutError())
    coordinator = make_coordinator(hass, device)

    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 1


async def test_failing_device_does_not_block_others(hass):
    bad = make_fake_device("aa", side_effect=RequestError("boom"))
    good = make_fake_device("bb")
    coordinator = make_coordinator(hass, bad, good)

    await coordinator._async_update_data()
    good.async_update_data.assert_awaited_once()


async def test_devices_update_concurrently(hass):
    """Both devices must be in flight at once (sequential would deadlock)."""
    both = asyncio.Event()
    count = 0

    async def update() -> None:
        nonlocal count
        count += 1
        if count == 2:
            both.set()
        await asyncio.wait_for(both.wait(), timeout=1)

    first = make_fake_device("aa", side_effect=update)
    second = make_fake_device("bb", side_effect=update)
    coordinator = make_coordinator(hass, first, second)

    await coordinator._async_update_data()
    assert coordinator._state_fetch_failures == 0


def login_rejected() -> AuthenticationError:
    """Return what aiophyn raises when the sign-in service rejects the login."""
    error = AuthenticationError("Unable to authenticate with Phyn")
    error.__cause__ = ClientError(
        {"Error": {"Code": "NotAuthorizedException"}}, "RespondToAuthChallenge"
    )
    return error


def request_refused() -> AuthenticationError:
    """Return what aiophyn raises when a request is refused after a fresh login."""
    error = AuthenticationError("Unauthorized requesting https://api.example.invalid/")
    error.__cause__ = ClientResponseError(MagicMock(), (), status=403)
    return error


async def test_rejected_login_on_device_triggers_reauth(hass):
    device = make_fake_device("aa", side_effect=login_rejected())
    coordinator = make_coordinator(hass, device)

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


async def test_rejected_login_on_alerts_triggers_reauth(hass):
    coordinator = make_coordinator(hass, make_fake_device("aa"))
    coordinator.api_client.alert.get_active_summary.side_effect = login_rejected()

    with pytest.raises(ConfigEntryAuthFailed):
        await coordinator._async_update_data()


@pytest.mark.parametrize("source", ["device", "alerts"])
async def test_refused_request_keeps_polling_without_reauth(hass, source):
    """A refused request with a good login fails like an outage and recovers.

    The coordinator stops polling for good on ConfigEntryAuthFailed, so one
    refusal used to freeze every cloud sensor until someone signed in again.
    """
    device = make_fake_device("aa")
    coordinator = make_coordinator(hass, device)
    unsubscribe = coordinator.async_add_listener(lambda: None)
    call = (
        device.async_update_data
        if source == "device"
        else coordinator.api_client.alert.get_active_summary
    )

    call.side_effect = request_refused()
    for _ in range(STATE_FETCH_FAILURE_THRESHOLD - 1):
        await coordinator.async_refresh()
        assert coordinator.last_update_success is True
    await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert coordinator._unsub_refresh is not None  # still polling
    assert not hass.config_entries.flow.async_progress()

    call.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True
    unsubscribe()


async def test_alert_fetch_failure_keeps_previous_alerts(hass):
    coordinator = make_coordinator(hass, make_fake_device("aa"))
    coordinator._alert_latest_by_home["home1"] = [{"id": "old"}]
    coordinator.api_client.alert.get_latest.side_effect = RequestError("boom")

    await coordinator._async_update_data()
    assert coordinator._alert_latest_by_home["home1"] == [{"id": "old"}]


async def test_alert_types_are_unioned_per_home(hass):
    first = make_fake_device("aa", home_id="h1")
    second = make_fake_device("bb", home_id="h1")
    second.ALERT_EVENT_TYPES = ["battery", "leak"]
    other = make_fake_device("cc", home_id="h2")
    other.ALERT_EVENT_TYPES = []
    coordinator = make_coordinator(hass, first, second, other)

    await coordinator._async_update_data()
    get_latest = coordinator.api_client.alert.get_latest
    get_latest.assert_awaited_once()
    assert get_latest.await_args.args[1] == "h1"
    assert get_latest.await_args.kwargs["alert_type"] == ["battery", "leak"]


# --- unreachable versus answered failures (core 2026.12) --------------------

CONNECTION_KEY = MagicMock(host="api.example.invalid", port=443, ssl=True)
CERT_VERIFY_ERROR = ssl.SSLCertVerificationError(
    1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"
)


def wrapped(cause: BaseException) -> RequestError:
    """Return what aiophyn raises when the aiohttp request fails with ``cause``."""
    error = RequestError("There was an error while requesting https://api.example.invalid/")
    error.__cause__ = cause
    return error


def tls_dropped_after_handshake() -> ClientOSError:
    """aiohttp's error for a TLS failure after the handshake: a dropped connection."""
    error = ClientOSError(1, "[SSL: BAD_RECORD_MAC] bad record mac")
    error.__cause__ = ssl.SSLError(1, "[SSL: BAD_RECORD_MAC] bad record mac")
    return error


UNREACHABLE = {
    "connect": wrapped(ClientConnectorError(CONNECTION_KEY, OSError(111, "Connection refused"))),
    "disconnected": wrapped(ServerDisconnectedError()),
    "tls-dropped-after-handshake": wrapped(tls_dropped_after_handshake()),
    "timeout": TimeoutError(),
    # aiophyn 2026.11.1 wraps sign-in transport failures and its own
    # sign-in timeout in RequestError.
    "token-refresh-no-connection": wrapped(
        EndpointConnectionError(endpoint_url="https://cognito.example.invalid/")
    ),
    "token-refresh-timeout": wrapped(TimeoutError()),
    "token-refresh-unwrapped": EndpointConnectionError(
        endpoint_url="https://cognito.example.invalid/"
    ),
}

ANSWERED = {
    "http-500": wrapped(ClientResponseError(MagicMock(), (), status=500)),
    "certificate": wrapped(ClientConnectorCertificateError(CONNECTION_KEY, CERT_VERIFY_ERROR)),
    "tls-handshake": wrapped(
        ClientConnectorSSLError(CONNECTION_KEY, ssl.SSLError(1, "[SSL] handshake failure"))
    ),
    "no-cause": RequestError("boom"),
    "token-refresh-tls": wrapped(
        BotocoreSSLError(endpoint_url="https://cognito.example.invalid/", error="bad cert")
    ),
}


async def refresh_until_failed(coordinator: PhynDataUpdateCoordinator) -> None:
    """Refresh until the failure threshold makes the coordinator fail."""
    for _ in range(STATE_FETCH_FAILURE_THRESHOLD):
        await coordinator.async_refresh()
    assert coordinator.last_update_success is False


def failure_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the records core's coordinator logs for a failed refresh."""
    return [
        record
        for record in caplog.records
        if "is unavailable" in record.getMessage() or "Error fetching" in record.getMessage()
    ]


@pytest.mark.parametrize("error", UNREACHABLE.values(), ids=UNREACHABLE.keys())
async def test_unreachable_cloud_raises_update_failed_unreachable(
    hass, caplog: pytest.LogCaptureFixture, error: Exception
):
    """No answer from the Phyn cloud is logged once at info level."""
    coordinator = make_coordinator(hass, make_fake_device("aa", side_effect=error))
    caplog.set_level(logging.INFO)

    await refresh_until_failed(coordinator)

    assert isinstance(coordinator.last_exception, UpdateFailedUnreachable)
    assert [record.levelno for record in failure_records(caplog)] == [logging.INFO]


@pytest.mark.parametrize("error", ANSWERED.values(), ids=ANSWERED.keys())
async def test_answered_failure_stays_update_failed(
    hass, caplog: pytest.LogCaptureFixture, error: Exception
):
    """An HTTP error status or a TLS failure means the cloud answered: an error."""
    coordinator = make_coordinator(hass, make_fake_device("aa", side_effect=error))
    caplog.set_level(logging.INFO)

    await refresh_until_failed(coordinator)

    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert not isinstance(coordinator.last_exception, UpdateFailedUnreachable)
    assert [record.levelno for record in failure_records(caplog)] == [logging.ERROR]


async def test_certificate_failure_logs_at_error(hass, caplog: pytest.LogCaptureFixture):
    """A certificate the client cannot verify stays visible at error level."""
    coordinator = make_coordinator(
        hass, make_fake_device("aa", side_effect=ANSWERED["certificate"])
    )
    caplog.set_level(logging.INFO)

    await refresh_until_failed(coordinator)

    [record] = failure_records(caplog)
    assert record.levelno == logging.ERROR
    assert record.getMessage().startswith("Error fetching")
    assert coordinator.last_exception.__cause__ is ANSWERED["certificate"]
    assert isinstance(
        coordinator.last_exception.__cause__.__cause__, ClientConnectorCertificateError
    )


@pytest.mark.parametrize("order", ["answered-first", "unreachable-first"])
async def test_answered_failure_wins_over_unreachable(hass, order: str):
    """When devices fail differently, the failure where the cloud answered is reported."""
    answered = make_fake_device("aa", side_effect=ANSWERED["http-500"])
    unreachable = make_fake_device("bb", side_effect=UNREACHABLE["disconnected"])
    devices = (answered, unreachable) if order == "answered-first" else (unreachable, answered)
    coordinator = make_coordinator(hass, *devices)

    for _ in range(STATE_FETCH_FAILURE_THRESHOLD - 1):
        await coordinator._async_update_data()
    with pytest.raises(UpdateFailed) as excinfo:
        await coordinator._async_update_data()
    assert not isinstance(excinfo.value, UpdateFailedUnreachable)
    assert excinfo.value.__cause__ is ANSWERED["http-500"]


async def test_token_refresh_tls_failure_is_not_converted(hass):
    """A botocore TLS failure is not an unreachable cloud; it still propagates."""
    error = BotocoreSSLError(endpoint_url="https://cognito.example.invalid/", error="bad cert")
    coordinator = make_coordinator(hass, make_fake_device("aa", side_effect=error))

    with pytest.raises(BotocoreSSLError):
        await coordinator._async_update_data()


# --- MQTT down watchdog -----------------------------------------------------


def make_mqtt_down_coordinator(hass) -> PhynDataUpdateCoordinator:
    coordinator = make_coordinator(hass, make_fake_device("aa"))
    coordinator._push_topics.add("prd/app_subscriptions/aa")
    coordinator.api_client.mqtt.is_connected.return_value = False
    return coordinator


async def test_mqtt_down_reconnects_in_place_before_reloading(hass, monkeypatch):
    """The cheap in-place reconnect fires once, well before the reload tier."""
    coordinator = make_mqtt_down_coordinator(hass)
    reload = AsyncMock()
    monkeypatch.setattr(hass.config_entries, "async_reload", reload)
    ensure_connected = coordinator.api_client.mqtt.ensure_connected

    for _ in range(MQTT_DOWN_RECONNECT_THRESHOLD - 1):
        await coordinator._async_update_data()
    ensure_connected.assert_not_called()

    await coordinator._async_update_data()
    ensure_connected.assert_called_once_with()

    for _ in range(MQTT_DOWN_RELOAD_THRESHOLD - MQTT_DOWN_RECONNECT_THRESHOLD - 1):
        await coordinator._async_update_data()
    ensure_connected.assert_called_once_with()
    reload.assert_not_called()

    await coordinator._async_update_data()
    await hass.async_block_till_done()
    reload.assert_awaited_once_with(coordinator.config_entry.entry_id)


async def test_mqtt_reconnect_request_error_is_contained(hass):
    """A failing reconnect request is logged and the poll still succeeds."""
    coordinator = make_mqtt_down_coordinator(hass)
    coordinator.api_client.mqtt.ensure_connected.side_effect = RuntimeError("no loop")

    for _ in range(MQTT_DOWN_RECONNECT_THRESHOLD):
        await coordinator._async_update_data()

    coordinator.api_client.mqtt.ensure_connected.assert_called_once_with()


async def test_mqtt_reconnected_resets_down_cycles(hass):
    """Once MQTT is back, the count starts over."""
    coordinator = make_mqtt_down_coordinator(hass)
    await coordinator._async_update_data()
    coordinator.api_client.mqtt.is_connected.return_value = True
    await coordinator._async_update_data()
    coordinator.api_client.mqtt.is_connected.return_value = False
    await coordinator._async_update_data()

    coordinator.api_client.mqtt.ensure_connected.assert_not_called()
