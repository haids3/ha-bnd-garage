"""Base entity for the B&D Garage integration."""

from collections.abc import Awaitable, Callable

from bnd_garage_client import HubStatus, ToggleState
from bnd_garage_client.errors import (
    AuthenticationError,
    HubCommandError,
    HubUnreachableError,
)

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import BndGarageDataUpdateCoordinator


class BndGarageEntity(CoordinatorEntity[BndGarageDataUpdateCoordinator]):
    """Common base for B&D Garage entities."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: BndGarageDataUpdateCoordinator) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        hub_id = coordinator.config_entry.unique_id
        assert hub_id is not None
        device_key = f"{hub_id}_{coordinator.device_id}"
        self._attr_unique_id = device_key
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, device_key)},
            name=coordinator.data.name or "B&D Garage",
            manufacturer="B&D",
        )

    async def _async_set_toggle(
        self,
        read: Callable[[HubStatus], ToggleState | None],
        want_on: bool,
        send: Callable[[ToggleState], Awaitable[None]],
    ) -> None:
        """Bring one of the hub's toggles to the wanted state.

        The hub only takes whichever command flips a toggle right now, so which
        one to send, if any, depends on its current state. The last poll can be
        10 seconds old and the light changes by itself, so ask again first.
        """
        await self.coordinator.async_refresh()
        if not self.coordinator.last_update_success:
            raise HomeAssistantError("The hub did not answer")
        toggle = read(self.coordinator.data)
        if toggle is None:
            raise HomeAssistantError("The hub no longer reports this feature")
        if toggle.is_on == want_on:
            return
        try:
            await send(toggle)
        except (HubCommandError, AuthenticationError, HubUnreachableError) as err:
            raise HomeAssistantError(str(err)) from err
        await self.coordinator.async_request_refresh()
