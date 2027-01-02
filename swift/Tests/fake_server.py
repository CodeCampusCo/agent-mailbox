"""Run tests/fake_mailbox.py for the Swift tests, driven by JSON lines on stdin.

The Swift test process starts this script with `python3 -B swift/Tests/fake_server.py`. It
prints one line, {"url": ...}, once the fake listens on 127.0.0.1. Then each line it reads is a
command, {"op": ..., ...}, and it answers each with one line, {"ok": true, "value": ...} or
{"ok": false, "error": ...}. When stdin closes (the test ended or crashed) it stops the fake and
exits. Python 3.9 or later, standard library only.
"""

import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import suppress
from http.server import BaseHTTPRequestHandler

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "tests"))

from fake_mailbox import CUT, FakeMailbox, Fault, LocalHTTPServer, STALL, invalid_json_constant  # noqa: E402

OPENSSL_REQUIRED = "openssl is required to verify confirmation signatures in the Swift fake server"

SETTABLE = {"hold", "drop_wait", "cut_waits", "drop_send", "fail_mark", "drop_mark", "updating", "stall_wait",
            "storage_full", "daily_limit", "send_responses", "old_server", "unknown_paths", "stall_mark",
            "future_values", "fail_plain_ack", "send_check", "require_confirmation", "echo_confirmation_errors"}


