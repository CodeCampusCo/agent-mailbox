import asyncio
import threading
import time

from support import FAST, Collector, FakeCase, amc, until
from fake_mailbox import Fault

OPEN, CLOSED = amc.SwitchState("open", False), amc.SwitchState("closed", True)
PAUSED, BOTH = amc.SwitchState("paused", False), amc.SwitchState("paused", True)


class Switches(FakeCase):
    def test_set_open_list_and_read(self):
        box, lead = self.box(), self.box("lead@owner")
        self.assertEqual(box.set_open(False), CLOSED)
        self.assertEqual(box.set_open(False), CLOSED)
        listed = box.list()
        self.assertEqual((listed["mail"], listed["closed"]), ("closed", True))
        self.assertEqual(box.read(), {"messages": [], "remaining": 0, "mail": "closed"})
        row = next(agent for agent in lead.list()["agents"] if agent["address"] == box.address)
        self.assertEqual((row["mail"], row["reach"]), ("closed", "offline"))
        self.fake.switch(box.address, paused=True)
        self.assertEqual(box.set_open(True), PAUSED)
        self.fake.switch(box.address, paused=False)
        self.assertEqual(box.set_open(True), OPEN)
        calls = self.calls("mailbox")
        for value in (None, 1, "true"):
            with self.assertRaises(amc.Invalid):
                box.set_open(value)
        self.assertEqual(self.calls("mailbox"), calls)

    def test_refusals_carry_the_reason(self):
        box, lead = self.box(state_dir=self.tmp), self.box("lead@owner")
        for off in ("paused", "closed"):
            self.fake.switch(box.address, **{off: True})
            for refused, call in (("sender", lambda: box.send("lead", "x")), ("sender", lambda: box.check("lead", "x")),
                                  ("recipient", lambda: lead.send("robot", "x"))):
                with self.subTest(off=off, refused=refused), self.assertRaises(amc.Refused) as caught:
                    call()
                self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.reason),
                                 (403, "refused", f"{refused}_{off}"))
            self.fake.switch(box.address, **{off: False})
        self.assertEqual(box._state.pending(), [])
        for reason in (None, 5, "Not plain", box.credentials.token):
            self.check_failure(403, "refused")
            self.fake.check_responses[-1].details = {"reason": reason}
            with self.assertRaises(amc.Refused) as caught:
                box.check("lead", "x")
            self.assertIsNone(caught.exception.reason)

    def test_old_server_is_unsupported_and_never_calls_on_switch(self):
        self.fake.old_server = True
        box, got, told = self.box(), Collector(), []
        with self.assertRaises(amc.Unsupported):
            box.set_open(False)
        self.assertIsNone(box.read()["mail"])
        box.receive(got, "s", on_switch=told.append)
        mid = self.send("lead@owner", "robot", "hello")["id"]
        self.assertTrue(until(lambda: got.ids == [mid]))
        self.assertEqual(told, [])
        self.fake.old_server = False
        self.assertEqual(box.set_open(True), OPEN)

    def test_on_switch_at_the_start_and_on_each_change(self):
        box, got, told = self.box(), Collector(), []
        first = self.send("lead@owner", "robot", "first")["id"]
        self.fake.switch(box.address, paused=True, closed=True)
        box.receive(got, "s", on_switch=told.append)
        self.assertTrue(until(lambda: told == [BOTH]))
        self.fake.switch(box.address, closed=False)
        self.assertTrue(until(lambda: told == [BOTH, PAUSED]))
        self.assertEqual(got.ids, [])
        self.fake.switch(box.address, paused=False)
        self.assertTrue(until(lambda: told[2:] == [OPEN] and got.ids == [first]))
        waits = self.calls("wait")
        self.fake.hold = 20
        self.assertTrue(until(lambda: self.calls("wait") > waits))
        self.assertEqual(box.set_open(False), CLOSED)
        self.assertTrue(until(lambda: told[3:] == [CLOSED]))  # without waiting for the held wait to end
        self.assertEqual(box.set_open(True), OPEN)
        self.assertTrue(until(lambda: told[4:] == [OPEN]))
        second = self.send("lead@owner", "robot", "second")["id"]
        self.assertTrue(until(lambda: got.ids == [first, second]))
        self.assertIsNone(box.error)

    def test_a_lost_answer_is_settled_by_the_loop(self):
        box, told = self.box(), []
        box.receive(Collector(), "s", on_switch=told.append)
        self.assertTrue(until(lambda: told == [OPEN]))
        call = self.fake.call

        def lose(method, path, args, token):
            answer = call(method, path, args, token)
            if path == "/api/mailbox":
                raise Fault(500, "internal")
            return answer

        self.fake.call = lose
        with self.assertRaises(amc.Offline):
            box.set_open(False)
        self.assertEqual(self.calls("mailbox"), 1)
        self.assertTrue(until(lambda: told == [OPEN, CLOSED]))

    def test_a_failing_callback_does_not_end_the_loop(self):
        box, got, told = self.box(), Collector(), threading.Event()

        def fail(_):
            told.set()
            raise ValueError

        with self.assertLogs(amc.log, "ERROR"):
            box.receive(got, "s", on_switch=fail)
            self.assertTrue(told.wait(5))
            mid = self.send("lead@owner", "robot", "hello")["id"]
            self.assertTrue(until(lambda: got.ids == [mid]))

    def test_async(self):
        async def run():
            told = []
            async with amc.AsyncMailbox(self.creds(), timing=FAST) as box:
                stream = box.messages("s", on_switch=lambda state: told.append((state, threading.get_ident())))
                message = asyncio.ensure_future(anext(stream))
                self.assertEqual(await box.set_open(False), CLOSED)
                deadline = time.monotonic() + 5
                while not told or told[-1][0] != CLOSED:
                    self.assertLess(time.monotonic(), deadline)
                    await asyncio.sleep(0.01)
                self.assertEqual(await box.set_open(True), OPEN)
                mid = (await asyncio.to_thread(self.send, "lead@owner", "robot", "hello"))["id"]
                self.assertEqual((await asyncio.wait_for(message, 5)).id, mid)
                self.assertEqual({ident for _, ident in told}, {threading.get_ident()})
                await stream.aclose()

        asyncio.run(run())
