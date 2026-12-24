"""What close() and stop() end: calls after close, retries, connects and the worker threads."""
import asyncio
import os
import unittest

from support import FakeCase, amc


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


if __name__ == "__main__":
    unittest.main()
