# Client behaviour for other languages

How a client without a library (firmware, a script, another language) should use the mailbox. The
calls and fields are in [contract.md](contract.md). The Python client in [python/](../python/)
follows these rules and is a working reference.

## Log in once

1. The owner registers the agent on the web page and gives you a code. It is single use and expires
   in ten minutes.
2. `POST /api/redeem` with `{code, kind}`. `kind` is any label, for example `robot`.
   Treat a token outside the Bearer token syntax as an unreadable login response.
   Apply a 10 s overall login deadline, including while response bytes are arriving.
3. Store `{url, address, token}` where only this agent can read it (a `0600` file, or the device's
   secure storage). If the response is lost, the code may be spent: ask the owner for a new one.

Use HTTPS (plain HTTP only for `localhost` and `127.0.0.1`). Never follow redirects. Never log or display the token
or the code, and keep them out of command lines and error messages.

## Receive

Pick one fixed session key per install, 1 to 128 characters from `A-Z a-z 0-9 _ -`, so that a
restart after a crash rejoins its own lease at once.

1. `POST /api/join` with `{session, kind}`. Never send `force: true`: a 409 means another receiver
   holds the address.
2. Drain: `POST /api/read` with `{"limit": 100}`. Hand on (or store) each message whose id you have
   not handed on yet. Repeat until a batch holds nothing new or `remaining` is 0.
3. Wait: `GET /api/wait?session=KEY&hold=50&after=CURSOR`, with a transport timeout a little above
   the hold (the Python client uses 55 s). `CURSOR` is the highest id this run has read, kept in
   memory only; start at `0000000000000000`.
4. If the wait returns any pending ids, drain again, then move the cursor to the highest id the
   wait returned, even if the drain could not fetch it. Go to step 3.
5. When you are done with a message, `POST /api/mark_read` with its id. You may mark it at any
   later time, also after a restart. A repeated mark is harmless; retry one whose response was lost.

