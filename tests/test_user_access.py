"""User access discovery, explicit access types, and clearing temporary access."""

import json
from copy import deepcopy
from unittest.mock import AsyncMock, MagicMock

import pytest
from _pyalarmdotcomajax import AlarmBridge
from _pyalarmdotcomajax.access import (
    AccessCollectionDocument,
    AccessDocument,
    AccessValidationError,
    access_type_for,
    build_clear_temporary_payload,
    public_user_access,
)
from homeassistant.auth.const import GROUP_ID_ADMIN, GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from pytest_homeassistant.common import MockConfigEntry

from custom_components.alarmdotcom.access_service import async_register_access_service
from custom_components.alarmdotcom.const import DOMAIN

USER = "900001"
SYSTEM = "900002"
START = "2027-01-05T17:00:00.000Z"
END = "2027-01-10T17:00:00.000Z"


def resource(**attribute_overrides):
    """Synthetic access resource, mirroring test_temporary_access."""
    attributes = {
        "userCode": "private-pin-sentinel", "weeklySchedule": None, "temporarySchedule": None,
        "userType": 23, "isAccessPaused": False, "credentialStatus": 1, "isAllAccessUser": True,
    }
    attributes.update(attribute_overrides)
    return {"id": int(USER), "type": "users/access/device-access", "attributes": attributes,
            "relationships": {
                "user": {"data": {"id": USER, "type": "users/user"}},
                "accessPointCollectionsSummary": {"data": {
                    "id": USER, "type": "users/access/access-point-collections-summary",
                }},
                "systemsWithAccessPlanAccess": {"data": [], "meta": {"count": "0"}},
            }}


def test_access_type_from_both_schedule_fields():
    """At All Times requires both schedules null, never just temporary."""
    assert access_type_for({"temporarySchedule": None, "weeklySchedule": None,
                            "isAllAccessUser": True}) == "at_all_times"
    assert access_type_for({"temporarySchedule": None, "weeklySchedule": None,
                            "isAllAccessUser": False}) == "unknown"
    assert access_type_for({"temporarySchedule": None, "weeklySchedule": None}) == "unknown"
    assert access_type_for({"temporarySchedule": {"beginDateTime": START, "endDateTime": END},
                            "weeklySchedule": None}) == "temporary_access"
    assert access_type_for({"temporarySchedule": None, "weeklySchedule": {"days": [1]}}) == "restricted_schedule"
    with pytest.raises(AccessValidationError, match="both"):
        access_type_for({"temporarySchedule": {"beginDateTime": START, "endDateTime": END},
                         "weeklySchedule": {"days": [1]}})


def test_public_user_access_redacts_credentials_and_schedules():
    """The public view carries no PIN, even hidden inside a schedule."""
    body = resource(
        weeklySchedule={"days": [1, 3], "userCode": "private-pin-sentinel",
                        "window": {"beginTime": "09:00", "secretNote": "not-a-pin"}},
    )
    result = public_user_access(body, USER, name="Pet Sitter")
    assert result["name"] == "Pet Sitter"
    assert result["access_type"] == "restricted_schedule"
    assert result["is_access_paused"] is False
    assert result["credential_status"] == 1
    assert result["weekly_schedule"]["days"] == [1, 3]
    assert "private-pin-sentinel" not in json.dumps(result)


async def test_list_users_reads_collection_and_projects_each_user():
    """Discovery joins users/users names onto deviceAccesses by relationship."""
    user_one = {"id": int(USER), "type": "users/user",
                "attributes": {"firstName": "Pet", "lastName": "Sitter", "useOnlyOneName": False}}
    user_two = {"id": 900003, "type": "users/user",
                "attributes": {"firstName": "Ignored", "lastName": "Cleaner", "useOnlyOneName": True}}
    first = resource()
    second = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    second["id"] = 900003
    second["relationships"]["user"]["data"]["id"] = "900003"
    second["relationships"]["accessPointCollectionsSummary"]["data"]["id"] = "900003"
    bridge = AlarmBridge()
    bridge.request = AsyncMock(side_effect=[
        AccessCollectionDocument.from_dict({"data": [user_one, user_two], "meta": {"totalCount": 2}}),
        AccessCollectionDocument.from_dict({"data": [first, second]}),
    ])
    result = await bridge.device_access.list_users(SYSTEM)
    assert [user["user_id"] for user in result["users"]] == [USER, "900003"]
    assert [user["name"] for user in result["users"]] == ["Pet Sitter", "Cleaner"]
    assert [user["access_type"] for user in result["users"]] == ["at_all_times", "temporary_access"]
    assert "private-pin-sentinel" not in json.dumps(result)
    calls = bridge.request.call_args_list
    assert calls[0].args[1].split("?")[0].endswith("/users/users")
    assert "batchSize=100" in calls[0].args[1]
    assert calls[1].args[1].endswith("/users/access/deviceAccesses")
    assert all(call.kwargs["headers"] == {"context-id": SYSTEM} for call in calls)