class SwiftFakeMailbox(FakeMailbox):
    stall_mark = False
    future_values = False
    fail_plain_ack = False
    require_confirmation = False
    echo_confirmation_errors = False

    def __init__(self):
        super().__init__()
        self.check_fixtures = []
        self.confirm_keys = {}
        self.confirm_challenges = {}

    def call(self, method, path, args, token):
        if path == "/api/confirm_key" and not self.old_server and "confirm_key" not in self.unknown_paths:
            if method != "POST":
                raise Fault(400, "invalid")
            if self.updating:
                raise Fault(503, "updating")
            address = self.active_address(token)
            if not address:
                raise Fault(401, "unauthorized")
            if self.agents[address]["role"] != "agent":
                raise Fault(403, "refused")
            if len(args) > 128 * 1024:
                raise Fault(413, "too_large")
            try:
                body = json.loads(args.decode("utf-8"), parse_constant=invalid_json_constant)
            except (ValueError, UnicodeError):
                raise Fault(400, "invalid") from None
            if not isinstance(body, dict) or not {"public_key", "proof"} <= body.keys():
                raise Fault(400, "invalid")
            self.touch(address)
            self.record_call(method, path, body)
            if self.echo_confirmation_errors:
                raise Fault(400, "invalid", "Rejected proof: " + body["proof"])
            return self.enrol_key(address, body)
        if self.fail_plain_ack and method == "POST" and path == "/api/mark_read":
            body = json.loads(args)
            if "ids" in body and "withdrawn" not in body:
                self.calls.append((method, path, body))
                raise Fault(503, "unavailable")
        if self.stall_mark and method == "POST" and path == "/api/mark_read":
            # Record the request without applying it. Any later request proceeds normally.
            self.stall_mark = False
            self.calls.append((method, path, json.loads(args)))
            return STALL
        # Reserve the fixture for this request even if the base fake rejects it.
        fixture = self.check_fixtures.pop(0) if path == "/api/check" and self.check_fixtures else None
        response = super().call(method, path, args, token)
        if fixture is not None:
            # The condition releases the fake's lock so other requests can run during the delay.
            self.wake.wait_for(lambda: not self.running, timeout=fixture.get("delay", 0))
            if fixture.get("disconnect"):
                return CUT
            if "status" in fixture:
                raise Fault(fixture["status"], fixture["code"], fixture.get("message"))
            return fixture.get("response", response)
        if not self.future_values or not isinstance(response, dict):
            return response
        for item in response.get("messages", []) + response.get("pending", []):
            item["urgency"] = "critical"
        for agent in response.get("agents", []):
            agent["activity"] = "reviewing"
        if path == "/api/withdraw":
            for recipient in response["recipients"]:
                recipient["outcome"] = "notice_deferred"
        return response

    def record_call(self, method, path, args):
        super().record_call(method, path, {k: v for k, v in args.items() if k not in ("proof", "confirmation")})

    def send(self, address, args):
        if not self.old_server and "confirmation" in args:
            confirmation = args["confirmation"]
            if (not isinstance(confirmation, dict) or set(confirmation) != {"nonce", "key_id", "signature"}
                    or not all(self.is_hex(confirmation[k], n) for k, n in (("nonce", 64), ("key_id", 32),
                                                                          ("signature", 128)))):
                raise Fault(400, "invalid", "Invalid confirmation")
            if self.echo_confirmation_errors:
                raise Fault(400, "invalid", "Rejected signature: " + confirmation["signature"])
        return super().send(address, args)

    def send_verdict(self, address, cid, to, body, parent_id, urgency, args):
        verdict = None if self.old_server else self.send_check
        if self.old_server or not self.require_confirmation:
            return verdict
        return self.confirm_send(address, cid, to, body, parent_id, urgency,
                                 args.get("confirmation"), verdict or ("sensitive", "fixture-check"))

    @staticmethod
    def signed_fields(*values):
        fields = (value.encode() if isinstance(value, str) else value for value in values)
        return b"".join(len(field).to_bytes(4, "big") + field for field in fields)

    @staticmethod
    def verify_signature(public_key, message, signature):
        # The test driver has no third-party Python modules. Let the system OpenSSL
        # verify the independently reconstructed message after converting r||s to DER.
        def integer(raw):
            raw = raw.lstrip(b"\0") or b"\0"
            if raw[0] & 0x80:
                raw = b"\0" + raw
            return bytes((2, len(raw))) + raw

        raw = bytes.fromhex(signature)
        integers = integer(raw[:32]) + integer(raw[32:])
        der = bytes((0x30, len(integers))) + integers
        pem = b"-----BEGIN PUBLIC KEY-----\n" + base64.encodebytes(public_key) + b"-----END PUBLIC KEY-----\n"
        with tempfile.TemporaryDirectory() as directory:
            key_file = os.path.join(directory, "key.pem")
            sig_file = os.path.join(directory, "signature.der")
            with open(key_file, "wb") as file:
                file.write(pem)
            with open(sig_file, "wb") as file:
                file.write(der)
            try:
                result = subprocess.run(
                    ["openssl", "dgst", "-sha256", "-verify", key_file, "-signature", sig_file],
                    input=message, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False, timeout=5,
                )
            except FileNotFoundError:
                raise Fault(500, "internal", OPENSSL_REQUIRED) from None
        return result.returncode == 0

    @staticmethod
    def is_hex(value, length):
        return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None

    def enrol_key(self, address, args):
        spki, proof = args["public_key"], args["proof"]
        if not self.is_hex(spki, 182) or not self.is_hex(proof, 128):
            raise Fault(400, "invalid")
        public_key = bytes.fromhex(spki)
        if not public_key.startswith(bytes.fromhex("3059301306072a8648ce3d020106082a8648ce3d03010703420004")):
            raise Fault(400, "invalid")
        message = self.signed_fields("agent-mailbox key v1", self.url, address, public_key)
        if not self.verify_signature(public_key, message, proof):
            raise Fault(403, "bad_proof")
        digest = hashlib.sha256(public_key).hexdigest()
        key_id = digest[:32]
        fingerprint = " ".join(digest[i:i + 4] for i in range(0, 20, 4))
        now = self.now()
        expired = [kid for kid, key in self.confirm_keys.items()
                   if key["address"] == address and key["state"] == "pending" and key["expires"] <= now]
        for kid in expired:
            del self.confirm_keys[kid]
        if key_id in self.confirm_keys:
            record = self.confirm_keys[key_id]
            if record["address"] != address:
                raise Fault(403, "key_other_agent")
            if record["state"] == "revoked":
                raise Fault(403, "key_revoked")
        else:
            if sum(key["state"] == "pending" and key["address"] == address
                   for key in self.confirm_keys.values()) >= 3:
                raise Fault(403, "too_many_pending")
            record = {"address": address, "state": "pending", "public_key": public_key, "expires": now + 3600}
            self.confirm_keys[key_id] = record
        return {"key_id": key_id, "fingerprint": fingerprint, "state": record["state"]}

    def confirm_send(self, address, cid, to, body, parent_id, urgency, confirmation, verdict):
        active = {key_id: key["public_key"] for key_id, key in self.confirm_keys.items()
                  if key["address"] == address and key["state"] == "active"}
        check, check_id = verdict
        details = {"check": check, "check_id": check_id}
        key = address, cid
        recipients = sorted(to)
        digest = (recipients, hashlib.sha256(body.encode()).digest(), parent_id, urgency)
        now = self.now()
        challenge, matched, expires, label = self.confirm_challenges.get(key, (None, None, 0, details))
        if (confirmation and matched == digest and expires > now
                and confirmation["nonce"] == challenge["nonce"]):
            key_id = confirmation["key_id"]
            if not active:
                raise Fault(428, "no_key", **label)
            if key_id not in active:
                raise Fault(403, "key_inactive")
            fields = self.signed_fields
            message = (fields("agent-mailbox confirm v1", self.url, address, key_id,
                              bytes.fromhex(challenge["nonce"]), challenge["expires_at"])
                       + len(recipients).to_bytes(4, "big") + fields(*recipients)
                       + fields(digest[1], parent_id or "", urgency, cid))
            if not self.verify_signature(active[key_id], message, confirmation["signature"]):
                raise Fault(403, "bad_signature")
            del self.confirm_challenges[key]
            return label["check"], label["check_id"]
        if check == "ordinary":
            return verdict
        if not active:
            raise Fault(428, "no_key", **details)
        if matched != digest or expires - now < 30:
            expires = now + 120
            challenge = {"nonce": secrets.token_hex(32), "expires_at": self.stamp(expires),
                         "from": address, "to": recipients}
            label = details
            self.confirm_challenges[key] = challenge, digest, expires, label
        raise Fault(428, "confirmation_required", challenge=challenge, **label)


