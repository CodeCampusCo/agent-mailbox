import os, shutil, tempfile, unittest, sys
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "core"))
import mailbox as mb

class HubCase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="mbx-test-")
        self.hub = os.path.join(self.dir, "hub")
        self._env = {k: os.environ.get(k) for k in ("AGENT_MAILBOX_DIR", "CODEX_HOME")}
        os.environ["AGENT_MAILBOX_DIR"] = self.hub
        os.environ["CODEX_HOME"] = os.path.join(self.dir, "no-codex")  # nothing in-process reaches a real daemon
        self.addCleanup(self.restore)

    def restore(self):
        for k, v in self._env.items():
            if v is None: os.environ.pop(k, None)
            else: os.environ[k] = v
        shutil.rmtree(self.dir, ignore_errors=True)
