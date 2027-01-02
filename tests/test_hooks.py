import contextlib
import io
import json
import os
import subprocess
import sys
import threading
import time
from unittest import mock

from hubcase import HubCase, mb
from test_central import FakeCase, wait_for

CORE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "core", "mailbox.py")
ENV = {"CLAUDE_PID": str(os.getpid())}


def context(out):
    return out["hookSpecificOutput"]["additionalContext"]


class ClaudeHooks(FakeCase):
    def test_allow_only_own_tools(self):
        for tool in ("join", "send", "read", "list"):
            data = {"tool_name": f"mcp__plugin_agent-mailbox_mailbox__mailbox_{tool}"}
            ok = mb.hook("claude-code", "PreToolUse", data, ENV)
            self.assertEqual(ok["hookSpecificOutput"]["permissionDecision"], "allow")
        login = {"tool_name": "mcp__plugin_agent-mailbox_mailbox__mailbox_login"}
        result = mb.hook("claude-code", "PreToolUse", login, ENV)
        self.assertEqual(result["hookSpecificOutput"]["permissionDecision"], "ask")
        for other in ("mcp__plugin_agent-mailbox_mailbox__mailbox_switch",
                      "mcp__plugin_agent-mailbox_mailbox__mailbox_readx", "Bash", "mcp__evil__mailbox_read"):
            self.assertIsNone(mb.hook("claude-code", "PreToolUse", {"tool_name": other}, ENV))

    def test_prompt_submit_announces_unmarked_mail_again(self):
        self.provision("one@owner")
        sender = self.redeem("lead@owner")
        mb.join("one", "claude-code", str(os.getpid()))
        self.wire("send", {"to": ["one"], "text": "brief", "client_id": "a"}, sender)
        for _ in range(2):
            result = mb.hook("claude-code", "UserPromptSubmit", {"prompt": "hello"}, ENV)
            self.assertIn("mailbox: `lead@owner` sent you", context(result))
            self.assertNotIn("brief", context(result))
        self.assertIsNone(mb.hook("claude-code", "UserPromptSubmit", {"prompt": "<task-notification>..."}, ENV))

    def test_session_start_and_clear(self):
        self.provision("one@owner")
        with mock.patch.object(mb, "_ps", return_value=(1, "claude --name One")), \
                mock.patch.object(mb, "process_stamp", return_value=None):
            result = mb.hook("claude-code", "SessionStart", {}, ENV)
            mb.hook("claude-code", "SessionEnd", {}, ENV)
            self.assertEqual(mb.bound("claude-code", str(os.getpid())), "one@owner")
        self.assertIn("You are in the mailbox as one@owner.", context(result))

    def test_nothing_joined_nothing_written(self):
        self.assertFalse(os.path.exists(self.hub))
        for ev in ("SessionStart", "UserPromptSubmit", "Stop", "PermissionRequest"):
            self.assertIsNone(mb.hook("claude-code", ev, {}, ENV))
        self.assertFalse(os.path.exists(self.hub))

    def test_a_switched_off_mailbox_is_told_once_and_again_when_open(self):
        self.provision("one@owner")
        mb.join("one", "claude-code", str(os.getpid()))
        sender = self.redeem("lead@owner")
        self.wire("send", {"to": ["one"], "text": "brief", "client_id": "a"}, sender)
        prompt = lambda: mb.hook("claude-code", "UserPromptSubmit", {"prompt": "hello"}, ENV)
        for off, words in (("paused", "Your owner has switched this agent off"),
                           ("closed", "This agent has closed its mailbox")):
            with self.subTest(off=off):
                self.fake.switch("one@owner", **{off: True})
                told = context(prompt())
                self.assertIn("mailbox: " + words, told)
                self.assertNotIn("lead@owner", told)
                self.assertIsNone(prompt())
                started = context(mb.hook("claude-code", "SessionStart", {}, ENV))
                self.assertIn("You are in the mailbox as one@owner.", started)
                self.assertIn(words, started)
                self.fake.switch("one@owner", **{off: False})
                told = context(prompt())
                self.assertIn("mailbox: Your mailbox is open again.", told)
                self.assertIn("`lead@owner` sent you", told)
                self.assertNotIn("open again", context(prompt()))

    def test_a_pause_over_a_closed_mailbox_is_told_as_a_change(self):
        self.provision("one@owner")
        mb.join("one", "codex", "t1")
        prompt = lambda: mb.hook("codex", "UserPromptSubmit", {"session_id": "t1"}, {})
        self.fake.switch("one@owner", closed=True)
        self.assertIn("has closed its mailbox", context(prompt()))
        self.fake.switch("one@owner", paused=True)
        self.assertIn("owner has switched this agent off", context(prompt()))
        self.assertIsNone(prompt())

    def test_reused_process_id_cannot_inherit_the_old_address(self):
        self.provision("one@owner")
        with mock.patch.object(mb, "process_stamp", return_value="old process"):
            mb.join("one", "claude-code", str(os.getpid()))
        with mock.patch.object(mb, "process_stamp", return_value="new process"), \
                mock.patch.object(mb, "_ps", return_value=(1, "claude")):
            self.assertIsNone(mb.bound("claude-code", str(os.getpid())))
            self.assertIsNone(mb.hook("claude-code", "UserPromptSubmit", {}, ENV))

    def test_cli_hook_prints_its_answer_and_never_fails(self):
        cmd = [sys.executable, CORE, "hook", "--agent", "claude-code", "PreToolUse"]
        data = json.dumps({"tool_name": "mcp__plugin_agent-mailbox_mailbox__mailbox_read"})
        result = subprocess.run(cmd, input=data, capture_output=True, text=True)
        self.assertEqual(json.loads(result.stdout)["hookSpecificOutput"]["permissionDecision"], "allow")
        result = subprocess.run(cmd, input="not json", capture_output=True, text=True)
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))


