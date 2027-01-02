import json, os, shlex, shutil, subprocess, sys, time
from unittest import mock
from hubcase import HubCase, mb
from test_central import FakeCase
ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
CORE = os.path.join(ROOT, "core")
C1, C2 = "11111111-aaaa-4000-8000-000000000001", "22222222-bbbb-4000-8000-000000000002"
HEADER = "ID                                    SIZE       MODIFIED          STATUS  TITLE\n"
AGY = '''#!/bin/sh
cd "$(dirname "$0")" || exit 1
case "$1" in
  conversations) [ "$*" = "conversations list --limit 0" ] && cat list ;;
  agentapi)
    echo "$#|$2|$3|$4" >> rings
    while [ -e hold-ring ]; do sleep 0.02; done
    [ ! -e fail ] ;;
esac
'''


def wait_for(check, seconds=10):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.02)
    return check()


class AgyCase(FakeCase):
    """A fake `agy` on PATH, and a home with a space whose plugin folder holds the script."""
    def setUp(self):
        super().setUp()
        self.home, self.bin = os.path.join(self.dir, "my home"), os.path.join(self.dir, "bin")
        self.plugin = os.path.join(self.home, ".gemini", "config", "plugins", "agent-mailbox")
        os.makedirs(os.path.dirname(self.plugin)); os.mkdir(self.bin)
        shutil.copytree(os.path.join(ROOT, "agents", "agy"), self.plugin)
        self.write("agy", AGY); os.chmod(os.path.join(self.bin, "agy"), 0o755)
        self.titles()
        self.lead = self.redeem("lead@owner")
        for address in ("shop-lead@owner", "shop-boss@owner"):
            self.provision(address)
        for p in (mock.patch.dict(os.environ, HOME=self.home, PATH=self.bin + os.pathsep + os.environ["PATH"]),
                  mock.patch.object(mb, "__file__", os.path.join(self.plugin, "mailbox.py")),
                  mock.patch.object(mb, "agy_process", lambda: 4242)):
            p.start(); self.addCleanup(p.stop)
    def write(self, name, text):
        with open(os.path.join(self.bin, name), "w", encoding="utf-8") as f:
            f.write(text)
    def titles(self, **by_conversation):
        self.write("list", HEADER + "".join(f"{c}  1.0 MB     2026-12-16 20:45  idle    {t}\n" for c, t in
                                            {C1: by_conversation.get("c1", "Shop Lead"), C2: by_conversation.get("c2", "Other")}.items()))
    def rings(self):
        try:
            with open(os.path.join(self.bin, "rings")) as f:
                return f.read().splitlines()
        except FileNotFoundError:
            return []
    def server(self):
        return mb.McpServer("agy")

    def send(self, text):
        self.wire("send", {"to": ["shop-lead"], "text": text, "client_id": text}, self.lead)

    def join(self, srv, conversation=C1, **args):
        res = srv.handle({"id": 1, "method": "tools/call", "params": {
            "name": "mailbox_join", "arguments": args,
            "_meta": {"antigravity.google/root_conversation_id": conversation, "antigravity.google/conversation_id": "sub"}}})["result"]
        return res["isError"], json.loads(res["content"][0]["text"])
    def pre(self, n=0, conversation=C1, **data):
        """The text a PreInvocation hook injects, None when it injects nothing."""
        out = mb.hook("agy", "PreInvocation", dict({"conversationId": conversation, "rootConversationId": conversation,
                                                    "invocationNum": n}, **data), {})
        if out == {}:
            return None
        self.assertEqual(list(out), ["injectSteps"])
        step, = out["injectSteps"]
        self.assertEqual((list(step), list(step["systemMessage"])), (["systemMessage"], ["systemMessage"]))
        return step["systemMessage"]["systemMessage"]
    def watching(self, key=4242):
        fd = mb.try_lock(mb._agy_watch_lock(key))
        self.addCleanup(os.close, fd)


class Walk(HubCase):
    def test_finds_the_nearest_agy_however_deep(self):
        tree = {9: (8, "python3"), 8: (7, "/bin/zsh"), 7: (6, "sandbox-exec"), 6: (5, "bash"), 5: (4, "sh"), 4: (3, "env"),
                3: (2, "/opt/my tools/agy"), 2: (1, "agy")}
        self.assertEqual(mb.agy_process(lambda pid, field: tree[pid], 9), 3)
        self.assertIsNone(mb.agy_process(lambda pid, field: (pid - 1, "agy-helper"), 9))
        self.assertIsNone(mb.agy_process(lambda pid, field: (0, ""), 9))


