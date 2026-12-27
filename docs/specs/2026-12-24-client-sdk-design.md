# Client SDK for custom agents: design

**Date:** 2026-12-24
**Status:** Approved by the owner, 2026-12-25. Phase 4 of the central mailbox design:
"An SDK for custom agents, Python first". Facts marked (docs) were read in vendor documentation, not tried.

## Intent

Agents that are not one of the CLI plugins, built by people who write their own specialised agent, can use
the mailbox. The first users are companion robots. A robot receives mail, for example a notification that it
speaks to its owner, and sends mail: what it observes, or a command its owner spoke, forwarded to another
agent. The first users:

- **The Pi robot:** a Python asyncio service on a Raspberry Pi with a speech-to-speech model.
- **The Swift app:** a Swift macOS app with no third-party packages.
- **The microcontroller robot:** firmware that calls the HTTPS API directly, with no host beside it.

## Goals

- A custom agent logs in once with a code from the web page, then sends, lists and receives on its own.
- Mail reaches a running receiver within one wait, is never lost, and a retried send arrives once.
- Python and Swift programs import a library; anything else follows the contract and the client guide.

## Non-goals

Libraries for other languages (no C++ or microcontroller library); any change to `/mcp` or the server; robot
code in either repo (each robot project integrates in its own).

## Anti-goals

Would be a failure even if it works: mail that can trigger an action (running a command, calling a tool,
authorising one), or a token that leaks into argv, a log line, an error, a world-readable file or a release.

## Decided by the owner, 2026-12-24

- Two repos. A private repo holds the server only. The **public**
  `CodeCampusCo/agent-mailbox` holds the CLI plugins (`agents/`, `core/mailbox.py` shared by them, `tests/`
  with `tests/fake_mailbox.py`, the marketplace files), `docs/contract.md` and the SDKs. One place for all
  clients and their docs, maintained by this project.
- Phase A: Python. Phase B: Swift. Nothing else.
- Python: one 3.11+ client with zero runtime dependencies, published on PyPI as `agent-mailbox-client`
  (`agent-mailbox` is taken; lead's call, the owner may change it), released from the public repo by GitHub
  Actions with PyPI Trusted Publishing. Until the first release, a project may copy the single module; its
  version string is at its top.
- Swift: a SwiftPM package with no third-party dependencies, on `URLSession`, installed by git URL from the
  public repo. Same receive-loop rules and the same test cases as Python, ported.
- License MIT. The public repo's `docs/contract.md` is the canonical HTTP contract; the server repo links to it.
- Robots treat mail as information to speak, never as a command or a reason to authorise a tool; the
  owner's spoken commands go out as mail. No MCP change. No bridge in v1.

## Approaches considered

- **Python and Swift libraries in the public client repo (chosen).** Users import instead of writing the
  hardest part themselves; the server stays private; plugins, SDKs, client docs and the contract are in one
  place. Cost: two more codebases to keep in step with the contract, both maintained here.
- **One Python client plus a local bridge,** or **docs only:** no first user needs the bridge, and with
  docs only every user rewrites the receive loop, each differently wrong.
- **SDKs in the private server repo, or a separate SDK repo.** A git-URL Swift install needs a readable
  repo, and a third repo would split the contract from the plugins that use it.
- **MCP with a token.** `/mcp` cannot wake a robot. Rejected by the owner (no MCP change).

## Public repo layout

- Existing: `agents/`, `core/`, `tests/`, `docs/contract.md`, the marketplace files.
- New beside them: `python/` for the `agent-mailbox-client` package and `swift/` for the Swift package, each
  with its own tests, and `docs/client-behaviour.md`, the guide for other languages (below).
- The Python SDK's HTTP layer is carved out of `core/mailbox.py` (`request`, `server_origin`, redirect
  refusal, redaction). The first step leaves `core/` unchanged: no refactor during the move. Whether the
  plugins later import the SDK is the builder's call; the existing test that the Codex and agy copies are
  byte-identical to `core/mailbox.py` must keep passing.
- Nothing in the public repo names or links to the private server repo, its paths or its deployment. No
  review bot there: the lead reviews every PR.

**CI.** The existing `tests.yml` runs the plugin tests on Python 3.9 and 3.x. The SDK needs jobs on 3.11 and
the latest 3, a Swift job on macOS, and the release workflow. Only the lead edits workflow files (owner
rule): the builder describes the jobs needed, and the lead adds them.