class Reply:
    """A server that answers every request with one fixed status, body and headers."""

    def __init__(self, status, body, headers, byte_interval=0):
        server = self
        self.requests = []

        class Handler(BaseHTTPRequestHandler):
            def handle_any(self):
                server.requests.append(self.path)
                self.rfile.read(int(self.headers.get("Content-Length", "0")))
                self.send_response(status)
                for key, value in headers.items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if byte_interval:
                    with suppress(OSError):
                        for byte in body:
                            self.wfile.write(bytes([byte]))
                            time.sleep(byte_interval)
                else:
                    self.wfile.write(body)

            do_GET = do_POST = handle_any

            def log_message(self, *_):
                pass

        self.http = LocalHTTPServer(("127.0.0.1", 0), Handler)
        self.url = "http://127.0.0.1:%d" % self.http.server_port
        threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()


class Silent:
    """A listener that accepts every connection and never answers: a hanging server."""

    def __init__(self):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = "http://127.0.0.1:%d" % self.listener.getsockname()[1]
        self.accepted = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.accepted.append(conn)


class Flood:
    """A server that answers 200 with `size` body bytes and then holds the connection open, so
    the body never ends. With `length` it also declares that Content-Length."""

    def __init__(self, size, length):
        self.size, self.length = size, length
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.url = "http://127.0.0.1:%d" % self.listener.getsockname()[1]
        self.held = []
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self):
        while True:
            try:
                conn, _ = self.listener.accept()
            except OSError:
                return
            self.held.append(conn)
            threading.Thread(target=self._serve, args=(conn,), daemon=True).start()

    def _serve(self, conn):
        try:
            conn.settimeout(30)
            data = b""
            while b"\r\n\r\n" not in data:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                data += chunk
            head = "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
            if self.length is not None:
                head += "Content-Length: %d\r\n" % self.length
            conn.sendall(head.encode("ascii") + b"\r\n")
            block = b" " * 65536
            sent = 0
            while sent < self.size:
                count = min(len(block), self.size - sent)
                conn.sendall(block[:count])
                sent += count
        except OSError:
            return


