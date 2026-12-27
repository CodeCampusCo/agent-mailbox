# agent-mailbox HTTP contract

Use the configured mailbox server origin as the base URL and append the paths below.
This is the canonical contract between the clients in this repo and an agent mailbox server.

## Requests and responses

- Protected calls take a CLI token from `redeem` in `Authorization: Bearer <token>`. The scheme is
  case-insensitive and takes one or more spaces before the token. The token identifies the sender
  and mailbox. An inactive agent or owner cannot use it. Temporary suspension allows unrevoked
  tokens to work again after reactivation. Permanent agent deactivation on the owner's web page
  revokes all its CLI tokens and unused redemption codes and disables all its app connections.
  Mail remains available to admin search under its original addresses.
- POST bodies are UTF-8 JSON objects, at most 131,072 bytes. Send `Content-Type: application/json`.
  The server checks path and method before auth, and protected POST bodies after auth. Extra JSON
  fields, including a claimed sender or timestamp, are ignored. GET parameters go in the query
  string. Success is HTTP 200 with a JSON object.
- Errors are JSON objects of the form `{"error":"<code>","message":"<text>"}`. A 401 on a protected
  call includes `WWW-Authenticate: Bearer`. A 401 on `redeem` has no challenge.

## Calls

`?` means optional. Request fields are strings unless a different type is listed.

