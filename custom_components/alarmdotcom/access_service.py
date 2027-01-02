"""Home Assistant actions for Alarm.com user access management."""

from __future__ import annotations

from collections.abc import Callable, Coroutine
from typing import TYPE_CHECKING, Any

from _pyalarmdotcomajax.access import AccessValidationError
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_admin_service

from .const import DOMAIN
from .schema import vol

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant, ServiceCall, ServiceResponse

SERVICE_SET_TEMPORARY_ACCESS = "set_temporary_access"
SERVICE_GET_TEMPORARY_USER_SCHEDULE = "get_temporary_user_schedule"
SERVICE_GET_USER_ACCESS = "get_user_access"
SERVICE_LIST_USERS = "list_users"
SERVICE_CLEAR_TEMPORARY_ACCESS = "clear_temporary_access"
SERVICE_SET_ACCESS_TYPE = "set_access_type"

_ALL_SERVICES = (
    SERVICE_SET_TEMPORARY_ACCESS,
    SERVICE_GET_TEMPORARY_USER_SCHEDULE,
    SERVICE_GET_USER_ACCESS,
    SERVICE_LIST_USERS,
    SERVICE_CLEAR_TEMPORARY_ACCESS,
    SERVICE_SET_ACCESS_TYPE,
)


def async_register_access_service(hass: HomeAssistant) -> None:
    """Register once, resolving the live account for every invocation."""
    if all(hass.services.has_service(DOMAIN, name) for name in _ALL_SERVICES):
        return

    def selected_api(call: ServiceCall) -> Any:
        """Route explicitly to a loaded account, never the first registered hub."""
        entry = hass.config_entries.async_get_entry(call.data["config_entry_id"])
        if entry is None or entry.domain != DOMAIN or entry.state is not ConfigEntryState.LOADED:
            raise ServiceValidationError("Select a loaded Alarm.com configuration entry.")
        hub = entry.runtime_data.hub
        system_id = call.data["system_id"]
        if not any(system.id == system_id for system in hub.api.systems):
            raise ServiceValidationError("System ID does not belong to the selected Alarm.com account.")
        return hub.api

    async def handle(call: ServiceCall) -> None:
        """Set temporary access dates on the selected account."""
        api = selected_api(call)
        try:
            await api.device_access.set_temporary_access(
                call.data["user_id"], call.data["system_id"], call.data["begin"], call.data["end"],
            )
        except AccessValidationError as err:
            raise ServiceValidationError(str(err)) from None
        except Exception:
            # HTTP/parser exceptions may embed private server content. Do not
            # put their text or traceback into an automation trace or log.
            raise HomeAssistantError(
                "Could not confirm the access update. Check the Alarm.com portal before retrying."
            ) from None

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_TEMPORARY_ACCESS,
        handle,
        schema=vol.Schema({
            vol.Required("config_entry_id"): cv.string,
            vol.Required("system_id"): cv.string,
            vol.Required("user_id"): cv.string,
            vol.Required("begin"): cv.datetime,
            vol.Required("end"): cv.datetime,
        }),
    )

    async def clear_temporary(call: ServiceCall) -> None:
        """Clear the temporary schedule on the selected account."""
        api = selected_api(call)
        try:
            await api.device_access.clear_temporary_access(
                call.data["user_id"], call.data["system_id"],
            )
        except AccessValidationError as err:
            raise ServiceValidationError(str(err)) from None
        except Exception:
            raise HomeAssistantError(
                "Could not confirm the access update. Check the Alarm.com portal before retrying."
            ) from None

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_CLEAR_TEMPORARY_ACCESS,
        clear_temporary,
        schema=vol.Schema({
            vol.Required("config_entry_id"): cv.string,
            vol.Required("system_id"): cv.string,
            vol.Required("user_id"): cv.string,
        }),
    )

    async def set_access_type(call: ServiceCall) -> None:
        """Transition the user to a new access type on the selected account."""
        api = selected_api(call)
        try:
            await api.device_access.set_access_type(
                call.data["user_id"], call.data["system_id"], call.data["access_type"],
                begin=call.data.get("begin"), end=call.data.get("end"),
                weekly_schedule=call.data.get("weekly_schedule"),
            )
        except AccessValidationError as err:
            raise ServiceValidationError(str(err)) from None
        except Exception:
            raise HomeAssistantError(
                "Could not confirm the access update. Check the Alarm.com portal before retrying."
            ) from None

    async_register_admin_service(
        hass,
        DOMAIN,
        SERVICE_SET_ACCESS_TYPE,
        set_access_type,
        schema=vol.Schema({
            vol.Required("config_entry_id"): cv.string,
            vol.Required("system_id"): cv.string,
            vol.Required("user_id"): cv.string,
            vol.Required("access_type"): cv.string,
            vol.Optional("begin"): cv.datetime,
            vol.Optional("end"): cv.datetime,
            vol.Optional("weekly_schedule"): dict,
        }),
    )

    def read_service(
        method_name: str, error_message: str, *, needs_user: bool = True,
    ) -> Callable[[ServiceCall], Coroutine[Any, Any, ServiceResponse]]:
        """Build a read-only response action bound to the selected account."""

        async def read(call: ServiceCall) -> ServiceResponse:
            """Read from the selected live account and return only public fields."""
            api = selected_api(call)
            method = getattr(api.device_access, method_name)
            try:
                if needs_user:
                    result: ServiceResponse = await method(call.data["user_id"], call.data["system_id"])
                else:
                    result = await method(call.data["system_id"])
            except AccessValidationError as err:
                raise ServiceValidationError(str(err)) from None
            except Exception:
                raise HomeAssistantError(error_message) from None
            return result

        return read

    read_schema_fields: dict[Any, Any] = {
        vol.Required("config_entry_id"): cv.string,
        vol.Required("system_id"): cv.string,
        vol.Required("user_id"): cv.string,
    }
    hass.services.async_register(
        DOMAIN, SERVICE_GET_TEMPORARY_USER_SCHEDULE,
        read_service("get_temporary_user_schedule", "Could not read the access schedule from Alarm.com."),
        schema=vol.Schema(read_schema_fields),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_GET_USER_ACCESS,
        read_service("get_user_access", "Could not read the user access from Alarm.com."),
        schema=vol.Schema(read_schema_fields),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, SERVICE_LIST_USERS,
        read_service("list_users", "Could not list the users from Alarm.com.", needs_user=False),
        schema=vol.Schema({
            vol.Required("config_entry_id"): cv.string,
            vol.Required("system_id"): cv.string,
        }),
        supports_response=SupportsResponse.ONLY,
    )
