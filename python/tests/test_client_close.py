"""What close() and stop() end: calls after close, retries, connects and the worker threads."""
import asyncio
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
import unittest
from unittest import mock

from support import FAST, PYTHON, FakeCase, Silent, amc, until

EXIT_AFTER_CLOSE = textwrap.dedent("""
    import asyncio, socket, sys, time
    sys.path.insert(0, sys.argv[1])
    import agent_mailbox_client as amc
    url, hang = sys.argv[2], sys.argv[3]
    if hang == "resolver":  # a name lookup that never returns: nothing close() can shut down
        socket.getaddrinfo = lambda *args, **kwargs: time.sleep(20)

    async def main():
        box = amc.AsyncMailbox(amc.Credentials(url, "robot@owner", "token"))  # default Timing: 10 s
        ack = asyncio.ensure_future(box.ack(["0" * 15 + "1"]))
        await asyncio.sleep(0.5)  # the ack is in its lookup, or its request to the hanging server
        await box.close()
        print("closed", flush=True)
    asyncio.run(main())
""")


def in_thread(call):
    """Run call() on a daemon thread; the returned dict gets "result" or "error"."""
    out = {}

    def run():
        try:
            out["result"] = call()
        except BaseException as error:
            out["error"] = error
    out["thread"] = threading.Thread(target=run, daemon=True)
    out["thread"].start()
    return out


class AfterClose(FakeCase):
    def test_every_call_that_would_make_a_request_raises_closed_after_close(self):
        state = os.path.join(self.tmp, "state")
        box = self.box(state_dir=state)
        box.close()
        calls = len(self.fake.calls)
        for call in (lambda: box.send("lead", "hi"), box.list, box.read, lambda: box.ack(["0" * 16]),
                     box.resend_outbox, lambda: box.receive(lambda m: None, "robot")):
            with self.assertRaises(amc.Closed):
                call()
        self.assertTrue(issubclass(amc.Closed, amc.MailboxError))
        self.assertIn("Closed", amc.__all__)
        self.assertEqual(len(self.fake.calls), calls)
        self.assertEqual(os.listdir(os.path.join(state, "outbox")), [])  # nothing queued to resend
        box.close()  # a second close is harmless

    def test_async_calls_after_close_raise_closed_not_the_executors_runtime_error(self):
        box = amc.AsyncMailbox(self.creds(), timing=self.box().timing)

        async def main():
            await box.close()
            calls = len(self.fake.calls)
            for call in (lambda: box.send("lead", "hi"), box.list, box.read, lambda: box.ack(["0" * 16]),
                         box.resend_outbox):
                with self.assertRaises(amc.Closed):
                    await call()
            with self.assertRaises(amc.Closed):
                async for _ in box.messages("robot"):
                    pass
            self.assertEqual(len(self.fake.calls), calls)
        asyncio.run(main())



