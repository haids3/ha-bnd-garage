"""Test the B&D Garage hub light entity."""

from unittest.mock import AsyncMock

from bnd_garage_client import ToggleState
from bnd_garage_client.errors import HubUnreachableError
from bnd_garage_client.models import DoorState, HubStatus
import pytest

from homeassistant.const import ATTR_ENTITY_ID, Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from pytest_homeassistant_custom_component.common import MockConfigEntry

from . import setup_integration
from .conftest import TEST_DEVICE_ID

ENTITY_ID = "light.b_d_garage_light"


async def test_light_not_created_when_hub_reports_none(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test no light entity is created if the hub never reports a light action."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED, position=0, rate=0
    )
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])

    assert hass.states.get(ENTITY_ID) is None


@pytest.mark.parametrize(
    ("is_on", "expected_state"),
    [
        pytest.param(True, "on", id="on"),
        pytest.param(False, "off", id="off"),
    ],
)
async def test_light_state_tracks_hub(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    is_on: bool,
    expected_state: str,
) -> None:
    """Test the light's on/off state tracks whichever cmd the hub currently lists."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED,
        position=0,
        rate=0,
        light=ToggleState(command=17 if is_on else 16, is_on=is_on),
    )
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])

    state = hass.states.get(ENTITY_ID)
    assert state is not None
    assert state.state == expected_state


async def test_turn_on_sends_cmd_only_when_currently_off(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test turning on sends the hub's cmd only if the light isn't already on."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED,
        position=0,
        rate=0,
        light=ToggleState(command=16, is_on=False),
    )
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])

    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
    )

    mock_client.send_command.assert_awaited_once_with(TEST_DEVICE_ID, 16)


async def test_turn_on_is_noop_when_already_on(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test turning on does nothing if the light is already reported on."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED,
        position=0,
        rate=0,
        light=ToggleState(command=17, is_on=True),
    )
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])

    await hass.services.async_call(
        "light", "turn_on", {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
    )

    mock_client.send_command.assert_not_awaited()


async def test_turn_off_sends_cmd_only_when_currently_on(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test turning off sends the hub's cmd only if the light isn't already off."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED,
        position=0,
        rate=0,
        light=ToggleState(command=17, is_on=True),
    )
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])

    await hass.services.async_call(
        "light", "turn_off", {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
    )

    mock_client.send_command.assert_awaited_once_with(TEST_DEVICE_ID, 17)


async def test_turn_on_error_surfaces_as_home_assistant_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
) -> None:
    """Test a hub command failure surfaces as HomeAssistantError."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED,
        position=0,
        rate=0,
        light=ToggleState(command=16, is_on=False),
    )
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])
    mock_client.send_command.side_effect = HubUnreachableError("boom")

    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_on", {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )


@pytest.mark.parametrize(
    ("polled", "actual", "service", "command"),
    [
        pytest.param(False, True, "turn_off", 17, id="off"),
        pytest.param(True, False, "turn_on", 16, id="on"),
    ],
)
async def test_light_that_changed_since_the_last_poll_is_still_switched(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    polled: bool,
    actual: bool,
    service: str,
    command: int,
) -> None:
    """Test a request isn't dropped because of what the light was at the last poll."""

    def _status(is_on: bool) -> HubStatus:
        light = ToggleState(command=17 if is_on else 16, is_on=is_on)
        return HubStatus(state=DoorState.CLOSED, position=0, rate=0, light=light)

    mock_client.get_status.return_value = _status(polled)
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])

    mock_client.get_status.return_value = _status(actual)
    await hass.services.async_call(
        "light", service, {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
    )
    mock_client.send_command.assert_awaited_once_with(TEST_DEVICE_ID, command)


@pytest.mark.parametrize(
    "answer",
    [
        pytest.param({"side_effect": HubUnreachableError("boom")}, id="no-answer"),
        pytest.param(
            {"return_value": HubStatus(state=DoorState.CLOSED, position=0, rate=0)},
            id="light-gone",
        ),
    ],
)
async def test_light_request_that_cannot_be_carried_out_is_an_error(
    hass: HomeAssistant,
    mock_config_entry: MockConfigEntry,
    mock_client: AsyncMock,
    answer: dict[str, object],
) -> None:
    """Test a request that did nothing doesn't look like it worked."""
    mock_client.get_status.return_value = HubStatus(
        state=DoorState.CLOSED,
        position=0,
        rate=0,
        light=ToggleState(command=17, is_on=True),
    )
    await setup_integration(hass, mock_config_entry, [Platform.LIGHT])

    mock_client.get_status.configure_mock(**answer)
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "light", "turn_on", {ATTR_ENTITY_ID: ENTITY_ID}, blocking=True
        )
    mock_client.send_command.assert_not_awaited()
