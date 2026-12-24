"""Races and edge cases between the receive loop, the handler, ack and close."""
import os
import threading
import time
import unittest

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


if __name__ == "__main__":
    unittest.main()