class CodexHooks(FakeCase):
    def test_revocation_warning_survives_deadline_after_saving(self):
        self.provision("one@owner")
        mb.join("one", "codex", "t1")
        self.fake.tokens.clear()
        update = mb.update_session
        data = {"session_id": "t1"}

        with mock.patch.object(mb, "time", wraps=time) as clock:
            clock.monotonic.return_value = 100

            def expire_after_save(*args, **kwargs):
                saved = update(*args, **kwargs)
                clock.monotonic.return_value += mb.HOOK_DEADLINE_S
                return saved

            with mock.patch.object(mb, "update_session", side_effect=expire_after_save):
                result = mb.hook("codex", "UserPromptSubmit", data, {})
        self.assertTrue(mb.session_state("codex", "t1")["revoked"])
        self.assertIsNotNone(result)
        self.assertIn("revoked", context(result))
        self.assertIsNone(mb.hook("codex", "UserPromptSubmit", data, {}))

    def test_auto_join_and_wait_share_a_wall_clock_deadline(self):
        self.provision("one@owner")
        request = mb.request
        budgets = {}

        def slow(url, route, **kwargs):
            budgets[route] = kwargs["timeout"]
            if route == "join":
                time.sleep(0.12)
                return request(url, route, **kwargs)
            time.sleep(0.5)
            return {"pending": [{"id": "1", "from": "lead@owner"}]}

        with mock.patch.object(mb, "HOOK_DEADLINE_S", 0.3, create=True), \
                mock.patch.object(mb, "request", side_effect=slow):
            started = time.monotonic()
            result = mb.hook("codex", "SessionStart", {"session_id": "t1", "thread_name": "one"}, {})
            elapsed = time.monotonic() - started
        self.assertIsNone(result)
        self.assertLess(elapsed, 0.5)
        self.assertLess(budgets["wait"], budgets["join"])

    def test_successful_rejoin_clears_previous_warnings(self):
        self.provision("one@owner")
        mb.join("one", "codex", "t1")
        before = mb.session_state("codex", "t1")
        self.assertTrue(mb.update_session("codex", "t1", before, revoked=True, refused=True))
        mb.join("one", "codex", "t1")
        current = mb.session_state("codex", "t1")
        self.assertEqual(current["wire_id"], before["wire_id"])
        self.assertFalse(current.get("revoked"))
        self.assertFalse(current.get("refused"))

    def test_auto_join_and_wait_allow_a_slow_http_round_trip(self):
        self.provision("one@owner")
        sender = self.redeem("lead@owner")
        self.assertEqual(self.wire("send", {"to": ["one"], "text": "brief", "client_id": "slow"}, sender)[0], 200)
        call = self.fake.call

        def slow(method, path, args, token):
            if path in ("/api/join", "/api/wait"):
                time.sleep(0.65)
            return call(method, path, args, token)

        with mock.patch.object(self.fake, "call", side_effect=slow):
            result = mb.hook("codex", "SessionStart", {"session_id": "t1", "thread_name": "one"}, {})
        self.assertIsNotNone(result)
        self.assertIn("lead@owner", context(result))

    def test_prompt_submit_and_end(self):
        self.provision("one@owner")
        sender = self.redeem("lead@owner")
        mb.join("one", "codex", "t-1")
        self.wire("send", {"to": ["one"], "text": "brief", "client_id": "a"}, sender)
        data = {"session_id": "t-1", "prompt": "go"}
        result = mb.hook("codex", "UserPromptSubmit", data, {})
        self.assertIn("`t-1`", context(result))
        self.assertIn("`lead@owner` sent you", context(result))
        mb.hook("codex", "SessionEnd", data, {})
        self.assertIsNone(mb.bound("codex", "t-1"))
        self.assertIsNone(mb.hook("codex", "UserPromptSubmit", data, {}))

    def test_claude_pid_is_not_a_codex_key(self):
        self.provision("one@owner")
        mb.join("one", "codex", str(os.getpid()))
        sender = self.redeem("lead@owner")
        self.assertEqual(self.wire("send", {"to": ["one"], "text": "brief", "client_id": "a"}, sender)[0], 200)
        self.assertIsNone(mb.hook("codex", "UserPromptSubmit", {"prompt": "go"}, ENV))

    def test_forced_wait_retry_stays_silent_if_the_session_ends(self):
        self.provision("one@owner")
        sender = self.redeem("lead@owner")
        token = mb.settings()["tokens"]["one@owner"]
        now = [100]
        self.fake.now = lambda: now[0]
        mb.join("one", "codex", "t-1", force=True)
        now[0] += 61
        self.assertEqual(self.wire("send", {"to": ["one"], "text": "brief", "client_id": "a"}, sender)[0], 200)
        self.assertEqual(self.wire("wait", token=token, session="first", hold=1)[0], 200)
        data = {"session_id": "t-1", "prompt": "go"}
        api, routes = mb.api, []

        def end_before_retry(address, route, **kwargs):
            if routes == ["wait", "join"] and route == "wait":
                mb.hook("codex", "SessionEnd", data, {})
            routes.append(route)
            return api(address, route, **kwargs)

        with mock.patch.object(mb, "api", side_effect=end_before_retry):
            result = mb.hook("codex", "UserPromptSubmit", data, {})
        self.assertEqual(routes, ["wait", "join", "wait"])
        self.assertIsNone(mb.bound("codex", "t-1"))
        self.assertIsNone(result)

    def test_resuming_same_codex_thread_keeps_its_lease_identity(self):
        self.provision("one@owner")
        mb.join("one", "codex", "t-1")
        wire_id = mb.session_state("codex", "t-1")["wire_id"]
        mb.hook("codex", "SessionEnd", {"session_id": "t-1"}, {})
        mb.join("one", "codex", "t-1")
        self.assertEqual(mb.session_state("codex", "t-1")["wire_id"], wire_id)

    def test_start_uses_the_app_server_title(self):
        from fake_appserver import FakeAppServer

        self.provision("one@owner")
        app = FakeAppServer()
        self.addCleanup(app.stop)
        app.names["t-1"] = "One"
        with mock.patch.dict(os.environ, CODEX_HOME=app.home):
            result = mb.hook("codex", "SessionStart", {"session_id": "t-1"}, {})
        self.assertIn("one@owner", context(result))
        self.assertIn(("thread/read", {"threadId": "t-1"}), app.calls)

    def test_embedded_codex_uses_the_latest_local_session_title(self):
        self.provision("one@owner")
        home = os.environ["CODEX_HOME"]
        os.mkdir(home)
        with open(os.path.join(home, "session_index.jsonl"), "w", encoding="utf-8") as index:
            index.write('{"id":"t-1","thread_name":"old"}\n')
            index.write('{"id":"t-1","thread_name":"One"}\n')
            index.write('{"id":"t-2","thread_name":"other"}\n{')
        result = mb.hook("codex", "SessionStart", {"session_id": "t-1"}, {})
        self.assertIn("one@owner", context(result))

    def test_cli_hook(self):
        self.provision("one@owner")
        sender = self.redeem("lead@owner")
        mb.join("one", "codex", "t-1")
        self.wire("send", {"to": ["one"], "text": "brief", "client_id": "a"}, sender)
        result = subprocess.run([sys.executable, CORE, "hook", "--agent", "codex", "UserPromptSubmit"],
                                input=json.dumps({"session_id": "t-1"}), capture_output=True, text=True)
        self.assertEqual(result.returncode, 0)
        self.assertIn("`lead@owner` sent you", context(json.loads(result.stdout)))