async def test_list_users_rejects_unexpected_resource():
    """A non-access item in the access collection fails the whole read."""
    bridge = AlarmBridge()
    bridge.request = AsyncMock(side_effect=[
        AccessCollectionDocument.from_dict({"data": []}),
        AccessCollectionDocument.from_dict({"data": [{"id": 1, "type": "devices/lock"}]}),
    ])
    with pytest.raises(AccessValidationError, match="unexpected"):
        await bridge.device_access.list_users(SYSTEM)


def test_clear_payload_preserves_pin_and_clears_schedule():
    """Clearing temporary access touches only the temporary schedule."""
    body = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    snapshot = deepcopy(body)
    payload = build_clear_temporary_payload(body, USER)
    assert body == snapshot
    assert payload["temporarySchedule"] is None
    assert payload["userCode"] == "private-pin-sentinel"
    assert payload["type"] == "users/access/device-accesses"


async def test_clear_temporary_access_get_put_and_confirm():
    """Clear performs one GET and one PUT and confirms the null schedule."""
    before = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    after = resource()
    bridge = AlarmBridge()
    bridge.request = AsyncMock(side_effect=[
        AccessDocument(data=body) for body in (before, after)
    ])
    await bridge.device_access.clear_temporary_access(USER, SYSTEM)
    assert [call.args[0] for call in bridge.request.call_args_list] == ["get", "put"]
    put = bridge.request.call_args_list[1]
    assert put.kwargs["json"]["temporarySchedule"] is None
    assert put.kwargs["allow_login_repair"] is False


async def test_clear_temporary_access_refuses_weekly_user():
    """A restricted-schedule user is refused before any PUT is sent."""
    bridge = AlarmBridge()
    bridge.request = AsyncMock(
        return_value=AccessDocument(data=resource(weeklySchedule={"days": [1]})),
    )
    with pytest.raises(AccessValidationError):
        await bridge.device_access.clear_temporary_access(USER, SYSTEM)
    assert bridge.request.await_count == 1


async def test_clear_temporary_access_unconfirmed_is_reported():
    """A PUT response still showing a schedule is not a confirmed clear."""
    scheduled = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    bridge = AlarmBridge()
    bridge.request = AsyncMock(side_effect=[
        AccessDocument(data=body) for body in (scheduled, scheduled, scheduled)
    ])
    with pytest.raises(AccessValidationError, match="did not confirm"):
        await bridge.device_access.clear_temporary_access(USER, SYSTEM)
    writes = [call for call in bridge.request.call_args_list if call.args[0] == "put"]
    assert len(writes) == 1


def account(hass):
    """One loaded account with a mock device-access manager."""
    entry = MockConfigEntry(domain=DOMAIN, title="Account", data={})
    entry.add_to_hass(hass)
    entry.mock_state(hass, ConfigEntryState.LOADED)
    entry.runtime_data = MagicMock()
    entry.runtime_data.hub.api.systems = [MagicMock(id=SYSTEM)]
    return entry


async def test_new_read_services_route_to_selected_account(hass):
    """list_users and get_user_access return the selected account's data."""
    entry = account(hass)
    expected_list = {"users": [{"user_id": USER, "access_type": "at_all_times"}]}
    expected_access = {"user_id": USER, "access_type": "temporary_access"}
    entry.runtime_data.hub.api.device_access.list_users = AsyncMock(return_value=expected_list)
    entry.runtime_data.hub.api.device_access.get_user_access = AsyncMock(return_value=expected_access)
    async_register_access_service(hass)
    result = await hass.services.async_call(DOMAIN, "list_users", {
        "config_entry_id": entry.entry_id, "system_id": SYSTEM,
    }, blocking=True, return_response=True)
    assert result == expected_list
    result = await hass.services.async_call(DOMAIN, "get_user_access", {
        "config_entry_id": entry.entry_id, "system_id": SYSTEM, "user_id": USER,
    }, blocking=True, return_response=True)
    assert result == expected_access
    with pytest.raises(ServiceValidationError, match="does not belong"):
        await hass.services.async_call(DOMAIN, "list_users", {
            "config_entry_id": entry.entry_id, "system_id": "900099",
        }, blocking=True, return_response=True)


async def test_clear_service_requires_admin(hass):
    """Clearing access is an admin action, like setting it."""
    entry = account(hass)
    clear = AsyncMock()
    entry.runtime_data.hub.api.device_access.clear_temporary_access = clear
    admin = await hass.auth.async_create_user("Admin", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user("User", group_ids=[GROUP_ID_USER])
    async_register_access_service(hass)
    data = {"config_entry_id": entry.entry_id, "system_id": SYSTEM, "user_id": USER}
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "clear_temporary_access", data, blocking=True, context=Context(user_id=user.id),
        )
    clear.assert_not_awaited()
    await hass.services.async_call(
        DOMAIN, "clear_temporary_access", data, blocking=True, context=Context(user_id=admin.id),
    )
    clear.assert_awaited_once_with(USER, SYSTEM)


from datetime import datetime  # noqa: E402

from _pyalarmdotcomajax.access import validate_weekly_schedule  # noqa: E402

WEEKLY = {"days": [1, 3], "window": {"beginTime": "09:00", "endTime": "17:00"}}