class Retries(FakeCase):
    def silent_box(self, **kwargs):
        silent = Silent()
        self.addCleanup(silent.close)
        timing = amc.Timing(**{**FAST.__dict__, "request_timeout": 1, "offline_base": 0.05, "offline_cap": 0.05})
        box = amc.Mailbox(amc.Credentials(silent.url(), "robot@owner", "token"), timing=timing, **kwargs)
        self.addCleanup(box.close)
        return silent, box

    def test_close_ends_an_ack_on_a_hanging_server_and_no_request_leaves_after_it(self):
        silent, box = self.silent_box()
        ack = in_thread(lambda: box.ack(["0" * 15 + "1"]))
        self.assertTrue(until(lambda: silent.count == 1))
        started = time.monotonic()
        box.close()
        ack["thread"].join(2)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIsInstance(ack.get("error"), amc.Closed)
        time.sleep(1.5)  # past the old request timeout and backoff: the retry would be out by now
        self.assertEqual(silent.count, 1)

    def test_close_ends_a_send_on_a_hanging_server_and_keeps_its_outbox_entry(self):
        state = os.path.join(self.tmp, "state")
        silent, box = self.silent_box(state_dir=state)
        send = in_thread(lambda: box.send("lead", "hi", client_id="kept"))
        self.assertTrue(until(lambda: silent.count == 1))
        started = time.monotonic()
        box.close()
        send["thread"].join(2)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIsInstance(send.get("error"), amc.Closed)
        self.assertEqual(send["error"].client_id, "kept")
        self.assertEqual(len(os.listdir(os.path.join(state, "outbox"))), 1)
        time.sleep(1.5)
        self.assertEqual(silent.count, 1)

    def backing_off(self):
        """Patch the network backoff to 30 s; the returned event is set once one has begun."""
        begun = threading.Event()

        def delay(timing, failures, rand=None):
            begun.set()
            return 30
        patch = mock.patch.object(amc.Timing, "offline_delay", delay)
        patch.start()
        self.addCleanup(patch.stop)
        return begun

    def test_stop_ends_an_ack_backoff_with_its_offline_and_later_calls_retry_again(self):
        box = self.box()
        self.fake.fail_mark = True  # 503 unavailable: Offline
        begun = self.backing_off()
        ack = in_thread(lambda: box.ack(["0" * 15 + "1"]))
        self.assertTrue(begun.wait(5))
        box.stop()
        ack["thread"].join(2)
        self.assertFalse(ack["thread"].is_alive())
        self.assertIsInstance(ack.get("error"), amc.Offline)
        self.assertEqual(self.calls("mark_read"), 1)
        self.fake.fail_mark = False
        self.assertEqual(box.ack(["0" * 15 + "1"]), 0)  # a call after stop() still works

    def test_close_ends_a_send_backoff_with_closed(self):
        box = self.box()
        self.fake.send_responses = [500] * 5
        begun = self.backing_off()
        send = in_thread(lambda: box.send("lead", "hi", client_id="kept"))
        self.assertTrue(begun.wait(5))
        box.close()
        send["thread"].join(2)
        self.assertIsInstance(send.get("error"), amc.Closed)
        self.assertEqual(send["error"].client_id, "kept")
        self.assertEqual(self.calls("send"), 1)

    def test_async_close_ends_an_ack_on_a_hanging_server(self):
        silent = Silent()
        self.addCleanup(silent.close)
        timing = amc.Timing(**{**FAST.__dict__, "request_timeout": 1})
        box = amc.AsyncMailbox(amc.Credentials(silent.url(), "robot@owner", "token"), timing=timing)

        async def main():
            ack = asyncio.ensure_future(box.ack(["0" * 15 + "1"]))
            while silent.count < 1:
                await asyncio.sleep(0.01)
            await box.close()
            with self.assertRaises(amc.Closed):
                await asyncio.wait_for(ack, 0.5)
        asyncio.run(main())
        time.sleep(1.5)
        self.assertEqual(silent.count, 1)



    def test_cancelling_async_close_while_it_waits_for_the_receive_thread_still_shuts_the_workers(self):
        box = amc.AsyncMailbox(self.creds(), state_dir=self.tmp, timing=FAST)
        self.send("lead@owner", "robot", "Start the handoff worker")
        workers = (box._executor, box._acker, box._receiver)
        original, lingering = box.mailbox._call, threading.Event()

        def slow_to_end(method, route, **kwargs):
            try:
                return original(method, route, **kwargs)
            finally:
                if route == "wait":
                    lingering.wait(5)  # the thread lingers after close() shut its wait down
        box.mailbox._call = slow_to_end
        self.addCleanup(lingering.set)

        async def main():
            await box.list()
            await box.ack([])
            received = asyncio.Event()

            async def consume():
                async for _ in box.messages("robot"):
                    received.set()
            consumer = asyncio.create_task(consume())
            await asyncio.wait_for(received.wait(), 2)
            for worker in workers:  # all three started, so the exit hook would join them
                self.assertIn(worker, amc._open_workers)
            while not self.fake.waiters:
                await asyncio.sleep(0.01)
            closing = asyncio.create_task(box.close())
            await asyncio.sleep(0.1)  # close() is polling for the receive thread to end
            self.assertFalse(closing.done())
            closing.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await closing
            lingering.set()
            await consumer
        asyncio.run(main())
        for worker in workers:
            self.assertTrue(worker._shut)
            self.assertNotIn(worker, amc._open_workers)
        with self.assertRaises(amc.Closed):
            asyncio.run(box.list())

