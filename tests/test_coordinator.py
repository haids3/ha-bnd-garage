"""Test the B&D Garage coordinator's adaptive poll interval."""

from datetime import timedelta
import time
from unittest.mock import AsyncMock, patch

from bnd_garage_client import ActivityLogEntry
from bnd_garage_client.errors import AuthenticationError, HubUnreachableError
from bnd_garage_client.models import DoorState, HubStatus
from freezegun.api import FrozenDateTimeFactory
import pytest

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.bnd_garage.calibration import CalibrationCurve
from custom_components.bnd_garage.coordinator import (
    MAX_AUTH_FAILURES,
    MIN_AUTH_FAILURE_TIME,
    MOVING_UPDATE_INTERVAL,
    UPDATE_INTERVAL,
)

from . import setup_integration
from .conftest import TEST_DEVICE_ID


@pytest.mark.parametrize(
    ("state", "expected_interval"),
    [
        pytest.param(DoorState.MOVING, MOVING_UPDATE_INTERVAL, id="moving"),
        pytest.param(DoorState.OPEN, UPDATE_INTERVAL, id="open"),
        pytest.param(DoorState.CLOSED, UPDATE_INTERVAL, id="closed"),
        pytest.param(DoorState.PARTIAL, UPDATE_INTERVAL, id="partial"),
    ],
)
async def test_poll_interval_tracks_door_state(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    state: DoorState,
    expected_interval: object,
) -> None:
    """Test the coordinator speeds up while the door is moving and slows back down."""
    mock_client.get_status.return_value = HubStatus(
        state=state, position=50, rate=5 if state == DoorState.MOVING else 0
    )
    await setup_integration(hass, mock_config_entry, [])

    assert mock_config_entry.runtime_data[0].update_interval == expected_interval

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_poll_interval_reverts_after_movement_stops(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test the interval returns to normal once the door stops moving."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=50, rate=5
    )
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    assert coordinator.update_interval == MOVING_UPDATE_INTERVAL

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN, position=100, rate=0
    )
    await coordinator.async_refresh()

    assert coordinator.update_interval == UPDATE_INTERVAL

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_transient_timeout_is_retried_without_going_unavailable(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a single failed poll is retried instead of surfacing immediately."""
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    mock_client.get_status.reset_mock()

    mock_client.get_status.side_effect = [
        HubUnreachableError("timed out calling app/res/devices/fetch"),
        HubStatus(state=DoorState.CLOSED, position=0, rate=0),
    ]
    await coordinator.async_refresh()

    assert coordinator.last_update_success is True
    assert mock_client.get_status.await_count == 2


async def test_repeated_timeout_still_surfaces_as_unavailable(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test the retry doesn't mask a genuinely unreachable hub."""
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    mock_client.get_status.reset_mock()

    mock_client.get_status.side_effect = HubUnreachableError("timed out")
    await coordinator.async_refresh()

    assert coordinator.last_update_success is False
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert mock_client.get_status.await_count == 2


async def test_moving_position_is_estimated_from_elapsed_time(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test position is extrapolated locally from elapsed time and rate."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=100.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=100.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 1  # clamped, elapsed == 0

    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=103.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 30  # 0 + 10%/s * 3s

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_moving_position_picks_up_rate_drift_mid_travel(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a same-direction rate change is picked up within one poll."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=300.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=300.0
    ):
        await coordinator.async_refresh()

    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=302.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 20  # 0 + 10%/s * 2s

    # Same direction, but the hub now reports a slower rate.
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=5
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=304.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 40  # 20 + 10%/s * 2s (still-old rate)

    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=306.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 50  # 40 + 5%/s * 2s (new rate applied)

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_moving_position_reanchors_on_direction_reversal(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a mid-travel direction reversal re-anchors from the current estimate."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=200.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=200.0
    ):
        await coordinator.async_refresh()  # anchors here: elapsed 0, position 1

    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=203.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 30  # 0 + 10%/s * 3s

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=-10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=204.0
    ):
        await coordinator.async_refresh()
    # Re-anchors from the 40 it would have reached by t=204 on the old
    # trajectory, not from the pre-movement position (0).
    assert coordinator.data.position == 40

    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=205.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 30  # 40 - 10%/s * 1s on the new rate

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_moving_position_trusts_hub_when_it_advances_live(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test the coordinator prefers the hub's own live-advancing position."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=700.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    # First poll of a new move: no prior raw position to compare against yet,
    # so the flat-rate estimate is used (clamped to 1).
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=700.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 1

    # Second poll: the hub's raw position actually advanced to 27, not the
    # flat-rate estimate's 20 (0 + 10%/s * 2s) - trust the hub's own value.
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=27, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=702.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 27

    # Third poll: the hub's raw position hasn't changed since the last poll,
    # but it's still a genuine non-extreme value - keep trusting it rather
    # than letting the flat-rate estimate advance past it to 47.
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=27, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=704.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 27

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_moving_position_trusts_hub_intermediate_value_over_curve(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a live intermediate raw position overrides the calibrated curve.

    A percent-open move starting from an extreme (e.g. fully closed) starts
    its segment at the same position an ordinary full open would, so the
    calibrated curve - built from full-range travel and blind to any
    target - would otherwise keep extrapolating toward 100 well past
    wherever the move actually stops. As soon as the hub reports a genuine
    non-extreme position, trust it directly instead of the curve.
    """
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=800.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    coordinator.open_curve = CalibrationCurve(points=((0, 0), (5, 40), (10, 100)))

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=800.0
    ):
        await coordinator.async_refresh()

    # The curve alone would report 76 here (40 + (100-40) * 3/5 past its
    # second point) - the hub's own live value of 55 wins instead.
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=55, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=808.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 55

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.PARTIAL, position=55, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=810.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 55

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_moving_position_uses_calibrated_curve(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a calibrated curve is used instead of the flat-rate estimate."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=400.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    coordinator.open_curve = CalibrationCurve(points=((0, 0), (5, 40), (10, 100)))

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=400.0
    ):
        await coordinator.async_refresh()  # segment starts here, at the extreme

    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=405.0
    ):
        await coordinator.async_refresh()
    # From the curve (5s -> 40), not the flat-rate estimate (0 + 10%/s * 5s = 50).
    assert coordinator.data.position == 40

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_moving_position_ignores_curve_when_not_starting_at_reference(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a movement starting mid-travel falls back to the flat-rate estimate."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.PARTIAL, position=30, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=500.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    coordinator.open_curve = CalibrationCurve(points=((0, 0), (5, 40), (10, 100)))

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=30, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=500.0
    ):
        await coordinator.async_refresh()

    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=503.0
    ):
        await coordinator.async_refresh()
    assert coordinator.data.position == 60  # 30 + 10%/s * 3s, curve not applicable

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_auto_calibrates_from_full_open_movement(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a normal full open passively builds the open curve."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=1000.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    assert coordinator.open_curve is None

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=1000.0
    ):
        await coordinator.async_refresh()

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN, position=100, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=1016.0
    ):
        await coordinator.async_refresh()

    assert coordinator.open_curve is not None
    assert coordinator.open_curve.points[0] == (0.0, 0)
    assert coordinator.open_curve.points[-1] == (16.0, 100)
    assert (
        mock_config_entry.options["devices"][TEST_DEVICE_ID]["open_curve"]
        == coordinator.open_curve.to_json()
    )

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_auto_calibrates_from_full_close_movement(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a normal full close passively builds the close curve."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN, position=100, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=2000.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=100, rate=-10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=2000.0
    ):
        await coordinator.async_refresh()

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=2020.0
    ):
        await coordinator.async_refresh()

    assert coordinator.close_curve is not None
    assert coordinator.close_curve.points[0] == (0.0, 100)
    assert coordinator.close_curve.points[-1] == (20.0, 0)
    assert (
        mock_config_entry.options["devices"][TEST_DEVICE_ID]["close_curve"]
        == coordinator.close_curve.to_json()
    )

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_auto_calibrate_skips_movement_not_starting_at_extreme(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test resuming from a partial position doesn't produce a curve.

    That segment can't represent the full 0-100 range, so a curve built
    from it would never match a real future full-range movement anyway.
    """
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.PARTIAL, position=30, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=3000.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=30, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=3000.0
    ):
        await coordinator.async_refresh()

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN, position=100, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=3010.0
    ):
        await coordinator.async_refresh()

    assert coordinator.open_curve is None
    assert "open_curve" not in mock_config_entry.options.get("devices", {}).get(
        TEST_DEVICE_ID, {}
    )

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_auto_calibrate_skips_movement_stopped_short_of_extreme(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a movement that stops short of the far extreme isn't calibrated.

    E.g. an obstruction safety-stop partway through - that's not a
    representative full-range measurement.
    """
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=4000.0
    ):
        await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=10
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=4000.0
    ):
        await coordinator.async_refresh()

    mock_client.get_status.return_value = HubStatus(
        state=DoorState.PARTIAL, position=60, rate=0
    )
    with patch(
        "custom_components.bnd_garage.coordinator.time.monotonic", return_value=4008.0
    ):
        await coordinator.async_refresh()

    assert coordinator.open_curve is None
    assert "open_curve" not in mock_config_entry.options.get("devices", {}).get(
        TEST_DEVICE_ID, {}
    )

    assert await hass.config_entries.async_unload(mock_config_entry.entry_id)
    await hass.async_block_till_done()


async def test_passing_rejection_does_not_ask_to_pair_again(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a hub that turns polls away for a moment is simply asked again."""
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.side_effect = AuthenticationError("rejected")
    for _ in range(MAX_AUTH_FAILURES):
        await coordinator.async_refresh()
    assert coordinator.last_update_success is False
    assert not hass.config_entries.flow.async_progress()

    freezer.tick(MIN_AUTH_FAILURE_TIME)
    mock_client.get_status.side_effect = None
    await coordinator.async_refresh()
    assert coordinator.last_update_success is True

    # The count starts over once the hub has answered.
    mock_client.get_status.side_effect = AuthenticationError("rejected")
    for _ in range(MAX_AUTH_FAILURES):
        await coordinator.async_refresh()
    assert not hass.config_entries.flow.async_progress()


async def test_lasting_rejection_asks_to_pair_again(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test credentials the hub keeps rejecting do start re-pairing."""
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    mock_client.get_status.side_effect = AuthenticationError("rejected")
    for _ in range(MAX_AUTH_FAILURES):
        await coordinator.async_refresh()
        freezer.tick(MIN_AUTH_FAILURE_TIME / 2)
    await hass.async_block_till_done()

    (flow,) = hass.config_entries.flow.async_progress()
    assert flow["context"]["source"] == SOURCE_REAUTH


def _log(text: str, log_id: int, at: float) -> ActivityLogEntry:
    """Build a hub log entry written at the given Unix time."""
    return ActivityLogEntry(text=text, log_id=log_id, logged_at=int(at * 1000), alert=0)


CLOSED = HubStatus(state=DoorState.CLOSED, position=0, rate=0)


async def test_calibration_uses_the_hubs_own_times(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a door opened by a remote is timed right though noticed 8 seconds late."""
    start = time.time()
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED,
        position=0,
        rate=0,
        activity=_log("Closed by remote", 1, start - 600),
    )
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    freezer.tick(timedelta(seconds=10))
    began = start + 2
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING,
        position=0,
        rate=7,
        activity=_log("Opening by remote", 2, began),
    )
    await coordinator.async_refresh()

    freezer.tick(timedelta(seconds=8))
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN,
        position=100,
        rate=0,
        activity=_log("Open by remote", 3, began + 14.6),
    )
    await coordinator.async_refresh()

    assert coordinator.open_curve is not None
    assert coordinator.open_curve.points[-1] == (14.6, 100)


