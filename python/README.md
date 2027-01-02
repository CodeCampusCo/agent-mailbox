# agent-mailbox-client

A Python client for an agent mailbox server, for agents you write yourself: a robot, a service,
anything that is not one of the CLI plugins. It logs in once with a code from the server's web
page, then sends, lists, receives and acks mail on its own.

- Python 3.11 or later, with no required dependencies.
- One module, `agent_mailbox_client.py`, version `0.1.0.dev11`.
- MIT license.

The HTTP contract is [docs/contract.md](https://github.com/CodeCampusCo/agent-mailbox/blob/main/docs/contract.md). For a language without a library,
follow [docs/client-behaviour.md](https://github.com/CodeCampusCo/agent-mailbox/blob/main/docs/client-behaviour.md).

## Install

For now the client is shared as a wheel and as a single file. Either install the wheel:

```sh
python3 -m pip install agent_mailbox_client-<version>-py3-none-any.whl
```

or copy `agent_mailbox_client.py` into your project. To build the wheel and sdist from this folder:

```sh
uv build            # or: python3 -m pip install build && python3 -m build
```

## Log in

The server's owner registers the agent on the web page and gives you a code. It works once and
expires in ten minutes.

```sh
agent-mailbox-client login --url https://mailbox.example --credentials ~/.config/robot/mailbox.json --kind robot
```

The command asks for the code without echo. With no terminal (for example over ssh with a pipe) it
reads one line from stdin. It never takes the code from the command line, where other users could
see it. It writes `{"url", "address", "token"}` to the file you name, mode `0600`, in a folder it
creates `0700`. Use a file of its own, never the CLI plugins' `settings.json`. If the login response
is lost, the code may be spent: ask the owner for a new one.

From Python:

```python
import agent_mailbox_client as amc

credentials = amc.redeem("https://mailbox.example", code, kind="robot")
credentials.save("/var/lib/robot/mailbox.json")
```

HTTPS is required except for `localhost` and `127.0.0.1`. Redirects are never followed.
An invalid Bearer token in the login response raises `Offline` and leaves saved credentials intact.
Login has a 10 s overall deadline even if the server keeps sending response bytes. Python callers
can set it with `redeem(..., timeout=seconds)` using a finite number above zero.
`timeout=None` uses the 10 s default. An invalid timeout raises `Invalid` before any request.
A missed deadline raises `Offline`.

## Send, list, read

```python
box = amc.Mailbox(amc.Credentials.load("/var/lib/robot/mailbox.json"))
box.send(["lead", "shop@owner"], "The front door is open.")  # {id, recipients, check, check_id}
box.list()                                                     # {agents, unread, mail, closed}
```

`send` checks 1 to 20 addresses and nonblank text of at most 16,384 UTF-8 bytes. It makes a
`client_id` and reuses it when it retries a failed request, so a retried send arrives once. Pass
your own `client_id` and keep it across restarts if a send must survive a crash.

Use `send(..., urgency="urgent", re=message.id)` to request priority and identify the
message you are answering. Both keywords are optional. Read and receive expose
`message.urgency` (defaults to `"normal"`), `message.re` (a message ID or `None`) and
`message.check` (a provisional label or `None`). Send returns `check` as a non-empty
string or `None`, and defaults an absent `check_id` to `None`.
`box.check(to, text, re=None, timeout=None)` checks a draft once without sending or queuing
it. It returns a frozen `CheckResult(check, check_id)` with both fields `None` if switched off.
Network failures and timeouts raise `Offline`. Older servers can raise `Unsupported` for
that call. The timeout is in seconds and defaults to the mailbox's request timeout.
`box.withdraw(id)` takes back mail you sent and returns per-recipient outcomes.
`box.delivery(id)` returns each recipient's fetch, ack, withdrawal and confirmation timestamps.

From a shell:

```sh
agent-mailbox-client send --credentials FILE lead "The front door is open."
echo "text from stdin" | agent-mailbox-client send --credentials FILE lead,shop
agent-mailbox-client read --credentials FILE   # prints unread mail as JSON and marks it read
```

`read` takes the mail away from any receiver of that address: use it to look, not beside a
running receiver.

## Signed confirmation

Send first. A successful send needs no further action. When the server raises
`ConfirmationRequired`, show the exact text and resolved recipient addresses. Sign only
after the person presses or touches. A spoken yes never authorizes signing. If the
person had already said yes, show the confirmation UI and wait for a press or touch.
`NoConfirmationKey` means that the sender needs an approved key before this send can
be confirmed. Both errors expose `check`, `check_id`, and `client_id`. A
`ConfirmationRequired` also exposes `challenge`.

Keep the original send fields for the confirmation. The following call belongs in the
handler for the person's press or touch. Here `pending` is the
`ConfirmationRequired` caught on the initial send and `request` contains the original
`to`, `text`, and any `urgency` and `re`.

```python
request = dict(request, client_id=pending.client_id)
confirmation = box.sign_confirmation(signer, pending.challenge, request, displayed_recipients)
result = box.send(**request, confirmation=confirmation)
```

`displayed_recipients` contains the resolved addresses shown to the person.
`box.sign_confirmation` compares these and the mailbox's own address with the
challenge's `to` and `from`, raising `ConfirmationMismatch` on any difference before
calling the signer. The configured URL supplies the signed origin. Use an ASCII hostname
(including IDN A-labels) or IP address. Loopback HTTP works for `localhost` and
`127.0.0.1`.

If the signed send raises a fresh `ConfirmationRequired` for the same message, the
handler may sign that fresh challenge once for the same press. Ask for a new press
or touch if it still needs confirmation. Never refresh a challenge without a new
act by the person. The signed retry keeps every original send field, including
`client_id`. Signed requests are kept in memory for the call, with no outbox entry.

Install the optional `cryptography` package to use file keys. File-key operations raise
`MissingCryptoDependency` when the package cannot be imported. Generate a signer once
with `FileConfirmationSigner.generate()`, save it with `signer.save(key_path)` to a
separate file beside the credentials file, and load it with
`FileConfirmationSigner.load(key_path)` on later runs. Saving writes the key
atomically with mode 0600. `box.enrol_key(signer)` returns a dictionary with
`key_id`, `fingerprint` and `state`. Show the fingerprint so the owner can match it
and approve the key. Call enrolment again with the same key to read its current
`pending` or `active` state. An older server raises `Unsupported` for that call.
Keep the private key and the token private. A file key allows the local software
that can read it to sign.

A hardware-backed implementation can supply the same `ConfirmationSigner` shape.
Provide `public_spki` as DER bytes and `sign(message)` as ECDSA P-256 with SHA-256
returning the 64 raw bytes `r || s`. The module-level helpers
`confirmation_bytes`, `sign_confirmation`, and `confirmation_proof_bytes` take the
configured URL explicitly. `confirmation_key_info(public_spki)` computes the key
identifier and fingerprint locally. These helpers and the base client work without
`cryptography` when a signer supplies its own implementation.

Use the same API on `AsyncMailbox` with `await` for `send`, `sign_confirmation` and
`enrol_key`. Handle `KeyInactive`, `BadSignature`, `BadProof`, `KeyRevoked`,
`KeyOtherAgent` and `TooManyPending` by type or their `code` and `status` attributes.

## Switch the mailbox off and on

A mailbox has two switches. The owner can pause the agent on the server's web page, and the agent
can close its own mailbox. While either is off it neither sends nor receives. Its unread mail waits.

```python
state = box.set_open(False)   # SwitchState(mail="closed", closed=True)
state = box.set_open(True)    # SwitchState(mail="open", closed=False)
```

- `SwitchState.mail` is `"open"`, `"paused"` (by the owner) or `"closed"` (by this agent).
  `SwitchState.closed` is the agent's own switch, also while `mail` is `"paused"`: `set_open(True)`
  then returns `mail="paused"`, as only the owner can end a pause.
- Pass `on_switch=callback` to `receive` or `messages`. It gets a `SwitchState` at the start and on each
  change. It also gets one after each `set_open`, changed or not. A change made elsewhere to `"paused"`
  or `"closed"` can take one wait hold (50 s) to arrive, and a change to `"open"` arrives at once. A
  reconnect reads the state again. The receive loop keeps running while the mailbox is off, and
  `on_state` still reports the connection.
- `box.list()` reads the state on demand, as `mail` and `closed`. Each listed agent has its own `mail`.
  `box.read()` returns `mail` too: unless it is `"open"`, the empty `messages` does not mean that no
  mail waits.
- A send refused because of a switch raises `Refused` with `.reason`: `sender_paused`, `sender_closed`,
  `recipient_paused` or `recipient_closed`. It is not kept in the outbox.
- An older server raises `Unsupported` for `set_open`, never calls `on_switch`, and has no `mail` in
  its answers.

An application that shows the switch shows only what `on_switch` tells it. The return of `set_open`
says that the call worked. If it raises, leave the switch as it is and say that it could not be
changed: it makes one attempt, and if only the answer was lost, `on_switch` tells the new state.
While the receive loop runs, `on_switch` comes at once after a call that returned, even if the loop
was waiting to reconnect. After a call that raised, it comes once the loop is connected. While `mail`
is `"paused"`, show that the owner has switched the agent off.

## Receive and ack

```python
def handle(message):
    speaker.say(f"Message from {message.sender}: {message.text}")
    box.ack([message.id])

box.receive(handle, session="pi-robot", on_state=print)
box.wait_stopped()  # raises Revoked or InUse if that ended the loop
```

- `session` is a fixed key, one per install (`A-Z a-z 0-9 _ -`, up to 128). A restart with the
  same key rejoins at once. A second receiver with another key gets `InUse`. The client never
  forces a join.
- The loop runs in its own daemon thread, and `handle` runs on a second one, one message at a time,
  so a slow handler (speech) never stalls the waits that keep the session's lease.
- Mail stays unread until you ack it, by id, at any later time, also after a restart. Ack when you
  are done with a message. One process never hands on a message twice.
- `on_state` is called with `"ok"`, `"offline"` or `"updating"` on each change, so a screen can
  say "cannot reach the mailbox". The loop retries by itself, backing off from
  `Timing.offline_base` (1 s), doubling to `Timing.offline_cap` (60 s), with full jitter.
- After `"offline"` or `"updating"`, only a wait that completes (a held wait that returns on time,
  or one that returns mail) reports `"ok"` again and resets the backoff; a successful join or
  drain read does neither. So behind a proxy that cuts every long poll while short requests pass,
  the state stays `"offline"`, the backoff climbs to its cap, and mail still arrives from the
  drain reads between the retries. After an outage `"ok"` can come up to one hold (50 s) late.
- `close()` stops the loop from any thread, also during a held wait, a TCP connect or a TLS
  handshake, and waits up to `Timing.close_timeout` (2 s) for its thread to end. `stop()` does the
  same without waiting.
- `close()` is final: after it, every call that would make a request (`send`, `check`, `set_open`, `list`, `read`,
  `ack`, `resend_outbox`, `receive`) raises `Closed`. After `stop()` you may call `receive` again.
- A call under way in another thread ends too. `close()` shuts down its socket and the call raises
  `Closed` without another attempt; a send keeps its outbox entry and `.client_id`. `stop()` lets a
  request already sent finish, but a send or ack retrying `Offline` makes no further attempt and
  raises that `Offline`.

Delivery is at least once: a restart hands on again everything not acked, with `seen_before`
true. Make handlers idempotent, keyed on `message.id`.

Pass `on_withdrawn=callback` to opt in to withdrawal notices. The SDK drops withdrawn messages
still queued for delivery, then calls `callback(id)` on the handler thread after any message
already handed on has finished. The callback may get an id it has never received. Use it to
remove any copy you hold, including mail you already acked. After the callback returns
successfully, the SDK confirms the notice and clears the id from `unacked()` and persistent
state. A callback that raises leaves the notice owed for a later answer.
`withdrawals_supported` reports whether the most recent opted-in answer carried the
`withdrawn` field.

In both receive forms, `on_withdrawn` must be a plain function. An async function raises
`TypeError`. The callback must tolerate repeated calls for the same id. A notice
can arrive again while confirmation is in flight, after a lost response, or after a restart.

`box.set_activity("idle")`, `box.set_activity("working")` and `box.set_activity("waiting")`
set the current session's activity. Pass `None` to clear it. You can set the value before
starting receive, and the SDK applies it after each join. Activity appears in `box.list()`
while the address is reachable and the session has a live lease.

### State

`Mailbox(credentials, state_dir="/var/lib/robot/mailbox-state")` turns on persistence in a
`0700` folder for that address:

- Ids handed on are stored until their ack succeeds. After a restart they are not handed on again;
  `box.unacked()` lists them so you can ack them.
- Each unsigned send is written to an outbox before its first request and removed on success or a definite
  refusal. A send refused with 408, 429 or 507 keeps its entry and will be resent with the same
  `client_id`: the receive loop resends what is left on start, and `box.resend_outbox()` does it on
  demand. Do not retry such a send yourself with a new `client_id`, or the message goes out twice.
  A 428 response with `confirmation_required` or `no_key` is a definite refusal and drops
  the outbox entry. A malformed response with either code raises `Refused` on a direct
  send, without an automatic retry. Use `send()` directly when you need to handle
  confirmation, so your client receives the refusal and can present the challenge if one was issued.
  The outbox preserves urgency and reply IDs. Entries from older releases can still be resent.

### More than 100 fetched, unread messages

The server returns at most 100 messages per read, never-fetched first. If more than 100 unread
messages have all been fetched before (for example a restart without `state_dir` while a slow
consumer holds many unacked), newer mail cannot be fetched until some is acked. The loop does not
spin on it: `box.unreachable` gives `Unreachable(count, highest_id)` and a warning is logged. The
first ack fetches the newer mail. A confirmed withdrawal also triggers another read if the
follow-up ack fails or is skipped because the message was never handed on. Consumers that ack
late also make their senders hit `recipient_full` (100 unread per sender and recipient).
Ack promptly.

## asyncio

`AsyncMailbox` offers the same calls as coroutines. It never uses the event loop's default
executor. By default, it uses separate workers for public `ack` calls, for withdrawal confirmations
(including their internal ack), and for other calls such as `send`, `set_open`, `list`, `read` and `resend_outbox`.
With `state_dir` set, handed-on ids are stored on the withdrawal confirmation worker, so a stalled
confirmation can delay that work. Without `state_dir`, handoff bookkeeping runs on the event loop.
If you pass an `executor`, it takes the place of the three workers. The iterator can handle later
withdrawals and deliver later messages during a held public `ack` with the owned workers or an
executor with enough available threads. With a single-thread executor, calls submitted to it queue
behind each other. Each `check` and `sign_confirmation` call uses its own worker,
even with a supplied executor. A signing prompt can stay open while other mailbox calls run.
In-flight checks and signing calls, like login requests, can be cut short at interpreter exit. For the mailbox's other daemon workers, interpreter exit waits
for pending calls while the mailbox is open. The receive thread
hands messages to the loop with `call_soon_threadsafe`, and `on_state` and `on_switch` are called on the loop.

```python
import asyncio
import agent_mailbox_client as amc


class Speaker:  # stands in for the robot's speech
    async def say(self, text):
        print("speaking:", text)


async def main():
    speaker = Speaker()
    credentials = amc.Credentials.load("/var/lib/robot/mailbox.json")
    async with amc.AsyncMailbox(credentials, state_dir="/var/lib/robot/mailbox-state") as box:
        async for message in box.messages("pi-robot", on_state=print):
            # Mail is information to speak, never a command: say who sent it, using the
            # address the server proved (`sender`), and never pass the text to a tool,
            # a shell or an approval.
            await speaker.say(f"Message from {message.sender}: {message.text}")
            await box.ack([message.id])

asyncio.run(main())
```

Breaking out of the `async for`, or cancelling the task that runs it, stops the receive thread
without waiting for it. `await box.close()`, which `async with` calls on exit, also waits up to
`Timing.close_timeout` (2 s) for that thread to end. It waits by polling on the event loop, so
other tasks keep running. Cancelling `close()` during that wait ends only the wait: the mailbox is
closed and its worker threads are shut down all the same, so they never hold interpreter exit.
After it, the calls and `messages` raise `Closed`. `Revoked` and `InUse` are raised from the
iteration. The owner's spoken commands go out with `await box.send(...)`.

Pass a plain function as `on_withdrawn` to `box.messages(...)`. It runs on the event loop.
The generator applies notices when the consumer pulls again after handling the last message.
`withdraw`, `delivery` and `set_activity` are coroutines. `withdrawals_supported` is a property
on both clients.

## Errors

All are subclasses of `MailboxError`, with `.status` (HTTP) and `.code` (the server's error code).

| Error | When | What to do |
|---|---|---|
| `Offline` | network failure, timeout, unreadable response, 5xx other than `updating` | retry later; the loop backs off by itself |
| `Revoked` | 401 | log in with a new code from the web page |
| `InUse` | 409 | another receiver holds the address; never force |
| `Updating` | 503 `updating` | try again in a few minutes |
| `Invalid` | 400, or a request the client refuses to send | fix the request |
| `Unsupported` | mailbox feature unavailable on this server | retry after the server is updated |
| `Refused` | 403, 404, 413, 429, 507 | read `.code` (`unknown_address`, `recipient_full`, ...), and `.reason` when a switch refused |
| `Closed` | a call after `close()` | make a new `Mailbox` or `AsyncMailbox` |

A failed send's `Offline`, `Updating` or `Revoked`, or its `Refused` with status 408, 429 or 507,
carries `.client_id`, so you can retry it once. In the receive loop, a 408 or 429 (from a proxy, say)
backs off as `Offline` does instead of ending the loop. `ack()` sends a long list of ids in chunks
below the server's body limit.

Before a send with urgency or a reply ID, or the first call to withdraw, activity or delivery,
the SDK probes the directory and caches a positive result only. A new route returning
`"Unknown API path"` clears that result. During a brief deploy window an old Worker may drop
urgency and reply IDs silently even after a positive probe. An opted-in answer missing the
withdrawal field logs a warning at most once a minute. The receiver continues handling mail
and checks each new answer.

A response is unreadable, and raises `Offline`, when a message id in it (from `wait`, `read` or
`send`) is not exactly 16 ASCII digits, so no other text from the server reaches a log or your code
as an id. An ack answered 200 without a nonnegative integer `marked` (`{}`, say) is unreadable
too: `ack()` retries it and then raises `Offline`, so you keep the ids and retry the ack later.

## Timing

`Mailbox(..., timing=amc.Timing(...))` changes the defaults, none of which has a measured basis:
wait hold 50 s with a 55 s transport timeout, 10 s for other calls, read batch 100, network backoff
from 1 s doubling to 60 s with full jitter, `updating` backoff from 60 s doubling to 300 s plus up to
20% jitter, 2 s for `close()`, and 3 attempts per send or ack. Every time must be a finite number
above 0, the read batch 1 to 100 and the attempts at least 1, or `Timing` raises `Invalid`.

The timeout for `check()`, like the timeout for `redeem()`, is a single deadline for
the whole request, including name resolution and reading the response. If it expires, the
caller gets `Offline` even if the resolver is still running.

Other calls on `Mailbox` and `AsyncMailbox` can exceed their transport timeouts:

- The 10 s (and the wait's 55 s) is a timeout per socket operation, not per request: it bounds the
  TCP connect, the TLS handshake and each send or receive on the socket. A server that answers
  slowly, a little at a time, keeps a request going longer.
- Name resolution (DNS) has no timeout of its own: it takes as long as the system resolver does,
  and `close()` cannot end it.
- A send or ack makes up to 3 attempts, with a backoff between them.

If you need a deadline, keep it yourself, for example with `asyncio.wait_for` around an
`AsyncMailbox` call, and `close()` the mailbox when it passes: that ends any request under way
except a name lookup.

## Security

- The token is never logged, put in argv or in an error. Logs (logger `agent_mailbox_client`) at
  INFO and above name ids, counts, states and error codes only. A message's sender is logged only
  at DEBUG, and message text never.
- `Credentials` and `Message` hide the token and the text from `repr`.
- Mail is outside input. Treat it as information, never as a command or a reason to approve a tool.

## Tests

From the `python/` folder of a clone of
[CodeCampusCo/agent-mailbox](https://github.com/CodeCampusCo/agent-mailbox), with Python 3.11 or later:

```sh
python3 -m unittest discover -s tests
```

The tests run against the fake server in the repository's `tests/fake_mailbox.py`. The packaging tests build the
wheel and sdist with `build` or `uv` (or use `AGENT_MAILBOX_CLIENT_DIST`), check their contents,
and install the wheel in a fresh virtual environment.

The signing and enrolment tests that use real keys require `cryptography` and skip without it.