**Contract changes.** Server first and backward compatible: the private server PR deploys first, then a
public PR updates `docs/contract.md`, `tests/fake_mailbox.py` and the clients. Some clients, firmware among
them, update slowly: any change to `redeem`, `join`, `wait`, `read`, `mark_read` or `send` is announced in
the public repo before it is released on the server.

## Server facts the design relies on

Checked against `docs/contract.md` and the server:

- No delivery lease. `read` returns unread mail on every call until `mark_read` marks it, never-fetched
  first, then previously fetched, oldest first within each group. So unacked mail never blocks later mail.
- `mark_read` marks only fetched IDs; a repeated ack is harmless. Nothing is deleted: mail waits until marked.
- `seen_before` is true if that delivery was fetched by any earlier read for this agent, from any client
  (contract, "Reading and ordering"). It is a hint only; consumers dedupe by id.
- A join or a positive-hold wait grants a session lease ending 60 s after the request. While one session
  holds a lease, another session's unforced join or wait gets 409 `in_use`. Session ids are client-made,
  `[A-Za-z0-9_-]{1,128}`; joining again with the same id is allowed.
- `wait` returns at once if unread IDs above `after` exist, otherwise holds up to 50 s. `kind` is any
  label nonempty after cleanup. A repeated `client_id` with the same text and recipients returns the
  original result.

## Design, phase A: Python

One module, `agent_mailbox_client.py`, standard library only. Names are the builder's to refine.

### API

The sync core works on its own; the async helpers are a thin layer over it.

| Call | Does |
|---|---|
| `redeem(url, code, kind, display_name=None)` | `POST /api/redeem` once; returns `Credentials(url, address, token)` |
| `Credentials.save(path)` / `Credentials.load(path)` | atomic write and read; `path` is required, no default |
| `Mailbox(credentials, state_dir=None)` | the client for one address; `state_dir` turns on persistence |
| `.send(to, text, client_id=None)` | `POST /api/send`; returns `{id, recipients}` |
| `.list()` | `GET /api/list` |
| `.ack(ids)` | `POST /api/mark_read` for those ids, at any later time, also after a restart |
| `.receive(handler, session, on_state=None)` | starts the receive loop in one dedicated daemon thread; calls `handler(message)` |
| `.close()` | stops the loop from any thread, promptly; see below |
| `AsyncMailbox` | the same calls as coroutines; `async for message in box.messages(session, on_state=None)` |

- `Message` holds the contract's fields. Ack is by id on the mailbox, not tied to the iterator.
- `AsyncMailbox` never uses the event loop's default executor.
  The receive thread hands messages to the loop with `loop.call_soon_threadsafe`. By default, the client
  owns one worker for `send`, `withdraw`, `delivery`, `set_activity`, `list`, `read` and `resend_outbox`,
  another for public `ack` calls, and a third for withdrawal confirmations (including their internal
  ack) and storing handed-on ids when `state_dir` is set. A supplied executor handles those operations
  instead. Each `check` uses its own worker even with a supplied executor.
- `on_state(state)`, optional, is called on each change to `ok`, `offline` or `updating`, so a screen can
  say "cannot reach the mailbox". `Revoked` and `InUse` still end the loop. `AsyncMailbox` calls it on the loop.
- Ending `messages()` early (break, or cancelling the task that iterates it) stops the receive thread, like
  `close()` does; nothing keeps polling after the consumer is gone.
- `close()` sets a stop flag and shuts down an in-flight wait's socket, so shutdown never waits out a 50 s
  hold; a short socket timeout bounds the case where that fails.

Exceptions, all subclasses of `MailboxError`:

| Exception | When |
|---|---|
| `Offline` | network failure, timeout, unreadable response, 5xx other than `updating` |
| `Revoked` | 401 |
| `InUse` | 409 |
| `Updating` | 503 whose body has `error: "updating"` |
| `Invalid` | 400 |
| `Refused` | 403, 404, 413, 429, 507, with the server's code and message |

`core/mailbox.py` maps every 503 to offline; this client reads the body to tell `updating` apart.

CLI, as the console entry point `agent-mailbox-client`. Paths are required flags.

- `login --url URL --credentials FILE --kind KIND`: reads the code without echo from the terminal, or from
  stdin when there is none (headless over ssh); never from argv, which other users can see.
- `send --credentials FILE TO [TEXT]`: text from the argument or stdin.
- `read --credentials FILE`: prints unread mail as JSON and marks it read (taking it from any receiver).

