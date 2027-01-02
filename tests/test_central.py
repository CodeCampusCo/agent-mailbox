import contextlib
import http.client
import io
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from fake_appserver import FakeAppServer
from fake_mailbox import Fault, FakeMailbox
from hubcase import HubCase, mb


def wait_for(pred, seconds=5):
    end = time.monotonic() + seconds
    while not pred() and time.monotonic() < end:
        time.sleep(0.01)
    return pred()


class FakeCase(HubCase):
    def setUp(self):
        super().setUp()
        self.fake = FakeMailbox()
        self.addCleanup(self.fake.stop)
        for address in ("lead@owner", "one@owner", "two@owner", "guest@other"):
            self.fake.register(address)

    def wire(self, route, args=None, token=None, **query):
        url = self.fake.url + "/api/" + route
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {"Authorization": "Bearer " + token} if token else {}
        request = urllib.request.Request(url, None if args is None else json.dumps(args).encode(), headers)
        try:
            response = urllib.request.urlopen(request, timeout=3)
        except urllib.error.HTTPError as exc:
            response = exc
        with response:
            return response.code, json.load(response)

    def redeem(self, address):
        return self.wire("redeem", {"code": address, "kind": "codex"})[1]["token"]

    def provision(self, address):
        self.fake.register(address)
        return mb.login(self.fake.url, address)


