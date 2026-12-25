import contextlib
import io
import json
import logging
import os
import stat
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

from support import FAST, Collector, FakeCase, amc, until


class StatusServer:
    """Answers every request with the status and body in `reply`."""

    def __init__(self):
        self.reply, self.requests = (200, b"{}", {}), []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                server.requests.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                status, body, headers = server.reply
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            do_GET = do_POST = handle_any

            def log_message(self, *_):
                pass

        self.http = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.http.server_port}"
        self.thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def stop(self):
        self.http.shutdown()
        self.http.server_close()
        self.thread.join()


class Login(FakeCase):
    def test_redeem_save_and_load_write_exactly_the_three_keys_0600_in_a_0700_folder(self):
        credentials = self.creds()
        self.assertEqual((credentials.url, credentials.address), (self.fake.url, "robot@owner"))
        path = os.path.join(self.tmp, "new", "robot.json")
        credentials.save(path)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.dirname(path)).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, encoding="utf-8") as f:
            self.assertEqual(json.load(f), {"url": self.fake.url, "address": "robot@owner",
                                            "token": credentials.token})
        self.assertEqual(amc.Credentials.load(path), credentials)
        self.assertNotIn(credentials.token, repr(credentials))
        self.assertEqual(os.listdir(os.path.dirname(path)), ["robot.json"])

    def test_load_ignores_unknown_extra_keys(self):
        path = os.path.join(self.tmp, "robot.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"url": self.fake.url + "/", "address": "robot@owner", "token": "t", "note": 1}, f)
        self.assertEqual(amc.Credentials.load(path), amc.Credentials(self.fake.url, "robot@owner", "t"))
        for bad in ({"url": self.fake.url, "address": "robot@owner"}, ["x"], {"url": 1, "address": "a", "token": "t"}):
            with open(path, "w", encoding="utf-8") as f:
                json.dump(bad, f)
            with self.assertRaises(amc.Invalid):
                amc.Credentials.load(path)

    def test_save_is_atomic(self):
        path = os.path.join(self.tmp, "robot.json")
        amc.Credentials(self.fake.url, "robot@owner", "old").save(path)
        with mock.patch.object(amc.os, "replace", side_effect=OSError("disk")), self.assertRaises(OSError):
            amc.Credentials(self.fake.url, "robot@owner", "new").save(path)
        self.assertEqual(amc.Credentials.load(path).token, "old")
        self.assertEqual(os.listdir(self.tmp), ["robot.json"])

    def test_atomic_writes_fsync_the_folder_after_the_rename(self):
        synced, real_fsync, real_replace = [], os.fsync, os.replace

        def fsync(fd):
            synced.append("folder" if stat.S_ISDIR(os.fstat(fd).st_mode) else "file")
            real_fsync(fd)

        def replace(*args):
            synced.append("rename")
            real_replace(*args)

        with mock.patch.object(amc.os, "fsync", fsync), mock.patch.object(amc.os, "replace", replace):
            amc.Credentials(self.fake.url, "robot@owner", "t").save(os.path.join(self.tmp, "robot.json"))
        self.assertEqual(synced, ["file", "rename", "folder"])

    def test_http_is_refused_outside_localhost_and_only_origins_are_accepted(self):
        for url in ("http://example.com", "http://10.0.0.1:8080", "ftp://localhost", "https://h/path",
                    "https://user@h", "https://h?q", "https://h#f", "localhost", "", None, "https://h:0"):
            with self.assertRaises(amc.Invalid, msg=url):
                amc.redeem(url, "code", "robot")
        for url in ("https://example.com", "https://example.com:8443/", "http://localhost:1", "http://127.0.0.1"):
            self.assertEqual(amc.server_origin(url), url.rstrip("/"))

    def test_redirects_are_refused(self):
        server = StatusServer()
        self.addCleanup(server.stop)
        server.reply = 307, b"", {"Location": self.fake.url + "/api/redeem"}
        code = self.code("robot@owner")
        with self.assertRaises(amc.Refused) as caught:
            amc.redeem(server.url, code, "robot")
        self.assertEqual((caught.exception.status, caught.exception.code), (307, "redirect"))
        self.assertEqual(self.fake.calls, [])

    def test_used_code_and_lost_redeem_response(self):
        code = self.code("robot@owner")
        amc.redeem(self.fake.url, code, "robot")
        with self.assertRaises(amc.Revoked) as caught:
            amc.redeem(self.fake.url, code, "robot")
        self.assertIn("new code", str(caught.exception))
        server = StatusServer()
        self.addCleanup(server.stop)
        server.reply = 200, b"{", {}
        with self.assertRaises(amc.Offline) as caught:
            amc.redeem(server.url, "c", "robot")
        self.assertIn("new code", str(caught.exception))

    def test_control_characters_in_credentials_are_invalid(self):
        for url, address, token in ((self.fake.url, "robot@owner", "s3cr3t\r\nX-Evil: 1"),
                                    (self.fake.url, "robot@owner", "s3cr3t\n"),
                                    (self.fake.url, "robot@owner\r", "s3cr3t"),
                                    (self.fake.url + "\n", "robot@owner", "s3cr3t"),
                                    (self.fake.url, "robot@owner", "s3cr3t\x00"),
                                    (self.fake.url, "robot@owner", "")):
            with self.assertRaises(amc.Invalid, msg=repr((url, address))):
                amc.Credentials(url, address, token)
            path = os.path.join(self.tmp, "bad.json")
            with open(path, "w", encoding="utf-8") as f:
                json.dump({"url": url, "address": address, "token": token}, f)
            with self.assertRaises(amc.Invalid) as caught:
                amc.Credentials.load(path)
            self.assertNotIn("s3cr3t", str(caught.exception))


class Errors(FakeCase):
    def test_each_status_maps_to_its_error(self):
        server = StatusServer()
        self.addCleanup(server.stop)
        box = amc.Mailbox(amc.Credentials(server.url, "robot@owner", "secret-token"), timing=FAST)
        cases = [
            (400, "invalid", amc.Invalid), (401, "unauthorized", amc.Revoked), (403, "refused", amc.Refused),
            (404, "unknown_address", amc.Refused), (409, "in_use", amc.InUse), (413, "too_large", amc.Refused),
            (429, "recipient_full", amc.Refused), (429, "daily_limit", amc.Refused),
            (503, "updating", amc.Updating), (503, "unavailable", amc.Offline), (500, "internal", amc.Offline),
            (502, None, amc.Offline), (507, "storage_full", amc.Refused), (418, None, amc.Refused),
        ]
        for status, code, error in cases:
            body = json.dumps({"error": code, "message": f"{code} for secret-token"}).encode() if code else b"<html>"
            server.reply = status, body, {}
            with self.assertRaises(error, msg=(status, code)) as caught:
                box.list()
            self.assertIs(type(caught.exception), error)
            self.assertEqual(caught.exception.status, status)
            self.assertNotIn("secret-token", str(caught.exception))
            if error is amc.Refused and code:
                self.assertEqual(caught.exception.code, code)
                self.assertIn(code, str(caught.exception))
        for body in (b"[]", b"{", b"\xff"):
            server.reply = 200, body, {}
            with self.assertRaises(amc.Offline):
                box.list()
        server.stop()
        self.addCleanup(lambda: None)
        server.stop = lambda: None
        with self.assertRaises(amc.Offline):
            box.list()

    def test_an_error_code_carrying_a_secret_or_odd_characters_is_dropped(self):
        server = StatusServer()
        self.addCleanup(server.stop)
        box = amc.Mailbox(amc.Credentials(server.url, "robot@owner", "plainsecret"), timing=FAST)
        for code in ("plainsecret", "token plainsecret", "Bearer plainsecret", "x" * 65, "bad\ncode"):
            server.reply = 418, json.dumps({"error": code}).encode(), {}
            with self.assertRaises(amc.Refused, msg=code) as caught:
                box.list()
            self.assertIsNone(caught.exception.code, msg=code)
            self.assertNotIn("plainsecret", str(caught.exception))
            self.assertIn("HTTP 418", str(caught.exception))

    def test_timing_is_checked_and_the_hold_is_sent_as_plain_decimals(self):
        for bad in ({"hold": 0}, {"hold": -1}, {"hold": float("nan")}, {"hold": float("inf")}, {"hold": "50"},
                    {"hold": True}, {"wait_timeout": 0}, {"offline_cap": -0.5}, {"close_timeout": None},
                    {"read_batch": 0}, {"read_batch": 101}, {"read_batch": 50.0}, {"send_attempts": 0}):
            with self.assertRaises(amc.Invalid, msg=bad):
                amc.Timing(**bad)
        box = self.box(timing=amc.Timing(**{**FAST.__dict__, "hold": 1e-05}))
        box.receive(Collector(), "robot")
        self.assertTrue(until(lambda: self.calls("wait") >= 2))
        holds = {a["hold"] for _, p, a in self.fake.calls if p == "/api/wait"}
        self.assertEqual((holds, box.error), ({"0.00001"}, None))

    def test_backoff_stays_within_its_caps(self):
        timing = amc.Timing()
        self.assertEqual((timing.hold, timing.wait_timeout, timing.read_batch, timing.close_timeout), (50, 55, 100, 2))
        for failures in range(1, 30):
            cap = min(60, 2 ** (failures - 1))
            self.assertEqual(timing.offline_delay(failures, rand=lambda: 1), cap)
            self.assertEqual(timing.offline_delay(failures, rand=lambda: 0), 0)
            self.assertTrue(0 <= timing.offline_delay(failures) <= cap)
            low = min(300, 60 * 2 ** (failures - 1))
            self.assertTrue(low <= timing.updating_delay(failures) <= low * 1.2 <= 360)
        self.assertEqual(timing.updating_delay(1, rand=lambda: 0), 60)


class Send(FakeCase):
    def test_send_list_and_client_checks(self):
        box = self.box()
        result = box.send(["one", "lead@owner"], "hello")
        self.assertEqual([r["address"] for r in result["recipients"]], ["one@owner", "lead@owner"])
        self.assertEqual(box.send("one", "x" * 16384)["id"], "0000000000000002")
        listing = box.list()
        self.assertEqual(listing["unread"], 0)
        self.assertIn("one@owner", [a["address"] for a in listing["agents"]])
        for to, text in (([], "t"), (["a"] * 21, "t"), (["a@b@c"], "t"), ([""], "t"), (["one"], " \n"),
                         (["one"], "x" * 16385), (["one"], "\ud800"), (["one"], None)):
            with self.assertRaises(amc.Invalid, msg=(len(to), text and text[:5])):
                box.send(to, text)
        with self.assertRaises(amc.Invalid):
            box.send("one", "t", client_id=" ")
        self.assertEqual(len(self.fake.mail), 2)
        with self.assertRaises(amc.Refused) as caught:
            box.send("nobody", "t")
        self.assertEqual(caught.exception.code, "unknown_address")

    def test_a_lost_send_response_is_retried_with_the_same_client_id(self):
        box = self.box()
        self.fake.drop_send = True
        result = box.send("one", "hello")
        self.assertEqual(len(self.fake.mail), 1)
        self.assertEqual(result["id"], self.fake.mail[0]["id"])
        ids = {args["client_id"] for _, path, args in self.fake.calls if path == "/api/send"}
        self.assertEqual(len(ids), 1)
        self.assertEqual(self.calls("send"), 2)

    def test_the_outbox_resends_after_a_lost_response_and_gives_one_message(self):
        state = os.path.join(self.tmp, "state")
        credentials = self.creds()
        box = self.box(credentials=credentials, state_dir=state, timing=amc.Timing(send_attempts=1))
        self.fake.drop_send = True
        with self.assertRaises(amc.Offline) as caught:
            box.send("one", "hello")
        outbox = os.path.join(state, "outbox")
        self.assertEqual(len(os.listdir(outbox)), 1)
        self.assertEqual(stat.S_IMODE(os.stat(os.path.join(outbox, os.listdir(outbox)[0])).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(state).st_mode), 0o700)
        restarted = self.box(credentials=credentials, state_dir=state)
        results = restarted.resend_outbox()
        self.assertEqual([r["id"] for r in results], [self.fake.mail[0]["id"]])
        self.assertEqual(len(self.fake.mail), 1)
        self.assertEqual(os.listdir(outbox), [])
        self.assertEqual({a["client_id"] for _, p, a in self.fake.calls if p == "/api/send"},
                         {caught.exception.client_id})
        with self.assertRaises(amc.Refused):
            restarted.send("nobody", "t")
        self.assertEqual(os.listdir(outbox), [])

    def test_the_receive_loop_resends_the_outbox_on_start(self):
        state = os.path.join(self.tmp, "state")
        credentials = self.creds()
        self.fake.updating = True
        with self.assertRaises(amc.Updating):
            self.box(credentials=credentials, state_dir=state).send("one", "hello")
        self.fake.updating = False
        box = self.box(credentials=credentials, state_dir=state)
        box.receive(Collector(), "robot")
        self.assertTrue(until(lambda: len(self.fake.mail) == 1))
        self.assertTrue(until(lambda: not os.listdir(os.path.join(state, "outbox"))))

    def test_a_huge_ack_is_split_below_the_body_limit(self):
        box = self.box()
        sent = [self.send("lead@owner", "robot", f"m{i}")["id"] for i in range(3)]
        box.read()
        ids = [f"{n:016d}" for n in range(100, 20100)] + sent + sent  # about 400 KB as one body
        self.assertEqual(box.ack(ids), 3)
        self.assertEqual(self.unread(), 0)
        bodies = [a["ids"] for _, p, a in self.fake.calls if p == "/api/mark_read"]
        self.assertGreater(len(bodies), 1)
        self.assertEqual(sorted(i for body in bodies for i in body), sorted(set(ids)))
        self.assertEqual(box.ack([]), 0)

    def test_transient_refusals_keep_the_outbox_entry(self):
        state = os.path.join(self.tmp, "state")
        box = self.box(state_dir=state)
        outbox = os.path.join(state, "outbox")
        self.fake.storage_full = True
        with self.assertRaises(amc.Refused) as full:
            box.send("one", "first")
        self.assertEqual((full.exception.status, len(os.listdir(outbox))), (507, 1))
        self.fake.storage_full, self.fake.daily_limit = False, 0
        with self.assertRaises(amc.Refused) as limit:
            box.send("one", "second")
        self.assertEqual((limit.exception.status, len(os.listdir(outbox))), (429, 2))
        self.assertEqual(box.resend_outbox(), [])  # still refused: both kept
        self.assertEqual(len(os.listdir(outbox)), 2)
        self.fake.daily_limit = 2000
        self.assertEqual(len(box.resend_outbox()), 2)
        self.assertEqual(sorted(m["text"] for m in self.fake.mail), ["first", "second"])
        self.assertEqual({a["client_id"] for _, p, a in self.fake.calls if p == "/api/send"},
                         {full.exception.client_id, limit.exception.client_id})
        self.assertEqual(os.listdir(outbox), [])

    def test_a_send_answer_without_an_id_is_an_error_and_keeps_the_outbox_entry(self):
        server = StatusServer()
        self.addCleanup(server.stop)
        state = os.path.join(self.tmp, "state")
        box = amc.Mailbox(amc.Credentials(server.url, "robot@owner", "t"), state_dir=state, timing=FAST)
        for body in (b"{}", b'{"id": 7, "recipients": []}', b'{"id": "0000000000000001"}'):
            server.reply = 200, body, {}
            with self.assertRaises(amc.MailboxError, msg=body):
                box.send("one", "hello")
        self.assertEqual(len(os.listdir(os.path.join(state, "outbox"))), 3)
        self.assertEqual(sum(p == "/api/send" for p in server.requests), 3 * FAST.send_attempts)

    def test_a_state_dir_belongs_to_one_address(self):
        state = os.path.join(self.tmp, "state")
        self.box(state_dir=state)
        with self.assertRaises(amc.Invalid):
            self.box("one@owner", state_dir=state)


class Receive(FakeCase):
    def test_receive_delivers_once_and_ack_marks_read(self):
        box = self.box()
        got = Collector()
        box.receive(got, "robot")
        self.assertTrue(until(lambda: self.fake.waiters))
        sent = self.send("lead@owner", "robot", "hello")
        self.assertTrue(until(lambda: got.ids == [sent["id"]]))
        message = got.messages[0]
        self.assertEqual((message.sender, message.to, message.text, message.seen_before),
                         ("lead@owner", ("robot@owner",), "hello", False))
        self.assertNotIn("hello", repr(message))
        self.assertEqual(box.unacked(), [sent["id"]])
        self.assertEqual(box.ack([message.id]), 1)
        self.assertEqual((self.unread(), box.unacked()), (0, []))
        time.sleep(0.5)
        self.assertEqual(got.ids, [sent["id"]])

    def test_several_batches_sent_while_down_all_arrive(self):
        sent = [self.send("lead@owner", "robot", f"a{i}")["id"] for i in range(80)]
        sent += [self.send("one@owner", "robot", f"b{i}")["id"] for i in range(80)]
        box = self.box()
        got = Collector()
        box.receive(got, "robot")
        self.assertTrue(until(lambda: len(got.ids) == 160, 10))
        sent.append(self.send("lead@owner", "robot", "late")["id"])
        self.assertTrue(until(lambda: len(got.ids) == 161))
        self.assertEqual(sorted(got.ids), sent)
        box.ack(got.ids)
        self.assertEqual(self.unread(), 0)

    def test_ack_by_id_after_a_restart_without_state_dir(self):
        credentials = self.creds()
        ids = [self.send("lead@owner", "robot", f"m{i}")["id"] for i in range(3)]
        box = self.box(credentials=credentials)
        got = Collector()
        box.receive(got, "robot")
        self.assertTrue(until(lambda: len(got.ids) == 3))
        box.ack(ids[0])
        box.close()
        again = Collector()
        restarted = self.box(credentials=credentials)
        restarted.receive(again, "robot")
        self.assertTrue(until(lambda: len(again.ids) == 2))
        self.assertEqual(again.ids, ids[1:])
        self.assertTrue(all(m.seen_before for m in again.messages))
        self.assertEqual(restarted.ack(ids[1:]), 2)
        self.assertEqual(self.unread(), 0)

    def test_ack_by_id_after_a_restart_with_state_dir_offers_unacked_ids_instead_of_redelivering(self):
        credentials, state = self.creds(), os.path.join(self.tmp, "state")
        ids = [self.send("lead@owner", "robot", f"m{i}")["id"] for i in range(3)]
        box = self.box(credentials=credentials, state_dir=state)
        got = Collector()
        box.receive(got, "robot")
        self.assertTrue(until(lambda: len(got.ids) == 3))
        box.ack(ids[0])
        box.close()
        restarted = self.box(credentials=credentials, state_dir=state)
        self.assertEqual(restarted.unacked(), ids[1:])
        again = Collector()
        restarted.receive(again, "robot")
        self.assertTrue(until(lambda: self.fake.waiters))
        newer = self.send("one@owner", "robot", "new")["id"]
        self.assertTrue(until(lambda: again.ids == [newer]))
        self.assertEqual(restarted.ack(restarted.unacked()), 3)
        self.assertEqual((self.unread(), restarted.unacked()), (0, []))
        restarted.close()
        self.assertEqual(self.box(credentials=credentials, state_dir=state).unacked(), [])

    def test_a_lost_ack_response_is_retried(self):
        box = self.box()
        got = Collector()
        box.receive(got, "robot")
        self.send("lead@owner", "robot", "hi")
        self.assertTrue(until(lambda: got.ids))
        self.fake.drop_mark = True
        box.ack(got.ids)
        self.assertEqual((self.unread(), self.calls("mark_read"), box.unacked()), (0, 2, []))

    def test_an_ack_answer_without_an_integer_marked_is_offline_so_the_caller_retries(self):
        server = StatusServer()
        self.addCleanup(server.stop)
        box = amc.Mailbox(amc.Credentials(server.url, "robot@owner", "t"), timing=FAST)
        self.addCleanup(box.close)
        for body in (b"{}", b'{"marked": "1"}', b'{"marked": true}', b'{"marked": -1}', b'{"marked": 1.0}'):
            server.reply = 200, body, {}
            server.requests.clear()
            with self.assertRaises(amc.Offline, msg=body):
                box.ack(["0000000000000001"])
            self.assertEqual(server.requests, ["/api/mark_read"] * FAST.send_attempts, body)
        server.reply = 200, b'{"marked": 1}', {}
        self.assertEqual(box.ack(["0000000000000001"]), 1)

    def test_handler_errors_do_not_stop_the_loop(self):
        box = self.box()
        got = Collector()

        def handler(message):
            got(message)
            raise RuntimeError(message.text)

        box.receive(handler, "robot")
        self.send("lead@owner", "robot", "one")
        self.assertTrue(until(lambda: len(got.ids) == 1))
        self.send("lead@owner", "robot", "two")
        self.assertTrue(until(lambda: len(got.ids) == 2))

    def test_the_lease_is_kept_while_a_handler_blocks_and_a_second_receiver_gets_in_use(self):
        offset = [0.0]
        self.fake.now = lambda: time.time() + offset[0]
        credentials = self.creds()
        release, started = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def handler(message):
            started.set()
            release.wait(10)

        box = self.box(credentials=credentials)
        box.receive(handler, "robot-1")
        self.send("lead@owner", "robot", "slow")
        self.assertTrue(started.wait(5))
        for _ in range(3):  # 210 s of server time while the handler blocks
            offset[0] += 70
            time.sleep(0.5)
        other = self.box()
        other.receive(Collector(), "robot-2")
        with self.assertRaises(amc.InUse):
            other.wait_stopped(5)
        self.assertNotIn(("POST", "/api/join"), [(m, p) for m, p, a in self.fake.calls if a.get("force")])
        release.set()
        box.close()
        restarted = self.box(credentials=credentials)
        states = []
        restarted.receive(Collector(), "robot-1", on_state=states.append)
        self.assertTrue(until(lambda: states == ["ok"], 2))
        self.assertIsNone(restarted.error)

    def test_close_from_another_thread_ends_an_in_flight_wait_promptly(self):
        self.fake.stall_wait = True
        box = self.box()
        box.receive(Collector(), "robot")
        self.assertTrue(self.fake.stalled.wait(5))
        started = time.monotonic()
        threading.Thread(target=box.close).start()
        self.assertTrue(box.wait_stopped(FAST.close_timeout))
        self.assertLess(time.monotonic() - started, FAST.close_timeout)
        self.assertFalse([t for t in threading.enumerate() if t.name == "agent-mailbox-receive"])

    def test_close_ends_a_held_wait_promptly(self):
        self.fake.hold = 30
        box = self.box()
        box.receive(Collector(), "robot")
        self.assertTrue(until(lambda: self.fake.waiters))
        started = time.monotonic()
        box.close()
        self.assertLess(time.monotonic() - started, 1)
        self.assertTrue(box.wait_stopped(0))

    def test_on_state_reports_offline_ok_and_updating(self):
        box = self.box()
        states = []
        box.receive(Collector(), "robot", on_state=states.append)
        self.assertTrue(until(lambda: states == ["ok"]))
        # Drop three held waits. The fake drops only waits, so each retry's drain read succeeds;
        # a drain does not report ok after a failure, so the state stays offline until a wait
        # completes, and then reports ok once.
        self.fake.drop_wait = 3
        self.assertTrue(until(lambda: states == ["ok", "offline", "ok"]))
        self.assertEqual(self.fake.drop_wait, 0)
        self.fake.updating = True
        self.assertTrue(until(lambda: states[-1:] == ["updating"]))
        self.fake.updating = False
        self.assertTrue(until(lambda: states[-1:] == ["ok"]))
        self.assertEqual(states, ["ok", "offline", "ok", "updating", "ok"])
        sent = self.send("lead@owner", "robot", "after")
        self.assertTrue(until(lambda: box.unacked() == [sent["id"]]))

    def test_a_proxy_that_cuts_every_wait_backs_off_to_the_cap_without_flapping(self):
        # Every wait is cut while drain reads pass. Only a completed wait resets the backoff and
        # reports ok, so the backoff climbs to its cap and on_state stays offline.
        timing = amc.Timing(**{**FAST.__dict__, "offline_base": 0.01, "offline_cap": 0.08})
        real, bounds = amc.Timing.offline_delay, []

        def delay(self, failures, rand=None):
            bounds.append(min(self.offline_cap, self.offline_base * 2 ** max(0, failures - 1)))
            return real(self, failures)

        box, got, states = self.box(timing=timing), Collector(), []
        with mock.patch.object(amc.Timing, "offline_delay", delay):
            box.receive(got, "robot", on_state=states.append)
            self.assertTrue(until(lambda: states == ["ok"] and self.fake.waiters))
            self.fake.cut_waits = True
            sent = self.send("lead@owner", "robot", "during the cuts")["id"]
            self.assertTrue(until(lambda: bounds.count(timing.offline_cap) >= 3))
            self.assertTrue(until(lambda: got.ids == [sent]))  # delivered by a drain
            self.assertEqual(states, ["ok", "offline"])
            self.assertEqual(bounds[:4], [0.01, 0.02, 0.04, 0.08])
            self.fake.cut_waits = False
            self.assertTrue(until(lambda: states == ["ok", "offline", "ok"]))
            steps = len(bounds)
            self.fake.drop_wait = 1  # the first failure after a completed wait starts at the base
            self.assertTrue(until(lambda: len(bounds) > steps))
            self.assertEqual(bounds[steps], timing.offline_base)
        self.assertLessEqual(len(states) - 1, len(bounds))
        self.assertIsNone(box.error)

    def test_revocation_during_a_wait_raises_revoked(self):
        credentials = self.creds()
        box = self.box(credentials=credentials)
        box.receive(Collector(), "robot")
        self.assertTrue(until(lambda: self.fake.waiters))
        self.fake.revoke(credentials.token)
        with self.assertRaises(amc.Revoked):
            box.wait_stopped(3)
        self.assertIsInstance(box.error, amc.Revoked)

    def test_101_fetched_unread_messages_do_not_spin_and_the_newest_arrives_after_one_ack(self):
        sent = [self.send("lead@owner", "robot", f"a{i}")["id"] for i in range(60)]
        sent += [self.send("one@owner", "robot", f"b{i}")["id"] for i in range(41)]
        for message in self.fake.mail:
            message["seen"].add("robot@owner")
        box = self.box()
        got = Collector()
        box.receive(got, "robot")
        self.assertTrue(until(lambda: box.unreachable is not None))
        self.assertEqual(box.unreachable, amc.Unreachable(1, sent[-1]))
        self.assertEqual(sorted(got.ids), sent[:100])
        waits, reads = self.calls("wait"), self.calls("read")
        time.sleep(3)  # the fake holds a wait 0.3 s
        self.assertLessEqual(self.calls("wait") - waits, 12)
        self.assertLessEqual(self.calls("read") - reads, 2)
        self.assertEqual(len(got.ids), 100)
        box.ack(sent[0])
        self.assertTrue(until(lambda: sent[-1] in got.ids))
        self.assertIsNone(box.unreachable)
        self.assertEqual(len(got.ids), 101)

    def test_one_receive_loop_per_mailbox_and_session_keys_are_checked(self):
        box = self.box()
        box.receive(Collector(), "robot")
        with self.assertRaises(RuntimeError):
            box.receive(Collector(), "robot")
        with self.assertRaises(amc.Invalid):
            self.box().receive(Collector(), "bad key")

    def test_a_proxy_408_or_429_in_the_loop_backs_off_instead_of_ending_it(self):
        box = self.box()
        original, refusals = box._call, [408, 429]

        def call(method, route, **kwargs):
            if route == "wait" and refusals:
                raise amc.Refused("refused", status=refusals.pop(0))
            return original(method, route, **kwargs)

        box._call = call
        got, states = Collector(), []
        box.receive(got, "robot", on_state=states.append)
        self.assertTrue(until(lambda: not refusals and self.calls("wait") >= 1))
        sent = self.send("lead@owner", "robot", "after the refusals")["id"]
        self.assertTrue(until(lambda: got.ids == [sent]))
        self.assertIsNone(box.error)
        self.assertIn("offline", states)


class Secrets(FakeCase):
    def test_token_code_and_text_are_absent_from_logs_errors_and_reprs(self):
        logger = logging.getLogger("agent_mailbox_client")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(logger.setLevel, logging.NOTSET)
        code = self.code("robot@owner")
        credentials = amc.redeem(self.fake.url, code, "robot")
        texts, errors = ["the secret plan 42", "second secret 43"], []
        with contextlib.suppress(amc.MailboxError) as _:
            try:
                amc.redeem(self.fake.url, code, "robot")
            except amc.MailboxError as error:
                errors.append(error)
        box = self.box(credentials=credentials, state_dir=os.path.join(self.tmp, "s"))
        got = Collector()
        states = []
        box.receive(got, "robot", on_state=states.append)
        self.send("lead@owner", "robot", texts[0])
        self.assertTrue(until(lambda: got.ids))
        for error in (lambda: box.send("nobody", texts[1]), lambda: box.send("one", "x" * 20000)):
            try:
                error()
            except amc.MailboxError as caught:
                errors.append(caught)
        self.fake.drop_wait = 3
        self.assertTrue(until(lambda: "offline" in states))
        box.ack(got.ids)
        self.fake.revoke(credentials.token)
        with self.assertRaises(amc.Revoked):
            box.wait_stopped(3)
        errors.append(box.error)
        output = stream.getvalue() + "".join(f"{e!s}{e!r}" for e in errors)
        output += repr(credentials) + repr(box) + "".join(map(repr, got.messages))
        self.assertGreater(len(errors), 3)
        self.assertIn("delivering", stream.getvalue())
        for secret in [credentials.token, code] + texts:
            self.assertNotIn(secret, output)

    def test_a_message_id_that_is_not_16_digits_is_an_unreadable_response_and_never_logged(self):
        logger = logging.getLogger("agent_mailbox_client")
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(logger.setLevel, logging.NOTSET)
        server = StatusServer()
        self.addCleanup(server.stop)
        bad = "9999999999999999 forged\nWARNING fake line"
        message = {"id": bad, "from": "lead@owner", "text": "hi"}
        # One body for every route: join passes, a drain reads nothing and leaves mail unread, and
        # the wait names an id that is not 16 digits.
        server.reply = 200, json.dumps({"messages": [], "remaining": 1, "pending": [{"id": bad}]}).encode(), {}
        box = amc.Mailbox(amc.Credentials(server.url, "robot@owner", "t"), timing=FAST)
        self.addCleanup(box.close)
        states = []
        box.receive(Collector(), "robot", on_state=states.append)
        self.assertTrue(until(lambda: sum(p.startswith("/api/wait?") for p in list(server.requests)) >= 3))
        box.close()
        self.assertNotIn("forged", stream.getvalue())
        self.assertIsNone(box.unreachable)
        self.assertEqual(states, ["ok", "offline"])  # join says ok; no wait ever completes
        for body in ({"messages": [message], "remaining": 0}, {"id": bad, "recipients": []},
                     {"id": "123456789012345", "recipients": []}, {"id": "\u0661" * 16, "recipients": []}):
            server.reply = 200, json.dumps(body).encode(), {}
            reader = amc.Mailbox(amc.Credentials(server.url, "robot@owner", "t"), timing=FAST)
            self.addCleanup(reader.close)
            with self.assertRaises(amc.Offline, msg=body):
                reader.read() if "messages" in body else reader.send("one", "hello")
        self.assertNotIn("forged", stream.getvalue())

    def test_info_logs_name_no_sender_and_debug_logs_name_the_sender(self):
        logger = logging.getLogger("agent_mailbox_client")
        records = []
        handler = logging.Handler()
        handler.emit = records.append
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)
        self.addCleanup(logger.removeHandler, handler)
        self.addCleanup(logger.setLevel, logging.NOTSET)
        box = self.box()
        got = Collector()
        box.receive(got, "robot")
        sent = self.send("lead@owner", "robot", "a private note")["id"]
        self.assertTrue(until(lambda: got.ids == [sent]))
        box.ack(got.ids)
        box.close()
        info = [r.getMessage() for r in records if r.levelno >= logging.INFO]
        debug = [r.getMessage() for r in records if r.levelno < logging.INFO]
        self.assertIn(f"delivering {sent}", info)
        for line in info:
            self.assertNotIn("lead", line)
            self.assertNotIn("private note", line)
        self.assertTrue(any("lead@owner" in line for line in debug))
        for line in debug:
            self.assertNotIn("private note", line)

    def test_shutting_down_a_tls_request_keeps_its_ssl_object(self):
        import socket
        import ssl
        import types
        context = ssl.create_default_context()
        context.check_hostname, context.verify_mode = False, ssl.CERT_NONE
        ours, peer = socket.socketpair()
        self.addCleanup(peer.close)
        tls = context.wrap_socket(ours, do_handshake_on_connect=False)
        self.addCleanup(tls.close)
        amc._shutdown(types.SimpleNamespace(sock=tls))
        self.assertIsNotNone(tls._sslobj)  # a racing send() cannot fall back to a plain send
        with self.assertRaises(OSError):
            tls.send(b"Authorization: Bearer secret-token")
        peer.settimeout(2)
        self.assertEqual(peer.recv(100), b"")


if __name__ == "__main__":
    unittest.main()