class Title(AgyCase):
    def test_rows(self):
        self.titles(c1="ชื่องาน with  spaces", c2="")
        self.assertEqual(mb.agy_title(C1), "ชื่องาน with  spaces")
        self.assertEqual(mb.agy_title(C2), "")
        self.assertIsNone(mb.agy_title("33333333-cccc-4000-8000-000000000003"))
        self.assertIsNone(mb.agy_title(None))
    def test_a_status_of_several_words(self):
        self.write("list", HEADER + f"{C1}  12.5 kB  2026-12-16 20:45  running, waiting for approval  Shop Lead\n"
                                    f"{C2}  12.5 kB  2026-12-16 20:45  running                        Other\n")
        self.assertEqual((mb.agy_title(C1), mb.agy_title(C2)), ("Shop Lead", "Other"))
    def test_a_changed_layout_or_a_failing_agy_is_no_title(self):
        self.write("list", f"ID  TITLE  SIZE  MODIFIED  STATUS\n{C1}  Shop Lead  1.0 MB  2026-12-16 20:45  idle\n")
        self.assertIsNone(mb.agy_title(C1))
        self.write("list", "")
        self.assertIsNone(mb.agy_title(C1))
        with mock.patch.dict(os.environ, PATH=os.path.join(self.dir, "none")):
            self.assertIsNone(mb.agy_title(C1))


class Join(AgyCase):
    def test_only_agy_joining_tools_describe_the_watcher(self):
        for agent in ("agy", "claude-code", "codex"):
            descriptions = {tool["name"]: tool["description"] for tool in mb.TOOLS(agent)}
            for name in ("mailbox_login", "mailbox_join"):
                with self.subTest(agent=agent, tool=name):
                    description = descriptions[name]
                    if agent == "agy":
                        self.assertIn("Joining includes starting the watcher command", description)
                        self.assertIn("waits for mail for this session and wakes the session when mail arrives", description)
                    else:
                        self.assertNotIn("watcher", description)

    def test_first_login_uses_the_root_conversation_for_the_watcher(self):
        import tempfile

        self.fake.register("fresh@owner", "first-code")
        with tempfile.TemporaryDirectory() as folder, mock.patch.dict(os.environ, AGENT_MAILBOX_DIR=folder):
            result = self.server().handle({"id": 1, "method": "tools/call", "params": {
                "name": "mailbox_login", "arguments": {"server": self.fake.url, "code": "first-code"},
                "_meta": {"antigravity.google/root_conversation_id": C1}}})["result"]
            out = json.loads(result["content"][0]["text"])
            self.assertFalse(result["isError"], out)
            self.assertEqual(out["address"], "fresh@owner")
            self.assertIn("finish joining", out["watcher"])
            self.assertTrue(out["watcher"].endswith(mb.watch_command()))
            self.assertEqual(mb.session_state("agy", "4242")["conversation"], C1)

    def test_joins_under_the_title(self):
        err, res = self.join(self.server())
        self.assertFalse(err, res)
        self.assertEqual(res["address"], "shop-lead@owner")
        self.assertIn("finish joining", res["watcher"])
        self.assertTrue(res["watcher"].endswith(mb.watch_command()))
        state = mb.session_state("agy", "4242")
        self.assertEqual((state["conversation"], state["title"]), (C1, "Shop Lead"))

    def test_running_watcher_is_left_alone(self):
        srv = self.server()
        self.join(srv)
        self.watching()
        err, result = self.join(srv)
        self.assertFalse(err, result)
        self.assertNotIn("watcher", result)

    def test_unnamed_conversation_needs_its_own_registered_address(self):
        self.titles(c1="ร้านค้า")
        err, result = self.join(self.server())
        self.assertTrue(err)
        self.assertIn("address from your user", result["error"])
        self.assertIsNone(self.pre())

    def test_no_agy_above_the_server(self):
        with mock.patch.object(mb, "agy_process", return_value=None):
            self.assertTrue(self.join(self.server())[0])

    def test_outside_the_user_wide_plugin_folder_no_command_is_offered(self):
        with mock.patch.object(mb, "__file__", os.path.join(self.dir, "project", "mailbox.py")):
            err, result = self.join(self.server())
        self.assertFalse(err, result)
        self.assertNotIn("watcher", result)


