import time
from unittest.mock import Mock, patch

from support import FakeCase, amc
from test_client import StatusServer


class Redeem(FakeCase):
    def test_redeem_offline_preserves_server_error_metadata(self):
        server = StatusServer()
        self.addCleanup(server.stop)
        for status, body, expected in (
            (500, b'{"error":"internal"}', (500, "internal")),
            (200, b"{", (None, None)),
        ):
            with self.subTest(status=status):
                server.reply = status, body, {}
                with self.assertRaisesRegex(amc.Offline, "could not finish the login") as caught:
                    amc.redeem(server.url, self.code("robot@owner"), "robot")
                self.assertEqual((caught.exception.status, caught.exception.code), expected)

    def test_redeem_validates_timeout_before_sending(self):
        code = self.code("robot@owner")
        for timeout in (0, -1, float("nan"), float("inf"), True, "10", 10**400):
            with self.subTest(timeout=timeout):
                with self.assertRaisesRegex(amc.Invalid, "timeout must be a finite number of seconds above 0"):
                    amc.redeem(self.fake.url, code, "robot", timeout=timeout)
                self.assertEqual(self.calls("redeem"), 0)
                self.assertIn(code, self.fake.codes)
        for timeout in (None, 1e12):
            with self.subTest(timeout=timeout):
                credentials = amc.redeem(self.fake.url, self.code("robot@owner"), "robot", timeout=timeout)
                self.assertEqual(credentials.address, "robot@owner")

    def test_redeem_returns_completed_answer_observed_after_deadline(self):
        clock = Mock()
        clock.monotonic.side_effect = [0, 0, 11]
        with patch.object(amc, "time", clock):
            self.assertEqual(self.creds().address, "robot@owner")

    def test_redeem_worker_is_not_joined_at_exit(self):
        exit_workers = Mock(wraps=set())
        with patch.object(amc, "_open_workers", exit_workers):
            self.creds()
        exit_workers.add.assert_not_called()

    def test_redeem_deadline_includes_trickled_response(self):
        self.fake.redeem_byte_interval = 0.03
        code = self.code("robot@owner")
        start = time.monotonic()
        with self.assertRaisesRegex(amc.Offline, "could not finish the login"):
            amc.redeem(self.fake.url, code, "robot", timeout=0.3)
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(self.calls("redeem"), 1)
        self.assertNotIn(code, self.fake.codes)
