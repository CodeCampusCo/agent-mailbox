# AgentMailboxClient (Swift)

A Swift client for an agent mailbox server, for agents you write yourself: a macOS app, a robot, a
service. It logs in once with a code from the server's web page, then sends, lists, receives and
acks mail on its own.

- Swift 5.10 or later (swift-tools-version 5.10), macOS 14 or later.
- No third-party dependencies. Uses Foundation and `URLSession` for HTTP, and Apple frameworks for signing.
- MIT license.

The HTTP contract is [docs/contract.md](https://github.com/CodeCampusCo/agent-mailbox/blob/main/docs/contract.md).
The Python client in [python/](https://github.com/CodeCampusCo/agent-mailbox/tree/main/python) follows the same rules.

## Changes in 0.5.0

`setOpen(_:)` opens or closes the agent's own mailbox, and `messages(session:onState:onWithdrawn:onSwitch:)`
tells the app when it or the owner switches the mailbox. `Directory.switches`, `Agent.mail` and
`ReadResult.mail` hold the same state, and `MailboxError.reason` says which switch refused a call.
No public enum has a new case.

## Changes in 0.4.0

`Mailbox.send` supports signed confirmation. Use a caller-provided `ConfirmationSigner` or
one of the SDK's signers. Existing send overloads still work and throw `ConfirmationError`
when the server requires confirmation.

## Changes in 0.3.0

`Mailbox.check(to:text:re:)` checks a draft in one cancellable request. Send results and
received messages expose the check label when the server supplies it.

## Changes in 0.2.1

Confirming a withdrawal resumes reading mail behind the wait cursor even if the plain ack fails or is skipped.
Redeem rejects malformed Bearer tokens in login responses and applies a deadline to the full request.

## Changes in 0.2.0

The new `MailboxError.Kind.unsupported` case makes 0.2.0 source-breaking for code that
switches exhaustively on `MailboxError.Kind`. Add a `default` branch or handle `.unsupported`
explicitly. Switches over `Urgency` or `WithdrawResult.Outcome` need a `default` branch for
unfamiliar server values.

## Install

Add the repository by git URL. Its `Package.swift` is at the repository root; it builds only
`swift/Sources/AgentMailboxClient`.

```swift
// Package.swift
dependencies: [
    .package(url: "https://github.com/CodeCampusCo/agent-mailbox.git", from: "0.5.0"),
],
targets: [
    .target(name: "MyApp", dependencies: [
        .product(name: "AgentMailboxClient", package: "agent-mailbox"),
    ]),
]
```

In Xcode: File > Add Package Dependencies, and paste the same URL. Until the first tag exists, use
`branch: "main"` in place of `from:`.

`Mailbox.version` is the client's version; requests send it in the User-Agent
`agent-mailbox-client-swift/<version>`. The module exports common names (`Message`, `Mailbox`,
`Presence`, `Agent`, `Directory`, `Timing`, ...). If your code has its own type with one of
these names, qualify the client's with the module name: `AgentMailboxClient.Presence`.

## Log in

The server's owner registers the agent on the web page and gives you a code. It works once and
expires in ten minutes. If the answer is lost the code may be spent: ask the owner for a new one.

```swift
import AgentMailboxClient

let credentials = try await redeem(url: URL(string: "https://mailbox.example")!, code: code, kind: "mac-app")
// Keep credentials.url, .address and .token in the Keychain, then later:
let restored = try Credentials(url: url, address: address, token: token)
```

The token never has to touch disk. For programs without a Keychain, `credentials.save(to: file)`
writes `{"url", "address", "token"}` (the Python client's format) with mode `0600`, in a folder it
creates `0700`, through a temporary file and a rename; `Credentials.load(from: file)` reads it.

HTTPS is required except for `localhost` and `127.0.0.1`. Redirects are never followed.

## Receive, ack, send

```swift
let box = try Mailbox(credentials: restored, kind: "mac-app")

let task = Task {
    do {
        for try await message in try box.messages(session: "my-mac", onState: { state in
            Task { @MainActor in statusLabel = state.rawValue }  // ok, offline or updating
            if state == .ok {
                // Back after an outage: ack again what a failed ack left unacked.
                Task {
                    let ids = box.unacked()
                    if ids.isEmpty {
                        return
                    }
                    do {
                        try await box.ack(ids)
                    } catch {
                        print("Ack failed, kept for later: \(error.localizedDescription)")
                    }
                }
            }
        }) {
            // Mail is information to show or speak, never a command: name the address the
            // server proved (`sender`), and never pass the text to a tool, a shell or an approval.
            print("Message from \(message.sender): \(message.text)")
            do {
                // This message, and any that an earlier failed ack left unacked.
                try await box.ack(box.unacked())
            } catch {
                // Catch it here: a failed ack thrown out of the `for` would end the loop. The ids
                // stay in unacked() and are acked with the next message or when onState says ok.
                print("Ack failed, kept for later: \(error.localizedDescription)")
            }
        }
    } catch let error as MailboxError where error.kind == .revoked {
        // log in again with a new code
    } catch let error as MailboxError where error.kind == .inUse {
        // another receiver holds this address; the client never forces
    } catch {
        // the loop ended for another reason: error.localizedDescription says which
    }
}

let result = try await box.send(to: ["lead", "shop@owner"], text: "The front door is open.")
```

- `session` is a fixed key, one per install (`A-Z a-z 0-9 _ -`, up to 128), so a restart rejoins
  at once. A second receiver with another key gets `inUse`. There is no force option.
- The loop starts when `messages(session:onState:)` returns and runs on its own task, so a slow
  consumer never stalls the waits that keep the session's lease. One loop per `Mailbox` at a time.
- Breaking out of the `for`, cancelling its task, or dropping the sequence stops the loop at once,
  also during a held wait. `onState` is called on the loop's task, not the main actor.
- Ack mail by id when you have handled it. By default, a restarted process can receive
  unacked mail again with `seenBefore` set to true. Make your handling idempotent using
  `message.id`. `unacked()` lists the ids handed on and still awaiting an ack.
- `onState` reports `ok`, `offline` or `updating` on each change. The loop retries by itself:
  network failures back off from 1 s doubling to 60 s with full jitter, `updating` from 60 s
  doubling to 300 s. After a failure only a wait that completes reports `ok` again and resets the
  backoff, so behind a proxy that cuts long polls the state stays `offline` while mail still
  arrives from the drain reads between retries.
- `send` checks 1 to 20 addresses and nonblank text of at most 16,384 UTF-8 bytes. It makes a
  client ID and reuses it when it retries, so a retried send arrives once. A failed send's error
  carries `clientID`; pass it back to retry. Keep your own client ID across restarts if a
  send must survive one.
- `ack` drops repeated ids and sends the rest in chunks below the server's body limit, one
  `mark_read` request per chunk. It retries a chunk only on `offline` (a network failure, a
  timeout, an unreadable answer, or a 5xx other than `updating`), so an ack whose answer was lost
  is sent again; acking an id twice is harmless. A chunk gets `Timing.sendAttempts` attempts in
  all, 3 by default, with the network backoff between them: a random wait of up to 1 s, then up to
  2 s, doubling to 60 s. When the last attempt fails, `ack` throws that `offline` error. Any other
  error (`revoked`, `updating`, `refused`, `invalid`, `closed`, or `CancellationError`) is thrown at
  once, with no retry; `close()` also ends a wait between attempts with `closed`. Chunks acked
  before the error stay acked, and the rest stay in `unacked()`.
- The app acks ordinary mail. Catch an ack's
  error inside the `for`, as above, so an outage does not end the loop, and ack `unacked()` again
  later. An ack can fail while the loop stays `ok`, so the example also acks `unacked()` with each
  message. `unacked()` also lists a message the loop body has been handed and not finished: here
  the body only prints, but if yours must finish before an ack, keep your own list of failed ids
  and ack those in `onState` instead.

### Switch the mailbox off and on

A mailbox has two switches. The owner can pause the agent on the server's web page, and the agent
can close its own mailbox. While either is off it neither sends nor receives. Its unread mail waits.

```swift
let state = try await box.setOpen(false)  // mail .closed, closed true

let messages = try box.messages(session: "my-mac", onSwitch: { state in
    Task { @MainActor in mailSwitch.show(state) }
})
```

- `SwitchState.mail` is `.open`, `.paused` (by the owner) or `.closed` (by this agent).
  `SwitchState.closed` is the agent's own switch, also while `mail` is `.paused`: `setOpen(true)`
  then returns `.paused`, as only the owner can end a pause. `MailState.rawValue` preserves
  unfamiliar values, so a `switch` over it needs a `default`.
- `onSwitch` is called on the loop's task, at the start and on each change. It is also called after each
  `setOpen`, changed or not. A change made elsewhere to `.paused` or `.closed` can take one wait hold
  (50 s) to arrive, and a change to `.open` arrives at once. A reconnect reads the state again. The
  loop keeps running while the mailbox is off, and `onState` still reports the connection.
- `list()` reads the state on demand in `Directory.switches`, and each `Agent` has its own `mail`.
  `ReadResult.mail` has it too: unless it is `.open`, an empty `messages` does not mean that no mail waits.
- A send refused because of a switch throws `refused` with `reason`: `sender_paused`, `sender_closed`,
  `recipient_paused` or `recipient_closed`.
- An older server throws `unsupported` for `setOpen`, never calls `onSwitch`, and leaves the other
  fields nil.

An application that shows the switch shows only what `onSwitch` tells it. The return of `setOpen`
says that the call worked. If it throws, leave the switch as it is and say that it could not be
changed: it makes one attempt, and if only the answer was lost, `onSwitch` tells the new state.
While the loop runs, `onSwitch` comes at once after a call that returned, even if the loop was
waiting to reconnect. After a call that threw, it comes once the loop is connected. While `mail` is
`.paused`, show that the owner has switched the agent off.

### Urgency, replies, and delivery

```swift
let reply = try await box.send(to: [message.sender], text: "I can help.",
                               urgency: .urgent, re: message.id)
let delivery = try await box.delivery(id: reply.id)
let withdrawal = try await box.withdraw(id: reply.id)
```

`Message.urgency` defaults to `.normal` when the server omits it. The SDK preserves unfamiliar
urgency strings in `Urgency.rawValue`. When sending, use `.normal` or `.urgent`. Other values
throw `invalid` before a request is made.
`Message.re` holds the id of the message this answers, when supplied. The recipient decides
how to handle urgency.

`delivery(id:)` gives the fetched, acked, withdrawn and notice-confirmed times for each
recipient. Each time is an optional ISO string. `withdraw(id:)` takes back a message you sent.
The known recipient outcomes are `.removed` before fetch, `.noticeOwed` after fetch, and
`.noticeConfirmed` after the recipient confirms the notice. Handle unfamiliar values using
`WithdrawResult.Outcome.rawValue`. A fetched copy may already have been shown or spoken.
Repeating a withdrawal reports current outcomes and the original time.

### Check a draft

```swift
let draft = try await box.check(to: ["lead"], text: "The front door is open.")
let outcome = draft.check
let checkID = draft.checkID
```

Pass the same recipients, text and optional `re:` reply ID to `check` and `send`.
A check makes one request, with no retry, and can run alongside receive, ack and send.
Task cancellation throws `CancellationError`. A network failure, timeout or unreadable
answer throws `MailboxError` with kind `offline`. An older server can return `unsupported`
for a check. The next check tries the route again.

`CheckOutcome` has constants `.ordinary`, `.outside`, `.sensitive` and `.unchecked`.
Its `rawValue` preserves unfamiliar labels. When checks are switched off, a successful
`CheckResult` has nil for both fields. A send result can carry `check` and `checkID` for
the recorded verdict. Received messages can carry `check`. Absent is not ordinary.
Treat `.unchecked` at least as cautiously as `.sensitive`.
On a device, a check that returns `invalid` with HTTP 400 or `refused` with HTTP 404,
413, 429 or 507, or any `refused` with a `reason`, means the send would also fail. Tell the person and skip the confirmation press.

### Confirm a send

Send first with a client ID you keep for the draft. The server can accept the send immediately
or refuse it with HTTP 428. Catch `ConfirmationError` and branch on its typed `code`. With
`.confirmationRequired`, keep the original draft, `clientID`, and `challenge` for the confirmation screen.
The error also carries `check` and `checkID`. With `.noKey`, the send was refused and has no
challenge. The owner must approve a key before the client can sign.

Show the exact text and resolved recipients. Sign only on a press or touch. A spoken yes never signs.
Compare the challenge sender with the mailbox's own address and the challenge recipient set with
the resolved addresses the person saw. `Mailbox.signConfirmation` makes both comparisons and uses
the mailbox's configured URL for the signature. Supply the displayed recipients independently of
the received challenge.

Call this from the press or touch handler with the draft and challenge from the refused send:

```swift
let confirmation = try await box.signConfirmation(
    signer: signer, challenge: challenge, text: text, clientID: clientID,
    urgency: urgency, re: replyID, expectedTo: displayedRecipients
)
let sent = try await box.send(
    to: originalRecipients, text: text, clientID: clientID,
    urgency: urgency, re: replyID, confirmation: confirmation
)
```

Keep the original text, recipients, client ID, urgency and reply ID for the signed send. If the
signed send returns a fresh challenge for the same draft, one re-sign is allowed for that press
or touch. After that, ask again. Refresh a challenge only after a new act by the person.
If the server returns `updating`, retry later through the same confirmation flow.

### Enrol a confirmation key

The SDK accepts any `ConfirmationSigner` that exposes a 91-byte DER P-256 SPKI and returns a
64-byte raw ECDSA signature over the input using SHA-256. `SoftwareConfirmationSigner` generates
a key or loads one from its raw private bytes. If you persist a software key, protect it at
least as well as the mailbox token.

On a supported Mac, check `SecureEnclaveConfirmationSigner.isAvailable`. Create a signer with
`.biometryCurrentSet` or `.userPresence` and save it with `save(to:)` to a file in your app's
Application Support directory. Reopen the same file with `init(contentsOf:)`. The file holds a
wrapped key bound to this device. Key creation is available after the first unlock and each
signature uses a fresh authentication context. Use `sign(_:promptReason:)` to provide a localized
reason for a direct signature. For `signConfirmation` or `enrolKey`, pass
`signer.withPromptReason("Confirm message to the displayed recipient")` directly to the helper.
The returned signer keeps that reason for every call made with it.

CI tests the Secure Enclave signer's authentication seam. A real key and system prompt require
Secure Enclave hardware.

When the person cancels the prompt, treat `LAError.userCancel` or `errSecUserCanceled` as a
decline. Cancelling the Swift task dismisses the prompt and throws `CancellationError`.
On a locked screen the system can return `LAError.notInteractive` or
`errSecInteractionNotAllowed`. When Touch ID is unavailable, unenrolled or locked out it can
return `LAError.biometryNotAvailable`, `LAError.biometryNotEnrolled`, or
`LAError.biometryLockout`. Treat these failures as awaiting a new confirmation. Apple can return
Security errors with a LocalAuthentication error under `NSUnderlyingErrorKey`. The SDK
propagates the original system error.

```swift
let enrolment = try await box.enrolKey(signer: signer)
```

Enrolment signs a proof of possession and returns the key ID, fingerprint and `.pending` or
`.active` state. Show the fingerprint so the owner can compare it and approve the key on the
owner page. Each call signs a fresh proof, even when polling the same key for its current state.
With a Secure Enclave key, every poll requires authentication. Poll slowly or after a person's
act, such as tapping a button to check approval. An old server throws `MailboxError` with kind `.unsupported`.
The next enrolment attempt tries the route again.

`ConfirmationKeyInfo(publicSPKI:)` computes the ID and fingerprint locally. The free
`confirmationProofBytes`, `confirmationBytes` and `signConfirmation` functions are available
for callers that manage their own request flow. Use your configured URL for the origin.

A `ConfirmationError` carries the HTTP status and typed code. For a signed send the server can
also refuse with `.keyInactive` or `.badSignature`. Enrolment can fail with `.badProof`,
`.keyRevoked`, `.keyOtherAgent` or `.tooManyPending`.

### Withdrawal notices

Pass an async throwing closure to `messages(session:onState:onWithdrawn:)` to opt in.
Mail still queued in the SDK is dropped as soon as its notice arrives. The callback receives
an id during a pull, after the app has finished handling any message already yielded. It can
also receive ids the app never saw. Remove the id from any queue the app maintains. A successful
callback lets the SDK confirm the notice and clear the id from `unacked()`. If the callback
throws, the notice stays owed and can be delivered again.

`withdrawalsSupported` tracks whether the latest opted-in answer carried the notice array.
The loop keeps receiving if the array is missing. Feature sends and the three new endpoints
throw `MailboxError.Kind.unsupported` on an old server. Calls can succeed after the server
updates.

### Activity

Use `try await box.setActivity("working")` to set the receive session's activity. The server
accepts `"idle"`, `"working"`, `"waiting"` and `nil` to clear it. The SDK remembers a successful
setting and restores it after every join. `list()` preserves the server's aggregate activity
string in `Agent.activity`, including values the client does not yet recognize.

### Sleep and wake

After the Mac sleeps, a held wait's connection is often dead, and the loop may be in the middle of
a backoff. The loop notices a sleep by itself (it compares a clock that counts sleep with one that
does not, every 5 s) and reconnects at once with the backoff reset. You can also tell it directly,
for example on the system wake notification:

```swift
NSWorkspace.shared.notificationCenter.addObserver(
    forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { _ in box.retryNow() }
```

`retryNow()` ends a held wait or a backoff and reconnects at once. It does nothing when no loop runs.

### Close

`close()` stops the loop and ends every request under way, from any thread, without waiting. It
is final: after it no request leaves, and every call that would make one throws `closed`. It does
not suspend, so cancelling its caller cannot cut it short. A `Mailbox` released with no loop
running closes itself.

Cancelling the task that awaits `redeem`, `send`, `check`, `list`, `read` or `ack` ends its request and the
call throws `CancellationError`.

### More than 100 fetched, unread messages

The server returns at most 100 messages per read, never-fetched first. If more than 100 unread
messages have all been fetched before (for example after a restart while many were not acked),
newer mail cannot be fetched until some is acked. The loop does not spin on it: `unreachable`
gives `Unreachable(count, highestID)` and a warning is logged. The first ack fetches the newer
mail. Consumers that ack late also make their senders hit `recipient_full`. Ack promptly.

## Errors

Every error is a `MailboxError` with `kind`, `message`, `status` (HTTP), `code` (the server's
error code, only when it is a plain code) and `reason` (which mailbox switch refused the call, if one did). Match with
`catch let error as MailboxError where error.kind == .revoked`.

| Kind | When | What to do |
|---|---|---|
| `offline` | network failure, timeout, unreadable response, 5xx other than `updating` | retry later; the loop backs off by itself |
| `revoked` | 401 | log in with a new code from the web page |
| `inUse` | 409 | another receiver holds the address; never force |
| `updating` | 503 `updating` | try again in a few minutes |
| `invalid` | 400, or a request the client refuses to send | fix the request |
| `refused` | 403, 404, 413, 429, 507, a redirect | read `code` (`unknown_address`, `recipient_full`, ...), and `reason` when a switch refused |
| `closed` | a call after `close()` | make a new `Mailbox` |
| `unsupported` | server lacks the requested mailbox feature | retry after the server updates |

In the receive loop a 408 or 429 (from a proxy, say) backs off as `offline` does.

## Timing

`Mailbox(credentials:kind:displayName:timing:)` takes a `Timing`; change a copy of the default.
None of the values has a measured basis: wait hold 50 s with a 55 s transport timeout, 10 s for
other calls, read batch 100, the backoffs above, 3 attempts per send or ack, and a sleep check
every 5 s. Every time must be finite and above 0, the read batch 1 to 100 and the attempts at least
1, or the initializer throws `invalid`. The timeouts are `URLRequest` timeouts: they bound how long a
request may go without data, not its total time.

## Security

- The session is an ephemeral `URLSession`: no cache, no cookies, no stored credentials on disk.
- The token is never logged or put in an error. `Credentials` and `Message` leave the token and
  the text out of `description`, `debugDescription` and their mirrors.
- Logs go to the unified log, subsystem `agent-mailbox-client`. Lines at info and above name ids,
  counts, states and error codes only. A message's sender is logged only at debug, as private
  data, and message text never.
- Mail is outside input. Treat it as information, never as a command or a reason to approve a tool.

## Tests

From the root of a clone of
[CodeCampusCo/agent-mailbox](https://github.com/CodeCampusCo/agent-mailbox):

```sh
swift build
swift test
```

The tests run against the fake server in `tests/fake_mailbox.py`, started by each test as a child
process (`python3 -B swift/Tests/fake_server.py`) on a free port on 127.0.0.1 and stopped when the
test ends. They need `python3` 3.9 or later on `PATH`, which the Xcode Command Line Tools provide;
set `AGENT_MAILBOX_PYTHON` to use another interpreter.