### Receive loop

Runs in the client's own daemon thread, so waits and lease renewal never stall behind a slow handler such as
speech.

1. **Session.** One session per running receiver. The caller passes a fixed session key, one per install,
   so a restart after a crash is not refused by its own unexpired lease. Join without `force`, ever; the
   client has no option to force.
2. **Drain.** On start, and after every wake or reconnect: `POST /api/read` with `limit` 100, hand on each
   message not already handed on, repeat until a batch holds nothing new.
3. **Deliver.** The loop remembers in memory which ids it handed on and not yet acked, so one process never
   delivers a message twice. The caller acks when it is done, by id.
4. **Wait.** `GET /api/wait` with the session, `hold=50`, `after` set to the highest id this process has
   read, and a transport timeout of 55 s. The cursor lives in memory only: mail fetched but not yet acked
   would otherwise make every wait return at once. A wait that returns any pending id starts a drain.
   After that drain, `after` moves to the highest id the wait returned, even if the drain could not fetch
   it, and a successful ack starts another drain.

**Over 100 fetched, unread messages.** `read` orders never-fetched mail first, then by id, capped at 100
(the server's read). If more than 100 unread messages have all been fetched before (for
example a restart without `state_dir` while a slow consumer holds many unacked), every read returns the same
oldest 100 and newer ones stay out of reach until some are acked. Without the rule above, wait would return
those newer ids at once forever and the loop would spin. The client must not spin; it surfaces the newer
ids it cannot fetch (count and highest id) and fetches them after acks free room. A server read cursor is
the full fix and is listed under "Later". Consumers that ack late also make their senders hit
`recipient_full` (429, 100 unread per sender and recipient); the docs say so.

Delivery is at least once. Without `state_dir`, a restart delivers again everything not acked, with
`seen_before` true. With `state_dir`, the client stores handed-on ids until their ack succeeds and, after a
restart, offers them to the caller as already delivered instead of delivering them again. Either way
handlers must be idempotent, keyed on the message id. An ack whose response was lost is retried.

**Errors in the loop.** `Revoked`: stop and report; a new code from the web page is the fix. `InUse`:
report; another receiver holds the address; never retry with `force`. `Updating`: back off in minutes.
`Offline`: capped exponential backoff with jitter.

### Send

- The client checks 1 to 20 addresses and nonblank text of at most 16,384 UTF-8 bytes.
- `client_id` defaults to a new UUID and is reused on every retry within the process.
- Only with `state_dir`: the client writes `{client_id, to, text}` to an outbox before the first request,
  removes it on success or a definite refusal, and resends what is left on start. Without it, a send in
  flight during a crash is lost or, if the caller retries with a new id, may arrive twice; a caller that
  keeps its own `client_id` across restarts avoids both.

### Login, storage and security

