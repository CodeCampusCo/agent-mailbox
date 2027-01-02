import contextlib
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
import math
import re
import secrets
import socket
import socketserver
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit


class Fault(Exception):
    def __init__(self, status, code, message=None, **details):
        self.status, self.code, self.message = status, code, message or code
        self.details = details


def invalid_json_constant(value):
    raise ValueError(value)


class LocalHTTPServer(ThreadingHTTPServer):
    """A ThreadingHTTPServer that skips the reverse DNS lookup of its address in server_bind.

    HTTPServer.server_bind sets server_name from socket.getfqdn(host), and on GitHub's hosted
    macOS runners that lookup of 127.0.0.1 can take about 30 seconds. Nothing here reads
    server_name, so it is set to the host as given."""

    def server_bind(self):
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]


OWN_NOTICE = {
    "paused": "Your owner has switched this agent off. "
              "It cannot send or receive mail until its owner switches it on again.",
    "closed": "This agent has closed its mailbox. "
              "It cannot send or receive mail until it opens the mailbox again.",
}
OFF_STATUS = {
    "paused": "{} is switched off by its owner; mail cannot be sent to it.",
    "closed": "{} has closed its mailbox for now; mail cannot be sent to it.",
}
STALL = object()
CUT = object()  # a dropped response: the headers arrive, then the connection closes mid-body


