"""Update existing users' temporary access using the portal's captured format."""

from __future__ import annotations

import asyncio
from copy import deepcopy
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from _pyalarmdotcomajax.models.jsonapi import JsonApiBaseElement

if TYPE_CHECKING:
    from _pyalarmdotcomajax import AlarmBridge


class AccessValidationError(ValueError):
    """An access validation failure containing only a fixed, public-safe message."""


@dataclass(repr=False)
class AccessDocument(JsonApiBaseElement):
    """Keep unknown access attributes in memory without exposing credentials in repr."""

    data: dict[str, Any] = field(repr=False)

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        """Preserve portal key spelling, including unknown nested attributes."""
        if "errors" in d or not isinstance(d.get("data"), dict):
            raise AccessValidationError("Expected a single access resource.")
        return d


@dataclass(repr=False)
class AccessCollectionDocument(JsonApiBaseElement):
    """A list of access resources, kept raw in memory and never in a repr."""

    data: list[dict[str, Any]] = field(repr=False, default_factory=list)
    meta: dict[str, Any] = field(repr=False, default_factory=dict)

    @classmethod
    def __pre_deserialize__(cls, d: dict[Any, Any]) -> dict[Any, Any]:
        """Require a JSON:API collection of access resources."""
        if "errors" in d or not isinstance(d.get("data"), list):
            raise AccessValidationError("Expected a list of access resources.")
        return d


_FORBIDDEN_SCHEDULE_KEYS = ("code", "pin", "credential", "token", "secret", "password")


def validate_period(begin: datetime, end: datetime) -> tuple[str, str]:
    """Require explicit time zones and an increasing interval, then serialize UTC."""
    if begin.utcoffset() is None or end.utcoffset() is None:
        raise AccessValidationError("Access dates must include a time zone or UTC offset.")
    if end <= begin:
        raise AccessValidationError("Access end must be after access start.")

    def utc_text(value: datetime) -> str:
        """Serialize one endpoint without relying on the machine time zone."""
        return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    return utc_text(begin), utc_text(end)


def _flatten_access_resource(resource: dict[str, Any], user_id: str, *, allow_weekly: bool) -> dict[str, Any]:
    """Flatten a fresh GET resource into the observed PUT shape, preserving fields."""
    if str(resource.get("id")) != user_id or resource.get("type") != "users/access/device-access":
        raise AccessValidationError("Access response does not match the requested user.")
    attributes = resource.get("attributes")
    relationships = resource.get("relationships")
    if not isinstance(attributes, dict) or not isinstance(relationships, dict):
        raise AccessValidationError("Access response is missing attributes or relationships.")
    if not {"temporarySchedule", "weeklySchedule", "userCode"} <= attributes.keys():
        raise AccessValidationError("Access response is missing required access fields.")
    if not allow_weekly and attributes.get("weeklySchedule") is not None:
        # Replacing a restricted weekly plan has not been captured or tested.
        raise AccessValidationError("Weekly access schedules cannot be replaced by this action.")
    if {"id", "type"} & attributes.keys() or attributes.keys() & relationships.keys():
        raise AccessValidationError("Access response contains conflicting fields.")
    payload = deepcopy(attributes)
    payload.update(id=user_id, type="users/access/device-accesses")
    relationship_types = {
        "user": ("users/user", "users/users"),
        "accessPointCollectionsSummary": (
            "users/access/access-point-collections-summary",
            "users/access/access-point-collections-summaries",
        ),
    }
    if relationships.keys() != {*relationship_types, "systemsWithAccessPlanAccess"}:
        raise AccessValidationError("Access response contains unsupported relationships.")
    for name, (read_type, write_type) in relationship_types.items():
        relation = relationships[name]
        data = relation.get("data") if isinstance(relation, dict) else None
        if not isinstance(data, dict) or str(data.get("id")) != user_id or data.get("type") != read_type:
            raise AccessValidationError("Access relationship does not match the requested user.")
        payload[name] = {"type": write_type, "id": user_id}
    plan = relationships["systemsWithAccessPlanAccess"]
    if not isinstance(plan, dict) or plan.get("data") != []:
        raise AccessValidationError("Access plans are not supported by this action.")
    payload["systemsWithAccessPlanAccess"] = []
    return payload