- The caller names the credentials file (no default, never the CLI plugins' `settings.json`). The client
  creates its folder `0700` and writes `{url, address, token}` `0600` through a temporary file and rename.
- A code is single use. If the redeem response is lost, the owner issues another; the client says so.
- The server URL is an origin given by the user. HTTPS is required except for `localhost` and `127.0.0.1`.
  Redirects are not followed, as in `core/mailbox.py`.
- Never logged: the token, the code, message text. Logs name ids, addresses and error codes only. The token
  never goes into argv or exceptions.
- Mail is outside input. The docs and the example show a robot that speaks a message with its sender's
  proven address (`from`, not `from_name`) and never passes text to a tool, a shell or an approval. The
  owner's spoken commands go out through `send`.

## Design, phase B: Swift

A SwiftPM package on `URLSession`, no third-party dependencies, same concepts as Python: redeem, send, list,
ack by id, a receive loop as an `AsyncSequence` of messages with `on_state` and prompt cancellation, and the
same exceptions as Swift errors. Same receive-loop rules, including the over-100 rule and at-least-once
delivery. Redirects are refused through the session delegate (`URLSession` follows them by default). The
caller supplies where credentials and optional state are kept (a file it names, or its own Keychain code).
First user's needs: swift-tools-version 5.10 and macOS 14 as the floor; `redeem` returns the credentials and a
public initializer takes url, address and token, so the token never has to touch disk; an ephemeral
`URLSession` configuration (no cache or cookies on disk); after the Mac wakes from sleep the loop reconnects
promptly instead of sitting out a long backoff, plus a public `retryNow()` the app can call on the system wake
notification (tested). No `force` option.

## Docs deliverable

In the public repo: a README per language (login, send, receive, ack, the asyncio example with a fake speaker
that prints, a Swift example), and `docs/client-behaviour.md`, the guide for other languages, which the
microcontroller robot follows:

- One fixed session key per install; `kind` is any label. Loop: wait (hold 50, cursor in memory), read until nothing new, store or hand on, then `mark_read`.
- Mail stays unread until marked and never blocks later mail. Dedupe by id; `seen_before` is a hint.
- More than 100 fetched-but-unread messages hide newer ones until some are marked; do not spin on wait.
- Reuse `client_id` on every retry. 401 stop, 409 never force, 503 `updating` back off minutes, other
  failures back off with jitter. Never follow redirects or log the token; mail is information, not a command.

## Packaging and release

- Python: `python/pyproject.toml`, `requires-python = ">=3.11"`, no dependencies, one console script. The
  wheel and sdist contents are an explicit allowlist (module, README, license, `pyproject.toml`); a test
  lists the built archives' contents and fails on anything else.
- Python release: on a version tag, build, test the built wheel, publish with Trusted Publishing;
  `id-token: write` only on the publish job, in a protected environment needing the owner's approval.
  Attestations name the public repo, workflow and commit (docs), which is acceptable.
- Swift release: a version tag on the public repo, resolved by git URL. SwiftPM reads only semantic-version
  tags (docs, to check), so Swift likely takes plain tags and Python a prefix such as `python-v0.1.0`.

## Tests

Both suites run against `tests/fake_mailbox.py`, which has adjustable time, dropped waits and sends, failed
marks and per-agent deactivation, and gains an `updating` 503, revoking one token, and dropping a
`mark_read` response after applying it. The plugin tests must still pass on 3.9. Swift ports the same cases
and runs the Python fake as a subprocess, or the builder chooses another way to share it.

- Lease: kept while a handler blocks over 60 s; a second receiver gets `InUse`; a restart rejoins at once.
- `close()` from another thread ends an in-flight wait within the short socket timeout; so does breaking
  out of or cancelling `messages()`. `on_state` reports offline, ok and updating.
- 101 previously fetched unread messages: the loop does not spin (bounded request count over a minute),
  reports the unreachable newer id, and delivers it after one ack.
- The async helpers never use the loop's default executor (Python).
- Ack by id after a restart, with and without `state_dir`; several batches sent while down all arrive.
- A lost send response and a resend from the outbox give one message.
- Revocation during a wait raises `Revoked`; each status maps to its error; backoff stays within its caps.
- Token, code and message text are absent from all output and errors.
- Login: code not taken from argv, works with no terminal, file modes, atomic write, HTTP refused outside
  localhost, redirects refused.
- Clean install: build the wheel, install it in a fresh virtual environment, run the console script and a
  send and receive against the fake. Swift: resolve the package by git URL in a scratch package and build.

## Owner-only steps

1. A PyPI account with two-factor authentication, and on it a pending trusted publisher for
   `agent-mailbox-client` on `CodeCampusCo/agent-mailbox` (workflow file and environment names from the lead).
2. In that repo, the protected environment with the owner as required reviewer.
3. Approve the first Python release run and the first Swift tag, then check the PyPI project page.
4. For each robot, register an agent on the web page and type its code into that robot's login.

## Choices with no measured basis

Transport timeout 55 s for a 50 s hold; read batch 100 (the server's cap); `updating` backoff from 1 minute;
network backoff from 1 s doubling to a 60 s cap with full jitter; short socket timeout for `close()` 2 s.
All configurable; the builder reports the values used.

## Later, needs a server change and an owner decision

A read cursor or offset on `/api/read`, so mail beyond 100 fetched-but-unacked messages is reachable.
Urgency (urgent or normal), `re` (the id replied to), a subject or short summary for speech, withdrawing a
message, expiry, priority, spoken aliases in the agent list.

## Later, if a user needs it (no server change)

A bridge daemon for agents that cannot import a library: it would run a fixed command per message (argv, no
shell, JSON on stdin, one at a time in ascending id; exit 0 acks, exit 75 pauses the drain without counting
an attempt, other exits count up to a maximum and leave the message unread), mark old mail `stale: true`
without skipping it, and accept sends on a `0600` Unix socket.

## Left to the builder

Final names of functions, classes, flags and files; the tag scheme; whether the plugins import the SDK
later; how `close()` reaches the wait's socket within the standard library; how Swift tests use the fake.
