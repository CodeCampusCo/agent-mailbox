import time

from support import FakeCase, amc


class Redeem(FakeCase):
    def test_redeem_deadline_includes_trickled_response(self):
        self.fake.redeem_byte_interval = 0.03
        code = self.code("robot@owner")
        start = time.monotonic()
        with self.assertRaisesRegex(amc.Offline, "could not finish the login"):
            amc.redeem(self.fake.url, code, "robot", timeout=0.3)
        self.assertLess(time.monotonic() - start, 1.0)
        self.assertEqual(self.calls("redeem"), 1)
        self.assertNotIn(code, self.fake.codes)