async def _transition(bridge, before, after):
    """Run one transition with a GET/PUT pair returning the given bodies."""
    bridge.request = AsyncMock(side_effect=[
        AccessDocument(data=body) for body in (before, after)
    ])


async def test_transition_to_at_all_times_clears_both_schedules():
    """At All Times is an explicit state: both schedules null after the PUT."""
    bridge = AlarmBridge()
    before = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    after = resource(isAllAccessUser=True)
    await _transition(bridge, before, after)
    await bridge.device_access.set_access_type(USER, SYSTEM, "at_all_times")
    put = bridge.request.call_args_list[1]
    assert put.kwargs["json"]["temporarySchedule"] is None
    assert put.kwargs["json"]["weeklySchedule"] is None
    assert put.kwargs["json"]["userCode"] == "private-pin-sentinel"
    assert put.kwargs["allow_login_repair"] is False


async def test_transition_weekly_to_temporary_clears_weekly():
    """A restricted user can move to temporary; the weekly plan is cleared."""
    bridge = AlarmBridge()
    before = resource(weeklySchedule=WEEKLY)
    after = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    await _transition(bridge, before, after)
    await bridge.device_access.set_access_type(
        USER, SYSTEM, "temporary_access",
        begin=datetime.fromisoformat(START), end=datetime.fromisoformat(END),
    )
    put = bridge.request.call_args_list[1]
    assert put.kwargs["json"]["weeklySchedule"] is None
    assert put.kwargs["json"]["temporarySchedule"] == {"beginDateTime": START, "endDateTime": END}


async def test_transition_to_restricted_sets_weekly_and_clears_temporary():
    """Restricted writes the weekly schedule and removes the temporary one."""
    bridge = AlarmBridge()
    before = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    after = resource(weeklySchedule=WEEKLY)
    await _transition(bridge, before, after)
    await bridge.device_access.set_access_type(
        USER, SYSTEM, "restricted_schedule", weekly_schedule=WEEKLY,
    )
    put = bridge.request.call_args_list[1]
    assert put.kwargs["json"]["weeklySchedule"] == WEEKLY
    assert put.kwargs["json"]["temporarySchedule"] is None


async def test_transition_unconfirmed_is_reported():
    """A PUT that leaves the old schedule in place is not a confirmation."""
    bridge = AlarmBridge()
    before = resource(temporarySchedule={"beginDateTime": START, "endDateTime": END})
    await _transition(bridge, before, before)
    bridge.request = AsyncMock(side_effect=[
        AccessDocument(data=body) for body in (before, before, before)
    ])
    with pytest.raises(AccessValidationError, match="did not confirm"):
        await bridge.device_access.set_access_type(USER, SYSTEM, "at_all_times")
    writes = [call for call in bridge.request.call_args_list if call.args[0] == "put"]
    assert len(writes) == 1


@pytest.mark.parametrize(("access_type", "kwargs"), [
    ("bogus_type", {}),
    ("temporary_access", {}),
    ("restricted_schedule", {}),
    ("restricted_schedule", {"weekly_schedule": {"userCode": "1234"}}),
    ("restricted_schedule", {"weekly_schedule": ["not", "a", "dict"]}),
])
async def test_transition_rejects_invalid_requests(access_type, kwargs):
    """Unknown types and missing or credential-bearing inputs fail early."""
    bridge = AlarmBridge()
    bridge.request = AsyncMock()
    with pytest.raises(AccessValidationError):
        await bridge.device_access.set_access_type(USER, SYSTEM, access_type, **kwargs)
    bridge.request.assert_not_awaited()


def test_weekly_schedule_validation_rejects_credentials_and_non_json():
    """Weekly schedules are opaque schedule data, never credential carriers."""
    assert validate_weekly_schedule(WEEKLY) == WEEKLY
    with pytest.raises(AccessValidationError):
        validate_weekly_schedule({"window": {"pinCode": "1234"}})
    with pytest.raises(AccessValidationError):
        validate_weekly_schedule({"window": {"when": object()}})


async def test_set_access_type_service_requires_admin_and_routes(hass):
    """The transition action is admin-only and reaches the selected account."""
    entry = account(hass)
    setter = AsyncMock()
    entry.runtime_data.hub.api.device_access.set_access_type = setter
    admin = await hass.auth.async_create_user("Admin2", group_ids=[GROUP_ID_ADMIN])
    user = await hass.auth.async_create_user("User2", group_ids=[GROUP_ID_USER])
    async_register_access_service(hass)
    data = {"config_entry_id": entry.entry_id, "system_id": SYSTEM, "user_id": USER,
            "access_type": "restricted_schedule", "weekly_schedule": WEEKLY}
    with pytest.raises(Unauthorized):
        await hass.services.async_call(
            DOMAIN, "set_access_type", data, blocking=True, context=Context(user_id=user.id),
        )
    setter.assert_not_awaited()
    await hass.services.async_call(
        DOMAIN, "set_access_type", data, blocking=True, context=Context(user_id=admin.id),
    )
    setter.assert_awaited_once_with(
        USER, SYSTEM, "restricted_schedule", begin=None, end=None, weekly_schedule=WEEKLY,
    )
