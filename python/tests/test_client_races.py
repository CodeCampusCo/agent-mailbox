"""Races and edge cases between the receive loop, the handler, ack and close."""
import os
import threading
import time
import unittest
from unittest import mock

from support import FAST, Collector, FakeCase, amc, until


def hook_calls(box, before=None, after=None):
    """Wrap box._call: before(route) runs before the request, after(route) once its answer is in."""
    original = box._call

    def call(method, route, **kwargs):
        if before:
            before(route)
        result = original(method, route, **kwargs)
        if after:
            after(route)
        return result

    box._call = call


class Races(FakeCase):
    def test_a_read_answered_before_an_ack_does_not_hand_the_message_on_again(self):
        box = self.box(state_dir=os.path.join(self.tmp, "state"))
        got = Collector()
        armed, answered, go = threading.Event(), threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def after(route):
            if route == "read" and armed.is_set():
                armed.clear()
                answered.set()
                go.wait(5)

        hook_calls(box, after=after)
        box.receive(got, "robot")
        first = self.send("lead@owner", "robot", "first")["id"]
        self.assertTrue(until(lambda: got.ids == [first]))
        armed.set()
        second = self.send("lead@owner", "robot", "second")["id"]
        self.assertTrue(answered.wait(5))  # the server answered with first still unread
        box.ack([first])
        go.set()
        self.assertTrue(until(lambda: second in got.ids))
        time.sleep(0.5)
        self.assertEqual(got.ids, [first, second])
        self.assertEqual(box.unacked(), [second])

    def test_close_with_a_handler_backlog_stores_only_ids_the_handler_got(self):
        credentials, state = self.creds(), os.path.join(self.tmp, "state")
        ids = [self.send("lead@owner", "robot", f"m{i}")["id"] for i in range(3)]
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        handled = []

        def handler(message):
            handled.append(message.id)
            started.set()
            release.wait(5)

        box = self.box(credentials=credentials, state_dir=state)
        box.receive(handler, "robot")
        self.assertTrue(started.wait(5))
        box.close()
        release.set()
        time.sleep(0.3)
        self.assertEqual(handled, ids[:1])
        self.assertEqual(box.unacked(), ids[:1])
        restarted = self.box(credentials=credentials, state_dir=state)
        self.assertEqual(restarted.unacked(), ids[:1])
        got = Collector()
        restarted.receive(got, "robot")
        self.assertTrue(until(lambda: got.ids == ids[1:]))

    def test_unacked_leaves_out_mail_still_queued_for_the_handler(self):
        ids = [self.send("lead@owner", "robot", f"m{i}")["id"] for i in range(3)]
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def busy(message):
            started.set()
            release.wait(5)

        box = self.box()
        box.receive(busy, "robot")
        self.assertTrue(started.wait(5))
        self.assertTrue(until(lambda: self.calls("wait") >= 1))  # the other two are queued
        self.assertEqual(box.unacked(), ids[:1])
        box.stop()  # not close(): a closed Mailbox acks nothing
        self.assertTrue(box.wait_stopped(2))
        self.assertEqual(box.unacked(), ids[:1])
        box.ack(box.unacked())
        self.assertEqual([m["id"] for m in self.fake.unread("robot@owner")], ids[1:])

    def test_receive_again_while_the_old_handler_is_busy_delivers_its_backlog(self):
        ids = [self.send("lead@owner", "robot", f"m{i}")["id"] for i in range(3)]
        started, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)

        def busy(message):
            started.set()
            release.wait(5)

        box = self.box()
        box.receive(busy, "robot")
        self.assertTrue(started.wait(5))
        self.assertTrue(until(lambda: self.calls("wait") >= 1))  # the other two are queued
        box.stop()  # not close(): a closed Mailbox starts no receive loop
        got = Collector()
        waits = self.calls("wait")
        box.receive(got, "robot")
        self.assertTrue(until(lambda: self.calls("wait") > waits))  # the new loop drained, skipping them
        self.assertEqual(got.ids, [])
        release.set()  # the old handler thread now finds the two queued ones stopped
        self.assertTrue(until(lambda: got.ids == ids[1:], 3))

    def test_ending_messages_early_stores_only_ids_the_consumer_got(self):
        import asyncio
        credentials, state = self.creds(), os.path.join(self.tmp, "state")
        ids = [self.send("lead@owner", "robot", f"m{i}")["id"] for i in range(3)]

        async def main():
            box = amc.AsyncMailbox(credentials, state_dir=state, timing=FAST)
            async for message in box.messages("robot"):
                await asyncio.sleep(0.3)  # the other two are queued by now
                break
            await asyncio.sleep(0.2)
            await box.close()
            return message.id, box.unacked()
        first, unacked = asyncio.run(main())
        self.assertEqual((first, unacked), (ids[0], ids[:1]))
        self.assertEqual(self.box(credentials=credentials, state_dir=state).unacked(), ids[:1])

    def test_cancelling_messages_while_the_handed_on_id_is_stored_leaves_it_undelivered(self):
        import asyncio
        from concurrent.futures import ThreadPoolExecutor
        credentials, state = self.creds(), os.path.join(self.tmp, "state")
        first = self.send("lead@owner", "robot", "first")["id"]
        storing, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)
        executor = ThreadPoolExecutor(1)

        async def main():
            box = amc.AsyncMailbox(credentials, state_dir=state, timing=FAST, executor=executor)
            store = box.mailbox._handing_on

            def slow_store(message):
                storing.set()
                go.wait(5)  # cancelled while the worker thread is about to store the id
                store(message)

            box.mailbox._handing_on = slow_store
            got = []

            async def consume():
                async for message in box.messages("robot"):
                    got.append(message.id)

            task = asyncio.create_task(consume())
            await asyncio.to_thread(storing.wait, 5)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            go.set()
            await asyncio.to_thread(executor.shutdown, True)
            await box.close()
            return got

        self.assertEqual(asyncio.run(main()), [])
        restarted = self.box(credentials=credentials, state_dir=state)
        self.assertEqual(restarted.unacked(), [])
        got = Collector()
        restarted.receive(got, "robot")
        self.assertTrue(until(lambda: got.ids == [first]))

    def test_an_ack_before_a_wait_connects_still_drains_at_once(self):
        sent = [self.send("lead@owner", "robot", f"a{i}")["id"] for i in range(60)]
        sent += [self.send("one@owner", "robot", f"b{i}")["id"] for i in range(41)]
        for message in self.fake.mail:
            message["seen"].add("robot@owner")
        self.fake.hold = 5
        box = self.box()
        got = Collector()
        waits, connecting, go = [0], threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def before(route):
            if route == "wait":
                waits[0] += 1
                if waits[0] == 2:  # the wait after the newest id became unreachable
                    connecting.set()
                    go.wait(5)

        hook_calls(box, before=before)
        box.receive(got, "robot")
        self.assertTrue(connecting.wait(5))
        self.assertEqual(box.unreachable, amc.Unreachable(1, sent[-1]))
        box.ack(sent[0])
        go.set()
        started = time.monotonic()
        self.assertTrue(until(lambda: sent[-1] in got.ids, 4))
        self.assertLess(time.monotonic() - started, 2)

    def fill_fetched(self, count):
        """`count` messages to robot, all fetched before (seen) and unread."""
        sent = [self.send(("lead@owner", "one@owner")[i % 2], "robot", f"m{i}")["id"] for i in range(count)]
        for message in self.fake.mail:
            message["seen"].add("robot@owner")
        return sent

    def test_an_ack_after_the_drain_and_before_the_wait_is_settled_still_drains(self):
        sent = self.fill_fetched(101)  # the read returns 1..100; 101 stays hidden behind them
        box = self.box()
        got = Collector()
        inside, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)
        settle = box._after_wait

        def after_wait(*args):
            inside.set()
            go.wait(5)  # the drain after the wait has read; its result is not settled yet
            settle(*args)

        box._after_wait = after_wait
        box.receive(got, "robot")
        self.assertTrue(inside.wait(5))
        self.assertEqual(got.ids, sent[:100])
        box.ack(sent[:100])
        go.set()
        self.assertTrue(until(lambda: sent[-1] in got.ids, 3))

    def test_an_ack_during_a_read_after_a_complete_drain_still_drains(self):
        sent = self.fill_fetched(100)
        box = self.box()
        got = Collector()
        reads, reading, go_read, answered, go_on = [0], *(threading.Event() for _ in range(4))
        for event in (go_read, go_on):
            self.addCleanup(event.set)

        def before(route):
            if route == "read":
                reads[0] += 1
                if reads[0] == 2:  # the read after the wait for the new message
                    reading.set()
                    go_read.wait(5)

        def after(route):
            if route == "read" and reads[0] == 2:
                answered.set()
                go_on.wait(5)

        hook_calls(box, before=before, after=after)
        box.receive(got, "robot")
        self.assertTrue(until(lambda: got.ids == sent))  # the first drain read everything
        newest = self.send("one@owner", "robot", "newest")["id"]
        self.assertTrue(reading.wait(5))
        self.fake.mail[-1]["seen"].add("robot@owner")  # fetched before, so it sorts after 1..100
        go_read.set()
        self.assertTrue(answered.wait(5))  # the server answered 1..100 with one remaining
        box.ack(sent)  # lands before the client handles that answer
        go_on.set()
        self.assertTrue(until(lambda: newest in got.ids, 3))

    def test_a_drain_request_while_a_wait_is_tracked_ends_that_wait(self):
        self.fake.hold = 5
        box = self.box()
        lock, armed, fired = box._lock, threading.Event(), threading.Event()

        class Lock:
            """box._lock that asks for a drain, as an ack would, at the first release in the
            receive thread once a wait is about to connect."""

            def __enter__(self):
                lock.acquire()

            def __exit__(self, *exc):
                lock.release()
                if armed.is_set() and threading.current_thread().name == "agent-mailbox-receive":
                    armed.clear()
                    box._request_drain()
                    fired.set()

        box._lock = Lock()
        hook_calls(box, before=lambda route: route == "wait" and armed.set())
        box.receive(Collector(), "robot")
        self.assertTrue(fired.wait(5))
        reads = self.calls("read")
        self.assertTrue(until(lambda: self.calls("read") > reads, 2))  # not after the 5 s hold

    def close_during(self, route, state_dir=None):
        timing = amc.Timing(**{**FAST.__dict__, "close_timeout": 0.2})
        box = self.box(timing=timing, state_dir=state_dir)
        inside, go = threading.Event(), threading.Event()
        self.addCleanup(go.set)

        def after(r):
            if r == route:
                inside.set()
                go.wait(5)

        hook_calls(box, after=after)
        states = []
        return box, inside, go, states

    def test_close_during_join_makes_no_callback_and_no_more_requests(self):
        box, inside, go, states = self.close_during("join")
        box.receive(Collector(), "robot", on_state=states.append)
        self.assertTrue(inside.wait(5))
        box.close()
        calls = len(self.fake.calls)
        go.set()
        self.assertTrue(box.wait_stopped(2))
        self.assertEqual((states, len(self.fake.calls)), ([], calls))

    def test_close_during_the_outbox_resend_stops_before_the_next_entry(self):
        state = os.path.join(self.tmp, "state")
        credentials = self.creds()
        self.fake.updating = True
        early = self.box(credentials=credentials, state_dir=state)
        for text in ("one", "two"):
            with self.assertRaises(amc.Updating):
                early.send("one", text)
        self.fake.updating = False
        box, inside, go, states = self.close_during("send", state_dir=state)
        box.receive(Collector(), "robot", on_state=states.append)
        self.assertTrue(inside.wait(5))
        box.close()
        go.set()
        self.assertTrue(box.wait_stopped(2))
        self.assertEqual(len(self.fake.mail), 1)
        self.assertEqual(states, ["ok"])  # from the join, before close()
        self.assertEqual(self.calls("read") + self.calls("wait"), 0)

    def test_close_during_an_outbox_retry_backoff_ends_the_thread_at_once(self):
        state = os.path.join(self.tmp, "state")
        credentials = self.creds()
        self.fake.updating = True
        with self.assertRaises(amc.Updating):
            self.box(credentials=credentials, state_dir=state).send("one", "kept")
        self.fake.updating = False
        self.fake.send_responses = [500] * 5
        backing_off = threading.Event()

        def delay(timing, failures, rand=None):
            backing_off.set()
            return 30

        timing = amc.Timing(**{**FAST.__dict__, "close_timeout": 0.2})
        box = self.box(credentials=credentials, state_dir=state, timing=timing)
        with mock.patch.object(amc.Timing, "offline_delay", delay):
            box.receive(Collector(), "robot")
            self.assertTrue(backing_off.wait(5))
            box.close()
            self.assertTrue(box.wait_stopped(2))
        self.assertEqual(len(os.listdir(os.path.join(state, "outbox"))), 1)

    def test_two_concurrent_receive_calls_give_one_loop_and_a_clear_error(self):
        box = self.box()
        real = threading.Thread

        class SlowStart(real):
            def start(self):
                if self.name == "agent-mailbox-receive":
                    time.sleep(0.3)  # widen the window between the check and the start
                super().start()

        errors = []

        def call():
            try:
                box.receive(Collector(), "robot")
            except Exception as error:
                errors.append(error)

        with mock.patch.object(threading, "Thread", SlowStart):
            callers = [real(target=call) for _ in range(2)]
            for caller in callers:
                caller.start()
            for caller in callers:
                caller.join(5)
        self.assertEqual([type(e) for e in errors], [RuntimeError])
        self.assertIn("already has a receive loop", str(errors[0]))
        self.assertEqual(len([t for t in threading.enumerate() if t.name == "agent-mailbox-receive"]), 1)


if __name__ == "__main__":
    unittest.main()