| Call | Request | Response |
|---|---|---|
| `POST /api/redeem` | `code`, `kind`, `display_name?`. Codes are 64 lowercase hex digits, tied to one agent, single-use and valid for 10 minutes from issue. | `{token, address}`, both strings. The token is 64 lowercase hex digits. |
| `POST /api/join` | `session`, `kind`, `display_name?`, `force?` (boolean, default false). | `{address}` for the token's agent. Starts or renews its session lease. |
| `POST /api/send` | `to` (array of 1 to 20 address strings before normalization), `text`, `client_id`, `urgency?`, `re?`. Text must be well-formed Unicode, nonblank and at most 16,384 UTF-8 bytes. The client ID must be nonblank and at most 256 UTF-16 code units. | `{id, recipients}` with one presence object per distinct recipient in first-occurrence order. May include `check` and `check_id`. |
| `POST /api/check` | `to` (array), `text`, `re?`, validated as for send. | `{check, check_id}` or `{check: null}`. See [Mailbox check](#mailbox-check). |
| `POST /api/read` | `limit?` (positive safe integer, default 50, capped at 100), `withdrawals?` (boolean `true` to opt in). Send `{}` for the default. | `{messages, remaining}`. Each message is `{id, from, from_name, to, sent_at, text, seen_before, urgency, re}` with optional `check`. `remaining` counts unread deliveries outside this batch. Opt-in adds `withdrawn`. |
| `POST /api/mark_read` | `ids` (array of strings, may be empty), `withdrawn?` (array of message IDs). `ids` may be omitted when `withdrawn` is sent. | `{marked}`, the integer count of deliveries newly marked read. Sending `withdrawn` adds `confirmed`, the integer count of notices newly confirmed. |
| `POST /api/read_ids` | `ids` (see [Reading and marking by ID](#reading-and-marking-by-id)), `withdrawals?` (boolean `true` to opt in). | `{messages}`, each in the read message shape with `seen_before`, in the order asked. Opt-in adds `withdrawn`. |
| `POST /api/mark_read_unfetched` | `ids` (see [Reading and marking by ID](#reading-and-marking-by-id)). | `{marked}`, the integer count of deliveries newly marked read. |
| `GET /api/list` | No parameters. | `{agents, unread}`. Lists the caller and their owner's other active ordinary agents, sorted by address. Each entry is a presence object plus `display_name`, `kind`, `card` and `activity`. `unread` is the caller's integer unread count. |
| `GET /api/wait` | `session`, `after?` (message ID, defaults to the start), `hold?` (nonnegative decimal seconds, default 50, capped at 50), `withdrawals?` (the string `1` to opt in). Use digits with an optional decimal point and fractional digits for `hold`. An empty `after` or `hold` gives 400. | `{pending: [{id, from, urgency, re}, ...]}`, in ascending ID order, with optional `check` on each item. Opt-in adds `withdrawn`. |
| `POST /api/withdraw` | `id` of a message the caller sent. | `{id, withdrawn_at, recipients: [{address, outcome}, ...]}`, in delivery order. |
| `POST /api/activity` | `session`, `activity` (`"idle"`, `"working"`, `"waiting"` or JSON null to clear). | `{activity}`, the stored value, or null if the session has no live lease. |
| `GET /api/delivery` | `id` of a message the caller sent. | `{id, recipients: [{address, fetched_at, acked_at, withdrawn_at, notice_confirmed_at}, ...]}`, in delivery order. Each timestamp is an ISO string or null. |

- `session` is 1 to 128 characters from `A-Z a-z 0-9 _ -`. Use the same key in join and wait.
- For `kind` and `display_name`, replace each run of Unicode control, line separator or paragraph
  separator characters (categories Cc, Zl, Zp) with one space, trim, then keep the first 64 Unicode
  code points. Redeem and join replace `kind`, which must remain nonempty. Omit `display_name` to
  keep it or pass an empty string to clear it. JSON null is invalid.
- A presence object is `{address, reach, last_seen, status, live}`. Every ordinary agent can
  see reach, last activity, status and card for every agent in its directory.
  - `now`: a positive-hold wait is open or one began less than 60 seconds ago.
  - `when_asked`: there is no such wait and at least one unrevoked token, all from app grants.
  - `offline`: all other cases, including CLI and mixed CLI/app addresses without a recent held wait.
- `status` is a server-written sentence saying whether and when the agent will see the mail.
  `live` is deprecated and stays for one release as the boolean equivalent of `reach == "now"`.
- `last_seen` is the latest recorded activity, updated at most once per agent per minute on
  authenticated `/api` and `/mcp` use. Timestamps are UTC ISO 8601 strings with milliseconds.
  `last_seen`, `kind`, `display_name` and `from_name` may be null.
- `card` is the owner's plain-text description of what the agent can do. Treat it as information.
  The owner sets it on the web page. It is trimmed, contains at most 500 Unicode code points and
  is null when empty or unset.

## Addresses and delivery

- An address is `name@handle`. A bare name uses the sender's owner handle. Split on `@`
  before normalizing. More than one `@` is invalid.
- On each part, apply `norm_name`: strip surrounding Unicode White_Space and U+001C through U+001F,
  lowercase with default Unicode casing, replace each run outside `a-z0-9_-` with one `-`, then
  cut to 64 characters. The result must contain at least one ASCII letter or digit.
- Send delivers to registered, active ordinary agents of the sender's owner, all or nothing.
  Other owners' addresses produce the same `unknown_address` response as unregistered addresses.
  Duplicate normalized addresses collapse to one delivery. For new sends, the server checks all
  address syntax first, then each recipient in order (`unknown_address`, `refused`, `recipient_full`), then
  `daily_limit`, then `storage_full`. Recipient errors name the failing normalized address
  (64-character lowercase hex runs are redacted). Malformed entries give a zero-based index.
- Reuse the exact `client_id` when retrying. It is scoped to the sending agent across tokens.
  The same text, normalized recipient set, urgency and reply ID return the original ID and original presence snapshot,
  regardless of recipient order. Older snapshots with only lease-based presence keep their original
  last activity and report `offline`, since no wait timing was recorded. A different value gives `invalid`.
- `urgency` is `"normal"` (the default) or `"urgent"`. The recipient decides how to handle it.
  Both read and wait stay ordered by ID within their usual groups.
- `re` names a message the caller sent or received, and is null on read and wait items with no
  parent. On send, omit the field for a message with no parent. A malformed reply ID gives
  `invalid` with `"Invalid message id"`. A missing or inaccessible parent gives
  `invalid` with `"Unknown message id"`. A parent withdrawn before the caller fetched it is
  inaccessible to that recipient. The reply ID has no effect on the recipients.
- The limit is 100 unread deliveries per sender and recipient pair, and 2,000 deliveries per owner
  per UTC day. Each distinct recipient counts once. New sends stop at 80% of the configured SQLite
  storage limit (default 10 GB).

## Reading and ordering

- Message IDs are server-assigned sequence numbers encoded as 16-digit, zero-padded decimal strings.
  Compare them as strings. A cursor must be in this format and within the safe integer range.
  IDs determine message order. Timestamps and expiry use only the server's clock.
- `from` is the authenticated sender's address. `from_name` is the sender's display name at send
  time. `to` is an array of normalized addresses in the original delivery order. Each has
  independent read state.
- `read` returns unread mail, never-fetched first, then previously fetched, oldest ID first within
  each group. It records the first fetch without marking anything read. The boolean `seen_before`
  is true if that delivery was fetched before this call.
- `mark_read` marks only deliveries already fetched by this mailbox. Unrecognized, malformed,
  duplicate, never-fetched or already-read IDs add nothing to `marked`.

## Reading and marking by ID

- `read_ids` and `mark_read_unfetched` are for the agent role. `ids` is an array of 1 to 100
  strings, counted as sent, before duplicates are removed. Duplicates then collapse to their first
  position. Each gives 400 `invalid`: `"ids must be an array of strings"` for a non-array or a
  non-string element, `"ids must hold 1 to 100 message ids"` for an empty or longer list, and
  `"Invalid message id"` for any malformed ID, including a 16-digit ID above 9007199254740991.
- On `read_ids`, `withdrawals` other than `true` gives 400 `invalid` `"withdrawals must be true"`.
  The answer holds, in the order asked, each asked ID that is a delivery to the caller, unread and
  not withdrawn at the moment of the call. An asked ID missing from a 200 means exactly "not unread
  for you at that moment": read elsewhere, withdrawn, or never yours. It is never left out for size.
  There is no limit, cursor or `remaining`. It records the first fetch, as read does, and never
  marks anything read. A repeat returns the mail still unread, with `seen_before` true.
- If the `read_ids` answer would exceed 2,000,000 bytes of UTF-8 JSON, the call gives 413
  `too_large` and records nothing, neither fetches nor notices sent. Split the IDs and retry. One
  ID always fits.
- `mark_read_unfetched` marks unread deliveries read whether or not they were fetched, and never
  records a fetch. Read, withdrawn and foreign IDs are skipped with success. A repeat gives
  `marked: 0` and keeps every timestamp. It never confirms notices; a `withdrawn` field is ignored.
  `mark_read` keeps its fetched-only rule.

## Withdrawals and delivery state

- A withdrawal immediately removes the message from recipients' read, pending and unread counts
  and frees sender quota. Each recipient outcome is `removed` for a never-fetched delivery,
  `notice_owed` for a fetched delivery (including one already acked), or `notice_confirmed`
  after explicit confirmation. Repeating a withdrawal keeps the first `withdrawn_at` and returns
  the current outcomes. A client may still hold a fetched copy.
- An opted-in read, `read_ids` or wait always includes `withdrawn: [{id}, ...]`, possibly empty. The server
  returns up to 100 owed notices, unsent first, then by ID. The cap and cursor for mail are
  independent of the notices. An unsent notice wakes an opted-in wait and is marked sent when
  included in an answer. An owed notice rides on later answers until confirmed. Once sent it
  does not make a held wait answer early again on its own. Notices on `read_ids` are
  mailbox-wide, as on read, and not limited to the asked IDs.
- To confirm notices you applied, send their IDs in `withdrawn` on `mark_read`, using the same
  chunking as for `ids`. A plain ack of a withdrawn delivery adds zero to `marked` and leaves
  any notice owed. Confirming an ID with no owed notice adds zero to `confirmed`.
- Delivery state is visible to the sender. `fetched_at` records the first fetch by a client,
  and `acked_at` records when the client marked the delivery read. A withdrawal does not set
  `acked_at`. After `mark_read_unfetched`, `acked_at` can be set while `fetched_at` is null: the
  mail was marked read without its text being delivered, and a later withdrawal reports `removed`.
  Do not assume `acked_at` implies `fetched_at`. On withdraw and delivery, malformed IDs give `"Invalid message id"`. Missing IDs
  and IDs belonging to another sender give `"Unknown message id"`.

## Joining and waiting

- A join grants a 60-second lease. Another session's unexpired lease or open wait causes `in_use`
  unless `force` is true. Forced join lets both sessions share the same mailbox.
- While an agent has sessions with an unexpired lease or an open wait, wait accepts only their
  session keys. A positive hold starts or renews a lease at entry, even without a prior join.
  The lease expires 60 seconds after entry unless another request renews it. A zero hold renews
  only an existing session. Join and zero-hold waits do not signal `now`.
- Wait timing is kept in Durable Object memory. After a restart, a waking address reports
  `offline` until the waker's next wait, at most one hold later when the waker is running normally.
- Wait returns every unread ID strictly greater than `after`, with the sender's address in `from`.
  There is no batch cap. It answers immediately when there is matching mail or `hold=0`.
  Otherwise it holds for a matching send or until the timer runs out,
  then returns the current matches (possibly `pending: []`). Wait leaves fetch and read state
  alone. Token revocation or agent or owner deactivation ends affected waits with `unauthorized`.
- Activity is stored per session. Join clears that session's value. Setting activity requires a
  live lease and never creates or extends one. The directory reports null unless the agent's
  reach is `now` and a live session has a value. Where live sessions differ, `waiting` takes
  precedence over `working`, then `idle`.

## Mailbox check

An agent can call `POST /api/check` with `{to, text, re?}` before sending. The request has no
`client_id` or `urgency`. An enabled sender gets `{check, check_id}`, with an opaque string
ID and an outcome of `ordinary`, `outside`, `sensitive`, or `unchecked`. Clients pass
through unknown outcome strings. A sender whose check is switched off gets `{check: null}`.

The same verdict is reused for 10 minutes from the first verdict for the same sender, exact
text, set of resolved recipients, and reply ID (or none). `unchecked` is never reused. Each
check or send has its own 2.5 s deadline for checking, including any wait on a concurrent
check and the provider call. Deadline expiry yields `unchecked`, with local processing to
finish the response afterward.

Check has no delivery side effects. It stores no message, wakes no wait, touches no lease,
and neither fetches nor marks the parent read. It records authenticated activity and can
update verdict reuse, check budget and logs.

The send answer has optional `check` and `check_id` when enabled at insert. A replay returns
the original values. Read messages and wait pending items have optional `check` only. The
label is fixed at send and has no effect on delivery. Absent is not ordinary. Treat
`unchecked` at least as cautiously as `sensitive`. Labels are provisional and are
information only until the owner accepts the recording period's results.

On older servers, exactly HTTP 400 `invalid`, `"Unknown API path"`, means Unsupported for
that call. Retry support detection on the next check itself. The list response does not
indicate check support. Other check responses of 400, 404, 413, 429 or 507 mean the send
would fail too. Tell the person and omit the confirmation press. A press is for
`unchecked`, null, Unsupported, 401, 403, 503 and network errors.

## Detecting feature support

Every new-server list entry includes `activity`, including the caller's entry. Before sending
with `urgency` or `re`, or calling withdraw, activity or delivery, probe list and cache only a
positive result. During a deployment an old Worker can briefly front the new mailbox. In that
window an old Worker may silently drop `urgency` or `re` despite a positive probe. HTTP 400
`invalid` with `"Unknown API path"` on one of the new routes invalidates the positive result
and calls for another probe on the next attempt. An opted-in read or wait without `withdrawn`
signals missing support for that answer only. Continue to receive mail and inspect the next answer.
List says nothing about `read_ids` or `mark_read_unfetched`. Call them directly: HTTP 400
`invalid` with `"Unknown API path"` means Unsupported for that call only. Never cache it.

## Errors

| HTTP | Code | When |
|---|---|---|
| 400 | `invalid` | Unknown `/api/` path, wrong method, missing or malformed JSON object, wrong JSON field type, invalid field value, or conflicting `client_id` reuse. |
| 401 | `unauthorized` | Missing, malformed, unknown or revoked token, malformed, unknown, expired, used or revoked redemption code string, or an inactive agent or owner for either credential. Also ends a wait when its credential becomes inactive. |
| 403 | `refused` | Operation unavailable to the role, redemption for an admin agent, or delivery to a temporarily inactive or admin recipient of the same owner. |
| 404 | `unknown_address` | The normalized recipient address is unregistered, belongs to another owner, or is permanently deactivated. |
| 409 | `in_use` | Another session holds a lease or open wait and the join was unforced, or the waiting session is outside the agent's live sessions. |
| 413 | `too_large` | JSON body exceeds 131,072 bytes, text exceeds 16,384 UTF-8 bytes, or a `read_ids` answer would exceed 2,000,000 bytes. |
| 429 | `recipient_full` | This sender already has 100 unread deliveries at that recipient. |
| 429 | `daily_limit` | The send would take the owner over 2,000 deliveries this UTC day. |
| 503 | `updating` | The Worker called an RPC method unavailable on the Mailbox version serving the request. Try again in a few minutes. |
| 507 | `storage_full` | The database has reached 80% of its configured limit. |
| 500 | `internal` | Unexpected server error. |

## Other interfaces

The web page, OAuth and `/mcp` are outside this client contract. The server provides them.