@pytest.mark.parametrize(
    ("began", "expected"),
    [
        pytest.param(4, 50, id="between-polls"),
        pytest.param(-1, 90, id="hub-clock-a-second-behind"),
        pytest.param(10, 1, id="hub-clock-a-second-ahead"),
    ],
)
async def test_estimate_starts_when_the_hub_says_the_door_did(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    began: int,
    expected: int,
) -> None:
    """Test the position shown doesn't lag by the time it took to notice."""
    start = time.time()
    mock_client.get_status.return_value = CLOSED
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    coordinator.open_curve = CalibrationCurve(points=((0.0, 0), (10.0, 100)))

    freezer.tick(timedelta(seconds=9))
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING,
        position=0,
        rate=7,
        activity=_log("Opening by remote", 2, start + began),
    )
    await coordinator.async_refresh()
    assert coordinator.data.position == expected


@pytest.mark.parametrize("skew", [3600, -3600])
async def test_hub_clock_that_disagrees_is_not_believed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
    skew: int,
) -> None:
    """Test a wrong hub clock can't put the door at the end of its travel."""
    start = time.time()
    mock_client.get_status.return_value = CLOSED
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    coordinator.open_curve = CalibrationCurve(points=((0.0, 0), (10.0, 100)))

    freezer.tick(timedelta(seconds=9))
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING,
        position=0,
        rate=7,
        activity=_log("Opening by remote", 2, start + 4 + skew),
    )
    await coordinator.async_refresh()
    assert coordinator.data.position == 1


