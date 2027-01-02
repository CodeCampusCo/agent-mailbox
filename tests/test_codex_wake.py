import contextlib, io, json, os, socket, subprocess, sys, tempfile, time, unittest, shutil
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from unittest import mock
from hubcase import mb
from test_central import FakeCase
from fake_appserver import FakeAppServer


class ControlSocket(unittest.TestCase):
    def setUp(self):
        self._env = os.environ.get("CODEX_HOME")
    def tearDown(self):
        if self._env is None: os.environ.pop("CODEX_HOME", None)
        else: os.environ["CODEX_HOME"] = self._env
    def test_path(self):
        os.environ["CODEX_HOME"] = "/x/codex"
        self.assertEqual(mb.control_socket(), "/x/codex/app-server-control/app-server-control.sock")
        os.environ.pop("CODEX_HOME")
        self.assertEqual(mb.control_socket(), os.path.expanduser("~/.codex/app-server-control/app-server-control.sock"))


class Client(unittest.TestCase):
    def setUp(self):
        self.fake = FakeAppServer()
        self.addCleanup(self.fake.stop)

    def connect(self):
        app = mb.AppServer(self.fake.path)
        self.addCleanup(app.close)
        return app

    def wait_for(self, check):
        end = time.monotonic() + 5
        while not check() and time.monotonic() < end:
            time.sleep(0.01)
        return check()

    def test_handshake_and_loaded_list(self):
        self.fake.loaded = ["t1", "t2"]
        app = self.connect()
        self.assertEqual(app.request("thread/loaded/list", {}), {"data": ["t1", "t2"]})
        self.assertEqual(self.fake.calls[:3], [
            ("initialize", {"clientInfo": {"name": "agent_mailbox", "version": "0.1.0"},
                            "capabilities": {"experimentalApi": True}}),
            ("initialized", {}),
            ("thread/loaded/list", {})])

    def test_16_and_64_bit_lengths_arrive_whole(self):
        app = self.connect()
        for n in (100, 12000):  # about 1 KB and 70 KB of JSON
            self.fake.loaded = ["thread-%05d" % i for i in range(n)]
            self.assertEqual(app.request("thread/loaded/list", {}), {"data": self.fake.loaded})

    def test_server_requests_are_refused_and_pings_answered(self):
        app = self.connect()
        app.request("thread/read", {"threadId": "t1"})
        self.assertTrue(self.wait_for(lambda: self.fake.replies and self.fake.pongs))
        reply = self.fake.replies[0]
        self.assertEqual((reply["id"], reply["error"]["code"]), ("srv-1", -32601))
        self.assertNotIn("result", reply)
        self.assertEqual(self.fake.pongs, [b"hi"])
        self.assertEqual([m["method"] for m in app.notifications], ["item/commandExecution/requestApproval"])

    def test_thread_status(self):
        app = self.connect()
        self.assertEqual(app.request("thread/read", {"threadId": "t1"})["thread"]["status"], {"type": "idle"})
        self.fake.status = "active"
        self.assertEqual(app.request("thread/read", {"threadId": "t1"})["thread"]["status"]["type"], "active")

    def test_listen_collects_what_follows_an_answer(self):
        app = self.connect()
        app.request("turn/start", {"threadId": "t1", "input": [{"type": "text", "text": "hi"}]})
        seen = app.listen(0.3)
        self.assertEqual([m["method"] for m in seen], ["thread/status/changed"])
        self.assertEqual(seen[0]["params"]["status"]["type"], "active")
        self.assertEqual(app.notifications[-1], seen[0])

    def test_jsonrpc_error_raises(self):
        self.fake.errors["turn/start"] = "thread busy"
        app = self.connect()
        with self.assertRaisesRegex(mb.MailboxError, "thread busy"):
            app.request("turn/start", {"threadId": "t1", "input": []})
        self.assertEqual(app.request("thread/loaded/list", {}), {"data": []})  # the connection still works

    def test_no_answer_times_out(self):
        app = self.connect()
        start = time.monotonic()
        with self.assertRaises(OSError):
            app.request("test/silent", {}, timeout=0.2)
        self.assertLess(time.monotonic() - start, 2)

    def test_server_close_ends_the_connection(self):
        app = self.connect()
        with self.assertRaises(ConnectionError):
            app.request("test/close", {})