class Connecting(FakeCase):
    TIMING = amc.Timing(**{**FAST.__dict__, "request_timeout": 5, "close_timeout": 2})

    def receive_until_closed(self, url, connecting):
        """Start a receive loop at `url`, wait for connecting(), close, and return how long the
        receive thread lived after close() began."""
        box = amc.Mailbox(amc.Credentials(url, "robot@owner", "token"), timing=self.TIMING)
        self.addCleanup(box.close)
        box.receive(lambda m: None, "robot")
        self.assertTrue(until(connecting))
        started = time.monotonic()
        box.close()
        box._thread.join(5)
        return time.monotonic() - started

    def test_close_during_a_tls_handshake_that_never_answers_ends_the_receive_thread(self):
        silent = Silent()
        self.addCleanup(silent.close)
        self.assertLess(self.receive_until_closed(silent.url("https"), lambda: silent.count == 1), 0.5)

    @unittest.skipUnless(sys.platform.startswith("linux"), "a full listen backlog drops SYNs on Linux")
    def test_close_during_a_tcp_connect_that_never_answers_ends_the_receive_thread(self):
        listener = socket.create_server(("127.0.0.1", 0), backlog=0)
        self.addCleanup(listener.close)
        filler = socket.create_connection(listener.getsockname(), timeout=1)  # fills the backlog
        self.addCleanup(filler.close)
        probe = socket.socket()
        self.addCleanup(probe.close)
        probe.settimeout(0.3)
        with self.assertRaises(TimeoutError):  # a new connect now hangs, unanswered
            probe.connect(listener.getsockname())
        began = time.monotonic()
        url = "http://127.0.0.1:%d" % listener.getsockname()[1]
        self.assertLess(self.receive_until_closed(url, lambda: time.monotonic() - began > 0.6), 0.5)

    def test_close_during_a_tls_handshake_ends_an_ack_with_closed(self):
        silent = Silent()
        self.addCleanup(silent.close)
        box = amc.Mailbox(amc.Credentials(silent.url("https"), "robot@owner", "token"), timing=self.TIMING)
        ack = in_thread(lambda: box.ack(["0" * 15 + "1"]))
        self.assertTrue(until(lambda: silent.count == 1))
        started = time.monotonic()
        box.close()
        ack["thread"].join(5)
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertIsInstance(ack.get("error"), amc.Closed)
        self.assertEqual(silent.count, 1)



class InterpreterExit(unittest.TestCase):
    def exit_after_close(self, hang):
        """Seconds a process takes to exit after an AsyncMailbox close() with an ack hanging."""
        silent = Silent()
        self.addCleanup(silent.close)
        started = time.monotonic()
        done = subprocess.run([sys.executable, "-c", EXIT_AFTER_CLOSE, PYTHON, silent.url(), hang],
                              capture_output=True, text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, "closed\n"), done.stderr)
        if hang == "server":
            self.assertEqual(silent.count, 1)
        return time.monotonic() - started

    def test_a_closed_async_mailbox_does_not_hold_exit_with_an_ack_on_a_hanging_server(self):
        self.assertLess(self.exit_after_close("server"), 5)

    def test_a_closed_async_mailbox_does_not_hold_exit_with_an_ack_in_a_hung_name_lookup(self):
        self.assertLess(self.exit_after_close("resolver"), 5)


if __name__ == "__main__":
    unittest.main()