def main():
    fake = SwiftFakeMailbox()
    offset = [0.0]
    fake.now = lambda: time.time() + offset[0]
    codes = [0]
    replies, silents, floods = {}, {}, []

    def command(op, args):
        if op == "require_openssl":
            if shutil.which("openssl") is None:
                raise RuntimeError(OPENSSL_REQUIRED)
            return None
        if op == "confirm_key_state":
            fake.confirm_keys[args["key_id"]]["state"] = args["state"]
            return None
        if op == "check_next":
            fake.check_fixtures.append(args)
            return None
        if op == "register":
            fake.register(args["address"])
            return None
        if op == "code":
            codes[0] += 1
            code = "code-%d-%s" % (codes[0], args["address"])
            fake.codes[code] = args["address"], fake.now() + 600
            return code
        if op == "send":
            result = fake.send(args["from"], {"to": args["to"], "text": args["text"],
                                              "client_id": "driver-%d" % len(fake.mail)})
            return result["id"]
        if op == "set":
            if args["name"] not in SETTABLE:
                raise ValueError("not settable: " + args["name"])
            setattr(fake, args["name"], args["value"])
            return None
        if op == "get":
            if args["name"] not in SETTABLE:
                raise ValueError("not readable: " + args["name"])
            return getattr(fake, args["name"])
        if op == "revoke":
            fake.tokens.pop(args["token"], None)
            fake.wake.notify_all()
            return None
        if op == "switch":
            fake.switch(args["address"], **args["off"])
            return None
        if op == "unread":
            return len(fake.unread(args["address"]))
        if op == "mark_seen":  # every message to the address counts as fetched before
            for message in fake.mail:
                if args["address"] in message["to"]:
                    message["seen"].add(args["address"])
            return None
        if op == "calls":
            return sum(1 for _, path, _ in fake.calls if path == "/api/" + args["route"])
        if op == "bodies":
            return [body for _, path, body in fake.calls if path == "/api/" + args["route"]]
        if op == "forced_joins":
            return sum(1 for _, path, body in fake.calls if path == "/api/join" and body.get("force"))
        if op == "waiters":
            return sum(fake.waiters.values())
        if op == "expire_session":
            fake.leases.pop((args["address"], args["session"]), None)
            return None
        if op == "advance":
            offset[0] += args["seconds"]
            return None
        if op == "stalled":
            return fake.stalled.is_set()
        if op == "user_agents":
            return sorted(set(a for a in fake.user_agents if a))
        if op == "reply":  # a server that answers everything with this status and body
            server = Reply(args["status"], args.get("body", "").encode("utf-8"), args.get("headers", {}),
                           args.get("byte_interval", 0))
            replies[server.url] = server
            return server.url
        if op == "reply_requests":
            return list(replies[args["url"]].requests)
        if op == "silent":
            server = Silent()
            silents[server.url] = server
            return server.url
        if op == "flood":  # a 200 whose body never ends: `size` bytes, then nothing
            server = Flood(args["size"], args.get("length"))
            floods.append(server)
            return server.url
        if op == "silent_count":
            return len(silents[args["url"]].accepted)
        raise ValueError("unknown op: " + op)

    out = sys.stdout
    out.write(json.dumps({"url": fake.url}) + "\n")
    out.flush()
    try:
        for line in sys.stdin:
            if not line.strip():
                continue
            try:
                request = json.loads(line)
                with fake.wake:
                    value = command(request["op"], request)
                answer = {"ok": True, "value": value}
            except Exception as error:  # the test sees it and fails
                answer = {"ok": False, "error": "%s: %s" % (type(error).__name__, error)}
            out.write(json.dumps(answer) + "\n")
            out.flush()
    finally:
        fake.stop()
        for server in replies.values():
            server.http.shutdown()
            server.http.server_close()
        for server in floods:
            server.listener.close()
            for conn in server.held:
                conn.close()
        for server in silents.values():
            server.listener.close()
            for conn in server.accepted:
                conn.close()


if __name__ == "__main__":
    main()
