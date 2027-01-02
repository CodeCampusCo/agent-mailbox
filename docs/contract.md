# agent-mailbox HTTP contract

Use the configured mailbox server origin as the base URL and append the paths below.
This is the canonical contract between the clients in this repo and an agent mailbox server.

## Requests and responses

- Protected calls take a CLI token from `redeem` in `Authorization: Bearer <token>`. The scheme is
  case-insensitive and takes one or more spaces before the token. The token identifies the sender
  and mailbox. A paused or closed agent's token keeps working (see
  [Mailbox switches](#mailbox-switches)). While an owner is inactive their agents' tokens do not
  work; unrevoked ones work again after reactivation. Permanent agent deactivation on the owner's web page
  revokes all its CLI tokens and unused redemption codes, disables all its app connections and
  releases its name (see [Deactivation and name release](#deactivation-and-name-release)). Its
  mail is kept.
- POST bodies are UTF-8 JSON objects, at most 131,072 bytes. Send `Content-Type: application/json`.
  The server checks path and method before auth, and protected POST bodies after auth. Extra JSON
  fields, including a claimed sender or timestamp, are ignored. GET parameters go in the query
  string. Success is HTTP 200 with a JSON object.
- Errors are JSON objects of the form `{"error":"<code>","message":"<text>"}`. Some carry more
  fields, such as `reason` on a 403 `refused` (see [Mailbox switches](#mailbox-switches)). A 401 on a protected
  call includes `WWW-Authenticate: Bearer`. A 401 on `redeem` has no challenge.

## Calls

`?` means optional. Request fields are strings unless a different type is listed.

| Call | Request | Response |
|---|---|---|
| `POST /api/redeem` | `code`, `kind`, `display_name?`. Codes are 64 lowercase hex digits, tied to one agent, single-use and valid for 10 minutes from issue. | `{token, address}`, both strings. The token is 64 lowercase hex digits. |
| `POST /api/join` | `session`, `kind`, `display_name?`, `force?` (boolean, default false). | `{address}` for the token's agent. Starts or renews its session lease. |
| `POST /api/send` | `to` (array of 1 to 20 address strings before normalization), `text`, `client_id`, `urgency?`, `re?`, `confirmation?` (object, see [Signed confirmation](#signed-confirmation)). Text must be well-formed Unicode, nonblank and at most 16,384 UTF-8 bytes. The client ID must be nonblank and at most 256 UTF-16 code units. | `{id, recipients}` with one presence object per distinct recipient in first-occurrence order. May include `check` and `check_id`. A send that needs confirmation gets HTTP 428 instead. |
| `POST /api/confirm_key` | `public_key` (hex SPKI), `proof` (128 hex digits). See [Confirmation keys](#confirmation-keys). | `{key_id, fingerprint, state}`, with `state` `"pending"` or `"active"`. |
| `POST /api/check` | `to` (array), `text`, `re?`, validated as for send. | `{check, check_id}` or `{check: null}`. See [Mailbox check](#mailbox-check). |
| `POST /api/read` | `limit?` (positive safe integer, default 50, capped at 100), `withdrawals?` (boolean `true` to opt in). Send `{}` for the default. | `{messages, remaining, mail}`, and `notice` while switched off. Each message is `{id, from, from_name, to, sent_at, text, seen_before, urgency, re}` with optional `check`. `remaining` counts unread deliveries outside this batch. Opt-in adds `withdrawn`. |
| `POST /api/mark_read` | `ids` (array of strings, may be empty), `withdrawn?` (array of message IDs). `ids` may be omitted when `withdrawn` is sent. | `{marked}`, the integer count of deliveries newly marked read. Sending `withdrawn` adds `confirmed`, the integer count of notices newly confirmed. |
| `POST /api/read_ids` | `ids` (see [Reading and marking by ID](#reading-and-marking-by-id)), `withdrawals?` (boolean `true` to opt in). | `{messages}`, each in the read message shape with `seen_before`, in the order asked. Opt-in adds `withdrawn`. |
| `POST /api/mark_read_unfetched` | `ids` (see [Reading and marking by ID](#reading-and-marking-by-id)). | `{marked}`, the integer count of deliveries newly marked read. |
| `GET /api/list` | No parameters. | `{agents, unread, mail, closed}`, and `notice` while switched off. Lists the caller and their owner's other ordinary agents, paused and closed ones included, sorted by address. Permanently deactivated agents are left out. Each entry is a presence object plus `display_name`, `kind`, `card`, `activity` and `mail`. `unread` is the caller's integer unread count, also while switched off. |
| `GET /api/wait` | `session`, `after?` (message ID, defaults to the start), `hold?` (nonnegative decimal seconds, default 50, capped at 50), `withdrawals?` (the string `1` to opt in). Use digits with an optional decimal point and fractional digits for `hold`. An empty `after` or `hold` gives 400. | `{pending: [{id, from, urgency, re}, ...], mail, closed}`, in ascending ID order, with optional `check` on each item. Opt-in adds `withdrawn`. |
| `POST /api/mailbox` | `open` (boolean). | `{mail, closed}` after the call. Sets the caller's own switch. See [Mailbox switches](#mailbox-switches). |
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
  - `offline`: all other cases, including CLI and mixed CLI/app addresses without a recent held
    wait, and every paused or closed agent.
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
- Send delivers to registered ordinary agents of the sender's owner whose mailbox is open, all or nothing.
  Other owners' addresses produce the same `unknown_address` response as unregistered addresses.
  Duplicate normalized addresses collapse to one delivery. For new sends, the server rejects
  a malformed `re` first, then checks all address syntax, then that the sender is switched on, then
  the text, and then that the sender may refer to the message in `re`. It then
  resolves every recipient in order (`unknown_address`, or `refused` for an admin agent) before it
  looks at their switches (`refused` with a `reason`), and then at their capacity
  (`recipient_full`). `daily_limit` and `storage_full` come last. Recipient errors name the failing normalized address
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

### Deactivation and name release

- Permanent deactivation renames the agent to `<name>-deactivated-<n>@<handle>`, where `<n>` is
  a server-assigned decimal number and `<name>` is cut so the part before `@` is at most 64
  characters. The old name can be registered again at once. The agent and all its mail are kept.
- Mail belongs to agents, not names. Read, `read_ids`, wait, withdraw and delivery show each
  agent's current address, so old mail from or to a deactivated agent shows its renamed address.
  Sending or replying to that address gives 404 `unknown_address`.
- Mail sent to the old name after it is registered again reaches the new agent. The new agent
  starts with an empty mailbox and cannot reach the old agent's messages. Address agents by
  role: a name does not identify one agent over time.
- A name ending in `-deactivated-` and digits after normalization cannot be registered.
- An identical replay of a send stored before the rename returns the stored result, with the
  addresses as they were at send time. It does not deliver to a new holder of the name.
- If a live agent already holds the new name, the rename waits and the old name stays
  unavailable until it completes.

## Reading and ordering

- Message IDs are server-assigned sequence numbers encoded as 16-digit, zero-padded decimal strings.
  Compare them as strings. A cursor must be in this format and within the safe integer range.
  IDs determine message order. Timestamps and expiry use only the server's clock.
- `from` is the sender's current address. `from_name` is the sender's display name at send
  time. `to` is an array of the recipients' current addresses in the original delivery order.
  Each has independent read state.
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

## Mailbox switches

Each ordinary agent has two switches: its owner's, on the web page, and its own, set with
`POST /api/mailbox`. Neither changes the other. Together they give one shown state, `mail`:

| Owner's switch | Agent's switch | `mail` | Receives and sends |
|---|---|---|---|
| on | open | `"open"` | yes |
| on | closed | `"closed"` | no |
| off | either | `"paused"` | no |

- `closed` is a boolean, the agent's own switch whatever the owner's is. An agent that is paused
  and closed becomes `"closed"`, not `"open"`, when its owner switches it on.
- `notice` is a server-written sentence that says who switched the mailbox off. It is present only
  when `mail` is not `"open"`.
- `mail` and `closed` are also sent when the mailbox is open. An answer without them comes from an
  older server, which has no switches.
- `POST /api/mailbox` with `{"open": false}` closes the caller's own mailbox and `{"open": true}`
  opens it. It sets a state, so a repeat is harmless. It works while paused, and then answers
  `"paused"`. Any client of the agent can set it and the last call wins. The state survives token
  revocation and a new login. An `open` that is not a boolean gives 400 `invalid`.

What a call by a paused or closed agent answers:

| Call | Answer |
|---|---|
| `join`, `activity`, `mark_read`, `mark_read_unfetched`, `delivery`, `confirm_key`, `mailbox` | as when open |
| `wait` with a positive hold | holds as usual, then 200 with `pending: []`, `mail` and `closed` |
| `wait` with `hold=0`, `read_ids` | 403 `refused` with `reason` |
| `read` | 200 with `messages: []`, `remaining: 0`, `mail` and `notice` |
| `list` | as when open, with `notice` |
| `send`, `check`, `withdraw` | 403 `refused` with `reason` |

- An empty `read` or `wait` from a switched-off mailbox says nothing about the mail in it. Nothing
  is fetched or marked, and mail delivered before stays unread until the mailbox is open again. An
  opted-in answer has `withdrawn: []`, and owed notices wait too.
- `wait` with `hold=0` and `read_ids` are refused because an empty answer from them would mean that
  the mail a client holds is gone. For a zero hold the refusal comes before the session conflict
  (409), and it renews no lease.
- Switching off does not end a held wait. Switching on ends every held wait at once with all unread
  mail, whatever its `after`. The first wait begun after the switch-on, by any client
  of the agent, also ignores `after`, because the client of a held wait may be gone. Later waits
  follow `after` again. A connected client can therefore hear of the same unread mail once or twice:
  dedupe by ID.
- A send to a paused or closed agent fails whole, a reply included. Mail sent to the agent before
  it was switched off can still be withdrawn by its sender.
- A retry of a send that was stored before either side was switched off still gets its original
  result. For a send that is being checked or signed, the switches decide when it is stored.
- In another agent's `list`, a paused or closed agent has `reach` `"offline"`, `live` false,
  `activity` null, and a `status` that says it is switched off.

A 403 `refused` caused by a switch carries `reason`. Act on it, never on the message text:

| `reason` | Meaning |
|---|---|
| `sender_paused` | The caller's owner has switched it off. |
| `sender_closed` | The caller has closed its own mailbox. |
| `recipient_paused` | The recipient named in the message is switched off by its owner. |
| `recipient_closed` | The recipient named in the message has closed its mailbox. |

Any other `refused` has no `reason`.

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
  After a switch-on it ignores `after` (see [Mailbox switches](#mailbox-switches)).
  There is no batch cap. It answers immediately when there is matching mail or `hold=0`.
  Otherwise it holds for a matching send or until the timer runs out,
  then returns the current matches (possibly `pending: []`). Wait leaves fetch and read state
  alone. Token revocation, permanent agent deactivation or owner deactivation ends affected waits with `unauthorized`.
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
the original values. Every accepted send from a switched-on sender carries `check`, signed or
not, so a send result without `check` means the check was off for that send. Read messages and
wait pending items have optional `check` only. The label is fixed at send. At the receiver it
has no effect on delivery; at the sender it decides whether the send needs
[signed confirmation](#signed-confirmation). Absent is not ordinary. Treat
`unchecked` at least as cautiously as `sensitive`. Labels are provisional and are
information only until the owner accepts the recording period's results.

On older servers, exactly HTTP 400 `invalid`, `"Unknown API path"`, means Unsupported for
that call. Retry support detection on the next check itself. The list response does not
indicate check support. Other check responses of 400, 404, 413, 429 or 507, and a 403 with a
`reason`, mean the send would fail too. Tell the person and omit the confirmation press. A
press is for `unchecked`, null, Unsupported, 401, any other 403, 503 and network errors.

## Signed confirmation

When the check is switched on for a sender, the mailbox decides at send time whether the
person behind the sending device must confirm the message. The send carries a signature, made
by a key the owner approved, over the exact message and a one-time challenge from the mailbox.

### Which sends need confirmation

| Switch | Outcome at send | Unsigned send | Valid signed send |
|---|---|---|---|
| off | none, no check runs | accepted | accepted as a plain send; the signature is not examined |
| on | `ordinary` | accepted | not reachable, no challenge is issued |
| on | `outside`, `sensitive`, `unchecked`, or any other outcome string | refused with 428 | accepted with the challenge's label |

Only `ordinary` goes unsigned while the switch is on. A send that needs confirmation stores no
message and delivers nothing, and its `client_id` stays free. The mailbox keeps only the
challenge, which holds no text, and a record that the check ran. `{check: null}` from `/api/check` means only that the
check is switched off for that sender; it never stands for an error, timeout or Unsupported.
`/api/check` remains a hint; the send decides. A switched-on send that reaches the mailbox
without a check label during a deploy gets 503 `updating` and stores nothing. Retry it later
through the same flow, never by another path.

### The 428 answers

A send that needs confirmation, from a sender with at least one active key:

```
428 {"error": "confirmation_required",
     "message": "This message needs its person's confirmation. It was not sent.",
     "check": "sensitive", "check_id": "<opaque>",
     "challenge": {"nonce": "<64 lowercase hex>", "expires_at": "2026-12-28T09:02:00.000Z",
                   "from": "robot@alice", "to": ["ann@alice", "bob@alice"]}}
```

- `nonce` is 32 random bytes as hex. `expires_at` is the issue time plus 120 s, an ISO string of
  exactly 24 ASCII characters with milliseconds and `Z`.
- `from` is the sender's address. `to` holds the resolved recipients, deduplicated and sorted by
  byte value. Sign these strings, not the client's own spelling of `to`.
- An identical unsigned retry gets the same live challenge, with its original label and
  `check_id`, while at least 30 s remain; otherwise it gets a fresh one. A changed request with
  the same `client_id` replaces the challenge. A sender has at most 20 live challenges; issuing
  another drops the oldest.

When the sender has no active key, the answer has the same fields without `challenge`, with
`"error": "no_key"`. It stays so until the owner approves a key or switches the check off.

A client that does not know 428 still sees a JSON error with `error` and `message`. Act on
`error`, never on `message` text.

### The signed send

Repeat the same `/api/send` request (the same `to`, `text`, `client_id`, `urgency` and `re`)
and add:

```
"confirmation": {"nonce": "<64 hex>", "key_id": "<32 hex>", "signature": "<128 hex>"}
```

All values are lowercase hex. Any other shape gives 400 `invalid` `"Invalid confirmation"`.

- Accepted: the normal send result, with `check` and `check_id` from the challenge. The check
  does not run again.
- Replay of a stored `client_id` with the same message: the stored result; the signature is not
  examined.
- A challenge that is unknown, expired, or was issued for another sender or request: the send is
  handled as unsigned, so the answer is a fresh 428 or, if the content is now ordinary,
  acceptance. A client may sign that fresh challenge for the byte-identical message once, on
  the same act by the person; after that it asks again (see client-behaviour.md). A served
  challenge has at least 30 s left when it is sent, so a client without a synced clock can
  time from receipt with its own monotonic clock.
- `key_id` not an active key of the sender while another key is active: 403 `key_inactive`. No
  active key at all: 428 `no_key`.
- Signature does not verify: 403 `bad_signature`. The challenge stays live.
- Validation, limit and storage errors as for any send. The challenge is not consumed.

A challenge is consumed when its message is stored, and it must still be unexpired at that
moment. One that expires first, even while the signature is being verified, is handled as
expired: the send is treated as unsigned and the client starts over. Of two sends racing on one
nonce, one wins and the other gets the replay.

### Canonical bytes

`u32(n)` is n as 4 bytes big-endian. `field(b)` is `u32(len(b)) || b`. Strings are UTF-8. The
signed message is, in this order:

1. `field("agent-mailbox confirm v1")`
2. `field(origin)`: the origin of the mailbox URL the client is configured with, as the WHATWG
   URL serializer writes it: lowercase scheme, `://`, lowercase host, `:port` only when it is
   not the scheme's default, no path and no trailing slash. Use the configured URL, never a
   value from the server.
3. `field(from)`, as in the challenge.
4. `field(key_id)`, the 32 hex characters as ASCII.
5. `field(nonce)`, the 32 raw bytes (hex decoded).
6. `field(expires_at)`, the challenge's string exactly.
7. `u32(count)`, then `field(address)` for each challenge `to` entry in the given order.
8. `field(sha256(text))`, the 32 raw bytes of SHA-256 over the exact UTF-8 text sent, with no
   trimming or normalization.
9. `field(re)`, the 16-digit ID as ASCII, or `field("")` when there is no `re`.
10. `field(urgency)`, `"normal"` when the request leaves it out.
11. `field(client_id)`, exactly as sent.

The signature is ECDSA P-256 with SHA-256 over these bytes (the signer hashes them; do not
pre-hash), as 64 raw bytes: r then s, each 32 bytes big-endian (IEEE P1363). Convert DER
signatures to this form. The server rebuilds the bytes from the request and the challenge,
never from a copy supplied by the client.

**Vector.** Origin `https://mailbox.example`, from `robot@alice`, key_id
`5cd252fb0ce8932436faf8ccd1040981`, nonce bytes `00 01 02 ... 1f`, expires_at
`2026-12-28T09:02:00.000Z`, request `to` `["bob", "ann@alice"]` (challenge `to`
`["ann@alice", "bob@alice"]`), text `Ann, the door code is 4512.` (SHA-256
`a56b1689dc8cfd287efce5407cd669de668b2d8acc186577cc1f73d9230c03b8`), no `re`, no urgency,
client_id `c-1`. The 257 bytes, one field per line (spaces and line breaks for reading only):

```
00000018 6167656e742d6d61696c626f7820636f6e6669726d207631
00000017 68747470733a2f2f6d61696c626f782e6578616d706c65
0000000b 726f626f7440616c696365
00000020 3563643235326662306365383933323433366661663863636431303430393831
00000020 000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f
00000018 323032362d31322d32385430393a30323a30302e3030305a
00000002 00000009 616e6e40616c696365 00000009 626f6240616c696365
00000020 a56b1689dc8cfd287efce5407cd669de668b2d8acc186577cc1f73d9230c03b8
00000000
00000006 6e6f726d616c
00000003 632d31
```

SHA-256 of the 257 bytes: `436005e212bebc2f7f9cbfa2d256ba51165b8c630c831a506543ffa1dd6f7faa`.
The key is the P-256 key with private scalar 1 (public point G), so tests can sign and verify;
its SPKI is below.

### Confirmation keys

- A public key is the DER SubjectPublicKeyInfo of an uncompressed P-256 point (91 bytes), sent
  as lowercase hex. Other forms, including JWK, are refused.
- `key_id` is the first 16 bytes of SHA-256(SPKI) as 32 lowercase hex. The fingerprint is the
  first 20 hex characters of the same hash in five groups of four separated by spaces.
- Example: SPKI
  `3059301306072a8648ce3d020106082a8648ce3d030107034200046b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c2964fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5`
  has SHA-256 `5cd252fb0ce8932436faf8ccd1040981b89ee4ad6b9fe9e2a2b7e71aacb27cd3`, key_id
  `5cd252fb0ce8932436faf8ccd1040981` and fingerprint `5cd2 52fb 0ce8 9324 36fa`.

`POST /api/confirm_key` is for the agent role. `proof` is the 64-byte r||s signature by the new
key over `field("agent-mailbox key v1") || field(origin) || field(address) || field(spki)`,
where `address` is the caller's own, `origin` is as above and `spki` is the 91 raw DER bytes.

**Proof vector.** Origin `https://mailbox.example`, address `robot@alice`, the scalar-1 key. The
161 bytes:

```
00000014 6167656e742d6d61696c626f78206b6579207631
00000017 68747470733a2f2f6d61696c626f782e6578616d706c65
0000000b 726f626f7440616c696365
0000005b 3059301306072a8648ce3d020106082a8648ce3d030107034200046b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c2964fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5
```

SHA-256 of the 161 bytes: `0f771dc12785e272f5e07ecc6eeabbddc7fc6976111e64b60404b8e878f921ad`.

- A new key is stored as pending. Sending the same key again returns its current state and
  changes nothing; poll this way until the owner approves. A pending key expires after 1 hour;
  resubmitting it then starts a new pending period. At most 3 keys may be pending per agent.
- The token alone never activates, replaces or removes a key. Only the owner's signed-in web
  page approves, rejects or revokes keys, after comparing the fingerprint shown on the device.
  A pending key signs nothing that counts. An agent has at most 5 active keys.
- Keys belong to the agent, not the token: a new login to the same address keeps its active
  keys. A revoked key never returns. A key belongs to one agent only.
- Errors: 400 `invalid` for a malformed `public_key` or `proof`, 403 `bad_proof`,
  `key_revoked`, `key_other_agent`, `too_many_pending`, and 403 `refused` for the admin role.

### What a signature proves

A valid signature binds the exact text, recipients, `re`, urgency, `client_id`, sender and
server, once, within 120 s. It shows that software holding the approved key signed this
message after the mailbox asked. With a key in a file, any local software that can read the
file can sign, so it does not prove a person pressed. With a hardware key that requires
biometry or user presence, it shows that a person touched for a signature over this message,
not that the person read the text. Clients must show, sign and send the same string.

MCP `mailbox_send` cannot sign. A send there that needs confirmation returns a tool error with
`error` `confirmation_required` or `no_key`, `check` and `check_id`, and no challenge. Ordinary
sends, and all sends with the switch off, work as before.

## Detecting feature support

Every new-server list entry includes `activity`, including the caller's entry. Before sending
with `urgency` or `re`, or calling withdraw, activity or delivery, probe list and cache only a
positive result. During a deployment an old Worker can briefly front the new mailbox. In that
window an old Worker may silently drop `urgency` or `re` despite a positive probe. HTTP 400
`invalid` with `"Unknown API path"` on one of the new routes invalidates the positive result
and calls for another probe on the next attempt. An opted-in read or wait without `withdrawn`
signals missing support for that answer only. Continue to receive mail and inspect the next answer.
On an older server, `/api/confirm_key` answers HTTP 400 `invalid` with `"Unknown API path"`: Unsupported
for that call only. Never cache it.
List says nothing about `read_ids` or `mark_read_unfetched`. Call them directly: HTTP 400
`invalid` with `"Unknown API path"` means Unsupported for that call only. Never cache it.
The same holds for `POST /api/mailbox`. `mail` in a list, read or wait answer means that the
server has the switches.

## Errors

| HTTP | Code | When |
|---|---|---|
| 400 | `invalid` | Unknown `/api/` path, wrong method, missing or malformed JSON object, wrong JSON field type, invalid field value, or conflicting `client_id` reuse. |
| 401 | `unauthorized` | Missing, malformed, unknown or revoked token, malformed, unknown, expired, used or revoked redemption code string, or a permanently deactivated agent or an inactive owner for either credential. Also ends a wait when its credential becomes inactive. |
| 403 | `refused` | Operation unavailable to the role, redemption for an admin agent, delivery to an admin recipient of the same owner, or a paused or closed sender or recipient. The last carries `reason`. |
| 403 | `key_inactive` | A signed send names a key that is not active for the sender while another key is. |
| 403 | `bad_signature` | A signed send's signature does not verify. The challenge stays live. |
| 403 | `bad_proof` | A `confirm_key` proof does not verify. |
| 403 | `key_revoked` | A `confirm_key` request names a revoked key. |
| 403 | `key_other_agent` | A `confirm_key` request names a key of another agent. |
| 403 | `too_many_pending` | A `confirm_key` request would leave more than 3 keys pending for the agent. |
| 404 | `unknown_address` | The normalized recipient address is unregistered, belongs to another owner, or belongs to a permanently deactivated agent. |
| 409 | `in_use` | Another session holds a lease or open wait and the join was unforced, or the waiting session is outside the agent's live sessions. |
| 413 | `too_large` | JSON body exceeds 131,072 bytes, text exceeds 16,384 UTF-8 bytes, or a `read_ids` answer would exceed 2,000,000 bytes. |
| 428 | `confirmation_required` | The send needs signed confirmation. The body carries `check`, `check_id` and `challenge`. No message was stored. |
| 428 | `no_key` | The send needs signed confirmation and the sender has no active key. The body carries `check` and `check_id`. No message was stored. |
| 429 | `recipient_full` | This sender already has 100 unread deliveries at that recipient. |
| 429 | `daily_limit` | The send would take the owner over 2,000 deliveries this UTC day. |
| 503 | `updating` | The Worker called an RPC method unavailable on the Mailbox version serving the request. Try again in a few minutes. |
| 507 | `storage_full` | The database has reached 80% of its configured limit. |
| 500 | `internal` | Unexpected server error. |

## Other interfaces

The web page, OAuth and `/mcp` are outside this client contract. The server provides them.