def build_access_payload(resource: dict[str, Any], user_id: str, begin: str, end: str) -> dict[str, Any]:
    """Build the temporary-access PUT payload, refusing weekly-schedule users."""
    payload = _flatten_access_resource(resource, user_id, allow_weekly=False)
    payload["temporarySchedule"] = {"beginDateTime": begin, "endDateTime": end}
    return payload


def validate_weekly_schedule(value: Any) -> dict[str, Any]:
    """
    Validate a weekly schedule in Alarm.com's own returned shape.

    The schedule is treated as opaque schedule data: it must be an object
    of plain JSON values and must not carry any credential-like keys. Its
    semantics are Alarm.com's; this only guarantees the write cannot
    smuggle a code or secret into the access document.
    """
    if not isinstance(value, dict):
        raise AccessValidationError("Weekly schedule must be an object in Alarm.com's returned format.")

    def check(item: Any) -> Any:
        if isinstance(item, dict):
            cleaned = {}
            for key, val in item.items():
                if any(bad in str(key).lower() for bad in _FORBIDDEN_SCHEDULE_KEYS):
                    raise AccessValidationError("Weekly schedule must not contain credential fields.")
                cleaned[key] = check(val)
            return cleaned
        if isinstance(item, list):
            return [check(val) for val in item]
        if item is None or isinstance(item, (str, int, float, bool)):
            return item
        raise AccessValidationError("Weekly schedule contains an unsupported value.")

    return check(deepcopy(value))


def build_transition_payload(
    resource: dict[str, Any], user_id: str, *,
    temporary_schedule: dict[str, Any] | None, weekly_schedule: dict[str, Any] | None,
) -> dict[str, Any]:
    """
    Build a PUT payload that sets both schedule fields explicitly.

    Used for access-type transitions: whichever schedule the target type
    does not use is cleared to None, so a transition can never leave a
    stale schedule of the other kind behind. Access plans are refused.
    """
    payload = _flatten_access_resource(resource, user_id, allow_weekly=True)
    payload["temporarySchedule"] = deepcopy(temporary_schedule)
    payload["weeklySchedule"] = validate_weekly_schedule(weekly_schedule) if weekly_schedule is not None else None
    return payload


def build_clear_temporary_payload(resource: dict[str, Any], user_id: str) -> dict[str, Any]:
    """
    Build a payload that clears the temporary schedule, preserving all else.

    Reuses the temporary-access builder's strict validation (including its
    refusal of weekly schedules and access plans) with a sentinel period,
    then replaces the schedule with None, which is how the proven payload
    represents a user with no temporary schedule.
    """
    payload = build_access_payload(resource, user_id, "2000-01-01T00:00:00.000Z", "2000-01-02T00:00:00.000Z")
    payload["temporarySchedule"] = None
    return payload


def access_dates_match(resource: dict[str, Any], user_id: str, begin: str, end: str) -> bool:
    """Compare timezone-aware instants, accepting equivalent server formatting."""
    if str(resource.get("id")) != user_id or resource.get("type") != "users/access/device-access":
        return False
    attributes = resource.get("attributes")
    schedule = attributes.get("temporarySchedule") if isinstance(attributes, dict) else None
    if not isinstance(schedule, dict):
        return False
    for key, expected in (("beginDateTime", begin), ("endDateTime", end)):
        actual = schedule.get(key)
        if not isinstance(actual, str):
            return False
        try:
            parsed = datetime.fromisoformat(actual)
            requested = datetime.fromisoformat(expected)
        except ValueError:
            return False
        # Never assign a machine-local zone to an ambiguous server timestamp.
        if parsed.utcoffset() is None or parsed.astimezone(UTC) != requested.astimezone(UTC):
            return False
    return True


def public_access_schedule(resource: dict[str, Any], user_id: str) -> dict[str, Any]:
    """Project an access document onto a strict credential-free response."""
    if str(resource.get("id")) != user_id or resource.get("type") != "users/access/device-access":
        raise AccessValidationError("Access response does not match the requested user.")
    attributes = resource.get("attributes")
    if not isinstance(attributes, dict) or "temporarySchedule" not in attributes:
        raise AccessValidationError("Access response is missing schedule information.")
    schedule = attributes["temporarySchedule"]
    public_schedule = None
    if schedule is not None:
        if not isinstance(schedule, dict):
            raise AccessValidationError("Access response contains an invalid temporary schedule.")
        try:
            begin = datetime.fromisoformat(schedule["beginDateTime"])
            end = datetime.fromisoformat(schedule["endDateTime"])
            start, finish = validate_period(begin, end)
        except (KeyError, TypeError, ValueError):
            raise AccessValidationError("Access response contains an invalid temporary schedule.") from None
        public_schedule = {"begin": start, "end": finish}
    # Preserve the server's numeric status without guessing at undocumented enum
    # meanings. Never return arbitrary attributes, descriptions, or PIN values.
    status = attributes.get("credentialStatus")
    return {
        "temporary_schedule": public_schedule,
        "credential_status": status if type(status) is int else None,
    }