class FakeContract(FakeCase):
    def test_inactive_agents_cannot_authenticate_or_receive(self):
        token = self.redeem("one@owner")
        lead = self.redeem("lead@owner")
        self.fake.agents["one@owner"]["active"] = False
        self.assertEqual(self.wire("list", token=token)[0], 401)
        err = self.wire("send", {"to": ["one"], "text": "hi", "client_id": "1"}, lead)
        self.assertEqual((err[0], err[1]["error"]), (403, "refused"))
        self.assertFalse(self.fake.mail)

    def test_directory_and_code_validation_match_server(self):
        now = [1000]
        self.fake.now = lambda: now[0]
        self.fake.register("z@owner")
        self.fake.register("a@owner")
        self.fake.register("off@owner", active=False)
        self.fake.register("admin@owner", role="admin")
        self.assertEqual(self.wire("redeem", {"code": "a@owner", "kind": "\x00\x01"})[0], 400)
        self.assertEqual(self.wire("redeem", {"code": "off@owner", "kind": "codex"})[0], 401)
        self.assertEqual(self.wire("redeem", {"code": "admin@owner", "kind": "codex"})[0], 403)
        token = self.redeem("a@owner")
        status, listed = self.wire("list", token=token)
        self.assertEqual(status, 200)
        addresses = [row["address"] for row in listed["agents"]]
        self.assertEqual(addresses, sorted(addresses))
        other = next(row for row in listed["agents"] if row["address"] == "z@owner")
        self.assertIsNone(other["kind"])
        self.assertIsNone(other["display_name"])
        req = urllib.request.Request(self.fake.url + "/api/list", method="PUT")
        with self.assertRaises(urllib.error.HTTPError) as error:
            urllib.request.urlopen(req, timeout=3)
        with error.exception as response:
            self.assertEqual(response.code, 400)
            self.assertEqual(json.load(response)["error"], "invalid")
        now[0] += 600
        self.assertEqual(self.wire("redeem", {"code": "z@owner", "kind": "codex"})[0], 401)

    def test_wait_conflict_force_shares_and_bad_fields_are_rejected(self):
        token = self.redeem("one@owner")
        self.assertEqual(self.wire("wait", token=token, session="a", hold=0)[0], 200)
        self.assertFalse(self.fake.live("one@owner"))
        self.assertEqual(self.wire("wait", token=token, session="a", hold=1)[0], 200)
        self.assertTrue(self.fake.live("one@owner"))
        listed = self.wire("list", token=token)[1]["agents"]
        presence = next(agent for agent in listed if agent["address"] == "one@owner")
        self.assertTrue(presence["live"])
        self.assertIsNotNone(presence["last_seen"])
        self.assertEqual(self.wire("wait", token=token, session="b", hold=0)[0], 409)
        self.assertEqual(self.wire("join", {"session": "b", "kind": "codex", "force": "true"}, token)[0], 400)
        self.assertEqual(self.wire("join", {"session": "b", "kind": "codex", "force": True,
                                           "extra": True}, token)[0], 200)
        self.assertEqual(self.wire("wait", token=token, session="a", hold=0)[0], 200)
        self.assertEqual(self.wire("wait", token=token, session="b", hold=0, after="1")[0], 400)
        self.assertEqual(self.wire("mark_read", {"ids": [1]}, token)[0], 400)
        for auth, body, status in ((token, b"{}", 401), ("Bearer " + token, b"{", 400)):
            req = urllib.request.Request(self.fake.url + "/api/read", body, {"Authorization": auth})
            with self.assertRaises(urllib.error.HTTPError) as error:
                urllib.request.urlopen(req, timeout=3)
            with error.exception as response:
                self.assertEqual(response.code, status)

    def test_simultaneous_join_before_either_machine_waits(self):
        first = self.redeem("one@owner")
        self.fake.register("one@owner", "second-code")
        second = self.redeem("second-code")
        with ThreadPoolExecutor() as pool:
            joined = list(pool.map(lambda pair: self.wire("join", {"session": pair[0], "kind": "codex"}, pair[1]),
                                   [("machine-a", first), ("machine-b", second)]))
        self.assertEqual(sorted(status for status, _ in joined), [200, 409])
        self.assertEqual(next(result["error"] for status, result in joined if status == 409), "in_use")
        self.assertFalse(self.fake.active)

    def test_a_wait_refreshes_the_join_lease_for_the_same_session(self):
        token = self.redeem("one@owner")
        current = 100
        self.fake.now = lambda: current
        self.assertEqual(self.wire("join", {"session": "a", "kind": "codex"}, token)[0], 200)
        current = 159
        self.assertEqual(self.wire("wait", token=token, session="a", hold=0)[0], 200)
        current = 161
        self.assertEqual(self.wire("join", {"session": "b", "kind": "codex"}, token)[0], 409)
        current = 220
        self.assertEqual(self.wire("join", {"session": "b", "kind": "codex"}, token)[0], 200)

    def test_hold_completion_does_not_renew_lease(self):
        token = self.redeem("one@owner")
        now = [100]
        self.fake.now = lambda: now[0]
        self.fake.hold = 2
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(self.wire, "wait", None, token, session="a", hold=50)
            self.assertTrue(wait_for(lambda: self.fake.active))
            now[0] = 158
            self.wire("send", {"to": ["one"], "text": "wake", "client_id": "1"}, token)
            self.assertEqual(waiting.result(timeout=3)[0], 200)
        now[0] = 159
        self.assertEqual(self.wire("join", {"session": "b", "kind": "codex"}, token)[0], 409)
        now[0] = 161
        self.assertEqual(self.wire("join", {"session": "b", "kind": "codex"}, token)[0], 200)

    def test_fields_and_errors(self):
        def keys(response, expected):
            self.assertEqual(response[0], 200, response)
            self.assertEqual(set(response[1]), set(expected.split()))
            return response[1]

        def error(response, status, code):
            self.assertEqual(response[0], status, response)
            self.assertEqual(set(response[1]), {"error", "message"})
            self.assertEqual(response[1]["error"], code)

        redeemed = keys(self.wire("redeem", {"code": "lead@owner", "kind": "codex",
                                             "display_name": "lead"}), "token address")
        lead, one = redeemed["token"], self.redeem("one@owner")
        error(self.wire("redeem", {"code": "lead@owner", "kind": "codex"}), 401, "unauthorized")
        error(self.wire("list"), 401, "unauthorized")
        keys(self.wire("join", {"session": "a", "kind": "codex", "force": False}, one), "address")
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(self.wire, "wait", None, one, session="a", hold=50)
            self.assertTrue(wait_for(lambda: self.fake.active))
            error(self.wire("join", {"session": "b", "kind": "codex"}, one), 409, "in_use")
            keys(self.wire("join", {"session": "b", "kind": "codex", "force": True}, one), "address")
            body = {"to": ["one"], "text": "hi", "client_id": "first", "from": "guest@other"}
            sent = keys(self.wire("send", body, lead), "id recipients")
            self.assertEqual(set(sent["recipients"][0]), {"address", "live", "last_seen", "reach", "status"})
            pending = keys(waiting.result(), "pending mail closed")["pending"]
        self.assertEqual(pending, [{"id": sent["id"], "from": "lead@owner", "urgency": "normal", "re": None}])
        self.assertEqual(self.wire("send", body, lead), (200, sent))
        self.assertEqual(keys(self.wire("wait", token=one, session="a", hold=0, after=sent["id"]),
                              "pending mail closed")["pending"], [])
        error(self.wire("send", dict(body, text="changed"), lead), 400, "invalid")
        error(self.wire("send", dict(body, client_id="bad", to=["one", "missing"]), lead), 404, "unknown_address")
        error(self.wire("send", dict(body, client_id="external", to=["guest@other"]), lead), 404, "unknown_address")
        error(self.wire("send", dict(body, client_id="big", text="🙂" * 4097), lead), 413, "too_large")
        self.assertEqual(keys(self.wire("mark_read", {"ids": [sent["id"]]}, one), "marked")["marked"], 0)
        got = keys(self.wire("read", {"limit": 1}, one), "messages remaining mail")["messages"]
        self.assertEqual(len(got), 1)
        self.assertEqual(set(got[0]), set("id from from_name to sent_at text seen_before urgency re".split()))
        self.assertFalse(got[0]["seen_before"])
        self.assertTrue(self.wire("read", {}, one)[1]["messages"][0]["seen_before"])
        self.assertEqual(self.wire("mark_read", {"ids": [sent["id"]]}, one)[1], {"marked": 1})
        self.assertEqual(self.wire("mark_read", {"ids": [sent["id"]]}, one)[1], {"marked": 0})
        listed = keys(self.wire("list", token=one), "agents unread mail closed")
        self.assertEqual(set(listed["agents"][0]),
                         set("address display_name kind live last_seen card reach status activity mail".split()))
        self.fake.storage_full = True
        error(self.wire("send", dict(body, client_id="full"), lead), 507, "storage_full")
        self.fake.storage_full = False
        self.fake.daily_limit = 1
        error(self.wire("send", dict(body, client_id="daily"), lead), 429, "daily_limit")
        self.fake.daily_limit = 2000
        for i in range(100):
            self.assertEqual(self.wire("send", dict(body, client_id=str(i)), lead)[0], 200)
        error(self.wire("send", dict(body, client_id="cap"), lead), 429, "recipient_full")


    def test_switches_answer_as_the_server_does(self):
        lead, one = self.redeem("lead@owner"), self.redeem("one@owner")
        mid = self.wire("send", {"to": ["one"], "text": "before", "client_id": "a"}, lead)[1]["id"]
        self.assertEqual(self.wire("mailbox", {"open": "no"}, one)[0], 400)
        self.assertEqual(self.wire("mailbox", {"open": False}, one), (200, {"mail": "closed", "closed": True}))
        refused = self.wire("send", {"to": ["lead", "one"], "text": "x", "client_id": "b"}, lead)
        self.assertEqual((refused[0], refused[1]["reason"]), (403, "recipient_closed"))
        self.assertEqual(self.wire("check", {"to": ["lead", "one"], "text": "x"}, lead), refused)
        self.fake.switch("one@owner", paused=True)
        self.assertEqual(self.wire("mailbox", {"open": False}, one), (200, {"mail": "paused", "closed": True}))
        for route, body in (("send", {"to": ["lead"], "text": "x", "client_id": "c"}),
                            ("check", {"to": ["lead"], "text": "x"}), ("withdraw", {"id": mid})):
            refused = self.wire(route, body, one)
            self.assertEqual((refused[0], refused[1]["reason"]), (403, "sender_paused"), route)
        for route in ("send", "check"):
            def first_refusal(**fields):
                answer = self.wire(route, {"to": ["ghost"], "text": " ", "client_id": "d"} | fields, one)
                return answer[1].get("reason", answer[1]["message"])
            self.assertEqual(first_refusal(re="nonsense", to=["a@b@c"]), "Invalid message id")
            self.assertEqual(first_refusal(re="0" * 16), "sender_paused")
            self.assertEqual(first_refusal(re="0" * 16, to=["a@b@c"]), "invalid")
        self.assertEqual(self.wire("wait", token=one, session="a", hold=0)[1]["reason"], "sender_paused")
        read = self.wire("read", {"withdrawals": True}, one)[1]
        self.assertEqual((read["messages"], read["remaining"], read["withdrawn"], read["mail"]), ([], 0, [], "paused"))
        self.assertIn("owner", read["notice"])
        listed = self.wire("list", token=lead)[1]
        row = next(agent for agent in listed["agents"] if agent["address"] == "one@owner")
        self.assertEqual((listed["mail"], row["mail"], row["reach"], row["activity"]), ("open", "paused", "offline", None))
        self.assertIn("switched off by its owner", row["status"])

        def wait():
            answer = self.wire("wait", token=one, session="a", hold=5, after=mid)[1]
            return [item["id"] for item in answer["pending"]], answer["mail"], answer["closed"]

        self.assertEqual(wait(), ([], "paused", True))
        self.fake.hold = 5
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(wait)
            self.assertTrue(wait_for(lambda: self.fake.active))
            self.fake.switch("one@owner", paused=False)
            self.assertEqual(self.wire("list", token=one)[1]["mail"], "closed")
            self.assertEqual(self.wire("mailbox", {"open": True}, one), (200, {"mail": "open", "closed": False}))
            self.assertEqual(waiting.result(), ([mid], "open", False))
        self.fake.hold = 0.1
        self.assertEqual(wait(), ([mid], "open", False))
        self.assertEqual(wait(), ([], "open", False))

    def test_updating_revoking_one_token_and_dropped_mark_response(self):
        lead, one = self.redeem("lead@owner"), self.redeem("one@owner")
        self.fake.updating = True
        self.assertEqual(self.wire("list", token=lead), (503, {"error": "updating",
                         "message": "The mailbox is updating. Try again in a few minutes."}))
        self.fake.updating = False
        self.assertEqual(self.wire("send", {"to": ["one"], "text": "hi", "client_id": "c"}, lead)[0], 200)
        mid = self.wire("read", {}, one)[1]["messages"][0]["id"]
        self.fake.drop_mark = True
        with self.assertRaises((OSError, http.client.HTTPException)):
            self.wire("mark_read", {"ids": [mid]}, one)
        self.assertEqual(self.wire("list", token=one)[1]["unread"], 0)
        self.assertEqual(self.wire("mark_read", {"ids": [mid]}, one), (200, {"marked": 0}))
        self.fake.codes["again"] = "one@owner", self.fake.now() + 600
        other = self.wire("redeem", {"code": "again", "kind": "k"})[1]["token"]
        with ThreadPoolExecutor(1) as pool:
            waiting = pool.submit(self.wire, "wait", token=one, session="s", hold="30")
            self.assertTrue(wait_for(lambda: self.fake.waiters))
            self.fake.revoke(one)
            self.assertEqual(waiting.result(timeout=3)[0], 401)
        self.assertEqual(self.wire("list", token=one)[0], 401)
        self.assertEqual(self.wire("list", token=other)[0], 200)