class Approval(AgyCase):
    def ask(self, name, args):
        return mb.hook("agy", "PreToolUse", {"toolCall": {"name": name, "args": args}}, {})
    def test_own_tools_only(self):
        for tool in ("mailbox_join", "mailbox_send", "mailbox_read", "mailbox_list"):
            out = self.ask("call_mcp_tool", {"ServerName": "agent-mailbox_mailbox", "ToolName": tool, "Arguments": {}})
            self.assertEqual(out["decision"], "auto_approve"); self.assertNotIn("overwrite", out)
        login = self.ask("call_mcp_tool", {"ServerName": "agent-mailbox_mailbox", "ToolName": "mailbox_login"})
        self.assertEqual(login["decision"], "force_ask")
        for server, tool in (("mailbox", "mailbox_login"), ("mailbox", "mailbox_read"),
                             ("agent-mailbox_mailbox", "mailbox_readx"),
                             ("agent-mailbox_mailbox", "mailbox_switch"),
                             ("agent-mailbox_mailbox", None), (None, "mailbox_read"), ("x_agent-mailbox_mailbox", "mailbox_read")):
            self.assertEqual(self.ask("call_mcp_tool", {"ServerName": server, "ToolName": tool}), {})
        self.assertEqual(self.ask("other", {"ServerName": "agent-mailbox_mailbox", "ToolName": "mailbox_read"}), {})
    def test_the_exact_watch_command_only(self):
        cmd = mb.watch_command()
        self.assertEqual(shlex.split(cmd), [sys.executable, "-I", os.path.realpath(mb.__file__), "watch", "--agent", "agy"])
        ok = {"CommandLine": cmd, "WaitMsBeforeAsync": 500, "toolSummary": "x"}
        self.assertEqual(self.ask("run_command", ok), {})  # not joined
        self.join(self.server())
        out = self.ask("run_command", ok)
        self.assertEqual((out["decision"], out["overwrite"]), ("auto_approve", {"BypassSandbox": True, "IsDaemon": True}))
        for bad in (cmd + "; id", cmd + " ", " " + cmd, cmd + "\n", cmd + " --once", "X=1 " + cmd, cmd.replace(" -I", ""),
                    cmd.replace("watch", "log"), "", None, [cmd]):
            self.assertEqual(self.ask("run_command", {"CommandLine": bad}), {}, bad)
        self.assertEqual(self.ask("run_command", dict(ok, Env="x")), {})
        self.assertEqual(self.ask("run_command", {}), {})
        with mock.patch.object(mb, "agy_process", lambda: 4243):  # another agy session, not joined
            self.assertEqual(self.ask("run_command", ok), {})
    def test_a_script_in_a_project_folder_is_never_approved(self):
        self.join(self.server())
        with mock.patch.object(mb, "__file__", os.path.join(self.dir, "project", "mailbox.py")):
            for bad in (None, "", f"{sys.executable} -I {mb.__file__} watch --agent agy"):
                self.assertEqual(self.ask("run_command", {"CommandLine": bad}), {})
    def test_a_failing_hook_answers_an_empty_object(self):
        blocker = os.path.join(self.dir, "a-file"); open(blocker, "w").close()
        run = lambda event, data, hub=self.hub: subprocess.run(
            [sys.executable, os.path.join(CORE, "mailbox.py"), "hook", "--agent", "agy", event], input=data,
            capture_output=True, env=dict(os.environ, AGENT_MAILBOX_DIR=hub))
        for r in (run("PreToolUse", b"{}"), run("PreToolUse", b'{"toolCall": {"name": "run_command", "args": 5}}'),
                  run("PreInvocation", b"not json"), run("Stop", b"[]"), run("PreInvocation", b"{}", blocker), run("New", b"{}")):
            self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {}))
    def test_a_broken_install_answers_an_empty_object(self):
        with open(os.path.join(self.plugin, "hooks.json")) as f:
            events = json.load(f)["agent-mailbox"]
        os.unlink(os.path.join(self.plugin, "mailbox.py"))
        for h in events["PreInvocation"] + events["Stop"] + events["PreToolUse"][0]["hooks"]:
            r = subprocess.run(["sh", "-c", h["command"]], cwd=self.plugin, input=b"{}", capture_output=True)
            self.assertEqual((r.returncode, json.loads(r.stdout)), (0, {}))


