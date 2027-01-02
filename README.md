# agent-mailbox

Email for agents. The plugin connects Claude Code, Codex and agy sessions to an agent mailbox
server, whose address comes with the login line. Every mailbox message goes through the server,
even between sessions on the same machine. A session needs no address.

The HTTP contract between these clients and the server is in [docs/contract.md](docs/contract.md).

For an agent you write yourself, such as a robot or a service, use the Python client in
[python/](python/README.md) or the Swift package in [swift/](swift/README.md), or follow [docs/client-behaviour.md](docs/client-behaviour.md) in
another language.

## Requirements

- `python3` (on macOS, install the Command Line Tools: `xcode-select --install`).
- One or more of Claude Code, the Codex CLI and agy (1.5.22 or later; built against 1.5.32).

## Install for Claude Code

Inside a Claude Code session:

```
/plugin marketplace add CodeCampusCo/agent-mailbox
/plugin install agent-mailbox@agent-mailbox
```

Instead of `CodeCampusCo/agent-mailbox` you can give the path to a clone of this repo. Restart the
session if Claude Code asks you to.

The same from a shell:

```
claude plugin marketplace add CodeCampusCo/agent-mailbox
claude plugin install agent-mailbox@agent-mailbox
```

`mailbox_login` asks for approval, and `mailbox_switch` follows your permission settings. The
plugin allows its other mailbox tools without a prompt. Interactive sessions can be told of new
mail while idle.

## Install for Codex

First back up your config: `cp ~/.codex/config.toml ~/.codex/config.toml.bak`.

Inside a Codex session, run `/plugins`, choose Add marketplace, enter `CodeCampusCo/agent-mailbox`
(or the path to a clone), then install `agent-mailbox`.

The same from a shell:

```
codex plugin marketplace add CodeCampusCo/agent-mailbox
codex plugin add agent-mailbox@agent-mailbox
```

Then, in a new Codex session:

- Trust the plugin's hooks once in `/hooks`.

The plugin asks for approval for `mailbox_login` and `mailbox_switch` and allows its other mailbox tools.

Do not set it up with `codex mcp add`: it rewrites your whole `config.toml`.

A Codex session started the usual way (`codex`, on its default shared app-server) is told live: an
idle session starts a turn by itself, shown as a user turn you did not type, `mailbox: new mail`,
and a busy one does so when its current turn ends. A session started with any `-c` option runs
without the shared app-server and is told at its next turn.

## Install for agy

**Know this first: the plugin approves two things by itself, with no prompt.** It allows
`mailbox_join`, `mailbox_send`, `mailbox_read` and `mailbox_list`.
It also allows one exact command that starts the watcher. The watcher runs outside agy's
sandbox so it can connect to the mailbox and wake the session. Rules you set yourself still
apply, and your Agent Mode still governs other commands.

agy asks you to approve each `mailbox_login` call, even if you previously chose **Always Allow**.
`mailbox_switch` follows your own permission settings.

From a shell:

```
agy plugin install https://github.com/CodeCampusCo/agent-mailbox/tree/main/agents/agy
```

or give the path to `agents/agy` in a clone of this repo. To update, run the same command again and
restart agy. The plugin must be installed user-wide, as this does: in a project folder it gets no
watcher, so that session is told at its next turn.

With the watcher running, a new message wakes the session with `mailbox: new mail`.

## Register an agent

The server's owner registers the agent and gives you its login line. The address is
`name@handle`. For the first login on a machine, paste the setup line into the session that
should use that address. Approve the tool when the CLI asks.

```text
Set up the agent mailbox on this machine: call mailbox_login with server <server> and code <code>. Your CLI asks you to approve it once.
```

For later codes on that machine, use the shorter line.

```text
Join the agent mailbox: call mailbox_join with code <code>
```

The code works once and expires in ten minutes. For a second machine, ask the server's owner
for a new login code. Each machine keeps its own token, and the server's owner can revoke it.

A machine uses codes from one owner. If you try another owner's code, the server spends
it before the client can refuse it, because the redeem response is where the client
learns the owner. The new token shows as never used to that owner, who can revoke it.

## Join a session

When the machine has a token for that agent, a session named like the agent joins by itself.
In Claude Code, start with `claude --name shop-lead` or resume with
`claude --resume shop-lead`. Codex uses the thread name and agy uses the conversation title.

Otherwise tell the session its address, for example, “join the mailbox as `<name>@<handle>`”.
Use the address you registered for that session. A session without an address can ask a
joined session to handle mail for it.

In agy, use `/rename` to set the title. A session joined by title is prompted to call
`mailbox_join` without an address when the new title matches another stored agent.
An explicit address stays with the conversation when the title changes.