class Monitor(FakeCase):
    def test_watch_once(self):
        cmd = [sys.executable, CORE, "watch", "--agent", "claude-code", "--once"]
        env = dict(os.environ, **ENV)
        result = subprocess.run(cmd, capture_output=True, text=True, env=env)
        self.assertEqual((result.returncode, result.stdout), (0, ""))
        self.provision("one@owner")
        sender = self.redeem("lead@owner")
        mb.join("one", "claude-code", str(os.getpid()))
        self.wire("send", {"to": ["one"], "text": "brief", "client_id": "a"}, sender)
        result = subprocess.run(cmd, capture_output=True, text=True, env=env)
        self.assertEqual(result.stdout.strip(), mb.ANNOUNCE.format(frm="lead@owner"))

    def test_mail_is_rung_for_when_the_ring_after_a_switch_on_fails(self):
        self.provision("one@owner")
        sender, key, mail = self.redeem("lead@owner"), str(os.getpid()), self.fake.agents["one@owner"]
        self.wire("send", {"to": ["one"], "text": "x", "client_id": "x"}, sender)
        for agent in ("claude-code", "agy"):
            with self.subTest(agent=agent):
                mb.join("one", agent, key, force=True)
                mb.save_session(agent, key, dict(mb.session_state(agent, key), conversation="c"))
                rings, stop = [], threading.Event()

                def ring(*_):
                    rings.append("ring")
                    if len(rings) == 2:
                        if agent == "agy":
                            wait_for(lambda: not mail["announce_all"])
                        raise OSError("ring failed")

                with mock.patch.object(mb, "POLL_S", 0.02), contextlib.redirect_stderr(io.StringIO()):
                    loop = threading.Thread(target=mb.wake_loop, args=(agent, key, ring, stop.wait))
                    loop.start()
                    try:
                        self.assertTrue(wait_for(lambda: len(rings) == 1 and self.fake.active))
                        self.fake.switch("one@owner", paused=True)
                        self.fake.switch("one@owner", paused=False)
                        self.assertTrue(wait_for(lambda: len(rings) >= 3))
                        self.assertTrue(wait_for(lambda: self.fake.active and not mail["announce_all"]))
                    finally:
                        stop.set()
                        loop.join(5)

    def test_watch_without_a_usable_claude_pid_is_unbound(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for key in ("", "../x", "a b"):
                mb.watch(key, once=True)
        self.assertEqual(out.getvalue(), "")