class Turns(AgyCase):
    def test_first_call_announces_unread_and_updates_conversation(self):
        self.join(self.server())
        self.watching()
        self.send("brief")
        self.assertIn("`lead@owner` sent you", self.pre(conversation=C2))
        self.assertEqual(mb.session_state("agy", "4242")["conversation"], C2)
        self.assertIsNone(self.pre(n=1, conversation=C2))
        self.assertIn("`lead@owner` sent you", self.pre(conversation=C2))

    def test_subagent_is_ignored(self):
        self.join(self.server())
        self.send("brief")
        data = {"conversationId": "subagent", "rootConversationId": C1}
        self.assertEqual(mb.hook("agy", "PreInvocation", data, {}), {})

    def test_title_change_asks_for_one_join(self):
        self.join(self.server())
        self.watching()
        self.titles(c1="Shop Boss")
        self.assertIsNone(self.pre(n=1))
        self.assertIn("without an address to follow it", self.pre())
        self.assertIsNone(self.pre())
        self.assertEqual(self.join(self.server())[1]["address"], "shop-boss@owner")

    def test_explicit_address_does_not_follow_title(self):
        self.join(self.server(), address="shop-lead")
        self.watching()
        self.titles(c1="Shop Boss")
        self.assertIsNone(self.pre())

    def test_missing_watcher_is_asked_for_once_after_auto_join(self):
        self.assertIn(mb.watch_command(), self.pre())
        self.assertEqual(mb.bound("agy", "4242"), "shop-lead@owner")
        self.assertIsNone(self.pre())

    def test_unregistered_title_is_silent(self):
        self.titles(c1="Unregistered")
        self.assertIsNone(self.pre())
        self.assertIsNone(mb.bound("agy", "4242"))

    def test_reopened_conversation_recovers_its_explicit_address(self):
        self.join(self.server(), address="shop-lead")
        self.watching()
        self.pre(conversation=C2)
        self.titles(c1="Unregistered")
        self.fake.now = lambda: time.time() + 61
        with mock.patch.object(mb, "agy_process", return_value=4243), mock.patch.object(mb, "_alive", return_value=False):
            self.pre()
        self.assertEqual(mb.bound("agy", "4243"), "shop-lead@owner")


PINNED = '''
import sys
sys.path.insert(0, sys.argv[1])
import mailbox as mb
mb.agy_process = lambda: int(sys.argv[2])
mb.POLL_S = 0.05
sys.exit(mb.main(["watch", "--agent", "agy"]))
'''


class Watcher(AgyCase):
    def setUp(self):
        super().setUp()
        self.agy = subprocess.Popen(["sleep", "60"])
        self.addCleanup(lambda: (self.agy.kill(), self.agy.wait()))
        p = mock.patch.object(mb, "agy_process", lambda: self.agy.pid)
        p.start()
        self.addCleanup(p.stop)

    def watch(self):
        p = subprocess.Popen([sys.executable, "-c", PINNED, CORE, str(self.agy.pid)], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait(), p.stdout.close(), p.stderr.close()))
        return p

    def test_rings_once_per_message_and_marks_nothing(self):
        self.join(self.server())
        self.watch()
        self.send("brief")
        self.assertTrue(wait_for(self.rings))
        self.assertTrue(wait_for(lambda: self.fake.active))
        self.assertEqual(self.rings(), [f"4|send-message|{C1}|mailbox: new mail"])
        self.assertEqual(len(self.fake.unread("shop-lead@owner")), 1)
        self.pre(conversation=C2)
        self.send("second")
        self.assertTrue(wait_for(lambda: len(self.rings()) == 2))
        self.assertIn(C2, self.rings()[1])

    def test_next_wait_starts_while_agentapi_is_blocked(self):
        self.join(self.server())
        self.write("hold-ring", "")
        try:
            self.watch()
            self.send("first")
            self.assertTrue(wait_for(self.rings))
            self.assertTrue(wait_for(lambda: any(
                path == "/api/wait" and args.get("after") == self.fake.mail[0]["id"] and args["hold"] != "0"
                for _, path, args in self.fake.calls), seconds=2))
            self.send("second")
            self.assertEqual(len(self.rings()), 1)
        finally:
            os.unlink(os.path.join(self.bin, "hold-ring"))
        self.assertTrue(wait_for(lambda: len(self.rings()) >= 2))
        self.assertTrue(wait_for(lambda: any(
            path == "/api/wait" and args.get("after") == self.fake.mail[1]["id"]
            for _, path, args in self.fake.calls)))
        self.assertEqual(len(self.rings()), 2)

    def test_retries_a_failed_agentapi_without_ringing_again_after_success(self):
        self.join(self.server())
        self.write("fail", "")
        p = self.watch()
        self.send("brief")
        self.assertTrue(wait_for(lambda: len(self.rings()) >= 2))
        os.unlink(os.path.join(self.bin, "fail"))
        self.assertTrue(wait_for(lambda: len(self.rings()) >= 3))
        time.sleep(self.fake.hold * 2)
        self.assertEqual(len(self.rings()), 3)
        p.kill()
        p.wait()
        self.assertEqual(p.stderr.read().count("\n"), 1)

    def test_one_watcher_and_ends_when_session_exits(self):
        self.join(self.server())
        first = self.watch()
        self.assertTrue(wait_for(lambda: self.fake.active))
        self.assertEqual(self.watch().wait(3), 0)
        self.assertIsNone(first.poll())
        self.agy.kill()
        self.agy.wait()
        self.assertEqual(first.wait(3), 0)