def _public_weekly_schedule(value: Any) -> dict[str, Any] | None:
    """Copy a weekly schedule, recursively dropping any credential-like keys."""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise AccessValidationError("Access response contains an invalid weekly schedule.")

    def clean(item: Any) -> Any:
        if isinstance(item, dict):
            return {
                key: clean(val)
                for key, val in item.items()
                if not any(bad in str(key).lower() for bad in _FORBIDDEN_SCHEDULE_KEYS)
            }
        if isinstance(item, list):
            return [clean(val) for val in item]
        return item if item is None or isinstance(item, (str, int, float, bool)) else None

    return clean(value)


def access_type_for(attributes: dict[str, Any]) -> str:
    """
    Name the access type from both schedule fields, never from one alone.

    A null temporary schedule by itself does not prove unrestricted access;
    at_all_times is reported only when neither schedule is present and the
    resource explicitly flags the user as an all-access user. A user
    carrying both schedules is ambiguous and is refused rather than guessed.
    """
    has_temporary = attributes.get("temporarySchedule") is not None
    has_weekly = attributes.get("weeklySchedule") is not None
    if has_temporary and has_weekly:
        raise AccessValidationError("Access response contains both temporary and weekly schedules.")
    if has_temporary:
        return "temporary_access"
    if has_weekly:
        return "restricted_schedule"
    # With neither schedule, unrestricted access is stated explicitly by the
    # resource's isAllAccessUser flag (the same attribute independent
    # Alarm.com clients read from this resource type). Anything else is
    # reported as unknown rather than inferred.
    return "at_all_times" if attributes.get("isAllAccessUser") is True else "unknown"


def public_user_name(resource: dict[str, Any]) -> str | None:
    """
    Read a display name from a users/user resource.

    Names live on the user resource (firstName/lastName, with lastName alone
    when useOnlyOneName is set), not on the device-access resource.
    """
    attributes = resource.get("attributes") or {}
    first, last = attributes.get("firstName"), attributes.get("lastName")
    if attributes.get("useOnlyOneName") is True:
        return last if isinstance(last, str) and last else None
    parts = [part for part in (first, last) if isinstance(part, str) and part]
    return " ".join(parts) if parts else None


def public_user_access(resource: dict[str, Any], user_id: str, name: str | None = None) -> dict[str, Any]:
    """Project one access resource onto a credential-free user access view."""
    base = public_access_schedule(resource, user_id)
    attributes = resource.get("attributes") or {}
    paused = attributes.get("isAccessPaused")
    return {
        "user_id": user_id,
        "name": name,
        "access_type": access_type_for(attributes),
        "is_access_paused": paused if type(paused) is bool else None,
        "credential_status": base["credential_status"],
        "temporary_schedule": base["temporary_schedule"],
        "weekly_schedule": _public_weekly_schedule(attributes.get("weeklySchedule")),
    }