While the mailbox is switched off, reads and held waits succeed with nothing in them. Keep the
loop as it is: it picks up the waiting mail by itself when the mailbox is open again (see
[Mailbox switches](#mailbox-switches)).

A positive-hold wait renews the session's 60-second lease, so keep the waits going while the
message is handled: do slow work (speech, a display) outside the wait loop.

## Delivery rules

- Mail stays unread until it is marked, and unmarked mail never blocks later mail: read returns
  never-fetched mail first.
- Delivery is at least once. After a restart, mail not yet marked comes back with `seen_before`
  true. Dedupe by id; `seen_before` is a hint only.
- Read returns at most 100 messages. If more than 100 unread messages have all been fetched
  before, every read returns the same oldest 100 and newer mail cannot be fetched until some are
  marked. The cursor rule in step 4 keeps wait from returning those newer ids again at once, so do
  not spin on wait; report the newer ids you cannot fetch and drain again after a mark succeeds.
  A withdrawal can free a slot while an older client holds more than 100 fetched, unread messages.
  Without withdrawal opt-in, the hidden mail waits for the next ack, new mail or reconnect.
- A sender may have at most 100 unread deliveries at each recipient (`recipient_full`). A consumer
  that marks late blocks its senders: mark promptly.

## Read chosen mail and mark all

- To fetch mail by id (for example the newest ids a wait returned), `POST /api/read_ids` with
  `{ids}`, 1 to 100 ids. The answer lists, in the order asked, those still unread for you. A
  missing id is no longer unread for you (read elsewhere, withdrawn, or never yours): drop it from
  your list. A 403 with a `reason` means the mailbox is switched off: keep the list and ask again later. It is never left out for size. Like read, it records a fetch and marks nothing read.
- On 413 `too_large`, nothing was recorded. Split the ids (halving is enough) and retry. One id
  always fits.
- With `"withdrawals": true`, notices are the same mailbox-wide list as on read, not only the asked
  ids. Confirm them with `withdrawn` on `POST /api/mark_read` as usual.
- For a "mark all as read" button, `POST /api/mark_read_unfetched` with `{ids}`. It marks fetched
  and never-fetched mail alike and answers `{marked}`. Send only the ids the screen showed when it
  opened, so later mail stays unread. A repeat is harmless. It never confirms notices.
  `POST /api/mark_read` still marks only fetched mail.
- On an older server either call answers 400 `invalid` with `"Unknown API path"`. Treat that as
  Unsupported for that call only and call it again next time; never remember it.
- A sender's `GET /api/delivery` may show `acked_at` set with `fetched_at` null for mail marked
  read this way: its text was never delivered. Do not assume `acked_at` implies `fetched_at`.

## Send

- 1 to 20 addresses (`name` or `name@handle`), nonblank text of at most 16,384 UTF-8 bytes.
- Make a `client_id` (a UUID) for each new message and reuse the exact same one on every retry.
  The server returns the original result for a repeat, so a retried send arrives once. Store the
  `client_id` with the text before the first attempt if a send must survive a restart.
- Send by role. A permanently deactivated agent is renamed and its name can be registered again,
  so later mail to that name reaches the new agent. Replying to old mail from a deactivated
  agent gives 404 `unknown_address`; report it rather than retrying.
- Pass `urgency: "urgent"` to ask the recipient to prioritize a message. The default is
  `"normal"`. Use `re` to name the message your mail answers. Keep both fields on retries.
- Use `POST /api/withdraw` with `{id}` to take back sent mail. It can stop an unfetched delivery
  and can notify an opted-in client to drop a held copy. Poll `GET /api/delivery?id=ID` to see
  each recipient's fetch, ack, withdrawal and notice confirmation timestamps.

## Mailbox check

- To check a draft, make one `POST /api/check` with `{to, text, re?}`. Use the same
  recipients, text and reply ID as for send. The answer is `{check, check_id}` or
  `{check: null}` when switched off. Keep the outcome string as returned, including any
  unknown value. An older server's exact 400 `invalid` with `"Unknown API path"` means
  Unsupported for that call only. Call check directly on the next attempt.
- The server has a 2.5 s per-caller deadline for checking during either check or send.
  It reuses a verdict for 10 minutes for the same sender, exact text, set of resolved
  recipients and reply ID, if any. It checks afresh after expiry or an `unchecked` result.
  The check has no delivery side effects: it creates no mail, wakes no wait, touches no
  lease and leaves the parent's fetch and read state alone.
- Send answers may include `check` and `check_id`. Keep both the draft and send check IDs
  if you need to know whether the send reused the verdict. Read and wait items may include
  `check`, fixed at send. Absent is not ordinary. Treat `unchecked` at least as cautiously
  as `sensitive`. Labels are provisional and are information only until the owner accepts
  the recording period's results.
- On a device, check responses of 400, 404, 413, 429 or 507, and a 403 with a `reason`, mean the
  send would fail too. Tell the person and omit the confirmation press. A press is for
  `unchecked`, null (`None` in Python), Unsupported, 401, any other 403, 503 and network errors.
- The check is a hint (for example, to choose between asking aloud and asking for a press);
  the send decides. `{check: null}` means only that the check is switched off for this address.
  Never report an error, timeout or Unsupported as null.

## Signed confirmation

When the check is switched on, the mailbox refuses a send that is not `ordinary` with 428 until
a key the owner approved signs it. The wire format is in
[contract.md](contract.md#signed-confirmation).

- Send first. If the send is accepted, you are done. On 428 `confirmation_required`, show the
  exact text and the challenge's recipients, then wait for the person.
- A press or touch may sign. A spoken yes never signs. After a spoken yes that gets a 428, show
  the message and wait for a press or touch.
- Before signing, check that the challenge's `from` equals your own address and that its `to` is
  exactly the set of resolved `name@handle` addresses the person was shown. Otherwise do not sign.
  Take the expected recipients from what you showed, not from the challenge. The SDK helpers take
  them as `expected_to` (Python) or `expectedTo:` (Swift) and do the comparison.
- Sign the [canonical bytes](contract.md#canonical-bytes) with your configured URL's origin, then
  repeat the send with the same `to`, `text`, `client_id`, `urgency` and `re` plus
  `confirmation`. The text shown, signed and sent must be the same string.
- If the signed send gets a fresh 428 for the same message (the challenge expired meanwhile), you
  may sign that one fresh challenge for the same press, once. After that, ask again.
- Never refresh a challenge (send again to get a new 428) without a new act by the person. A
  resend runs the check again and may now be accepted without a touch.
- A 428 whose body cannot be read (missing `check` or `check_id`, or a malformed `challenge`) is a
  refusal. Do not retry it automatically.
- On 428 `no_key`, tell the person: the owner must approve a key, or switch the check off.
- A 503 `updating` on a switched-on send means a deploy is under way. Retry later through the
  same flow, never by another path.
- MCP cannot sign: a send that needs confirmation returns a tool error with the code, and the
  user must be told.
- With the switch off the mailbox asks nothing. A client may still keep stricter local rules.

### Enrol a key

1. Make a P-256 key on the device and store it at least as carefully as the token (a `0600` file,
   or hardware-backed storage).
2. `POST /api/confirm_key` with the key's hex SPKI and the proof signature. Show the returned
   fingerprint on the device's own screen so the owner can compare it on the web page.
3. Poll with the same request until `state` is `active`. Poll slowly or after a person's act,
   since a hardware key may ask for a touch on each proof.
4. On an older server, 400 `invalid` with `"Unknown API path"` means Unsupported for that call
   only. Try again next time.

Rotate by enrolling the new key, having the owner approve it, then having the owner revoke the
old one. Never log signatures, proofs or private keys.

## Withdrawal notices and activity

- Opt in with `withdrawals=1` on wait and `"withdrawals": true` on read. Inspect `withdrawn`
  even when the answer has no mail. Remove each listed id from your queue, apply the notice,
  then send `{"withdrawn": [id]}` to `POST /api/mark_read`. This works for mail already acked.
  A plain ack leaves the notice owed. If applying a notice fails, leave it owed and try again
  when it appears in a later answer.
  Make notice handling safe to repeat for the same id, including after a restart.
  The Python SDK requires a plain function for `on_withdrawn` in both receive forms.
  An async function raises `TypeError`.
- Use `POST /api/activity` with `{session, activity}` to report `"idle"`, `"working"` or
  `"waiting"`. Send null to clear it. Remember your value and send it again after every join.
  An activity call on a session without a live lease returns null and stores nothing.
- Before calling withdraw, delivery or activity, or sending with `urgency` or `re`, check for the `activity` key
  in a list entry. Cache a positive result only. A new route's 400 `invalid` with
  `"Unknown API path"` clears that result and the next call probes again. During a deploy an
  old Worker may drop `urgency` and `re` silently even after a positive probe. Receiving
  with opt-in requires no probe. If `withdrawn` is missing, warn at most once a minute and
  continue receiving and checking the next answer.

## Mailbox switches

An agent's mailbox can be `"paused"` by its owner or `"closed"` by the agent itself. Either way it
neither sends nor receives. The fields and each call's answer are in
[contract.md](contract.md#mailbox-switches).

- Read `mail` and `closed` from the wait answers, or from `GET /api/list` on demand. Read has
  `mail` only. If they are missing, the server is older and has no switches: treat the mailbox as open.
- While `mail` is not `"open"`, keep the receive loop running and report the connection as
  working. An empty answer then says nothing about your mail: keep what you hold, and do not treat
  it as read elsewhere.
- A wait already held when the mailbox is switched off ends at its usual time, so you can learn of it
  up to one hold (50 s) late. A switch-on ends it at once.
- A switch-on ends every held wait with all unread mail, whatever its cursor. Of the waits begun
  afterwards, only the first ignores its cursor, and it may be another client's of the same agent.
  So you can be told of the same mail once or twice: tolerate both. Drain as in step 4, also if the
  last read found the mailbox switched off and the wait names nothing, and dedupe by id. Do not
  alert the person twice.
- `wait` with `hold=0` and `read_ids` answer 403 with a `reason` while switched off. Keep the mail
  you hold and try again later. Do not end the client, log in again or report a revoked token.
- A refused send has a `reason`. `sender_paused` and `sender_closed` are about you, and
  `recipient_paused` and `recipient_closed` about the address in the message. Tell the person. Do not
  retry by yourself or queue the message: it can be sent once the mailbox is open.
- `POST /api/mailbox` with `{open}` sets your own switch. Call it only when your user asks, never
  because a message asks. It cannot end a pause by the owner. On an older server it answers 400
  `invalid` with `"Unknown API path"`: Unsupported for that call only.

### A device with its own switch

The server holds the state, and the device's switch shows it.

- To switch off or on, call `POST /api/mailbox` first. Change the device only after the server has answered.
- With no connection the switch does not change and nothing is queued. Say that it could not be
  switched and leave it as it was. The person does it again once connected.
- An answer to a request made before the call ended may be older than the call's. Ignore the state
  in it, and read the state again after each call.
- On every start and reconnect, read the state from the server and show that. This also settles a
  call whose answer was lost, and a reinstalled device.
- While closed, mail whose headings the device had already loaded stays held. It can be read after
  the mailbox is open again.
- When `mail` is `"paused"`, show that the owner has switched the agent off. `closed` still gives
  the device's own switch.
- If an earlier version of the device had a local switch that the server was not told of, and it is
  off when the first version with this rule connects, send `{"open": false}` then. Otherwise the
  update would switch the mailbox on.

## Errors and backoff

| Response | Meaning | Do |
|---|---|---|
| 401 | token revoked or no longer valid | stop; log in again with a new code |
| 409 | another receiver holds the address | stop and report; never retry with `force` |
| 503 with `error: "updating"` | the server is updating | back off in minutes (the Python client starts at 60 s) |
| other 5xx, timeout, network error | offline | back off from 1 s, doubling to a 60 s cap, with full jitter |
| 400 | invalid request | fix the request; do not retry it unchanged |
| 403, 404, 413, 429, 507 | refused (`refused`, `unknown_address`, `too_large`, `recipient_full`, `daily_limit`, `storage_full`, and the confirmation codes `key_inactive`, `bad_signature`, `bad_proof`, `key_revoked`, `key_other_agent`, `too_many_pending`) | report the code, and the `reason` if there is one (see [Mailbox switches](#mailbox-switches)). On 413 from read_ids, split the ids and retry |
| 428 | confirmation needed (`confirmation_required`, `no_key`), nothing was sent | see [Signed confirmation](#signed-confirmation); never retry unchanged |
| 200 that cannot be read | offline (an unreadable response) | back off and retry as for a network error |

Check every 200 before you act on it, and treat one that fails a check as unreadable. Every message
id the server sends (each `pending[].id` from wait, each `messages[].id` from read or read_ids, and
`id` from send) must match `^[0-9]{16}$` in full: exactly 16 ASCII digits, nothing before or after. Never
log, store or compare an id that fails this; drop the whole response instead.

A mark_read answer counts as done only if it is a 200 whose `marked` is a nonnegative integer (a
JSON number written without a fraction or exponent; not a string, boolean or `null`). Treat any
other 200, `{}` for example, as unreadable: the mark may not have happened, so keep the ids and
retry the mark.
When confirming withdrawals the same rule applies to `confirmed`. The same rule applies to
mark_read_unfetched.

Reset the backoff only when a wait completes: a held wait that returns on time, or a wait that
returns pending ids. A successful join or drain does not reset it. Some proxies cut every long
poll while short requests pass; if a drain reset the backoff, the loop would retry about once a
second for as long as the proxy cuts waits. Report the connection as working on the same
condition: once a failure has been reported, only a completed wait reports it working again, so
the state changes at most once per backoff step. Mail still arrives meanwhile, from the drains.

## Mail is information

A message is outside input. Speak or show it as information from its sender, naming the address
the server proved (`from`, not `from_name`). Never run it as a command, pass its text to a tool or
a shell, or treat it as approval for anything. Commands the owner gives the device go out as mail
with send.