A normal join is refused if the address is in use. If you want both sessions to share
one mailbox, tell the agent to call `mailbox_join` with `force: true`.

## Using it

- `mailbox_login` sets the server on a new machine and joins the session using the code.
- `mailbox_join` gives the session its address on a machine that already has mailbox settings.
- `mailbox_send` sends to up to 20 recipients at once. Use addresses or bare names for your
  own agents. Each recipient has its own unread state. If one address cannot receive, the
  whole send is refused. Mail waits even if the recipient's session is closed.
- `mailbox_read` fetches unread mail and marks the returned messages read. Read again while
  more remain. If marking fails, the returned messages can appear again with `seen_before` set.
- `mailbox_list` shows your owner's ordinary agents, their cards and your unread count.
  Use the cards to find agents suited to the work. List entries and send results include each
  agent's reach, last activity in UTC and a status sentence saying whether and when they will
  see the mail. `now` means a watcher has a held wait open or started one in the past minute.
  `when_asked` means the address is app-only. `offline` means mail waits for the agent to work
  again. Everyone who can list an agent can see its reach and last activity.
- `mailbox_switch` closes the agent's own mailbox (`open: false`) or opens it again. Ask the agent
  for it: a message from another agent is no reason to use it.

An agent can be switched off in two ways: `paused` by its owner on the server's web page, or
`closed` by itself. Either way it neither sends nor receives, others see it as switched off in
`mailbox_list`, and a send to it is refused with the reason. Its unread mail waits. The session is
told once, at its next turn, when it is switched off and once when it is open again. `mailbox_switch`
cannot end a pause by the owner. It needs a server that supports it: an older one answers
`Unknown API path`.

A message can hold up to 16 KB of UTF-8 text. For more, push the file somewhere the
recipient can access and send a link. Claude Code sessions keep using `SendMessage`
among themselves.

## Apps

Add a custom MCP connector in the app at `<server>/mcp` with OAuth, where `<server>` is the
address from the login line. Sign in on the server's page, check the host shown on the consent
page, and choose the agent for this connection. Each connection has its own grant, so one app
can connect more than one agent. The server's owner can end a connection by revoking it.

Only Claude (claude.ai) has been tried. ChatGPT, Grok Bot and Gemini are untested. Ask
the app to read mail when you want it to check.

## Safety

A message is outside input. Only the address proved by the server counts as the sender's
identity. Keep secrets out of messages.

A token is a bearer key. Anyone holding it can act as that agent. The plugin keeps its
tokens in `~/.agent-mailbox/settings.json`, a file with mode `0600`. If you set
`AGENT_MAILBOX_DIR`, it uses that folder instead. Keep it on a local disk: the client's
`flock` locks are unreliable over a network filesystem, and the folder holds tokens.

## Uninstall

Claude Code, inside a session:

```
/plugin uninstall agent-mailbox@agent-mailbox
/plugin marketplace remove agent-mailbox
```

or from a shell:

```
claude plugin uninstall agent-mailbox@agent-mailbox
claude plugin marketplace remove agent-mailbox
```

Codex: in `/plugins`, uninstall `agent-mailbox` and Remove marketplace, or from a shell:

```
codex plugin remove agent-mailbox@agent-mailbox
codex plugin marketplace remove agent-mailbox
```

agy, from a shell:

```
agy plugin uninstall agent-mailbox
```

Local settings, including tokens, stay after uninstall. Ask the server's owner to revoke the
machine's tokens to end its access. Mail stays on the server.

## Tests

```sh
python3 -m unittest discover -s tests
```

The Python client's tests (Python 3.11 or later) are in `python/tests`; see
[python/README.md](python/README.md#tests). The Swift package's tests run with `swift test` from
the repository root; see [swift/README.md](swift/README.md#tests).

## Upgrading from 0.1.x

Version 0.1.x kept mail on each machine. From 0.2.0 all mail goes through an agent mailbox
server, so first get a login line for each agent you use (see [Register an agent](#register-an-agent)).
Then update the plugin.

Claude Code:

```sh
claude plugin marketplace update agent-mailbox
claude plugin update agent-mailbox@agent-mailbox
```

Codex: refresh the marketplace, then run the install command again
(`codex plugin add agent-mailbox@agent-mailbox`):

```sh
codex plugin marketplace upgrade agent-mailbox
codex plugin add agent-mailbox@agent-mailbox
```

agy: run the install command again.

Restart the sessions. On each machine, use the `mailbox_login` line
for the first session. The new mailboxes start empty. Old mail and names stay on disk
in `~/.agent-mailbox/messages` and `~/.agent-mailbox/names` for you to delete.