class DeviceAccessManager:
    """Perform serialized read-modify-write operations without retaining access data."""

    def __init__(self, bridge: AlarmBridge) -> None:
        """Keep only the bridge and lock, never a cached PIN or access document."""
        self._bridge = bridge
        self._lock = asyncio.Lock()

    async def get_temporary_user_schedule(self, user_id: str, system_id: str) -> dict[str, Any]:
        """Read the current schedule without writing or retaining credential data."""
        if not all(value and value.isascii() and value.isdecimal() for value in (user_id, system_id)):
            raise AccessValidationError("User and system IDs must contain decimal digits only.")
        async with self._lock:
            current = await self._bridge.request(
                "get", f"{self._bridge.api_url}users/access/deviceAccesses/{user_id}",
                success_response_class=AccessDocument, headers={"context-id": system_id},
            )
            return public_access_schedule(current.data, user_id)

    async def set_temporary_access(self, user_id: str, system_id: str, begin: datetime, end: datetime) -> None:
        """Update dates for one existing user and require a matching response."""
        if not all(value and value.isascii() and value.isdecimal() for value in (user_id, system_id)):
            raise AccessValidationError("User and system IDs must contain decimal digits only.")
        start, finish = validate_period(begin, end)
        url = f"{self._bridge.api_url}users/access/deviceAccesses/{user_id}"
        async with self._lock:
            # Fetch immediately before writing so PINs and other fields are not
            # sourced from stale cached entity data or supplied by an automation.
            current = await self._bridge.request(
                "get", url, success_response_class=AccessDocument,
                headers={"context-id": system_id},
            )
            payload = build_access_payload(current.data, user_id, start, finish)
            updated = await self._bridge.request(
                "put", url, success_response_class=AccessDocument,
                headers={"context-id": system_id}, json=payload,
                # An expired login must not automatically replay a credential write.
                allow_login_repair=False,
            )
            # A 200 response confirms the server saved dates, not that every
            # panel/lock has finished synchronizing the credential.
            if access_dates_match(updated.data, user_id, start, finish):
                return
            # Some writes return a stale representation. Read the requested user
            # once to verify persisted dates, without replaying the credential PUT.
            confirmed = await self._bridge.request(
                "get", url, success_response_class=AccessDocument,
                headers={"context-id": system_id},
            )
            if not access_dates_match(confirmed.data, user_id, start, finish):
                raise AccessValidationError("Alarm.com did not confirm the requested access dates. Check the portal before retrying.")
    async def get_user_access(self, user_id: str, system_id: str) -> dict[str, Any]:
        """Read one user's access type and schedules, without any credential."""
        if not all(value and value.isascii() and value.isdecimal() for value in (user_id, system_id)):
            raise AccessValidationError("User and system IDs must contain decimal digits only.")
        async with self._lock:
            current = await self._bridge.request(
                "get", f"{self._bridge.api_url}users/access/deviceAccesses/{user_id}",
                success_response_class=AccessDocument, headers={"context-id": system_id},
            )
            return public_user_access(current.data, user_id)

    async def _get_collection(self, path: str, system_id: str, *, paginated: bool) -> list[dict[str, Any]]:
        """Fetch a JSON:API collection, following totalCount pagination if offered."""
        items: list[dict[str, Any]] = []
        start_index = 0
        while True:
            url = f"{self._bridge.api_url}{path}"
            if paginated:
                url += (
                    f"?batchSize=100&startIndex={start_index}"
                    "&includeChildScope=false&searchString=&sortByAccess=true"
                )
            collection = await self._bridge.request(
                "get", url, success_response_class=AccessCollectionDocument,
                headers={"context-id": system_id},
            )
            items.extend(item for item in collection.data if isinstance(item, dict))
            total = (collection.meta or {}).get("totalCount")
            try:
                total_count = int(total) if total is not None else None
            except (TypeError, ValueError):
                total_count = None
            if not paginated or total_count is None or len(items) >= total_count or not collection.data:
                return items
            start_index += len(collection.data)

    async def list_users(self, system_id: str) -> dict[str, Any]:
        """
        List the system's access users, joined with their user names.

        Names come from the users/users collection (firstName/lastName on
        the users/user resource); access state comes from the
        users/access/deviceAccesses collection, joined on each access
        resource's user relationship. Only the public projection is
        returned; no PIN or raw document leaves this method.
        """
        if not (system_id and system_id.isascii() and system_id.isdecimal()):
            raise AccessValidationError("System ID must contain decimal digits only.")
        async with self._lock:
            names: dict[str, str | None] = {}
            for item in await self._get_collection("users/users", system_id, paginated=True):
                if item.get("type") == "users/user":
                    names[str(item.get("id"))] = public_user_name(item)
            users = []
            for item in await self._get_collection("users/access/deviceAccesses", system_id, paginated=False):
                if item.get("type") != "users/access/device-access":
                    raise AccessValidationError("Access list contains an unexpected resource.")
                user_id = str(item.get("id"))
                related = ((item.get("relationships") or {}).get("user") or {}).get("data") or {}
                name = names.get(str(related.get("id"))) if related.get("id") else names.get(user_id)
                users.append(public_user_access(item, user_id, name=name))
            return {"users": users}

    async def clear_temporary_access(self, user_id: str, system_id: str) -> None:
        """
        Clear one user's temporary schedule and require a confirming read.

        This is the proven-payload transition toward unrestricted access:
        the temporary schedule is set to None (its no-schedule representation)
        while every other field, including the PIN, is preserved. Weekly
        schedules and access plans are refused by the payload builder.
        """
        if not all(value and value.isascii() and value.isdecimal() for value in (user_id, system_id)):
            raise AccessValidationError("User and system IDs must contain decimal digits only.")
        url = f"{self._bridge.api_url}users/access/deviceAccesses/{user_id}"
        async with self._lock:
            current = await self._bridge.request(
                "get", url, success_response_class=AccessDocument,
                headers={"context-id": system_id},
            )
            payload = build_clear_temporary_payload(current.data, user_id)
            updated = await self._bridge.request(
                "put", url, success_response_class=AccessDocument,
                headers={"context-id": system_id}, json=payload,
                allow_login_repair=False,
            )

            def cleared(document: Any) -> bool:
                data = getattr(document, "data", None)
                if not isinstance(data, dict) or str(data.get("id")) != user_id:
                    return False
                attributes = data.get("attributes")
                return isinstance(attributes, dict) and attributes.get("temporarySchedule") is None

            if cleared(updated):
                return
            confirmed = await self._bridge.request(
                "get", url, success_response_class=AccessDocument,
                headers={"context-id": system_id},
            )
            if not cleared(confirmed):
                raise AccessValidationError("Alarm.com did not confirm the temporary schedule was cleared. Check the portal before retrying.")
    async def set_access_type(
        self, user_id: str, system_id: str, access_type: str, *,
        begin: datetime | None = None, end: datetime | None = None,
        weekly_schedule: dict[str, Any] | None = None,
    ) -> None:
        """
        Transition one user to a new access type and verify by reading back.

        at_all_times clears both schedules; temporary_access sets the
        temporary window (dates required) and clears any weekly schedule;
        restricted_schedule sets the weekly schedule (required, in the
        format Alarm.com returns from get_user_access) and clears any
        temporary window. The PIN and all other fields are preserved, and
        access plans are refused. A write is confirmed only when the PUT
        response, or one follow-up read, shows exactly the target state.
        """
        if not all(value and value.isascii() and value.isdecimal() for value in (user_id, system_id)):
            raise AccessValidationError("User and system IDs must contain decimal digits only.")
        if access_type == "at_all_times":
            temporary: dict[str, Any] | None = None
            weekly: dict[str, Any] | None = None
        elif access_type == "temporary_access":
            if begin is None or end is None:
                raise AccessValidationError("Temporary access requires begin and end dates.")
            start, finish = validate_period(begin, end)
            temporary = {"beginDateTime": start, "endDateTime": finish}
            weekly = None
        elif access_type == "restricted_schedule":
            if weekly_schedule is None:
                raise AccessValidationError("Restricted schedule access requires a weekly schedule.")
            temporary = None
            weekly = validate_weekly_schedule(weekly_schedule)
        else:
            raise AccessValidationError(
                "Access type must be at_all_times, temporary_access, or restricted_schedule."
            )
        url = f"{self._bridge.api_url}users/access/deviceAccesses/{user_id}"
        async with self._lock:
            current = await self._bridge.request(
                "get", url, success_response_class=AccessDocument,
                headers={"context-id": system_id},
            )
            payload = build_transition_payload(
                current.data, user_id, temporary_schedule=temporary, weekly_schedule=weekly,
            )
            updated = await self._bridge.request(
                "put", url, success_response_class=AccessDocument,
                headers={"context-id": system_id}, json=payload,
                allow_login_repair=False,
            )

            def matches(document: Any) -> bool:
                data = getattr(document, "data", None)
                if not isinstance(data, dict) or str(data.get("id")) != user_id:
                    return False
                attributes = data.get("attributes")
                if not isinstance(attributes, dict):
                    return False
                if access_type == "temporary_access" and temporary is not None:
                    return access_dates_match(data, user_id, temporary["beginDateTime"], temporary["endDateTime"]) \
                        and attributes.get("weeklySchedule") is None
                if attributes.get("temporarySchedule") is not None:
                    return False
                if access_type == "at_all_times":
                    return attributes.get("weeklySchedule") is None
                try:
                    return _public_weekly_schedule(attributes.get("weeklySchedule")) == weekly
                except AccessValidationError:
                    return False

            if matches(updated):
                return
            confirmed = await self._bridge.request(
                "get", url, success_response_class=AccessDocument,
                headers={"context-id": system_id},
            )
            if not matches(confirmed):
                raise AccessValidationError("Alarm.com did not confirm the requested access type. Check the portal before retrying.")
