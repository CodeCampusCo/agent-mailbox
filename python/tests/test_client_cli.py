import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from support import PYTHON, FakeCase, amc

MODULE = os.path.join(PYTHON, "agent_mailbox_client.py")


def run(args, stdin="", command=(sys.executable, "-I", MODULE)):
    return subprocess.run([*command, *args], input=stdin, capture_output=True, text=True, timeout=30)


class Cli(FakeCase):
    def login(self, address="robot@owner", path=None, extra=()):
        path = path or os.path.join(self.tmp, address.split("@")[0], "credentials.json")
        code = self.code(address)
        result = run(["login", "--url", self.fake.url, "--credentials", path, "--kind", "robot", *extra],
                     stdin=code + "\n")
        return result, path, code

    def test_malformed_redeem_token_preserves_credentials(self):
        result, path, _ = self.login()
        self.assertEqual(result.returncode, 0, result.stderr)
        original = Path(path).read_bytes()
        for token in ("token\U0001f600", "token space", "token\x01", "to=ken", "="):
            with self.subTest(token=token, interface="SDK"):
                self.fake.redeem_token = token
                with self.assertRaisesRegex(amc.Offline, "could not read the .* login response"):
                    self.creds()
            with self.subTest(token=token, interface="CLI"):
                Path(path).write_bytes(original)
                result, _, _ = self.login(path=path, extra=["--replace"])
                self.assertEqual(
                    (result.returncode, Path(path).read_bytes() == original),
                    (5, True),
                )
                self.assertIn("could not read the mailbox server's login response", result.stderr)
                self.assertEqual(result.stdout, "")
        self.fake.redeem_token = "Az09-._~+/=="
        self.assertEqual(self.creds().token, self.fake.redeem_token)

    def test_login_reads_the_code_from_stdin_without_a_terminal_and_writes_0600(self):
        result, path, code = self.login()
        self.assertEqual((result.returncode, json.loads(result.stdout)), (0, {"address": "robot@owner"}))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        with open(path, encoding="utf-8") as f:
            saved = json.load(f)
        self.assertEqual(sorted(saved), ["address", "token", "url"])
        self.assertNotIn(saved["token"], result.stdout + result.stderr)
        self.assertNotIn(code, result.stdout + result.stderr)
        again, _, _ = self.login(path=path)
        self.assertEqual(again.returncode, 1)
        self.assertIn("--replace", again.stderr)
        self.assertEqual(self.login(path=path, extra=["--replace"])[0].returncode, 0)

    def test_a_path_that_cannot_be_written_fails_before_the_code_is_spent(self):
        blocker = os.path.join(self.tmp, "a-file")
        with open(blocker, "w", encoding="utf-8"):
            pass
        folder = os.path.join(self.tmp, "a-folder")
        os.mkdir(folder)
        for path in (os.path.join(blocker, "credentials.json"), folder):
            result, _, code = self.login(path=path)
            self.assertEqual(result.returncode, 1, path)
            self.assertIn(code, self.fake.codes)
            self.assertNotIn(code, result.stderr)
        self.assertEqual(os.listdir(folder), [])
        self.assertEqual(self.calls("redeem"), 0)

    def test_a_broken_link_at_the_destination_needs_replace(self):
        path, missing = os.path.join(self.tmp, "credentials.json"), os.path.join(self.tmp, "gone", "target.json")
        os.symlink(missing, path)
        result, _, code = self.login(path=path)
        self.assertEqual(result.returncode, 1)
        self.assertIn("--replace", result.stderr)
        self.assertIn(code, self.fake.codes)
        self.assertTrue(os.path.islink(path))
        result, _, _ = self.login(path=path, extra=["--replace"])
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(os.path.islink(path))
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        self.assertFalse(os.path.lexists(missing))

    def test_the_code_is_never_taken_from_argv(self):
        code = self.code("robot@owner")
        path = os.path.join(self.tmp, "c.json")
        result = run(["login", "--url", self.fake.url, "--credentials", path, "--kind", "robot", code])
        self.assertEqual(result.returncode, 2)
        self.assertIn(code, self.fake.codes)
        self.assertFalse(os.path.exists(path))
        for missing in (["--url", self.fake.url, "--kind", "k"], ["--credentials", path, "--kind", "k"]):
            self.assertEqual(run(["login", *missing], stdin=code).returncode, 2)

    def test_a_used_code_and_http_outside_localhost_fail_without_secrets(self):
        result, path, code = self.login()
        replay = run(["login", "--url", self.fake.url, "--credentials", path + "2", "--kind", "k"], stdin=code)
        self.assertEqual(replay.returncode, 3)
        self.assertIn("new code", replay.stderr)
        self.assertNotIn(code, replay.stderr)
        plain = run(["login", "--url", "http://example.com", "--credentials", path + "3", "--kind", "k"], stdin=code)
        self.assertEqual(plain.returncode, 1)
        self.assertIn("HTTPS", plain.stderr)

    def test_send_and_read(self):
        _, lead, _ = self.login("lead@owner")
        _, robot, _ = self.login("robot@owner")
        first = run(["send", "--credentials", lead, "robot,one", "from argv\n"])
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(len(json.loads(first.stdout)["recipients"]), 2)
        self.assertEqual(run(["send", "--credentials", lead, "robot"], stdin="from stdin\n").returncode, 0)
        self.assertEqual(run(["send", "--credentials", lead, "robot"], stdin="two lines\n\n").returncode, 0)
        self.assertEqual(run(["send", "--credentials", lead, "robot"], stdin="crlf\r\n").returncode, 0)
        read = run(["read", "--credentials", robot])
        self.assertEqual(read.returncode, 0, read.stderr)
        texts = [m["text"] for m in json.loads(read.stdout)["messages"]]
        self.assertEqual(texts, ["from argv\n", "from stdin", "two lines\n", "crlf"])
        self.assertEqual(json.loads(run(["read", "--credentials", robot]).stdout), {"messages": []})
        self.assertEqual(self.unread(), 0)
        refused = run(["send", "--credentials", lead, "nobody", "secret words"])
        self.assertEqual(refused.returncode, 1)
        self.assertIn("unknown_address", refused.stderr)
        self.assertNotIn("secret words", refused.stderr)
        self.assertEqual(run(["send", "--credentials", lead, "robot"], stdin="   ").returncode, 1)

    def test_version(self):
        result = run(["--version"])
        self.assertEqual(result.stdout.split(), ["agent-mailbox-client", __import__("support").amc.__version__])


if __name__ == "__main__":
    unittest.main()
