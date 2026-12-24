import asyncio
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor

from support import FAST, FakeCase, amc, until


class RefusingExecutor(ThreadPoolExecutor):
    def submit(self, *args, **kwargs):
        raise AssertionError("the default executor was used")


def receive_threads():
    return [t for t in threading.enumerate() if t.name == "agent-mailbox-receive"]


class Async(FakeCase):
    def run_async(self, coro_fn):
        async def main():
            asyncio.get_running_loop().set_default_executor(RefusingExecutor())
            return await asyncio.wait_for(coro_fn(), 15)
        return asyncio.run(main())

    def abox(self, address="robot@owner", **kwargs):
        kwargs.setdefault("timing", FAST)
        return amc.AsyncMailbox(self.creds(address), **kwargs)

    def test_calls_and_messages_never_use_the_default_executor(self):
        sender = self.abox("lead@owner")
        box = self.abox()

        async def main():
            async with box, sender:
                loop_thread = threading.current_thread()
                states, state_threads = [], []

                def on_state(value):
                    states.append(value)
                    state_threads.append(threading.current_thread())

                sent = await sender.send("robot", "hello")
                self.assertEqual((await sender.list())["unread"], 0)
                async for message in box.messages("robot", on_state=on_state):
                    self.assertEqual((message.id, message.text, message.sender), (sent["id"], "hello", "lead@owner"))
                    self.assertEqual(await box.ack([message.id]), 1)
                    break
                self.assertEqual(states, ["ok"])
                self.assertEqual(state_threads, [loop_thread])
                self.assertEqual((await box.read())["messages"], [])
        self.run_async(main)
        self.assertTrue(until(lambda: not receive_threads(), 3))

    def test_a_caller_executor_is_used_for_calls(self):
        pool = ThreadPoolExecutor(1, thread_name_prefix="caller-pool")
        self.addCleanup(pool.shutdown)
        box = self.abox(executor=pool)
        names = []
        original = box.mailbox.list

        def listing():
            names.append(threading.current_thread().name)
            return original()

        box.mailbox.list = listing

        async def main():
            await box.list()
            await box.close()
        self.run_async(main)
        self.assertTrue(names[0].startswith("caller-pool"))

    def test_a_hung_ack_does_not_delay_a_send(self):
        box = self.abox()
        acking, release = threading.Event(), threading.Event()
        self.addCleanup(release.set)
        names = {}

        def hung_ack(ids):
            names["ack"] = threading.current_thread().name
            acking.set()
            release.wait(10)  # as an ack retrying against a server that never answers
            return 0

        box.mailbox.ack = hung_ack

        async def main():
            ack = asyncio.ensure_future(box.ack(["0" * 15 + "1"]))
            while not acking.is_set():
                await asyncio.sleep(0.01)
            sent = await asyncio.wait_for(box.send("lead", "while the ack hangs"), 2)
            release.set()
            await ack
            await box.close()
            return sent
        self.assertEqual([r["address"] for r in self.run_async(main)["recipients"]], ["lead@owner"])
        self.assertEqual(names["ack"], "agent-mailbox-ack")

    def test_breaking_out_of_messages_stops_the_receive_thread(self):
        box = self.abox()

        async def main():
            self.send("lead@owner", "robot", "one")
            async for _ in box.messages("robot"):
                break
            for _ in range(100):
                if not receive_threads():
                    return True
                await asyncio.sleep(0.02)
            return False
        self.assertTrue(self.run_async(main))
        waits = self.calls("wait")
        time.sleep(0.5)
        self.assertEqual(self.calls("wait"), waits)

    def test_cancelling_the_task_that_iterates_messages_stops_the_receive_thread(self):
        self.fake.hold = 30
        box = self.abox()

        async def main():
            async def consume():
                async for _ in box.messages("robot"):
                    pass
            task = asyncio.create_task(consume())
            while not self.fake.waiters:
                await asyncio.sleep(0.01)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            started = time.monotonic()
            while receive_threads():
                await asyncio.sleep(0.01)
            return time.monotonic() - started
        self.assertLess(self.run_async(main), FAST.close_timeout)

    def test_close_waits_for_the_receive_thread_without_blocking_the_loop(self):
        box = self.abox()
        original = box.mailbox._call

        def slow_to_end(method, route, **kwargs):
            try:
                return original(method, route, **kwargs)
            finally:
                if route == "wait":
                    time.sleep(0.3)  # the thread lingers after the wait is shut down

        box.mailbox._call = slow_to_end

        async def main():
            async def consume():
                async for _ in box.messages("robot"):
                    pass
            task = asyncio.create_task(consume())
            while not self.fake.waiters:
                await asyncio.sleep(0.01)
            ticks = []

            async def tick():
                while True:
                    ticks.append(time.monotonic())
                    await asyncio.sleep(0.01)
            ticker = asyncio.create_task(tick())
            started = time.monotonic()
            await box.close()
            took = time.monotonic() - started
            alive = [t for t in receive_threads() if t.is_alive()]
            ticker.cancel()
            await task
            return took, alive, len(ticks)
        took, alive, ticks = self.run_async(main)
        self.assertEqual(alive, [])
        self.assertLess(took, FAST.close_timeout)
        self.assertGreater(ticks, 5)

    def test_revoked_is_raised_from_messages(self):
        credentials = self.creds()
        box = amc.AsyncMailbox(credentials, timing=FAST)

        async def main():
            async def consume():
                async for _ in box.messages("robot"):
                    pass
            task = asyncio.create_task(consume())
            while not self.fake.waiters:
                await asyncio.sleep(0.01)
            self.fake.revoke(credentials.token)
            with self.assertRaises(amc.Revoked):
                await task
            await box.close()
        self.run_async(main)

    def test_in_use_is_raised_from_messages(self):
        holder = self.box()
        holder.receive(lambda m: None, "robot-1")
        self.assertTrue(until(lambda: self.fake.waiters))
        box = self.abox()

        async def main():
            with self.assertRaises(amc.InUse):
                async for _ in box.messages("robot-2"):
                    pass
            await box.close()
        self.run_async(main)


if __name__ == "__main__":
    unittest.main()
