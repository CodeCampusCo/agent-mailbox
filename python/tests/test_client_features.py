import asyncio
import gc
import inspect
import json
import os
import threading
import time
import warnings
from dataclasses import replace
from unittest.mock import patch

from support import FAST, FakeCase, amc, until
from fake_mailbox import Fault, STALL


class Features(FakeCase):
    def test_receive_rejects_a_coroutine_callback_before_join(self):
        async def withdrawn(_):
            pass

        box = self.box()
        with self.assertRaisesRegex(TypeError, "on_withdrawn"):
            box.receive(lambda _: None, "features", on_withdrawn=withdrawn)
        self.assertIsNone(box._thread)

    def test_messages_rejects_a_coroutine_callback_before_join(self):
        async def withdrawn(_):
            pass

        async def run():
            async with amc.AsyncMailbox(self.creds(), timing=FAST) as box:
                stream = box.messages("features", on_withdrawn=withdrawn)
                try:
                    with self.assertRaisesRegex(TypeError, "on_withdrawn"):
                        await asyncio.wait_for(anext(stream), 2)
                    self.assertIsNone(box.mailbox._thread)
                finally:
                    await stream.aclose()

        asyncio.run(run())

    def test_returned_coroutine_is_closed_and_leaves_notice_owed(self):
        sender, receiver = self.box("lead@owner"), self.box()
        mid = sender.send("robot", "Held mail")["id"]
        receiver.read()
        sender.withdraw(mid)
        returned, calls = [], []
        retry, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        async def discard():
            pass

        def withdrawn(id):
            calls.append(id)
            if len(calls) == 1:
                result = discard()
                returned.append(result)
                return result
            retry.set()
            release.wait(5)

        with warnings.catch_warnings(record=True) as caught, self.assertLogs(amc.log, "ERROR") as logged:
            warnings.simplefilter("always", RuntimeWarning)
            receiver.receive(lambda _: None, "features", on_withdrawn=withdrawn)
            self.assertTrue(retry.wait(3))
            self.assertEqual(inspect.getcoroutinestate(returned[0]), inspect.CORO_CLOSED)
            returned.clear()
            gc.collect()
            self.assertFalse(any("was never awaited" in str(item.message) for item in caught))
            self.assertEqual(calls, [mid, mid])
            self.assertEqual(self.calls("mark_read"), 0)
            self.assertEqual(sender.withdraw(mid)["recipients"][0]["outcome"], "notice_owed")
            release.set()
            self.assertTrue(until(lambda: self.calls("mark_read") == 1))
        self.assertIn("callback returned an awaitable", logged.output[0])

    def test_message_fields_and_send_replay(self):
        sender, recipient = self.box("lead@owner"), self.box()
        parent = sender.send("robot", "Question")["id"]
        reply = sender.send("robot", "Answer", "reply", urgency="urgent", re=parent)
        self.assertEqual(sender.send("robot", "Answer", "reply", urgency="urgent", re=parent), reply)
        self.assertEqual(self.calls("list"), 1)
        with self.assertRaises(amc.Invalid):
            sender.send("robot", "Answer", "reply", urgency="normal", re=parent)
        normal, urgent = recipient.read()["messages"]
        self.assertEqual((normal.urgency, normal.re), ("normal", None))
        self.assertEqual((urgent.urgency, urgent.re), ("urgent", parent))
        payload = urgent.to_json()
        self.assertEqual((payload["urgency"], payload["re"]), ("urgent", parent))
        payload.pop("urgency")
        payload["re"] = "invalid"
        older = amc.Message.from_json(payload)
        self.assertEqual((older.urgency, older.re), ("normal", None))

    def test_old_and_new_outbox_entries_replay(self):
        timing = replace(FAST, send_attempts=1)
        sender = self.box("lead@owner", state_dir=self.tmp, timing=timing)
        parent = sender.send("robot", "Parent")["id"]
        self.fake.drop_send = True
        with self.assertRaises(amc.Offline):
            sender.send("robot", "Reply", "new", urgency="urgent", re=parent)
        self.fake.drop_send = True
        with self.assertRaises(amc.Offline):
            sender.send("robot", "Legacy", "old")
        entries = {entry["client_id"]: entry for entry in sender._state.pending()}
        self.assertEqual(set(entries["old"]), {"client_id", "to", "text"})
        self.assertEqual((entries["new"]["urgency"], entries["new"]["re"]), ("urgent", parent))

        restarted = self.box(credentials=sender.credentials, state_dir=self.tmp)
        self.fake.old_server = True
        with self.assertRaises(amc.Unsupported):
            restarted.resend_outbox()
        self.assertEqual([entry["client_id"] for entry in restarted._state.pending()], ["new"])
        self.fake.old_server = False
        restarted.resend_outbox()
        self.assertEqual(self.calls("list"), 3)
        self.assertEqual(len(self.fake.mail), 3)
        self.assertEqual(restarted._state.pending(), [])

    def test_withdraw_and_delivery(self):
        sender, recipient = self.box("lead@owner"), self.box()
        mid = sender.send(["robot", "one"], "Hold this")["id"]
        recipient.read()
        recipient.ack(mid)
        before = sender.delivery(mid)["recipients"]
        self.assertIsNotNone(before[0]["fetched_at"])
        self.assertIsNotNone(before[0]["acked_at"])
        self.assertIsNone(before[0]["withdrawn_at"])
        self.assertIsNone(before[1]["fetched_at"])
        answer = sender.withdraw(mid)
        self.assertEqual([item["outcome"] for item in answer["recipients"]], ["notice_owed", "removed"])
        self.assertEqual(sender.withdraw(mid), answer)
        self.assertEqual(self.box("one@owner").read()["messages"], [])
        self.assertEqual(recipient.ack(mid), 0)
        self.assertIsNone(sender.delivery(mid)["recipients"][0]["notice_confirmed_at"])
        for call in (recipient.withdraw, recipient.delivery):
            with self.assertRaisesRegex(amc.Invalid, "Unknown message id"):
                call(mid)

    def test_opted_in_read_can_report_mail_from_an_earlier_client(self):
        sender, earlier = self.box("lead@owner"), self.box()
        mid = sender.send("robot", "Held by an earlier client")["id"]
        earlier.read()
        earlier.ack(mid)
        sender.withdraw(mid)
        received, notices = [], []
        receiver = self.box(credentials=earlier.credentials)
        receiver.receive(received.append, "features", on_withdrawn=notices.append)
        self.assertTrue(until(lambda: self.fake.mail[0]["confirmed"]))
        self.assertEqual(received, [])
        self.assertEqual(notices, [mid])
        marks = [body for _, route, body in self.fake.calls if route == "/api/mark_read"]
        self.assertEqual(marks, [{"ids": [mid]}, {"withdrawn": [mid]}])
        self.assertEqual(sender.withdraw(mid)["recipients"][0]["outcome"], "notice_confirmed")

    def test_old_server_probe_and_unknown_paths_are_retried(self):
        box = self.box()
        mid = box.send("lead", "Original")["id"]
        operations = {
            "send": lambda: box.send("lead", "Reply", urgency="urgent", re=mid),
            "withdraw": lambda: box.withdraw(mid),
            "delivery": lambda: box.delivery(mid),
            "activity": lambda: box.set_activity("idle"),
        }
        box.receive(lambda _: None, "features")
        self.assertTrue(until(lambda: self.fake.active))
        self.fake.old_server = True
        for operation in operations.values():
            with self.assertRaises(amc.Unsupported):
                operation()
        self.assertEqual(self.calls("send"), 1)
        self.assertEqual(self.calls("list"), 4)
        self.fake.old_server = False
        for operation in operations.values():
            operation()
        self.assertEqual(self.calls("list"), 5)

        for route in ("withdraw", "delivery", "activity"):
            self.fake.unknown_paths.add(route)
            probes = self.calls("list")
            with self.assertRaises(amc.Unsupported) as error:
                operations[route]()
            self.assertEqual((error.exception.status, error.exception.code), (400, "invalid"))
            self.fake.unknown_paths.remove(route)
            operations[route]()
            self.assertEqual(self.calls("list"), probes + 1)

    def test_activity_is_restored_after_outage_and_lost_lease(self):
        box = self.box()
        box.set_activity("waiting")
        self.assertEqual(self.calls("activity"), 0)
        box.receive(lambda _: None, "features")
        key = box.address, "features"
        self.assertTrue(until(lambda: self.fake.active and self.fake.activities.get(key) == "waiting"))
        self.fake.cut_waits = True
        self.assertTrue(until(lambda: self.calls("join") >= 2 and self.calls("activity") >= 2))
        self.fake.cut_waits = False
        self.assertTrue(until(lambda: self.fake.active))
        with self.fake.wake:
            del self.fake.leases[key]
        joins = self.calls("join")
        box.set_activity("working")
        self.assertTrue(until(lambda: self.calls("join") > joins and self.fake.activities.get(key) == "working"))
        box.set_activity(None)
        self.assertIsNone(self.fake.activities[key])
        box.stop()
        self.assertTrue(box.wait_stopped(2))
        calls = self.calls("activity")
        box.receive(lambda _: None, "features")
        self.assertTrue(until(lambda: self.calls("activity") > calls))
        self.assertIsNone(self.fake.activities[key])

    def test_stop_finishes_while_activity_request_is_in_flight(self):
        box = self.box()
        box.receive(lambda _: None, "features")
        self.assertTrue(until(lambda: self.fake.active))
        entered, release = threading.Event(), threading.Event()
        feature_call = box._feature_call

        def slow_activity(method, route, **kwargs):
            if route == "activity":
                entered.set()
                release.wait(5)
            return feature_call(method, route, **kwargs)

        with patch.object(box, "_feature_call", side_effect=slow_activity):
            setter = threading.Thread(target=box.set_activity, args=("working",))
            setter.start()
            try:
                self.assertTrue(entered.wait(2))
                box.stop()
                self.assertTrue(box.wait_stopped(1))
                self.assertTrue(setter.is_alive())
            finally:
                release.set()
                setter.join(5)

    def test_wrong_method_on_known_feature_is_invalid(self):
        box = self.box()
        for route, verb, expected in (("withdraw", "GET", "POST"), ("activity", "GET", "POST"),
                                      ("delivery", "POST", "GET")):
            with self.subTest(route=route), self.assertRaisesRegex(amc.Invalid, f"Expected {expected}"):
                box._call(verb, route)

    def test_notice_removes_hidden_id_from_unreachable(self):
        sender, receiver = self.box("lead@owner"), self.box(timing=replace(FAST, read_batch=1))
        visible, hidden = [sender.send("robot", text)["id"] for text in ("Visible", "Hidden")]
        receiver.read()
        receiver.receive(lambda _: None, "features", on_withdrawn=lambda _: None)
        self.assertTrue(until(lambda: receiver.unreachable == amc.Unreachable(1, hidden)))
        self.assertEqual(receiver.unacked(), [visible])
        sender.withdraw(hidden)
        self.assertTrue(until(lambda: receiver.unreachable is None, 2))
        self.assertIsNone(receiver.error)

    def test_sync_withdrawal_state_write_failure_keeps_dispatching(self):
        sender, receiver = self.box("lead@owner"), self.box(state_dir=self.tmp)
        first = sender.send("robot", "First")["id"]
        received = []
        receiver.receive(lambda item: received.append(item.id), "features", on_withdrawn=lambda _: None)
        self.assertTrue(until(lambda: received == [first]))
        with (patch.object(receiver._state, "remove", side_effect=OSError("state write failed")),
              self.assertLogs(amc.log, "WARNING") as caught):
            sender.withdraw(first)
            self.assertTrue(until(lambda: bool(caught.records), 2))
        self.assertIn("OSError", caught.output[0])
        self.assertTrue(until(lambda: first not in receiver._withdrawals))
        last = sender.send("robot", "Last")["id"]
        self.assertTrue(until(lambda: received == [first, last]))

    def test_async_withdrawal_state_write_failure_keeps_dispatching(self):
        async def run():
            sender = self.box("lead@owner")
            first = sender.send("robot", "First")["id"]
            async with amc.AsyncMailbox(self.creds(), state_dir=self.tmp, timing=FAST) as receiver:
                stream = receiver.messages("features", on_withdrawn=lambda _: None)
                try:
                    self.assertEqual((await asyncio.wait_for(anext(stream), 2)).id, first)
                    sender.withdraw(first)
                    last = sender.send("robot", "Last")["id"]
                    with (patch.object(receiver.mailbox._state, "remove", side_effect=OSError("state write failed")),
                          self.assertLogs(amc.log, "WARNING") as caught):
                        self.assertEqual((await asyncio.wait_for(anext(stream), 2)).id, last)
                    self.assertIn("OSError", caught.output[0])
                    self.assertNotIn(first, receiver.mailbox._withdrawals)
                finally:
                    await stream.aclose()

        asyncio.run(run())

    def test_missing_notices_warn_at_most_once_a_minute(self):
        box = self.box()
        self.fake.old_server = True
        got = threading.Event()
        self.send("lead@owner", "robot", "Keep receiving")
        with self.assertLogs(amc.log, "WARNING") as caught:
            box.receive(lambda _: got.set(), "features", on_withdrawn=lambda _: None)
            self.assertTrue(got.wait(2))
            self.assertTrue(until(lambda: self.calls("wait") >= 2))
        self.assertEqual(len(caught.records), 1)
        self.assertFalse(box.withdrawals_supported)
        self.fake.old_server = False
        self.assertTrue(until(lambda: box.withdrawals_supported))
        box.stop()
        self.assertTrue(box.wait_stopped(2))

        initial_warning = box._withdrawal_warning_at = 1000.0
        with patch.object(amc, "time", wraps=time) as clock, self.assertLogs(amc.log, "WARNING") as caught:
            for seconds, warnings in ((10, 0), (59, 0), (60, 1), (61, 1), (120, 2)):
                clock.monotonic.return_value = initial_warning + seconds
                box._offer_withdrawals({}, None)
                self.assertEqual(len(caught.records), warnings, f"after {seconds} seconds")

    def test_sync_notices_drop_queued_mail_and_wait_for_handler(self):
        sender, receiver = self.box("lead@owner"), self.box(state_dir=self.tmp)
        first, queued = [sender.send("robot", text)["id"] for text in ("First", "Queued")]
        entered, finish_handler, retry_entered, finish_notice = (threading.Event() for _ in range(4))
        self.addCleanup(finish_handler.set)
        self.addCleanup(finish_notice.set)
        handled, notices, threads = [], [], []

        def handle(item):
            handled.append(item.id)
            threads.append(threading.get_ident())
            entered.set()
            finish_handler.wait(5)

        def withdrawn(mid):
            notices.append(mid)
            threads.append(threading.get_ident())
            if mid == first:
                if notices.count(first) == 1:
                    raise ValueError("try again")
                retry_entered.set()
                finish_notice.wait(5)

        with self.assertLogs(amc.log, "ERROR") as caught:
            receiver.receive(handle, "features", on_withdrawn=withdrawn)
            self.assertTrue(entered.wait(2))
            sender.withdraw(first)
            sender.withdraw(queued)
            self.assertTrue(until(lambda: queued in receiver._withdrawals))
            self.assertEqual(notices, [])
            self.assertEqual(self.calls("mark_read"), 0)
            finish_handler.set()
            self.assertTrue(retry_entered.wait(3))
            self.assertEqual(sender.withdraw(first)["recipients"][0]["outcome"], "notice_owed")
            self.assertEqual(receiver.unacked(), [first])
            finish_notice.set()
            self.assertTrue(until(lambda: not receiver._withdrawals))
        self.assertIn("on_withdrawn failed", caught.output[0])
        self.assertEqual(handled, [first])
        self.assertEqual(len(set(threads)), 1)
        self.assertEqual(notices, [first, queued, first])
        self.assertTrue(receiver.withdrawals_supported)
        self.assert_confirmations(first, queued)

    def assert_confirmations(self, first, queued, last=None):
        marks = [body for _, route, body in self.fake.calls if route == "/api/mark_read"]
        expected = [{"withdrawn": [queued]}, {"withdrawn": [first]}, {"ids": [first]}]
        if last is not None:
            expected.append({"ids": [last]})
        self.assertEqual(marks, expected)
        with open(os.path.join(self.tmp, "state.json"), encoding="utf-8") as state:
            self.assertEqual(json.load(state)["delivered"], [])
        self.assertTrue(any(body.get("withdrawals") is True for _, path, body in self.fake.calls
                            if path == "/api/read"))
        self.assertTrue(any(body.get("withdrawals") == "1" for _, path, body in self.fake.calls
                            if path == "/api/wait"))

    def test_async_notices_drop_queued_mail_and_wait_for_next_pull(self):
        async def run():
            async with (amc.AsyncMailbox(self.creds("lead@owner"), timing=FAST) as sender,
                        amc.AsyncMailbox(self.creds(), state_dir=self.tmp, timing=FAST) as receiver):
                first = (await sender.send("robot", "First", urgency="urgent"))["id"]
                queued = (await sender.send("robot", "Queued", re=first))["id"]
                notices, observations = [], []
                loop_thread = threading.get_ident()

                def withdrawn(mid):
                    notices.append(mid)
                    observations.append((threading.get_ident(), receiver.unacked(),
                                         [body for _, route, body in self.fake.calls
                                          if route == "/api/mark_read" and body.get("withdrawn") == [mid]]))
                    if mid == first and notices.count(first) == 1:
                        raise ValueError("try again")

                await receiver.set_activity("idle")
                with self.assertLogs(amc.log, "ERROR"):
                    stream = receiver.messages("features", on_withdrawn=withdrawn)
                    try:
                        item = await asyncio.wait_for(anext(stream), 2)
                        self.assertEqual((item.id, item.urgency), (first, "urgent"))
                        await sender.withdraw(first)
                        await sender.withdraw(queued)
                        self.assertTrue(await asyncio.to_thread(until, lambda: queued in receiver.mailbox._withdrawals))
                        self.assertEqual(notices, [])
                        self.assertEqual(self.calls("mark_read"), 0)
                        self.assertEqual((await sender.delivery(first))["recipients"][0]["notice_confirmed_at"], None)

                        pull = asyncio.create_task(anext(stream))
                        try:
                            self.assertTrue(await asyncio.to_thread(until, lambda: not receiver.unacked()))
                            last = (await sender.send("robot", "Last"))["id"]
                            self.assertEqual((await asyncio.wait_for(pull, 2)).id, last)
                        finally:
                            if not pull.done():
                                pull.cancel()
                                await asyncio.gather(pull, return_exceptions=True)
                        self.assertEqual(notices, [first, queued, first])
                        self.assertEqual(observations, [(loop_thread, [first], [])] * 3)
                        self.assertTrue(receiver.withdrawals_supported)
                        await receiver.ack(last)
                        self.assertNotEqual((await sender.delivery(first))["recipients"][0]["notice_confirmed_at"], None)
                    finally:
                        await stream.aclose()
                return first, queued, last

        first, queued, last = asyncio.run(run())
        self.assert_confirmations(first, queued, last)

    def test_failed_withdrawal_ack_drains_mail_behind_wait_cursor(self):
        sender = self.box("lead@owner")
        receiver = self.box(timing=replace(FAST, read_batch=1))
        first, later = [sender.send("robot", body)["id"] for body in ("First", "Later")]
        self.assertEqual([item.id for item in receiver.read()["messages"]], [first, later])
        received = []
        self.fake.hold = 5

        call = self.fake.call

        def fail_plain_ack(method, path, args, token):
            if path == "/api/mark_read" and json.loads(args).get("ids") == [first]:
                raise Fault(503, "unavailable")
            return call(method, path, args, token)

        with patch.object(self.fake, "call", side_effect=fail_plain_ack):
            receiver.receive(lambda item: received.append(item.id), "features", on_withdrawn=lambda _: None)
            self.assertTrue(until(lambda: any(path == "/api/wait" and args.get("after") == later
                                              for _, path, args in list(self.fake.calls))))
            self.assertEqual(received, [first])
            self.assertEqual(receiver.unreachable, amc.Unreachable(1, later))

            sender.withdraw(first)
            self.assertTrue(until(lambda: first not in receiver.unacked()))
            self.assertTrue(sender.delivery(first)["recipients"][0]["notice_confirmed_at"])
            self.assertTrue(until(lambda: received == [first, later], 2),
                            "mail behind the wait cursor stayed unread after the failed plain ack")

    def test_held_async_ack_allows_withdrawals_and_later_mail(self):
        async def run():
            sender = self.box("lead@owner")
            held, withdrawn = [sender.send("robot", body)["id"] for body in ("Held", "Withdrawn")]
            call = self.fake.call
            notices = []

            def hold_first_ack(method, path, args, token):
                if (path == "/api/mark_read" and json.loads(args).get("ids") == [held]
                        and not self.fake.stalled.is_set()):
                    return STALL
                return call(method, path, args, token)

            async with amc.AsyncMailbox(self.creds(), state_dir=self.tmp, timing=FAST) as receiver:
                stream = receiver.messages("features", on_withdrawn=notices.append)
                ack = None
                with patch.object(self.fake, "call", side_effect=hold_first_ack):
                    try:
                        self.assertEqual((await asyncio.wait_for(anext(stream), 2)).id, held)
                        self.assertEqual((await asyncio.wait_for(anext(stream), 2)).id, withdrawn)
                        ack = asyncio.create_task(receiver.ack(held))
                        self.assertTrue(await asyncio.to_thread(self.fake.stalled.wait, 2))
                        sender.withdraw(withdrawn)
                        later = sender.send("robot", "Later")["id"]

                        try:
                            item = await asyncio.wait_for(anext(stream), 2)
                        except asyncio.TimeoutError:
                            self.fail("held ack blocked a later withdrawal and mail")
                        self.assertEqual(item.id, later)
                        self.assertEqual(notices, [withdrawn])
                        self.assertTrue(sender.delivery(withdrawn)["recipients"][0]["notice_confirmed_at"])
                        self.assertFalse(ack.done())
                    finally:
                        self.fake.stall_release.set()
                        if ack is not None:
                            await asyncio.gather(ack, return_exceptions=True)
                        await stream.aclose()

        asyncio.run(run())

    def test_async_ack_during_handoff_does_not_leave_persisted_id(self):
        async def run():
            mid = self.send("lead@owner", "robot", "Ack during handoff")["id"]
            credentials = self.creds()
            storing, release = threading.Event(), threading.Event()
            async with amc.AsyncMailbox(credentials, state_dir=self.tmp, timing=FAST) as receiver:
                add = receiver.mailbox._state.add

                def hold_store(ids):
                    storing.set()
                    release.wait(5)
                    return add(ids)

                stream = receiver.messages("features")
                with patch.object(receiver.mailbox._state, "add", side_effect=hold_store):
                    pull = asyncio.create_task(anext(stream))
                    try:
                        self.assertTrue(await asyncio.to_thread(storing.wait, 2))
                        self.assertEqual(await asyncio.wait_for(receiver.ack(mid), 2), 1)
                    finally:
                        release.set()
                        await asyncio.gather(pull, return_exceptions=True)
                        await stream.aclose()
                self.assertEqual(pull.result().id, mid)
                self.assertEqual(receiver.unacked(), [])
            self.assertEqual(self.box(credentials=credentials, state_dir=self.tmp).unacked(), [])

        asyncio.run(run())

    def _queued_withdrawal_mail(self, receiver):
        sender = self.box("lead@owner")
        ids = [sender.send("robot", body)["id"] for body in ("First", "Queued", "Behind the cursor")]
        self.assertEqual([item.id for item in receiver.read()["messages"]], ids)
        self.fake.hold = 5
        return sender, ids

    def _withdraw_queued_mail(self, sender, receiver, queued, hidden):
        self.assertTrue(until(lambda: receiver.unreachable == amc.Unreachable(1, hidden)))
        sender.withdraw(queued)
        self.assertTrue(until(lambda: queued in receiver._withdrawals))

    def _assert_queued_withdrawal_confirmed(self, sender, queued, notices):
        self.assertEqual(notices, [queued])
        self.assertTrue(sender.delivery(queued)["recipients"][0]["notice_confirmed_at"])
        self.assertEqual([body for _, path, body in self.fake.calls if path == "/api/mark_read"],
                         [{"withdrawn": [queued]}])

    def test_sync_queued_withdrawal_drains_mail_behind_wait_cursor(self):
        receiver = self.box(timing=replace(FAST, read_batch=2))
        sender, (first, queued, hidden) = self._queued_withdrawal_mail(receiver)
        received, notices = [], []
        release = threading.Event()

        def handle(item):
            received.append(item.id)
            if item.id == first:
                release.wait(5)

        receiver.receive(handle, "features", on_withdrawn=notices.append)
        try:
            self.assertTrue(until(lambda: received == [first]))
            self._withdraw_queued_mail(sender, receiver, queued, hidden)
            self.assertEqual(received, [first])
        finally:
            release.set()

        self.assertTrue(until(lambda: bool(notices) and queued not in receiver._withdrawals))
        self._assert_queued_withdrawal_confirmed(sender, queued, notices)
        self.assertTrue(until(lambda: received == [first, hidden], 2),
                        "mail behind the wait cursor stayed unread after confirming queued withdrawal")
        self.assertTrue(until(lambda: receiver.unreachable is None))

    def test_async_queued_withdrawal_drains_mail_behind_wait_cursor(self):
        async def run():
            async with amc.AsyncMailbox(self.creds(), timing=replace(FAST, read_batch=2)) as receiver:
                sender, (first, queued, hidden) = self._queued_withdrawal_mail(receiver.mailbox)
                notices = []
                stream = receiver.messages("features", on_withdrawn=notices.append)
                try:
                    self.assertEqual((await asyncio.wait_for(anext(stream), 2)).id, first)
                    await asyncio.to_thread(self._withdraw_queued_mail, sender, receiver.mailbox, queued, hidden)
                    try:
                        item = await asyncio.wait_for(anext(stream), 2)
                    except asyncio.TimeoutError:
                        self._assert_queued_withdrawal_confirmed(sender, queued, notices)
                        self.fail("mail behind the wait cursor stayed unread after confirming queued withdrawal")
                    self.assertEqual(item.id, hidden)
                    self._assert_queued_withdrawal_confirmed(sender, queued, notices)
                    self.assertTrue(await asyncio.to_thread(until, lambda: receiver.unreachable is None))
                finally:
                    await stream.aclose()

        asyncio.run(run())
