"""Build the wheel and sdist, check their contents against an allowlist, and install the wheel
in a fresh virtual environment. Set AGENT_MAILBOX_CLIENT_DIST to a folder holding one built wheel
and sdist to test those instead of building here."""
import ast
import filecmp
import glob
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import textwrap
import unittest
import zipfile

from support import PYTHON, ROOT, FakeCase, amc

VERSION = amc.__version__
STEM = "agent_mailbox_client-" + VERSION
WHEEL_FILES = {
    "agent_mailbox_client.py",
    f"{STEM}.dist-info/METADATA",
    f"{STEM}.dist-info/WHEEL",
    f"{STEM}.dist-info/RECORD",
    f"{STEM}.dist-info/entry_points.txt",
    f"{STEM}.dist-info/licenses/LICENSE",
}
SDIST_FILES = {f"{STEM}/{name}" for name in
               ("agent_mailbox_client.py", "README.md", "LICENSE", "pyproject.toml", "PKG-INFO")}
_dist = {}


def dist():
    if "dir" in _dist:
        return _dist["dir"]
    folder = os.environ.get("AGENT_MAILBOX_CLIENT_DIST")
    if not folder:
        folder = tempfile.mkdtemp(prefix="amc-dist-")
        if importlib.util.find_spec("build"):
            command = [sys.executable, "-m", "build", "--outdir", folder, PYTHON]
        elif shutil.which("uv"):
            command = ["uv", "build", "--quiet", "--out-dir", folder, PYTHON]
        else:
            raise unittest.SkipTest("needs the build package or uv, or AGENT_MAILBOX_CLIENT_DIST")
        subprocess.run(command, check=True, capture_output=True, timeout=300)
    wheels = glob.glob(os.path.join(folder, "*.whl"))
    sdists = glob.glob(os.path.join(folder, "*.tar.gz"))
    if len(wheels) != 1 or len(sdists) != 1:
        raise AssertionError(f"expected one wheel and one sdist in {folder}")
    _dist.update(dir=folder, wheel=wheels[0], sdist=sdists[0])
    return folder


class Archives(unittest.TestCase):
    def test_the_wheel_and_sdist_hold_only_the_allowlist(self):
        dist()
        self.assertEqual(os.path.basename(_dist["wheel"]), STEM + "-py3-none-any.whl")
        self.assertEqual(os.path.basename(_dist["sdist"]), STEM + ".tar.gz")
        with zipfile.ZipFile(_dist["wheel"]) as wheel:
            self.assertEqual(set(wheel.namelist()), WHEEL_FILES)
            with open(os.path.join(PYTHON, "agent_mailbox_client.py"), "rb") as f:
                self.assertEqual(wheel.read("agent_mailbox_client.py"), f.read())
            metadata = wheel.read(f"{STEM}.dist-info/METADATA").decode()
            entry_points = wheel.read(f"{STEM}.dist-info/entry_points.txt").decode()
        self.assertIn("Requires-Python: >=3.11", metadata)
        self.assertNotIn("Requires-Dist", metadata)
        self.assertIn("License-Expression: MIT", metadata)
        self.assertEqual(entry_points.split(), ["[console_scripts]", "agent-mailbox-client=agent_mailbox_client:main"])
        with tarfile.open(_dist["sdist"]) as sdist:
            members = sdist.getmembers()
            self.assertEqual({m.name for m in members if m.isfile()}, SDIST_FILES)
            self.assertTrue(all(m.isfile() or m.isdir() for m in members))

    def test_the_package_license_is_the_repo_license(self):
        self.assertTrue(filecmp.cmp(os.path.join(PYTHON, "LICENSE"), os.path.join(ROOT, "LICENSE"), shallow=False))

    def test_the_version_string_is_at_the_top_and_the_module_works_as_a_copied_file(self):
        with open(os.path.join(PYTHON, "agent_mailbox_client.py"), encoding="utf-8") as f:
            tree = ast.parse(f.read())
        first = tree.body[1]
        self.assertIsInstance(tree.body[0].value, ast.Constant)
        self.assertEqual((first.targets[0].id, first.value.value), ("__version__", VERSION))
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        shutil.copy(os.path.join(PYTHON, "agent_mailbox_client.py"), folder)
        out = subprocess.run([sys.executable, "-E", "-s", "-c", "import agent_mailbox_client as m; print(m.__file__)"],
                             cwd=folder, capture_output=True, text=True, check=True)
        self.assertEqual(os.path.dirname(os.path.realpath(out.stdout.strip())), os.path.realpath(folder))

    def test_the_readme_links_are_absolute_and_the_guide_matches_the_client_on_http(self):
        import re
        with open(os.path.join(PYTHON, "README.md"), encoding="utf-8") as f:
            readme = f.read()
        links = re.findall(r"\]\(([^)]+)\)", readme)
        self.assertTrue(links)
        for link in links:
            self.assertTrue(re.fullmatch(r"https://github\.com/CodeCampusCo/agent-mailbox(/\S*)?", link), link)
        self.assertNotIn("PyPI yet", readme)
        with open(os.path.join(ROOT, "docs", "client-behaviour.md"), encoding="utf-8") as f:
            guide = f.read()
        self.assertIn("plain HTTP only for `localhost` and `127.0.0.1`", guide)


