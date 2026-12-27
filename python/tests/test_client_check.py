import asyncio
import contextlib
import dataclasses
import gc
import time
from concurrent.futures import ThreadPoolExecutor

from support import FAST, FakeCase, amc, until


class CheckTests(FakeCase):
    def test_outcomes_and_wire(self):
        box = self.box(state_dir=self.tmp)
        parent = box.send("one", "First message")["id"]
        for outcome in ("ordinary", "outside", "sensitive", "unchecked", None, "future-label"):
            with self.subTest(outcome=outcome):
                self.check_outcome(outcome)
                result = box.check("one", " Reply ", re=parent)
                self.assertEqual(result, amc.CheckResult(outcome, "fixture-check" if outcome is not None else None))
        self.assertIn("CheckResult", amc.__all__)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.check = "ordinary"
        bodies = [body for _, path, body in self.fake.calls if path == "/api/check"]
        self.assertEqual(bodies, [{"to": ["one"], "text": " Reply ", "re": parent}] * 6)
        self.assertEqual(len(self.fake.mail), 1)
        self.assertEqual(box.resend_outbox(), [])

    def test_unsupported_is_per_call(self):
        box = self.box()
        self.fake.unknown_paths.add("check")
        with self.assertRaises(amc.Unsupported) as failure:
            box.check("one", "A message")
        self.assertEqual((failure.exception.status, failure.exception.code), (400, "invalid"))
        self.fake.unknown_paths.remove("check")
        self.check_outcome("ordinary")
        self.assertEqual(box.check("one", "A message").check, "ordinary")
        self.assertEqual(self.fake.calls[-1], ("POST", "/api/check", {"to": ["one"], "text": "A message"}))

    def test_http_errors(self):
        box = self.box(state_dir=self.tmp)
        for status, code, error in (
            (400, "invalid", amc.Invalid),
            (404, "unknown_address", amc.Refused),
            (413, "too_large", amc.Refused),
            (429, "daily_limit", amc.Refused),
            (507, "storage_full", amc.Refused),
            (403, "refused", amc.Refused),
            (503, "updating", amc.Updating),
            (503, "unavailable", amc.Offline),
            (500, "internal", amc.Offline),
            (401, "unauthorized", amc.Revoked),
        ):
            with self.subTest(status=status, code=code):
                self.check_failure(status, code)
                with self.assertRaises(error) as failure:
                    box.check(["one"], "A message")
                self.assertEqual((failure.exception.status, failure.exception.code), (status, code))
        self.assertEqual(self.calls("check"), 10)
        self.assertEqual(box.resend_outbox(), [])

    def test_local_validation(self):
        box = self.box()
        for to, text, re in (
            ([], "A message", None),
            (["one"] * 21, "A message", None),
            (["one@@group"], "A message", None),
            ("one", " ", None),
            ("one", "\ud800", None),
            ("one", "x" * 16385, None),
            ("one", "A message", "short"),
        ):
            with self.subTest(to=to, re=re, size=len(text)):
                with self.assertRaises(amc.Invalid):
                    box.check(to, text, re)
        for timeout in (0, -1, True, float("inf"), float("nan"), "1"):
            with self.subTest(timeout=timeout), self.assertRaises(amc.Invalid):
                box.check("one", "A message", timeout=timeout)
        self.assertEqual(self.calls("check"), 0)

    def test_check_recipient_validation_message(self):
        box = self.box()
        with self.assertRaisesRegex(amc.Invalid, "^check to 1 to 20 addresses$"):
            box.check([], "A message")
        self.assertEqual(self.calls("check"), 0)

    def test_malformed_answer(self):
        box = self.box()
        responses = ({}, {"check": []}, {"check": "ordinary"},
                     {"check": "ordinary", "check_id": 1},
                     {"check": "", "check_id": "fixture-check"},
                     {"check": "ordinary", "check_id": ""})
        for response in responses:
            with self.subTest(response=response):
                self.fake.check_responses.append(response)
                with self.assertRaises(amc.Offline):
                    box.check("one", "A message")
        self.assertEqual(self.calls("check"), len(responses))

    def test_network_failure(self):
        box = self.box(state_dir=self.tmp)
        self.check_failure()
        with self.assertRaises(amc.Offline):
            box.check("one", "A message")
        self.assertEqual(self.calls("check"), 1)
        self.assertEqual(box.resend_outbox(), [])

    def test_timeout(self):
        deadline = 0.15
        box = self.box(timing=dataclasses.replace(FAST, request_timeout=deadline))
        self.fake.check_byte_interval = 0.04
        for timeout in (deadline, None):
            with self.subTest(timeout=timeout):
                self.fake.check_disconnected.clear()
                self.check_outcome("ordinary")
                start = time.monotonic()
                with self.assertRaises(amc.Offline):
                    box.check("one", "A message", timeout=timeout)
                elapsed = time.monotonic() - start
                self.assertGreaterEqual(elapsed, deadline - 0.05)
                self.assertLess(elapsed, deadline + 0.5)
                self.assertTrue(self.fake.check_disconnected.wait(0.5))
        self.assertEqual(self.calls("check"), 2)

    def test_close_interrupts_check(self):
        box = self.box()
        self.fake.check_delay = FAST.request_timeout
        with ThreadPoolExecutor(max_workers=1) as executor:
            check = executor.submit(box.check, "one", "A draft")
            self.assertTrue(self.fake.check_started.wait(2))
            box.close()
            with self.assertRaises(amc.Closed):
                check.result(timeout=0.5)
        with self.assertRaises(amc.Closed):
            box.check("one", "A draft")
        self.assertEqual(self.calls("check"), 1)

    def test_stop_leaves_check_running(self):
        box = self.box()
        self.fake.check_delay = FAST.request_timeout
        self.check_outcome("sensitive")
        with ThreadPoolExecutor(max_workers=1) as executor:
            check = executor.submit(box.check, "one", "A draft")
            self.assertTrue(self.fake.check_started.wait(2))
            box.stop()
            self.fake.stall_release.set()
            self.assertEqual(check.result(timeout=2), amc.CheckResult("sensitive", "fixture-check"))
        self.assertEqual(self.calls("check"), 1)

    def test_async_timeout(self):
        creds = self.creds()
        self.fake.check_byte_interval = 0.04
        self.check_outcome("ordinary")

        async def exercise():
            async with amc.AsyncMailbox(creds, timing=FAST) as box:
                start = time.monotonic()
                with self.assertRaises(amc.Offline):
                    await asyncio.wait_for(box.check("one", "A draft", timeout=0.15), 0.65)
                self.assertGreaterEqual(time.monotonic() - start, 0.1)
                self.assertTrue(await asyncio.to_thread(self.fake.check_disconnected.wait, 0.5))

        asyncio.run(exercise())
        self.assertEqual(self.calls("check"), 1)

    def test_cancel_async_check(self):
        creds = self.creds()
        self.fake.check_byte_interval = 0.04
        self.check_outcome("sensitive")
        reports = []

        async def exercise():
            loop = asyncio.get_running_loop()
            loop.set_exception_handler(lambda _, context: reports.append(context))
            async with amc.AsyncMailbox(creds, timing=FAST) as box:
                check = asyncio.create_task(box.check("one", "A draft", timeout=0.8))
                self.assertTrue(await asyncio.to_thread(self.fake.check_started.wait, 2))
                start = time.monotonic()
                check.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await check
                self.assertLess(time.monotonic() - start, 0.4)
                self.assertTrue(await asyncio.to_thread(self.fake.check_disconnected.wait, 2))

        asyncio.run(exercise())
        gc.collect()
        self.assertEqual(reports, [])
        self.assertEqual(self.calls("check"), 1)

    def test_message_check_on_read_and_wait(self):
        sender = self.box()
        receiver = self.box("one@owner")
        self.fake.send_check = ("future-label", "fixture-check")
        sender.send("one", "Labelled")
        self.fake.send_check = None
        sender.send("one", "Unlabelled")
        wire = receiver._call("GET", "wait", query={"session": "test", "hold": "0"})["pending"]
        self.assertEqual(wire[0]["check"], "future-label")
        self.assertNotIn("check_id", wire[0])
        self.assertNotIn("check", wire[1])
        for msg, expected in zip(receiver.read()["messages"], ("future-label", None), strict=True):
            self.assertEqual(msg.check, expected)
            self.assertEqual(msg.to_json()["check"], expected)
        receiver.ack([item["id"] for item in wire])

        async def receive():
            async with amc.AsyncMailbox(receiver.credentials, timing=FAST) as box:
                async with contextlib.aclosing(box.messages("test")) as inbox:
                    next_message = asyncio.create_task(anext(inbox))
                    try:
                        self.assertTrue(await asyncio.to_thread(until, lambda: bool(self.fake.active), 2))
                        sender.send("one", "Unlabelled again")
                        self.fake.send_check = ("sensitive", "another-check")
                        sender.send("one", "Labelled again")
                        first = await asyncio.wait_for(next_message, 2)
                        second = await asyncio.wait_for(anext(inbox), 2)
                        return [first.check, second.check]
                    finally:
                        if not next_message.done():
                            next_message.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await next_message

        self.assertEqual(asyncio.run(receive()), [None, "sensitive"])

    def test_unusable_message_check_on_read_and_wait(self):
        sender = self.box()
        receiver = self.box("one@owner")

        async def receive():
            async with amc.AsyncMailbox(receiver.credentials, timing=FAST) as box:
                async with contextlib.aclosing(box.messages("test")) as inbox:
                    return await asyncio.wait_for(anext(inbox), 2)

        for label in ("", 7):
            self.fake.send_check = (label, "fixture-check")
            sent = sender.send("one", "Unusable label")
            with self.subTest(label=label, endpoint="read"):
                message, = receiver.read()["messages"]
                self.assertIsNone(message.check)
            with self.subTest(label=label, endpoint="wait"):
                self.assertIsNone(asyncio.run(receive()).check)
            receiver.ack(sent["id"])

    def test_send_check_fields(self):
        box = self.box()
        off = box.send("one", "Unlabelled")
        self.assertIsNone(off["check"])
        self.assertIsNone(off["check_id"])
        self.fake.send_check = ("future-label", "fixture-check")
        on = box.send("one", "Labelled", "test-send")
        self.assertEqual((on["check"], on["check_id"]), ("future-label", "fixture-check"))
        self.assertEqual(on["recipients"][0]["address"], "one@owner")
        self.fake.send_check = ("outside", "another-check")
        self.assertEqual(box.send("one", "Labelled", "test-send"), on)

    def test_unusable_send_check_is_none(self):
        box = self.box()
        for label in ("", 7):
            with self.subTest(label=label):
                self.fake.send_check = (label, "fixture-check")
                result = box.send("one", "Unusable label")
                self.assertIsNone(result["check"])
                self.assertEqual(result["check_id"], "fixture-check")

    def test_slow_async_check_is_independent(self):
        creds = self.creds()
        sender = self.box("one@owner")
        self.fake.check_delay = 10

        async def exercise(executor):
            async with amc.AsyncMailbox(creds, state_dir=self.tmp, timing=FAST, executor=executor) as box:
                check = asyncio.create_task(box.check("one", "A draft"))
                try:
                    started = await asyncio.to_thread(self.fake.check_started.wait, 2)
                    if check.done():
                        await check
                    self.assertTrue(started)
                    async with contextlib.aclosing(box.messages("test")) as inbox:
                        incoming = sender.send(creds.address, "Incoming")["id"]
                        msg = await asyncio.wait_for(anext(inbox), 2)
                        self.assertEqual(msg.id, incoming)
                        self.assertEqual(await asyncio.wait_for(box.ack(msg.id), 2), 1)
                        self.assertTrue((await asyncio.wait_for(box.send("one", "Outgoing"), 2))["id"])
                        self.assertFalse(check.done())
                finally:
                    self.fake.stall_release.set()
                    result = await check
                self.assertEqual(result, amc.CheckResult("sensitive", "fixture-check"))

        with ThreadPoolExecutor(max_workers=1) as executor:
            for selected in (None, executor):
                with self.subTest(executor=selected):
                    self.fake.check_started.clear()
                    self.fake.stall_release.clear()
                    self.check_outcome("sensitive")
                    asyncio.run(exercise(selected))