async def test_calibration_skipped_when_the_start_was_missed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a hub without a log isn't timed from a movement noticed late."""
    mock_client.get_status.return_value = CLOSED
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]

    freezer.tick(timedelta(seconds=10))
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=0, rate=7
    )
    await coordinator.async_refresh()
    freezer.tick(timedelta(seconds=4))
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN, position=100, rate=0
    )
    await coordinator.async_refresh()

    assert coordinator.open_curve is None


async def test_calibration_skips_a_door_that_reversed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Test a close that backs up isn't learnt as a very quick full open.

    The close estimate reaches 0 before the door does, so the way back up looked
    like a full opening from the floor.
    """
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN, position=100, rate=0
    )
    await setup_integration(hass, mock_config_entry, [])
    coordinator = mock_config_entry.runtime_data[0]
    coordinator.close_curve = CalibrationCurve(points=((0.0, 100), (8.0, 0)))

    closing = HubStatus(state=DoorState.MOVING, position=100, rate=-5)
    mock_client.get_status.return_value = closing
    await coordinator.async_refresh()
    freezer.tick(timedelta(seconds=9))
    await coordinator.async_refresh()

    freezer.tick(timedelta(seconds=1))
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=50, rate=7
    )
    await coordinator.async_refresh()
    freezer.tick(timedelta(seconds=8))
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.OPEN, position=100, rate=0
    )
    await coordinator.async_refresh()

    assert coordinator.open_curve is None


async def test_door_already_closing_at_startup_is_not_shown_as_nearly_closed(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a restart mid-movement starts from where the door set off."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.MOVING, position=100, rate=-5
    )
    await setup_integration(hass, mock_config_entry, [])
    assert mock_config_entry.runtime_data[0].data.position == 99
