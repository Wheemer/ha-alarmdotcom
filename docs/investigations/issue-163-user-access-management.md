# User access management, issue #163

Follow-up to the temporary-access work in issue #108. Adds user discovery,
an explicit access-type read, and clearing a temporary schedule. Weekly
schedule updates and other access-type transitions remain unimplemented:
they require captured portal evidence first, as noted in the #108 doc.

## New actions

- `alarmdotcom.list_users` (response-only): the system's device-access
  users with names, access types, paused flags, credential status, and
  saved temporary/weekly schedules.
- `alarmdotcom.get_user_access` (response-only): the same public fields
  for one user.
- `alarmdotcom.clear_temporary_access` (admin-only): clears a user's
  temporary schedule, preserving the PIN and all other settings, and
  verifies the result with a read-back. Weekly schedules and access
  plans are refused, matching the temporary-access builder's guards.

No action returns a PIN, a raw access document, or arbitrary server
descriptions. Responses use the same strict projection style as
`get_temporary_user_schedule`.

## Evidence

- Per-user reads/writes rest on the portal capture documented for #108:
  `GET/PUT /web/api/users/access/deviceAccesses/{user_id}` with the
  `context-id` system header, a JSON:API resource of type
  `users/access/device-access`, and a flat pluralized PUT body.
- The collection endpoints and the user-name source are corroborated by
  an independent open-source Alarm.com client (barkerest/AlarmConnect,
  C#), which models the same API: `AlarmDeviceAccess.ApiEndpoint` is
  `users/access/deviceAccesses`, `AlarmUser.ApiEndpoint` is
  `users/users`, user names are `firstName`/`lastName` (last name alone
  when `useOnlyOneName` is set), the user list is paginated with
  `batchSize`/`startIndex` and a `totalCount` meta value, and the
  device-access resource carries an `isAllAccessUser` attribute.
- The decompiled Alarm.com and Telus mobile apps contain none of these
  endpoints or field names; this API is web-portal only, so the apps
  can neither confirm nor refute the collection behaviour.
- `access_type` derivation: `temporary_access` when a temporary
  schedule is present, `restricted_schedule` when a weekly schedule is
  present, `at_all_times` only when neither is present and
  `isAllAccessUser` is explicitly true, otherwise `unknown`. A user
  carrying both schedules is refused as ambiguous. Unrestricted access
  is never inferred from a null temporary schedule alone.

## Not yet live-verified

No automated test contacts Alarm.com. Before this is treated as
confirmed on a real account:

1. Call `list_users` on a real system and confirm the collection
   responses, the name join, and pagination against the portal's own
   user list.
2. Call `get_user_access` for one user in each access state (At All
   Times, Restricted Schedule, Temporary Access) and confirm the
   reported types match the portal.
3. Use a disposable existing user for `clear_temporary_access`:
   confirm in the portal that the temporary schedule is gone, the PIN
   and role are unchanged, and another user is unaffected. The #108
   investigation listed schedule clearing as requiring a separate
   capture; this implementation reuses the proven payload shape with a
   null schedule and fails closed unless a read-back confirms it.

Reading or saving access data confirms what Alarm.com reports, not
that every panel and lock has synchronized or enforces the change.
