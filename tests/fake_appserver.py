"""A fake Codex app-server: WebSocket JSON-RPC on a Unix socket in a temp dir laid out as a
CODEX_HOME, so control_socket() finds it. Answers from a script; the attributes below steer it."""
import base64, contextlib, hashlib, json, os, shutil, socket, struct, tempfile, threading, time

GUID = b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


def _peer_pid(conn):
    if hasattr(socket, "SO_PEERCRED"):  # Linux: struct ucred {pid, uid, gid}
        return struct.unpack("3i", conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[0]
    return conn.getsockopt(0, 2)  # macOS: SOL_LOCAL, LOCAL_PEERPID


class FakeAppServer:
    def __init__(self):
        # A Unix socket path is capped at 104 bytes on macOS, and its TMPDIR alone is about 50.
        self.home = tempfile.mkdtemp(prefix="mbx-fake-", dir="/tmp" if os.path.isdir("/tmp") else None)
        os.mkdir(os.path.join(self.home, "app-server-control"))
        self.path = os.path.join(self.home, "app-server-control", "app-server-control.sock")
        self.loaded = []       # thread ids thread/loaded/list answers
        self.page = 0          # thread/loaded/list page size; 0: all in one answer, as the daemon's default
        self.page_delay = 0
        self.page_error = None
        self.sessions = []     # per connection, the methods it called
        self.status = "idle"   # thread/read's status type: idle | active | notLoaded | systemError
        self.names = {}
        self.errors = {}       # method -> error message to answer that method with
        self.silent = set()
        self.queues = {}       # thread id -> pending submissions thread/queue/list answers
        self.peers = set()     # pids of the processes that connected
        self.calls = []        # (method, params) of every request and notification the client sent
        self.replies = []      # the client's answers to our server requests
        self.pongs = []        # payloads of the client's pongs
        self._lock = threading.Lock()
        self._conns, self._threads = [], []
        self._listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            self._listener.bind(self.path)
        except OSError:
            self._listener.close()
            shutil.rmtree(self.home, ignore_errors=True)
            raise
        self._listener.listen(8)
        self._listener.settimeout(0.05)
        self._stop = threading.Event()
        self._spawn(self._accept)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.stop()

    def notify(self, method, params):
        for conn in list(self._conns):
            with contextlib.suppress(OSError):
                self._send_json(conn, {"method": method, "params": params})

    def _spawn(self, target, *args):
        t = threading.Thread(target=target, args=args, daemon=True)
        with self._lock:
            self._threads.append(t)
        t.start()

    def stop(self):
        self._stop.set()
        with self._lock:
            conns, threads = list(self._conns), list(self._threads)
        for c in conns:
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        for t in threads:
            t.join(5)
        self._listener.close()
        for c in conns:
            c.close()
        shutil.rmtree(self.home, ignore_errors=True)

    def _accept(self):
        while not self._stop.is_set():
            try:
                conn, _ = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            conn.settimeout(None)
            with self._lock:
                self._conns.append(conn)
                self.peers.add(_peer_pid(conn))
            self._spawn(self._serve, conn)

    def _serve(self, conn):
        try:
            buf = b""
            while b"\r\n\r\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                buf += chunk
            head, buf = buf.split(b"\r\n\r\n", 1)
            key = [l.split(b":", 1)[1].strip() for l in head.split(b"\r\n")
                   if l.lower().startswith(b"sec-websocket-key:")][0]
            accept = base64.b64encode(hashlib.sha1(key + GUID).digest())
            conn.sendall(b"HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                         b"Sec-WebSocket-Accept: " + accept + b"\r\n\r\n")
            extras_sent = False
            with self._lock:
                mine = []
                self.sessions.append(mine)
            while True:
                op, payload, buf = self._read_frame(conn, buf)
                if op is None or op == 8:
                    return
                if op == 10:
                    with self._lock:
                        self.pongs.append(payload)
                    continue
                msg = json.loads(payload)
                if "method" not in msg:
                    with self._lock:
                        self.replies.append(msg)
                    continue
                with self._lock:
                    self.calls.append((msg["method"], msg.get("params")))
                    mine.append(msg["method"])
                if "id" not in msg:
                    continue
                if msg["method"] != "initialize" and not extras_sent:
                    extras_sent = True
                    self._send(conn, 9, b"hi")
                    self._send_json(conn, {"id": "srv-1", "method": "item/commandExecution/requestApproval",
                                           "params": {"threadId": "t1", "turnId": "u1", "itemId": "i1",
                                                      "command": "curl -sI https://example.com"}})
                if not self._answer(conn, msg):
                    return
        except OSError:
            return

    def _answer(self, conn, msg):
        method, mid, params = msg["method"], msg["id"], msg.get("params") or {}
        if method == "test/close":
            self._send(conn, 8, struct.pack(">H", 1000))
            return False
        if method == "test/silent" or method in self.silent:
            return True
        if method in self.errors:
            return self._send_json(conn, {"id": mid, "error": {"code": -32000, "message": self.errors[method]}})
        tid = params.get("threadId")
        if method == "initialize":
            result = {"userAgent": "fake/0", "platformFamily": "unix", "platformOs": "macos"}
        elif method == "thread/loaded/list":
            time.sleep(self.page_delay)
            if params.get("cursor") and self.page_error:
                return self._send_json(conn, {"id": mid, "error": {"code": -32000, "message": self.page_error}})
            if self.page:
                start = int(params.get("cursor") or 0)
                more = start + self.page < len(self.loaded)
                result = {"data": self.loaded[start:start + self.page],
                          "nextCursor": str(start + self.page) if more else None}
            else:
                result = {"data": list(self.loaded)}
        elif method == "thread/read":
            status = {"type": self.status}
            if self.status == "active":
                status["activeFlags"] = []
            result = {"thread": {"id": tid, "status": status, "name": self.names.get(tid)}}
        elif method == "thread/resume":
            result = {"thread": {"id": tid}}
        elif method == "turn/start":
            self._send_json(conn, {"id": mid, "result": {"turn": {"id": "turn-1", "status": "inProgress",
                                                                  "items": [], "error": None}}})
            return self._send_json(conn, {"method": "thread/status/changed", "params": {
                "threadId": tid, "status": {"type": "active", "activeFlags": []}}})
        elif method == "thread/queue/add":
            with self._lock:
                queue = self.queues.setdefault(tid, [])
                item = {"id": "q-%d" % (len(queue) + 1), "input": params.get("input"),
                        "clientUserMessageId": params.get("clientUserMessageId")}
                queue.append(item)
            result = {"queuedSubmission": item}
        elif method == "thread/queue/list":
            with self._lock:
                result = {"data": list(self.queues.get(tid, [])), "nextCursor": None}
        else:
            return self._send_json(conn, {"id": mid, "error": {"code": -32601, "message": "Method not found"}})
        return self._send_json(conn, {"id": mid, "result": result})

    def _send_json(self, conn, obj):
        self._send(conn, 1, json.dumps(obj).encode())
        return True

    @staticmethod
    def _send(conn, op, data):
        n = len(data)
        if n < 126:
            head = struct.pack(">BB", 0x80 | op, n)
        elif n < 65536:
            head = struct.pack(">BBH", 0x80 | op, 126, n)
        else:
            head = struct.pack(">BBQ", 0x80 | op, 127, n)
        conn.sendall(head + data)

    @staticmethod
    def _read_frame(conn, buf):
        def need(n, buf):
            while len(buf) < n:
                chunk = conn.recv(65536)
                if not chunk:
                    return None
                buf += chunk
            return buf
        buf = need(2, buf)
        if buf is None:
            return None, b"", b""
        op, masked, n, off = buf[0] & 0x0F, buf[1] & 0x80, buf[1] & 0x7F, 2
        assert masked, "a client frame must be masked"
        if n >= 126:
            size = 2 if n == 126 else 8
            buf = need(2 + size, buf)
            if buf is None:
                return None, b"", b""
            n = int.from_bytes(buf[2:2 + size], "big")
            off += size
        buf = need(off + 4 + n, buf)
        if buf is None:
            return None, b"", b""
        mask, data = buf[off:off + 4], buf[off + 4:off + 4 + n]
        payload = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        return op, payload, buf[off + 4 + n:]