class NoDaemon(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mbx-test-", dir="/tmp" if os.path.isdir("/tmp") else None)  # short: see fake_appserver
        self.addCleanup(shutil.rmtree, self.dir, True)
    def test_missing_socket_fails_fast(self):
        start = time.monotonic()
        with self.assertRaises(FileNotFoundError):
            mb.AppServer(os.path.join(self.dir, "none.sock"))
        self.assertLess(time.monotonic() - start, 1)
    def test_stale_socket_is_refused(self):
        path = os.path.join(self.dir, "stale.sock")
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.bind(path)  # bound, never listening: what a dead daemon leaves behind
        self.addCleanup(s.close)
        with self.assertRaises(ConnectionRefusedError):
            mb.AppServer(path)


def wait_for(check, seconds=5):
    end = time.monotonic() + seconds
    while not check() and time.monotonic() < end:
        time.sleep(0.01)
    return check()


class Watcher(FakeCase):
    def setUp(self):
        super().setUp()
        self.app = FakeAppServer()
        self.addCleanup(self.app.stop)
        self.watcher = mb.CodexWatcher(connect=lambda **kwargs: mb.AppServer(self.app.path, **kwargs))
        self.addCleanup(self.watcher.close)
        self.app.loaded = ["t1"]
        self.provision("one@owner")
        mb.join("one", "codex", "t1")
        self.lead = self.redeem("lead@owner")

    def send(self, text, to=("one",)):
        result = self.wire("send", {"to": list(to), "text": text, "client_id": text}, self.lead)
        self.assertEqual(result[0], 200, result)

    def methods(self):
        return [m for m, _ in self.app.calls if m not in ("initialize", "initialized")]

    def adds(self):
        return [p for m, p in self.app.calls if m == "thread/queue/add"]

    def settle_rings(self, watcher=None):
        watcher = watcher or self.watcher
        self.assertTrue(wait_for(lambda: all(future.done() for _, _, future in watcher.rings.values())))
        watcher._finish_rings()

    def test_loaded_thread_gets_one_doorbell_and_hook_announces(self):
        self.ready()
        self.send("brief")
        self.watcher.tick()
        self.settle_rings()
        self.assertEqual(self.methods(), ["thread/loaded/list", "thread/queue/list", "thread/read", "thread/queue/add"])
        add = self.adds()[0]
        self.assertEqual((add["threadId"], add["input"]), ("t1", [{"type": "text", "text": mb.DOORBELL}]))
        self.assertTrue(add["clientUserMessageId"].startswith("agent-mailbox-"))
        self.app.queues["t1"] = []
        out = mb.hook("codex", "UserPromptSubmit", {"session_id": "t1", "prompt": mb.DOORBELL}, {})
        self.assertIn(mb.ANNOUNCE.format(frm="lead@owner"), out["hookSpecificOutput"]["additionalContext"])
        self.watcher.tick()
        self.assertEqual(len(self.adds()), 1)
        self.assertEqual(len(self.fake.unread("one@owner")), 1)
        self.send("second")
        self.watcher.tick()
        self.settle_rings()
        self.assertEqual(len(self.adds()), 2)
        self.assertNotEqual(add["clientUserMessageId"], self.adds()[1]["clientUserMessageId"])
        self.assertNotIn("thread/resume", self.methods())
        self.assertNotIn("turn/start", self.methods())

    def test_mail_is_rung_for_when_the_ring_after_a_switch_on_fails(self):
        self.ready()
        mail = self.fake.agents["one@owner"]
        self.send("brief")
        rings = []

        def ring(*_):
            rings.append("ring")
            if len(rings) == 2:
                wait_for(lambda: not mail["announce_all"])
                raise OSError("ring failed")
            return True

        with mock.patch.object(mb, "POLL_S", 0.02), mock.patch.object(self.watcher, "_ring", side_effect=ring), \
                contextlib.redirect_stderr(io.StringIO()):
            worker = Thread(target=self.watcher.run)
            worker.start()
            try:
                self.assertTrue(wait_for(lambda: len(rings) == 1 and self.fake.active))
                self.fake.switch("one@owner", paused=True)
                self.fake.switch("one@owner", paused=False)
                self.assertTrue(wait_for(lambda: len(rings) == 3))
                before = len(self.fake.calls)
                self.assertTrue(wait_for(lambda: len(self.fake.calls) >= before + 4))
                self.assertEqual(len(rings), 3)
                self.send("second")
                self.assertTrue(wait_for(lambda: len(rings) == 4))
            finally:
                self.watcher.close()
                worker.join(5)
                os.close(self.watcher.fd)

    def test_unload_during_wait_defers_ring_until_reload(self):
        self.ready()
        self.fake.hold = 2
        with ThreadPoolExecutor() as pool:
            tick = pool.submit(self.watcher.tick)
            self.assertTrue(wait_for(lambda: self.fake.active))
            self.app.loaded = []
            self.app.status = "notLoaded"
            self.send("while unloaded")
            tick.result(timeout=3)
        self.settle_rings()
        self.assertEqual(self.adds(), [])
        self.assertEqual(self.watcher.cursors, {})
        self.assertFalse(self.watcher.confirmed("t1"))
        self.assertFalse(self.watcher.tick())
        self.app.loaded = ["t1"]
        self.app.status = "idle"
        self.watcher.next_load_refresh = 0
        self.ready()
        self.watcher.tick()
        self.settle_rings()
        self.assertEqual(len(self.adds()), 1)

    def test_idle_ticks_share_a_snapshot_and_respect_unload_notifications(self):
        self.ready()
        self.watcher.tick()
        self.watcher.tick()
        self.assertEqual(self.methods().count("thread/loaded/list"), 1)
        self.app.loaded = []
        self.app.notify("thread/closed", {"threadId": "t1"})
        self.assertTrue(wait_for(lambda: not self.watcher.confirmed("t1")))
        before = len(self.fake.calls)
        self.watcher.tick()
        self.assertEqual(len(self.fake.calls), before)

    def test_hung_snapshot_does_not_delay_a_finished_wait(self):
        self.fake.hold = 5
        self.ready()
        self.watcher.tick()
        self.assertTrue(self.fake.active)
        self.app.silent.add("thread/loaded/list")
        self.watcher.next_load_refresh = 0
        with ThreadPoolExecutor() as pool:
            tick = pool.submit(self.watcher.tick)
            try:
                self.assertTrue(wait_for(lambda: self.methods().count("thread/loaded/list") == 2))
                self.send("arrived during refresh")
                self.assertTrue(wait_for(self.adds, seconds=0.8))
                tick.result(timeout=1)
                self.assertEqual(self.methods().count("thread/loaded/list"), 2)
            finally:
                if not tick.done():
                    self.app.stop()

    def test_snapshot_rejects_repeating_cursor(self):
        app = mock.Mock()
        page = {"data": ["t1"], "nextCursor": "same"}
        app.request.side_effect = [page, page]
        with self.assertRaisesRegex(mb.MailboxError, "cursor"):
            self.watcher._loaded_snapshot(app)
        self.assertEqual(app.request.call_count, 2)

    def test_slow_pages_confirm_threads_on_every_page(self):
        self.app.loaded, self.app.page, self.app.page_delay = ["t1", "t2"], 1, 0.3
        self.provision("two@owner")
        mb.join("two", "codex", "t2")
        self.send("brief", ("one", "two"))
        self.watcher.start_discovery()
        self.assertTrue(wait_for(lambda: self.watcher.confirmed("t1") and self.watcher.confirmed("t2")))
        self.assertTrue(wait_for(lambda: self.watcher.tick() and len(self.adds()) == 2))

    def test_partial_snapshot_clears_the_confirmed_set(self):
        self.ready()
        self.app.loaded, self.app.page, self.app.page_error = ["new", "t1"], 1, "page unavailable"
        self.watcher.next_load_refresh = 0
        self.assertTrue(wait_for(lambda: self.watcher.reported))
        self.assertFalse(self.watcher.confirmed("t1"))
        self.assertFalse(self.watcher.confirmed("new"))
        self.watcher.tick()
        self.assertFalse(any(path == "/api/wait" for _, path, _ in self.fake.calls))

    def test_reconnected_notifications_wait_for_a_complete_snapshot(self):
        self.ready()
        self.app.loaded, self.app.page, self.app.page_error = ["new", "t1"], 1, "page unavailable"
        with mock.patch.object(mb, "POLL_S", 0.05):
            self.watcher.next_load_refresh = 0
            self.assertTrue(wait_for(lambda: self.watcher.reported))
            self.app.silent.add("thread/loaded/list")
            self.assertTrue(wait_for(lambda: self.methods().count("thread/loaded/list") == 4))
            self.app.notify("thread/status/changed", {"threadId": "t1", "status": {"type": "idle"}})
            self.assertTrue(wait_for(lambda: "t1" in self.watcher.load_changes))
            self.assertFalse(self.watcher.confirmed("t1"))
            self.watcher.tick()
            self.assertFalse(any(path == "/api/wait" for _, path, _ in self.fake.calls))

    def test_app_server_stop_prevents_new_holds(self):
        self.ready()
        key = ("one@owner", mb.session_state("codex", "t1")["wire_id"])
        expiry = self.fake.leases[key][1]
        self.app.stop()
        self.assertTrue(wait_for(lambda: self.watcher.reported))
        for _ in range(4):
            self.watcher.tick()
        self.assertFalse(any(path == "/api/wait" for _, path, _ in self.fake.calls))
        self.assertEqual(self.fake.leases[key][1], expiry)
        self.fake.now = lambda: expiry + 1
        self.assertFalse(self.fake.live("one@owner"))

    def test_malformed_notifications_do_not_stop_discovery(self):
        self.ready()
        self.app.notify("thread/closed", ["t1"])
        self.app.notify("thread/status/changed", {"threadId": "t1", "status": []})
        self.app.notify("thread/closed", {"threadId": "t1"})
        self.assertTrue(wait_for(lambda: not self.watcher.confirmed("t1")))
        self.app.notify("thread/status/changed", {"threadId": "t1", "status": {"type": "idle"}})
        self.assertTrue(wait_for(lambda: self.watcher.confirmed("t1")))

    def test_discovery_recovers_from_unexpected_errors(self):
        snapshot = self.watcher._loaded_snapshot
        with mock.patch.object(self.watcher, "_loaded_snapshot",
                               side_effect=[RuntimeError("unexpected"), {"t1"}]) as attempt, \
                mock.patch.object(mb, "POLL_S", 0.05):
            self.ready()
            self.assertEqual(attempt.call_count, 2)
            self.assertTrue(self.watcher.reported)

    def test_discovery_restarts_a_dead_thread(self):
        old = self.watcher.discovery = Thread(target=lambda: None)
        old.start()
        old.join()
        self.ready()
        self.assertIsNot(self.watcher.discovery, old)

    def test_close_interrupts_hung_discovery_request(self):
        self.app.silent.add("thread/loaded/list")
        self.watcher.start_discovery()
        self.assertTrue(wait_for(lambda: "thread/loaded/list" in self.methods()))
        self.watcher.close()
        self.assertFalse(self.watcher.discovery.is_alive())

    def test_close_interrupts_hung_discovery_initialize(self):
        self.app.silent.add("initialize")
        self.watcher.start_discovery()
        self.assertTrue(wait_for(lambda: any(method == "initialize" for method, _ in self.app.calls)))
        self.watcher.close()
        self.assertFalse(self.watcher.discovery.is_alive())

    def ready(self, watcher=None):
        watcher = watcher or self.watcher
        watcher.start_discovery()
        self.assertTrue(wait_for(lambda: watcher.confirmed("t1")))

    def test_existing_queued_mailbox_doorbell_is_respected(self):
        self.ready()
        self.send("brief")
        self.app.queues["t1"] = [{"clientUserMessageId": "agent-mailbox-older"}]
        self.watcher.tick()
        self.settle_rings()
        self.assertEqual(self.adds(), [])
        self.app.queues["t1"] = [{"clientUserMessageId": "user-1"}]
        self.send("second")
        self.watcher.tick()
        self.settle_rings()
        self.assertEqual(len(self.adds()), 1)

    def test_thread_ending_right_before_queue_add_gets_no_doorbell(self):
        self.send("brief")
        def connect(**kwargs):
            app = mb.AppServer(self.app.path, **kwargs)
            request = app.request
            def hooked(method, params, timeout=10):
                result = request(method, params, timeout)
                if method == "thread/queue/list":
                    mb.hook("codex", "SessionEnd", {"session_id": "t1"}, {})
                return result
            app.request = hooked
            return app
        watcher = mb.CodexWatcher(connect=connect)
        self.addCleanup(watcher.close)
        self.ready(watcher)
        watcher.tick()
        self.settle_rings(watcher)
        self.assertIn("thread/queue/list", self.methods())
        self.assertEqual(self.adds(), [])

    def test_every_page_of_loaded_threads_is_read(self):
        self.app.loaded, self.app.page = ["t0", "t00", "t1"], 1
        self.ready()
        self.send("brief")
        self.watcher.tick()
        self.settle_rings()
        self.assertEqual(self.methods().count("thread/loaded/list"), 3)
        self.assertEqual(len(self.adds()), 1)

    def test_queue_connection_closes_after_each_doorbell(self):
        self.app.loaded = ["t1", "t2"]
        self.provision("two@owner")
        mb.join("two", "codex", "t2")
        self.send("brief", ("one", "two"))
        self.ready()
        self.assertTrue(wait_for(lambda: self.watcher.tick() and len(self.adds()) == 2))
        for session in self.app.sessions:
            if "thread/queue/add" in session:
                self.assertEqual(session[-1], "thread/queue/add")

    def test_staggered_mail_renews_each_wait_while_rings_are_blocked(self):
        threads = {"t1": "one", "t2": "two", "t3": "three", "t4": "four"}
        for tid, name in list(threads.items())[1:]:
            self.provision(name + "@owner")
            mb.join(name, "codex", tid)
        self.app.loaded = list(threads)
        self.ready()
        gate, stop = Event(), Event()
        rings = []

        def ring(tid, state):
            rings.append(tid)
            return gate.wait(16)

        def ticks():
            while not stop.is_set():
                if not self.watcher.tick():
                    stop.wait(0.01)

        sessions = {name: mb.session_state("codex", tid)["wire_id"] for tid, name in threads.items()}
        with mock.patch.object(self.watcher, "_ring", side_effect=ring), mock.patch.object(mb, "POLL_S", 0.02):
            worker = Thread(target=ticks)
            worker.start()
            try:
                self.assertTrue(wait_for(lambda: len(self.fake.active) == 4))
                self.send("first", ("one",))
                self.assertTrue(wait_for(lambda: rings == ["t1"]))
                for name in ("two", "three", "four"):
                    self.send(name, (name,))
                    time.sleep(0.04)
                expected = {(sessions[name], item["id"]) for name, item in zip(threads.values(), self.fake.mail)}

                def replaced():
                    return {(args["session"], args.get("after")) for _, path, args in self.fake.calls
                            if path == "/api/wait" and args["hold"] != "0"}

                self.assertTrue(wait_for(lambda: expected <= replaced(), seconds=2))
                self.assertTrue(wait_for(lambda: set(rings) == set(threads), seconds=2))
                self.assertEqual(self.watcher.cursors, {})
            finally:
                gate.set()
                stop.set()
                worker.join(3)
        self.assertCountEqual(rings, list(threads))

    def test_queue_error_retries_after_backoff(self):
        self.ready()
        self.send("brief")
        self.app.errors["thread/queue/add"] = "experimental api off"
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            self.watcher.tick()
            self.settle_rings()
            self.watcher.tick()
        self.assertIn("experimental api off", err.getvalue())
        self.assertEqual(len(self.adds()), 1)
        self.assertEqual(self.app.queues.get("t1", []), [])
        del self.app.errors["thread/queue/add"]
        self.watcher.retry.clear()
        self.watcher.tick()
        self.settle_rings()
        self.assertEqual(len(self.app.queues["t1"]), 1)
        initial_cursor_waits = [args for _, path, args in self.fake.calls
                                if path == "/api/wait" and "after" not in args]
        self.assertEqual(len(initial_cursor_waits), 2)

    def test_failing_stderr_does_not_end_the_watcher(self):
        closed = io.StringIO()
        closed.close()
        with contextlib.redirect_stderr(closed):
            self.watcher._report(OSError("boom"))

    def test_one_watcher_holds_the_election_lock(self):
        other = mb.CodexWatcher()
        self.assertTrue(self.watcher.take_lock())
        self.addCleanup(os.close, self.watcher.fd)
        self.assertTrue(self.watcher.take_lock())
        self.assertFalse(other.take_lock())
        self.assertIsNone(other.fd)

    def test_two_stdio_servers_elect_one_watcher(self):
        self.send("brief")
        core = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "core", "mailbox.py")
        for _ in range(2):
            process = subprocess.Popen([sys.executable, core, "mcp", "--agent", "codex"],
                                       stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                       text=True, env=dict(os.environ, CODEX_HOME=self.app.home))
            self.addCleanup(lambda p=process: (p.stdin.close(), p.wait(timeout=5), p.stdout.close()))
            process.stdin.write(json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n")
            process.stdin.flush()
            self.assertEqual(json.loads(process.stdout.readline())["result"], {})
        self.assertTrue(wait_for(self.adds))
        self.assertTrue(wait_for(lambda: self.fake.active))
        self.assertEqual(len(self.adds()), 1)