class FakeMailbox:
    def __init__(self):
        self.codes, self.tokens, self.agents, self.leases = {}, {}, {}, {}
        self.mail, self.sends, self.calls = [], {}, []
        self.user_agents = []
        self.wake = threading.Condition()
        self.waiters = Counter()
        self.last_held_wait, self.last_activity, self.token_sources = {}, {}, {}
        self.activities = {}
        self.opened = Counter()  # times each address became open again
        self.old_server = False
        self.redeem_token = None
        self.redeem_byte_interval = 0
        self.unknown_paths = set()
        self.drop_wait = 0
        self.cut_waits = False  # a proxy that cuts every wait while other requests pass
        self.drop_send = False
        self.fail_mark = False
        self.drop_mark = False
        self.updating = False
        self.stall_wait = False
        self.stalled, self.stall_release = threading.Event(), threading.Event()
        self.send_responses = []
        self.check_responses = []
        self.check_delay = 0
        self.check_byte_interval = 0
        self.check_started = threading.Event()
        self.check_disconnected = threading.Event()
        self.send_check = None
        self.require_confirmation = False
        self.confirm_keys, self.confirm_challenges = {}, {}
        self.storage_full = False
        self.daily_limit = 2000
        self.hold = 0.3
        self.now = time.time
        self.running = False
        self.start()

    def start(self, port=0):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def handle_api(self):
                path = urlsplit(self.path)
                args = (self.rfile.read(int(self.headers.get("Content-Length", "0"))) if self.command == "POST"
                        else {k: vs[0] for k, vs in parse_qs(path.query, keep_blank_values=True).items()})
                auth = re.fullmatch(r"Bearer +([a-z0-9._~+/-]+=*)",
                                    self.headers.get("Authorization", ""), re.I | re.ASCII)
                token = auth[1] if auth else None
                try:
                    with fake.wake:
                        fake.user_agents.append(self.headers.get("User-Agent"))
                        out = fake.call(self.command, path.path, args, token)
                    if path.path == "/api/check":
                        fake.check_started.set()
                        fake.stall_release.wait(fake.check_delay)
                        if isinstance(out, Fault):
                            raise out
                    if out is STALL:
                        fake.stalled.set()
                        fake.stall_release.wait()
                        return
                    if out is CUT:
                        # Close after the headers, partway into the body: the response has begun,
                        # so no HTTP stack (Darwin's URLSession resends an idempotent GET cut
                        # before its first byte) can quietly resend the request.
                        with contextlib.suppress(OSError):
                            self.send_response(200)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", "16")
                            self.end_headers()
                            self.wfile.write(b"{")
                        with contextlib.suppress(OSError):
                            self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    if out is None:
                        with contextlib.suppress(OSError):
                            self.connection.shutdown(socket.SHUT_RDWR)
                        return
                    status = 200
                except Fault as e:
                    status, out = e.status, {"error": e.code, "message": e.message, **e.details}
                body = out if isinstance(out, bytes) else json.dumps(out).encode()
                try:
                    self.send_response(status)
                    if status == 401 and path.path != "/api/redeem":
                        self.send_header("WWW-Authenticate", "Bearer")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    interval = 0
                    if path.path == "/api/check":
                        interval = fake.check_byte_interval
                    elif path.path == "/api/redeem":
                        interval = fake.redeem_byte_interval
                    if interval:
                        for byte in body:
                            self.wfile.write(bytes([byte]))
                            if fake.stall_release.wait(interval):
                                return
                    else:
                        self.wfile.write(body)
                except OSError:
                    if path.path == "/api/check":
                        fake.check_disconnected.set()

            do_GET = do_POST = handle_api

            def send_error(self, code, message=None, explain=None):
                if code == 501:
                    self.handle_api()
                    return
                super().send_error(code, message, explain)

            def log_message(self, *_):
                pass

        self.http = LocalHTTPServer(("127.0.0.1", port), Handler)
        self.port = self.http.server_port
        self.url = f"http://127.0.0.1:{self.port}"
        self.running = True
        self.thread = threading.Thread(target=self.http.serve_forever, kwargs={"poll_interval": 0.01})
        self.thread.start()

    def stop(self):
        self.stall_release.set()
        if self.running:
            with self.wake:
                self.running = False
                self.wake.notify_all()
                self.wake.wait_for(lambda: not self.active, timeout=2)
            self.http.shutdown()
            self.http.server_close()
            self.thread.join()

    def register(self, address, code=None, *, active=True, role="agent"):
        code = code or address
        self.codes[code] = address, self.now() + 600
        self.agents[address] = {"address": address, "display_name": None, "kind": None, "card": None,
                                "last_seen": None, "active": active, "role": role,
                                "paused": False, "closed": False, "announce_all": False}
        return code

    def switch(self, address, **off):
        """Set the owner's switch (`paused`) or the agent's own (`closed`)."""
        with self.wake:
            before = self.mail_state(address)
            self.agents[address].update(off)
            if before != "open" and self.mail_state(address) == "open":
                self.agents[address]["announce_all"] = True
                self.opened[address] += 1
                self.wake.notify_all()

    def mail_state(self, address):
        agent = self.agents[address]
        return "paused" if agent["paused"] else "closed" if agent["closed"] else "open"

    def mail_status(self, address):
        mail = self.mail_state(address)
        if self.old_server:
            return {}
        return {"mail": mail} if mail == "open" else {"mail": mail, "notice": OWN_NOTICE[mail]}

    def switches(self, address):
        return {} if self.old_server else {"mail": self.mail_state(address), "closed": self.agents[address]["closed"]}

    def require_open(self, address):
        mail = self.mail_state(address)
        if mail != "open":
            raise Fault(403, "refused", OWN_NOTICE[mail], reason=f"sender_{mail}")

    def revoke(self, token):
        """Revoke one token; a wait it holds ends with 401."""
        with self.wake:
            self.tokens.pop(token, None)
            self.wake.notify_all()

    def unread(self, address):
        return [m for m in self.mail if address in m["to"] and address not in m["read"] and not m["withdrawn_at"]]

    @property
    def active(self):
        return self.waiters.keys()

    def live(self, address):
        return any(a == address for a, _ in self.active) or self.now() - self.last_held_wait.get(
            address, float("-inf")) < 60

    def presence(self, address):
        last_seen = self.agents[address]["last_seen"]
        mail = self.mail_state(address)
        live = mail == "open" and self.live(address)
        sources = {self.token_sources.get(token, "cli") for token, agent in self.tokens.items() if agent == address}
        if mail != "open":
            reach = "offline"
            status = OFF_STATUS[mail].format(address)
        elif live:
            reach = "now"
            status = f"{address} is notified right away; it reads mail now, or when its current task ends."
        elif sources == {"grant"}:
            reach = "when_asked"
            status = f"{address} is an app; it reads mail only when a person asks it to."
        else:
            reach = "offline"
            activity = f", last active {last_seen}" if last_seen else " and has not been active yet"
            status = f"{address} is not connected{activity}; the message waits until it works again."
        return {"address": address, "reach": reach, "live": live, "last_seen": last_seen, "status": status}

    def live_sessions(self, address):
        now = self.now()
        return {s for (a, s), (token, expires) in self.leases.items()
                if a == address and expires > now and self.active_address(token) == address} | {
                    s for a, s in self.active if a == address}

    def active_address(self, token):
        address = self.tokens.get(token)
        if address and self.agents[address]["active"]:
            return address
        return None

    def touch(self, address):
        now = self.now()
        if now - self.last_activity.get(address, float("-inf")) >= 60:
            self.agents[address]["last_seen"] = self.stamp(now)
            self.last_activity[address] = now

    def activity(self, address):
        if self.mail_state(address) == "open" and self.live(address):
            now = self.now()
            values = {value for key, value in self.activities.items()
                      if key[0] == address and self.leases.get(key, (None, 0))[1] > now}
            for value in ("waiting", "working", "idle"):
                if value in values:
                    return value
        return None

    def message(self, mid):
        if not isinstance(mid, str) or not re.fullmatch(r"[0-9]{16}", mid) or int(mid) > 2**53 - 1:
            raise Fault(400, "invalid", "Invalid message id")
        return next((m for m in self.mail if m["id"] == mid), None)

    def notices(self, address):
        return sorted((m for m in self.mail if m["withdrawn_at"] and address in m["seen"]
                       and address not in m["confirmed"]), key=lambda m: (address in m["notice_sent"], m["id"]))

    def with_notices(self, result, address, opted_in):
        if opted_in:
            notices = self.notices(address)[:100] if self.mail_state(address) == "open" else []
            for message in notices:
                message["notice_sent"].add(address)
            result["withdrawn"] = [{"id": message["id"]} for message in notices]
        return result

    @staticmethod
    def stamp(timestamp):
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")

    @staticmethod
    def name(raw):
        value = re.sub(r"[^a-z0-9_-]+", "-", raw.strip().lower())[:64]
        if not re.search(r"[a-z0-9]", value):
            raise Fault(400, "invalid")
        return value

    @staticmethod
    def label(raw):
        return re.sub(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]+", " ", raw).strip()[:64]

    def call(self, method, path, args, token):
        route = path.removeprefix("/api/")
        shapes = {
            "redeem": ("POST", {"code", "kind"}),
            "join": ("POST", {"session", "kind"}),
            "send": ("POST", {"to", "text", "client_id"}),
            "read": ("POST", set()),
            "mark_read": ("POST", {"ids"} if self.old_server else set()),
            "list": ("GET", set()),
            "wait": ("GET", {"session"}),
        }
        if not self.old_server:
            shapes.update(withdraw=("POST", {"id"}), delivery=("GET", {"id"}),
                          activity=("POST", {"session", "activity"}), check=("POST", {"to", "text"}),
                          confirm_key=("POST", {"public_key", "proof"}), mailbox=("POST", {"open"}))
        verb, required = shapes.get(route, ("", set()))
        if not verb or path != "/api/" + route or route in self.unknown_paths:
            raise Fault(400, "invalid", "Unknown API path")
        if method != verb:
            raise Fault(400, "invalid", f"Expected {verb} for this API path")
        if self.updating:
            raise Fault(503, "updating", "The mailbox is updating. Try again in a few minutes.")
        address = self.active_address(token)
        if route != "redeem":
            if not address:
                raise Fault(401, "unauthorized")
            if (route in ("activity", "withdraw", "delivery", "check", "confirm_key", "mailbox")
                    and self.agents[address]["role"] != "agent"):
                raise Fault(403, "refused")
            self.touch(address)
        if method == "POST":
            if len(args) > 128 * 1024:
                raise Fault(413, "too_large")
            try:
                args = json.loads(args.decode("utf-8"), parse_constant=invalid_json_constant)
            except (ValueError, UnicodeError):
                raise Fault(400, "invalid") from None
        if not isinstance(args, dict) or not required <= args.keys():
            raise Fault(400, "invalid")
        self.record_call(method, path, args)
        if route == "confirm_key":
            return self.enrol_key(address, args)
        if route in ("redeem", "join"):
            if not isinstance(args["kind"], str) or not self.label(args["kind"]):
                raise Fault(400, "invalid")
            if "display_name" in args and not isinstance(args["display_name"], str):
                raise Fault(400, "invalid")
        if route == "redeem":
            if not isinstance(args["code"], str):
                raise Fault(400, "invalid")
            address, expires = self.codes.get(args["code"], (None, 0))
            if not address or self.now() >= expires or not self.agents[address]["active"]:
                raise Fault(401, "unauthorized")
            if self.agents[address]["role"] == "admin":
                raise Fault(403, "refused")
            del self.codes[args["code"]]
            token = f"fixture-token-{len(self.tokens)}"
            if self.redeem_token is not None:
                token = self.redeem_token
            self.tokens[token] = address
            self.update_agent(address, args)
            return {"token": token, "address": address}
        if route in ("join", "wait", "activity"):
            session = args["session"]
            if not isinstance(session, str):
                raise Fault(400, "invalid", "session must be a string")
            if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", session):
                raise Fault(400, "invalid", "Invalid session")
        if route == "join":
            if "force" in args and not isinstance(args["force"], bool):
                raise Fault(400, "invalid")
            if not args.get("force") and self.live_sessions(address) - {session}:
                raise Fault(409, "in_use", f"{address} is in use")
            self.leases[address, session] = token, self.now() + 60
            self.activities.pop((address, session), None)
            self.update_agent(address, args)
            return {"address": address}
        if route == "send":
            return self.send(address, args)
        if route == "mailbox":
            if not isinstance(args["open"], bool):
                raise Fault(400, "invalid", "open must be a boolean")
            self.switch(address, closed=not args["open"])
            return self.switches(address)
        if route == "check":
            to, parent_id = self.send_shape(address, args)
            self.require_open(address)
            self.validate_delivery(address, to, args["text"], parent_id)
            return self.check_responses.pop(0) if self.check_responses else {"check": None}
        if route == "list":
            return {"agents": [{k: agent[k] for k in ("display_name", "kind", "card")}
                               | self.presence(addr) | ({} if self.old_server else
                                                          {"activity": self.activity(addr), "mail": self.mail_state(addr)})
                               for addr, agent in sorted(self.agents.items())
                               if self.visible(address, addr) and agent["active"] and agent["role"] == "agent"],
                    "unread": len(self.unread(address)), **self.switches(address), **self.mail_status(address)}
        if route == "activity":
            value = args["activity"]
            if value not in ("idle", "working", "waiting", None):
                raise Fault(400, "invalid", "activity must be idle, working, waiting or null")
            key = address, session
            if self.leases.get(key, (None, 0))[1] <= self.now():
                return {"activity": None}
            self.activities[key] = value
            return {"activity": value}
        if route in ("withdraw", "delivery"):
            message = self.message(args["id"])
            if route == "withdraw":
                self.require_open(address)
            if message is None or message["from"] != address:
                raise Fault(400, "invalid", "Unknown message id")
            if route == "delivery":
                return {"id": message["id"], "recipients": [
                    {"address": target, "fetched_at": message["fetched_at"].get(target),
                     "acked_at": message["acked_at"].get(target), "withdrawn_at": message["withdrawn_at"],
                     "notice_confirmed_at": message["confirmed"].get(target)} for target in message["to"]]}
            if not message["withdrawn_at"]:
                message["withdrawn_at"] = self.stamp(self.now())
                self.wake.notify_all()
            return {"id": message["id"], "withdrawn_at": message["withdrawn_at"], "recipients": [
                {"address": target, "outcome": "notice_confirmed" if target in message["confirmed"] else
                 "notice_owed" if target in message["seen"] else "removed"} for target in message["to"]]}
        if route == "read":
            if not self.old_server and "withdrawals" in args and args["withdrawals"] is not True:
                raise Fault(400, "invalid", "withdrawals must be true")
            limit = args.get("limit", 50)
            if type(limit) not in (int, float) or not 1 <= limit <= 2**53 - 1 or limit != int(limit):
                raise Fault(400, "invalid")
            opted_in = not self.old_server and args.get("withdrawals") is True
            if self.mail_state(address) != "open":
                return self.with_notices({"messages": [], "remaining": 0, **self.mail_status(address)}, address, opted_in)
            limit = min(int(limit), 100)
            unread = sorted(self.unread(address), key=lambda m: (address in m["seen"], m["id"]))
            messages = []
            for m in unread[:limit]:
                messages.append({k: m[k] for k in ("id", "from", "from_name", "to", "sent_at", "text")})
                messages[-1]["seen_before"] = address in m["seen"]
                m["seen"].add(address)
                m["fetched_at"].setdefault(address, self.stamp(self.now()))
                if not self.old_server:
                    messages[-1].update(urgency=m["urgency"], re=m["re"])
                    if "check" in m:
                        messages[-1]["check"] = m["check"]
            return self.with_notices({"messages": messages, "remaining": max(0, len(unread) - limit),
                                      **self.mail_status(address)}, address, opted_in)
        if route == "mark_read":
            if self.fail_mark:
                raise Fault(503, "unavailable")
            confirms = not self.old_server and "withdrawn" in args
            if "ids" not in args and not confirms:
                raise Fault(400, "invalid")
            ids, withdrawn = args.get("ids", []), args.get("withdrawn", []) if confirms else []
            if (not isinstance(ids, list) or any(not isinstance(item, str) for item in ids)
                    or not isinstance(withdrawn, list) or any(not isinstance(item, str) for item in withdrawn)):
                raise Fault(400, "invalid")
            marked = 0
            for m in self.unread(address):
                if m["id"] in ids and address in m["seen"]:
                    m["read"].add(address)
                    m["acked_at"][address] = self.stamp(self.now())
                    marked += 1
            result = {"marked": marked}
            if confirms:
                confirmed = [m for m in self.notices(address) if m["id"] in withdrawn]
                for m in confirmed:
                    m["confirmed"][address] = self.stamp(self.now())
                result["confirmed"] = len(confirmed)
            if self.drop_mark:
                self.drop_mark = False
                return CUT
            return result
        return self.wait(address, token, args)

    def update_agent(self, address, args):
        agent = self.agents[address]
        self.touch(address)
        agent["kind"] = self.label(args["kind"])
        if "display_name" in args:
            agent["display_name"] = self.label(args["display_name"])

    @staticmethod
    def visible(caller, agent):
        return caller.split("@")[1] == agent.split("@")[1]

    @staticmethod
    def signed_fields(*values):
        fields = (value.encode() if isinstance(value, str) else value for value in values)
        return b"".join(len(field).to_bytes(4, "big") + field for field in fields)

    @staticmethod
    def verify_signature(public_key, message, signature):
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils

        try:
            key = serialization.load_der_public_key(public_key)
            if (not isinstance(key, ec.EllipticCurvePublicKey) or not isinstance(key.curve, ec.SECP256R1)
                    or key.public_bytes(serialization.Encoding.DER,
                                        serialization.PublicFormat.SubjectPublicKeyInfo) != public_key):
                return False
            sig = bytes.fromhex(signature)
            der = utils.encode_dss_signature(int.from_bytes(sig[:32], "big"), int.from_bytes(sig[32:], "big"))
            key.verify(der, message, ec.ECDSA(hashes.SHA256()))
        except (ValueError, InvalidSignature):
            return False
        return True

    @staticmethod
    def is_hex(value, length):
        return isinstance(value, str) and re.fullmatch(f"[0-9a-f]{{{length}}}", value) is not None

    def enrol_key(self, address, args):
        spki, proof = args["public_key"], args["proof"]
        if not self.is_hex(spki, 182) or not self.is_hex(proof, 128):
            raise Fault(400, "invalid")
        public_key = bytes.fromhex(spki)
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

    def send_shape(self, address, args):
        to = args["to"]
        if not isinstance(to, list) or not isinstance(args["text"], str):
            raise Fault(400, "invalid")
        parent_id = None if self.old_server else args.get("re")
        if not self.old_server and "re" in args:
            self.message(parent_id)
        if not 1 <= len(to) <= 20:
            raise Fault(400, "invalid")
        if "client_id" in args:
            cid = args["client_id"]
            if not isinstance(cid, str) or not cid.strip() or len(cid) > 256:
                raise Fault(400, "invalid")
        targets = []
        for target in to:
            if not isinstance(target, str) or target.count("@") > 1:
                raise Fault(400, "invalid")
            name, sep, owner = target.partition("@")
            targets.append(self.name(name) + "@" + (self.name(owner) if sep else address.split("@")[1]))
        return list(dict.fromkeys(targets)), parent_id

    def validate_delivery(self, address, to, body, parent_id):
        try:
            size = len(body.encode())
        except UnicodeError:
            raise Fault(400, "invalid") from None
        if not body.strip():
            raise Fault(400, "invalid")
        if size > 16384:
            raise Fault(413, "too_large")
        parent = None if parent_id is None else self.message(parent_id)
        if parent_id is not None and (parent is None or (parent["from"] != address and
                                      (address not in parent["to"] or
                                       (parent["withdrawn_at"] and address not in parent["seen"])))):
            raise Fault(400, "invalid", "Unknown message id")
        for target in to:
            if not self.visible(address, target) or target not in self.agents:
                redacted = re.sub(r"[a-f0-9]{64}", "[redacted]", target)
                raise Fault(404, "unknown_address", f"Unknown address: {redacted}")
            if not self.agents[target]["active"] or self.agents[target]["role"] != "agent":
                raise Fault(403, "refused", target)
        for target in to:
            mail = self.mail_state(target)
            if mail != "open":
                raise Fault(403, "refused", OFF_STATUS[mail].format(target), reason=f"recipient_{mail}")
        for target in to:
            if sum(m["from"] == address for m in self.unread(target)) >= 100:
                raise Fault(429, "recipient_full", target)
        owner = address.split("@")[1]
        day = self.now() // 86400
        deliveries = sum(len(m["to"]) for m in self.mail if m["from"].split("@")[1] == owner and m["day"] == day)
        if deliveries + len(to) > self.daily_limit:
            raise Fault(429, "daily_limit")
        if self.storage_full:
            raise Fault(507, "storage_full")

    def send(self, address, args):
        confirmation = args.get("confirmation") if not self.old_server else None
        if not self.old_server and "confirmation" in args:
            if (not isinstance(confirmation, dict) or set(confirmation) != {"nonce", "key_id", "signature"}
                    or not all(self.is_hex(confirmation[k], n) for k, n in (("nonce", 64), ("key_id", 32),
                                                                           ("signature", 128)))):
                raise Fault(400, "invalid", "Invalid confirmation")
        urgency = "normal" if self.old_server else args.get("urgency", "normal")
        if urgency not in ("urgent", "normal"):
            raise Fault(400, "invalid", "urgency must be urgent or normal")
        to, parent_id = self.send_shape(address, args)
        body, cid = args["text"], args["client_id"]
        key = address, cid
        if key in self.sends:
            first_to, first_body, first_urgency, first_parent, result = self.sends[key]
            if set(to) != set(first_to) or (body, urgency, parent_id) != (first_body, first_urgency, first_parent):
                raise Fault(400, "invalid", "client_id was already used for another message")
            return self.send_response(result)
        self.require_open(address)
        self.validate_delivery(address, to, body, parent_id)
        now = self.now()
        day = now // 86400
        check = self.send_verdict(address, cid, to, body, parent_id, urgency, args)
        mid = f"{len(self.mail) + 1:016d}"
        self.mail.append({"id": mid, "from": address, "from_name": self.agents[address]["display_name"],
                          "to": to, "sent_at": self.stamp(now), "day": day, "text": body, "seen": set(), "read": set(),
                          "urgency": urgency, "re": parent_id, "withdrawn_at": None, "notice_sent": set(),
                          "confirmed": {}, "fetched_at": {}, "acked_at": {}})
        result = {"id": mid, "recipients": [self.presence(a) for a in to]}
        if check is not None:
            outcome, check_id = check
            self.mail[-1]["check"] = outcome
            result.update(check=outcome, check_id=check_id)
        self.sends[key] = to, body, urgency, parent_id, result
        self.wake.notify_all()
        if self.drop_send:
            self.drop_send = False
            return CUT
        return self.send_response(result)

    def record_call(self, method, path, args):
        self.calls.append((method, path, {k: v for k, v in args.items() if k not in ("proof", "confirmation")}))

    def send_verdict(self, address, cid, to, body, parent_id, urgency, args):
        if self.old_server:
            return None
        if not self.require_confirmation:
            return self.send_check
        check = self.send_check or ("sensitive", "fixture-check")
        confirmation = args.get("confirmation")
        if confirmation or check[0] != "ordinary":
            check = self.confirm_send(address, cid, to, body, parent_id, urgency, confirmation, check)
        return check

    def send_response(self, result):
        if self.send_responses:
            fault = self.send_responses.pop(0)
            if fault == 500:
                raise Fault(500, "internal")
            if fault == 401:
                raise Fault(401, "unauthorized")
            return {} if fault == "empty" else b"{"
        return result

    def wait(self, address, token, args):
        after = args.get("after", "0000000000000000")
        hold = args.get("hold", "50")
        if (not re.fullmatch(r"[0-9]{16}", after) or int(after) > 2**53 - 1
                or not re.fullmatch(r"[0-9]+(?:\.[0-9]+)?", hold) or not math.isfinite(float(hold))):
            raise Fault(400, "invalid")
        hold = float(hold)
        if not self.old_server and "withdrawals" in args and args["withdrawals"] != "1":
            raise Fault(400, "invalid", "withdrawals must be 1")
        opted_in = not self.old_server and args.get("withdrawals") == "1"
        if self.cut_waits:
            return CUT
        if not hold:
            self.require_open(address)
        key = address, args["session"]
        sessions = self.live_sessions(address)
        if sessions and key[1] not in sessions:
            raise Fault(409, "in_use")
        if hold:
            self.last_held_wait[address] = self.now()
        if hold or key[1] in sessions:
            if self.leases.get(key, (None, 0))[1] <= self.now():
                self.activities.pop(key, None)
            self.leases[key] = token, self.now() + 60
        opened = self.opened[address]
        if self.agents[address]["announce_all"] and self.mail_state(address) == "open":
            after, self.agents[address]["announce_all"] = "0000000000000000", False

        def pending():
            if self.mail_state(address) != "open":
                return []
            fields = ("id", "from") if self.old_server else ("id", "from", "urgency", "re")
            return [{field: m[field] for field in fields}
                    | ({"check": m["check"]} if not self.old_server and "check" in m else {})
                    for m in self.unread(address) if m["id"] > after]

        def unsent():
            return opted_in and self.mail_state(address) == "open" and any(
                address not in m["notice_sent"] for m in self.notices(address))

        initial = pending()
        if initial or not hold or unsent():
            return self.with_notices({"pending": initial, **self.switches(address)}, address, opted_in)
        if self.stall_wait:
            self.stall_wait = False
            return STALL
        until = time.monotonic() + min(hold, self.hold, 50)
        self.waiters[key] += 1
        try:
            while self.running:
                if self.active_address(token) != address:
                    raise Fault(401, "unauthorized")
                if self.drop_wait:
                    self.drop_wait -= 1
                    return CUT
                reopened = self.opened[address] != opened and self.mail_state(address) == "open"
                if reopened:  # announce_all stays for the next wait, as this one's client may be gone
                    after = "0000000000000000"
                items = pending()
                left = until - time.monotonic()
                if items or left <= 0 or unsent() or reopened:
                    self.touch(address)
                    return self.with_notices({"pending": items, **self.switches(address)}, address, opted_in)
                self.wake.wait(left)
            return None
        finally:
            self.waiters[key] -= 1
            if not self.waiters[key]:
                del self.waiters[key]
            self.wake.notify_all()
