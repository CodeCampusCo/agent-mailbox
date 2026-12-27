import contextlib
import os
import socket
import sys
import tempfile
import threading
import time
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
PYTHON = os.path.dirname(HERE)
ROOT = os.path.dirname(PYTHON)
sys.path.insert(0, PYTHON)
sys.path.append(os.path.join(ROOT, "tests"))  # fake_mailbox

import agent_mailbox_client as amc  # noqa: E402
from fake_mailbox import CUT, FakeMailbox, Fault  # noqa: E402

FAST = amc.Timing(wait_timeout=5, request_timeout=5, offline_base=0.05, offline_cap=0.2,
                  updating_base=0.1, updating_cap=0.3, close_timeout=2)


def until(pred, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if pred():
            return True
        time.sleep(0.01)
    return bool(pred())


class Silent:
    """A TCP listener that accepts every connection and never answers: a hanging server."""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.accepted, self.lock = [], threading.Lock()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            with self.lock:
                self.accepted.append(conn)

    @property
    def count(self):
        with self.lock:
            return len(self.accepted)

    def url(self, scheme="http"):
        return f"{scheme}://127.0.0.1:{self.port}"

    def close(self):
        with contextlib.suppress(OSError):
            self.listener.shutdown(socket.SHUT_RDWR)
        self.listener.close()
        with self.lock:
            for conn in self.accepted:
                conn.close()


class Collector:
    def __init__(self):
        self.messages, self.lock = [], threading.Lock()

    def __call__(self, message):
        with self.lock:
            self.messages.append(message)

    @property
    def ids(self):
        with self.lock:
            return [m.id for m in self.messages]


class FakeCase(unittest.TestCase):
    ADDRESSES = ("robot@owner", "lead@owner", "one@owner", "guest@other")

    def setUp(self):
        self.fake = FakeMailbox()
        self.addCleanup(self.fake.stop)
        for address in self.ADDRESSES:
            self.fake.register(address)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.tmp, True)
        self._codes = 0
        self.senders = {}

    def code(self, address):
        self._codes += 1
        code = f"code-{self._codes}-{address}"
        self.fake.codes[code] = address, self.fake.now() + 600
        return code

    def creds(self, address="robot@owner"):
        return amc.redeem(self.fake.url, self.code(address), "robot")

    def box(self, address="robot@owner", credentials=None, **kwargs):
        kwargs.setdefault("timing", FAST)
        box = amc.Mailbox(credentials or self.creds(address), **kwargs)
        self.addCleanup(box.close)
        return box

    def send(self, frm, to, text):
        if frm not in self.senders:
            self.senders[frm] = self.box(frm)
        return self.senders[frm].send(to, text)

    def unread(self, address="robot@owner"):
        return len(self.fake.unread(address))

    def calls(self, route):
        return sum(1 for _, path, _ in list(self.fake.calls) if path == "/api/" + route)

    def check_outcome(self, outcome, check_id="fixture-check"):
        self.fake.check_responses.append({"check": None} if outcome is None else
                                         {"check": outcome, "check_id": check_id})

    def check_failure(self, status=None, code=None, message=None):
        self.fake.check_responses.append(CUT if status is None else Fault(status, code, message))