RECEIVE = textwrap.dedent("""
    import json, sys, threading
    import agent_mailbox_client as amc
    assert amc.__file__.startswith(sys.prefix), amc.__file__
    box = amc.Mailbox(amc.Credentials.load(sys.argv[1]))
    got = threading.Event()
    def handler(message):
        print(json.dumps({"id": message.id, "from": message.sender}), flush=True)
        box.ack([message.id])
        got.set()
    box.receive(handler, "clean-install")
    print("ready", flush=True)
    assert got.wait(20)
    box.close()
""")


class CleanInstall(FakeCase):
    def venv(self):
        folder = os.path.join(self.tmp, "venv")
        python = os.path.join(folder, "bin", "python")
        made = subprocess.run([sys.executable, "-m", "venv", folder], capture_output=True)
        if made.returncode == 0:
            subprocess.run([python, "-m", "pip", "install", "--quiet", "--no-index", _dist["wheel"]],
                           check=True, capture_output=True, timeout=120)
        elif shutil.which("uv"):  # an interpreter without ensurepip
            shutil.rmtree(folder, ignore_errors=True)
            subprocess.run(["uv", "venv", "--quiet", "--python", sys.executable, folder], check=True,
                           capture_output=True)
            subprocess.run(["uv", "pip", "install", "--quiet", "--python", python, "--no-index", _dist["wheel"]],
                           check=True, capture_output=True, timeout=120)
        else:
            self.skipTest("this interpreter cannot make a virtual environment with pip")
        return folder, python

    def test_install_the_wheel_and_send_and_receive_with_the_console_script(self):
        dist()
        folder, python = self.venv()
        script = os.path.join(folder, "bin", "agent-mailbox-client")
        version = subprocess.run([script, "--version"], capture_output=True, text=True, check=True)
        self.assertEqual(version.stdout.split(), ["agent-mailbox-client", VERSION])
        paths = {}
        for address in ("robot@owner", "lead@owner"):
            paths[address] = os.path.join(self.tmp, address.split("@")[0] + ".json")
            login = subprocess.run([script, "login", "--url", self.fake.url, "--credentials", paths[address],
                                    "--kind", "robot"], input=self.code(address), capture_output=True, text=True)
            self.assertEqual(login.returncode, 0, login.stderr)
        receiver = subprocess.Popen([python, "-I", "-c", RECEIVE, paths["robot@owner"]], stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True)
        self.addCleanup(receiver.stderr.close)
        self.addCleanup(receiver.stdout.close)
        self.addCleanup(receiver.wait)
        self.addCleanup(receiver.kill)
        self.assertEqual(receiver.stdout.readline().strip(), "ready")
        sent = subprocess.run([script, "send", "--credentials", paths["lead@owner"], "robot", "hello"],
                              capture_output=True, text=True)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        mid = json.loads(sent.stdout)["id"]
        self.assertEqual(json.loads(receiver.stdout.readline()), {"id": mid, "from": "lead@owner"})
        self.assertEqual(receiver.wait(20), 0, receiver.stderr.read())
        self.assertEqual(self.unread(), 0)
        subprocess.run([script, "send", "--credentials", paths["lead@owner"], "robot", "second"], check=True,
                       capture_output=True)
        read = subprocess.run([script, "read", "--credentials", paths["robot@owner"]], capture_output=True,
                              text=True, check=True)
        self.assertEqual([m["text"] for m in json.loads(read.stdout)["messages"]], ["second"])


if __name__ == "__main__":
    unittest.main()