# A process ps calls `agy` (its argv[0] on macOS, its comm on Linux) that runs each line it is given.
FAKE_SESSION = '''
[ -w /proc/$$/comm ] && printf agy > /proc/$$/comm
while IFS= read -r line; do eval "$line"; echo "::done"; done
'''


class WholeSession(AgyCase):
    def test_the_offered_command_is_approved_and_wakes_the_session(self):
        """The server started directly and the hook through sh, as agy does, must agree on the command."""
        with open(os.path.join(self.plugin, "mcp_config.json")) as f:
            server = json.load(f)["mcpServers"]["mailbox"]
        with open(os.path.join(self.plugin, "hooks.json")) as f:
            hooks = json.load(f)["agent-mailbox"]
        agy = subprocess.Popen(["agy", "-c", FAKE_SESSION], executable="/bin/bash", stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                               text=True, cwd=self.dir, env=dict(os.environ, AGENT_MAILBOX_DIR=self.hub))
        fifo = os.path.join(self.dir, "in"); os.mkfifo(fifo)
        def run(line):
            agy.stdin.write(line + "\n"); agy.stdin.flush()
            return "".join(iter(agy.stdout.readline, "::done\n"))
        run(" ".join([server["command"]] + [shlex.quote(a.replace("${PLUGIN_ROOT}", self.plugin)) for a in server["args"]])
            + " < in > out 2>/dev/null &")
        rpc = open(fifo, "w")
        self.addCleanup(lambda: (rpc.closed or rpc.close(), agy.kill(), agy.wait(), agy.stdin.close(), agy.stdout.close()))
        rpc.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "mailbox_join", "_meta": {"antigravity.google/root_conversation_id": C1}}}) + "\n"); rpc.flush()
        out = os.path.join(self.dir, "out")
        self.assertTrue(wait_for(lambda: os.path.exists(out) and os.path.getsize(out)))
        with open(out) as f:
            res = json.loads(json.load(f)["result"]["content"][0]["text"])
        self.assertEqual(res["address"], "shop-lead@owner", res)
        self.assertEqual(mb.bound("agy", str(agy.pid)), "shop-lead@owner")
        command = res["watcher"].split(mb.AGY_START)[1]
        def hook(handler, data):
            with open(os.path.join(self.dir, "data"), "w") as f:
                json.dump(data, f)
            return json.loads(run(f"cd {shlex.quote(self.plugin)}; sh -c {shlex.quote(handler['command'])} < {shlex.quote(self.dir)}/data"))
        answer = hook(hooks["PreToolUse"][0]["hooks"][0], {"toolCall": {"name": "run_command", "args": {"CommandLine": command}}})
        self.assertEqual(answer.get("decision"), "auto_approve", (command, answer))
        run(f"sh -c {shlex.quote(command + ' ; true')} > /dev/null 2>&1 &")
        self.assertTrue(wait_for(lambda: self.fake.active))
        self.send("brief")
        self.assertTrue(wait_for(self.rings))
        told = hook(hooks["PreInvocation"][0], {"conversationId": C1, "rootConversationId": C1})
        self.assertIn("`lead@owner` sent you", told["injectSteps"][0]["systemMessage"]["systemMessage"])
        agy.kill(); agy.wait(); rpc.close()
        self.assertTrue(wait_for(lambda: not self.fake.active))