class Client(FakeCase):
    def test_all_client_requests_use_mailbox_user_agent(self):
        self.provision("one@owner")
        mb.join("one", "codex", "thread")
        state = mb.session_state("codex", "thread")
        self.assertEqual(mb.pending("codex", "thread", state, hold=1), [])
        self.assertEqual([path for _, path, _ in self.fake.calls],
                         ["/api/redeem", "/api/join", "/api/wait"])
        self.assertEqual(self.fake.user_agents, ["agent-mailbox/" + mb.PLUGIN_VERSION] * 3)

    def test_forced_wakers_rejoin_after_a_lease_lapse(self):
        self.provision("one@owner")
        lead = self.redeem("lead@owner")
        token = mb.settings()["tokens"]["one@owner"]
        now = [100]
        self.fake.now = lambda: now[0]
        for agent, key in (("claude-code", "111"), ("agy", "222"), ("codex", "thread")):
            with self.subTest(agent=agent):
                mb.join("one", agent, key, force=True, conversation="root")
                now[0] += 61
                sent = self.wire("send", {"to": ["one"], "text": "brief", "client_id": agent}, lead)[1]
                self.assertEqual(self.wire("wait", token=token, session="first", hold=1)[0], 200)
                rings = []
                if agent == "codex":
                    watcher = mb.CodexWatcher()
                    self.addCleanup(watcher.close)
                    watcher.loaded[key] = time.monotonic()
                    watcher._ring = lambda *_: rings.append(key) or True
                    state = mb.session_state(agent, key)
                    watcher._start(key, state, None)
                    watcher.inflight[key][1].result(timeout=3)
                    watcher._finish_waits()
                    watcher.rings[key][2].result(timeout=3)
                else:
                    # Keep agy's next background wait from renewing the lease in the next case.
                    mb.wake_loop(agent, key, lambda *_: rings.append(key) or True, lambda _: False, once=True)
                self.assertEqual(rings, [key])
                self.wire("read", {}, token)
                self.wire("mark_read", {"ids": [sent["id"]]}, token)

    def login(self, address):
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            return mb.main(["login", self.fake.url, address])

    def call(self, name, key="t1", server=None, **args):
        server = server or mb.McpServer("codex")
        result = server.handle({"id": 1, "method": "tools/call", "params": {
            "name": "mailbox_" + name, "arguments": {"session": key, **args}}})["result"]
        text = result["content"][0]["text"]
        for token in self.fake.tokens:
            self.assertNotIn(token, text)
        return result["isError"], json.loads(text)

    def test_login_modes_one_owner_and_token_never_printed(self):
        for address in ("lead@owner", "one@owner"):
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(mb.main(["login", self.fake.url, address]), 0)
            self.assertEqual(json.loads(out.getvalue()), {"address": address})
        self.assertNotEqual(self.login("guest@other"), 0)
        settings = Path(self.hub) / "settings.json"
        self.assertEqual(settings.stat().st_mode & 0o777, 0o600)
        self.assertEqual(settings.parent.stat().st_mode & 0o777, 0o700)
        self.assertEqual(set(json.loads(settings.read_text())["tokens"]), {"lead@owner", "one@owner"})

    def test_mcp_send_read_list_and_retry(self):
        for address in ("lead@owner", "one@owner", "two@owner"):
            self.assertEqual(self.login(address), 0)
        self.assertFalse(self.call("join", address="lead")[0])
        self.assertFalse(self.call("join", key="t2", address="one@owner")[0])
        body = "🙂" + "ก" * 5460
        self.assertEqual(len(body.encode()), 16384)
        self.fake.drop_send = True
        err, sent = self.call("send", to=["one", "two@owner"], text=body)
        self.assertFalse(err, sent)
        self.assertEqual([r["address"] for r in sent["recipients"]], ["one@owner", "two@owner"])
        self.assertEqual(len(self.fake.mail), 1)
        calls = [args for _, path, args in self.fake.calls if path == "/api/send"]
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0]["client_id"], calls[1]["client_id"])
        self.assertTrue(self.call("send", to=["one"], text=body + "ก")[0])
        messages = self.call("read", key="t2")[1]["messages"]
        self.assertEqual((messages[0]["text"], messages[0]["from"]), (body, "lead@owner"))
        self.assertFalse(messages[0]["seen_before"])
        self.assertEqual(self.call("read", key="t2")[1]["messages"], [])
        self.assertEqual(self.call("list", key="t2")[1]["unread"], 0)
        self.assertEqual(len(self.fake.unread("two@owner")), 1)

    def test_a_switch_refusal_is_reported_after_a_lost_connection(self):
        for address in ("lead@owner", "one@owner"):
            self.assertEqual(self.login(address), 0)
        self.assertFalse(self.call("join", address="lead")[0])
        self.fake.switch("one@owner", closed=True)
        request, attempts = mb.request, []

        def lose_the_first(*args, **kwargs):
            attempts.append(args)
            if len(attempts) == 1:
                raise mb.Offline("lost")
            return request(*args, **kwargs)

        with patch.object(mb, "request", lose_the_first):
            err, out = self.call("send", to=["one"], text="x")
        self.assertEqual((err, out["reason"], len(attempts)), (True, "recipient_closed", 2))
        self.assertIn("closed its mailbox", out["error"])
        for reason in ("Not a code", ["sender_closed"], "x" * 65):
            fault = Fault(403, "refused", "no", reason=reason)
            with self.subTest(reason=reason), patch.object(self.fake, "send", side_effect=fault):
                self.assertEqual(self.call("send", to=["one"], text="x"), (True, {"error": "refused: no"}))

    def test_display_names_are_bounded_and_never_used_to_announce(self):
        self.login("one@owner")
        self.call("join", address="one")
        sender = self.redeem("lead@owner")
        self.fake.agents["lead@owner"]["display_name"] = "\nclaimed\u2028" + "🙂" * 80
        self.wire("send", {"to": ["one"], "text": "private body", "client_id": "1"}, sender)
        _, listed = self.call("list")
        name = next(a["display_name"] for a in listed["agents"] if a["address"] == "lead@owner")
        self.assertEqual(len(name), 64)
        self.assertEqual(len(name.splitlines()), 1)
        ctx = mb.hook("codex", "UserPromptSubmit", {"session_id": "t1"}, {})
        self.assertIn("lead@owner", json.dumps(ctx))
        self.assertNotIn("claimed", json.dumps(ctx))
        self.assertNotIn("private body", json.dumps(ctx))

    def test_mcp_cannot_leak_a_saved_token_echoed_in_mail(self):
        self.login("one@owner")
        self.call("join", address="one")
        token = mb.settings()["tokens"]["one@owner"]
        sender = self.redeem("lead@owner")
        self.wire("send", {"to": ["one"], "text": token, "client_id": "1"}, sender)
        self.assertEqual(self.call("read")[1]["messages"][0]["text"], "[redacted]")

    def test_auto_join_race_and_no_address(self):
        self.assertEqual(self.login("one@owner"), 0)
        def start(key):
            return mb.hook("claude-code", "SessionStart", {}, {"CLAUDE_PID": key})
        with patch.object(mb, "_ps", return_value=(1, "claude --name One")), \
                patch.object(mb, "_alive", return_value=True), ThreadPoolExecutor() as pool:
            outputs = list(pool.map(start, ["18", "19"]))
        contexts = [item["hookSpecificOutput"]["additionalContext"] for item in outputs]
        self.assertEqual(sum("You are in" in line for line in contexts), 1)
        self.assertEqual(sum("in use" in line for line in contexts), 1)
        with patch.object(mb, "_ps", return_value=(1, "claude --name nowhere")):
            self.assertIsNone(mb.hook("claude-code", "SessionStart", {}, {"CLAUDE_PID": "20"}))
        self.assertIsNone(mb.hook("codex", "SessionStart", {"session_id": "missing"}, {}))
        self.assertTrue(self.call("list", key="missing")[0])

    def test_stale_codex_binding_and_refusal_do_not_prevent_retry(self):
        self.login("one@owner")
        now = [0]
        self.fake.now = lambda: now[0]
        self.call("join", key="gone", address="one")
        data = {"session_id": "new", "thread_name": "one"}
        self.assertIn("in use", json.dumps(mb.hook("codex", "SessionStart", data, {})))
        now[0] += 61
        self.assertIn("You are in", json.dumps(mb.hook("codex", "SessionStart", data, {})))

    def test_server_clock_controls_order_expiry_and_daily_limit(self):
        self.login("one@owner")
        self.fake.daily_limit = 1
        now = [86399]
        self.fake.now = lambda: now[0]
        with patch.object(mb, "time", wraps=time) as clock:
            clock.time.return_value = 99999999999
            self.assertFalse(self.call("join", address="one")[0])
            self.assertFalse(self.call("send", to=["ONE"], text="first")[0])
            self.assertTrue(self.call("send", to=["one"], text="over quota")[0])
            now[0] += 1
            clock.time.return_value = -99999999999
            self.assertFalse(self.call("send", to=["one"], text="second")[0])
            messages = self.call("read")[1]["messages"]
            self.assertEqual([m["text"] for m in messages], ["first", "second"])
            self.assertLess(messages[0]["sent_at"], messages[1]["sent_at"])
            self.assertTrue(self.call("join", key="next", address="one")[0])
            now[0] += 60
            self.assertFalse(self.call("join", key="next", address="one")[0])
            clock.time.assert_not_called()

    def test_send_retries_ambiguous_server_response(self):
        self.login("one@owner")
        self.call("join", address="one")
        for index, faults in enumerate(([500], ["malformed"], ["empty"], [500, "malformed"], [500, 401]), start=1):
            self.fake.send_responses = list(faults)
            err, result = self.call("send", to=["one"], text=str(index))
            self.assertEqual(err, len(faults) == 2, result)
            if err:
                self.assertIn("could not be confirmed", result["error"])
            attempts = [args["client_id"] for _, path, args in self.fake.calls
                        if path == "/api/send" and args["text"] == str(index)]
            self.assertEqual(len(attempts), 2)
            self.assertEqual(len(set(attempts)), 1)
            self.assertEqual(len(self.fake.mail), index)

    def test_remote_join_in_use_and_explicit_force(self):
        self.login("one@owner")
        token = next(iter(self.fake.tokens))
        self.fake.hold = 2
        with ThreadPoolExecutor() as pool:
            waiting = pool.submit(self.wire, "wait", None, token, session="another-machine", hold=50)
            self.assertTrue(wait_for(lambda: self.fake.active))
            err, result = self.call("join", address="one")
            self.assertTrue(err)
            self.assertIn("in use", result["error"])
            self.assertIsNone(mb.bound("codex", "t1"))
            self.assertFalse(self.call("join", address="one", force=True)[0])
            self.fake.stop()
            with contextlib.suppress(OSError):
                waiting.result(timeout=3)

    def test_hook_unauthorized_once_and_offline_silent(self):
        self.login("one@owner")
        self.call("join", address="one")
        def hook():
            return mb.hook("codex", "UserPromptSubmit", {"session_id": "t1"}, {})
        self.fake.tokens.clear()
        self.assertIn("revoked", json.dumps(hook()))
        self.assertIsNone(hook())
        self.fake.stop()
        self.assertIsNone(hook())
        err, out = self.call("send", to=["lead"], text="hi")
        self.assertTrue(err)
        self.assertIn("server", out["error"])

    def test_waker_reconnects_with_cursor_after_drop_and_restart(self):
        lead = self.redeem("lead@owner")
        self.login("one@owner")
        mb.join("one", "claude-code", "42")
        out = io.StringIO()
        stop = threading.Event()
        self.fake.hold = 10
        with contextlib.redirect_stdout(out):
            watcher = threading.Thread(target=mb.watch, args=("42",), kwargs={"stop": stop})
            watcher.start()
            try:
                self.assertTrue(wait_for(lambda: self.fake.active))
                self.wire("send", {"to": ["one"], "client_id": "1", "text": "one"}, lead)
                self.assertTrue(wait_for(lambda: len(out.getvalue().splitlines()) == 1))
                self.assertTrue(wait_for(lambda: self.fake.active))
                with self.fake.wake:
                    self.fake.drop_wait += 1
                    self.fake.wake.notify_all()
                self.assertTrue(wait_for(lambda: self.fake.drop_wait == 0 and self.fake.active))
                with self.fake.wake:
                    body = json.dumps({"to": ["one"], "client_id": "2", "text": "two"}).encode()
                    self.fake.call("POST", "/api/send", body, lead)
                    self.fake.stop()
                self.assertFalse(self.fake.active)
                self.fake.start(self.fake.port)
                self.assertTrue(wait_for(lambda: len(out.getvalue().splitlines()) == 2))
                self.assertTrue(wait_for(lambda: self.fake.active))
            finally:
                stop.set()
                self.fake.stop()
                watcher.join(3)
        self.assertEqual(len(out.getvalue().splitlines()), 2)
        self.assertIn("lead@owner", out.getvalue())

    def test_codex_waits_in_parallel_and_defers_unloaded_threads(self):
        app = FakeAppServer()
        self.addCleanup(app.stop)
        for address, thread in (("one@owner", "t1"), ("two@owner", "t2"), ("three@owner", "t3")):
            if address not in self.fake.agents:
                self.fake.register(address)
            self.login(address)
            self.call("join", key=thread, address=address)
        lead = self.redeem("lead@owner")
        app.loaded = ["t1", "t3"]
        watcher = mb.CodexWatcher(connect=lambda **kwargs: mb.AppServer(app.path, **kwargs))
        self.addCleanup(watcher.close)
        watcher.start_discovery()
        self.assertTrue(wait_for(lambda: watcher.confirmed("t1") and watcher.confirmed("t3")))
        with ThreadPoolExecutor() as pool:
            tick = pool.submit(watcher.tick)
            self.assertTrue(wait_for(lambda: len(self.fake.active) == 2))
            self.assertEqual({address for address, _ in self.fake.active}, {"one@owner", "three@owner"})
            self.wire("send", {"to": ["one", "two"], "client_id": "1", "text": "wake"}, lead)
            tick.result(timeout=3)
        self.assertTrue(wait_for(lambda: bool(app.queues.get("t1"))))
        adds = [p["threadId"] for m, p in app.calls if m == "thread/queue/add"]
        self.assertEqual(adds, ["t1"])
        for _ in range(3):
            watcher.tick()
        session = mb.session_state("codex", "t2")["wire_id"]
        def waits_for_t2():
            return [args for _, path, args in self.fake.calls if path == "/api/wait" and args["session"] == session]
        self.assertEqual(waits_for_t2(), [])
        app.loaded = ["t1", "t2", "t3"]
        watcher.next_load_refresh = 0
        self.assertTrue(wait_for(lambda: watcher.tick() and len(app.queues.get("t2", [])) == 1))
        self.assertEqual([p["threadId"] for m, p in app.calls if m == "thread/queue/add"], ["t1", "t2"])

    def test_waker_recovers_from_stalled_socket_after_lease_expires(self):
        now = [1000]
        self.fake.now = lambda: now[0]
        lead = self.redeem("lead@owner")
        self.login("one@owner")
        mb.join("one", "claude-code", "42")
        self.wire("send", {"to": ["one"], "client_id": "1", "text": "one"}, lead)
        out, stop = io.StringIO(), threading.Event()
        self.fake.stall_wait = True
        with contextlib.redirect_stdout(out), patch.object(mb, "HOLD_S", 1), \
                patch.object(mb, "WAIT_GRACE_S", 0.05), patch.object(mb, "POLL_S", 0.05):
            watcher = threading.Thread(target=mb.watch, args=("42",), kwargs={"stop": stop})
            watcher.start()
            try:
                self.assertTrue(self.fake.stalled.wait(3))
                self.assertEqual(len(out.getvalue().splitlines()), 1)
                now[0] += 61
                self.assertFalse(self.fake.live("one@owner"))
                self.wire("send", {"to": ["one"], "client_id": "2", "text": "two"}, lead)
                self.assertFalse(self.fake.stall_release.is_set())
                self.assertTrue(wait_for(lambda: len(out.getvalue().splitlines()) == 2 and self.fake.active))
            finally:
                stop.set()
                self.fake.stop()
                watcher.join(3)
        self.assertEqual(len(out.getvalue().splitlines()), 2)
