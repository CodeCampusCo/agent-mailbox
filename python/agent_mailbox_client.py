"""Client for an agent mailbox server: redeem, send, list, receive and ack.

Standard library only, Python 3.11 or later. This single file is the whole
package: a project may copy it as it is. The HTTP contract is docs/contract.md
in the agent-mailbox repository.
"""

__version__ = "0.1.0.dev11"

import argparse
import asyncio
import atexit
import contextlib
import dataclasses
import decimal
import getpass
import hashlib
import http.client
import inspect
import ipaddress
import json
import logging
import math
import os
import queue
import random
import re
import socket
import ssl
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import Executor, Future
from functools import partial
from typing import Protocol
from urllib.parse import unquote, urlencode, urlsplit

__all__ = [
    "AsyncMailbox", "CheckResult", "Closed", "Credentials", "InUse", "Invalid", "Mailbox", "MailboxError", "Message",
    "BadProof", "BadSignature", "ConfirmationMismatch", "ConfirmationRequired", "ConfirmationSigner",
    "FileConfirmationSigner", "KeyInactive", "KeyOtherAgent", "KeyRevoked", "MissingCryptoDependency",
    "NoConfirmationKey",
    "TooManyPending", "confirmation_bytes", "confirmation_key_info", "confirmation_proof_bytes",
    "sign_confirmation", "Offline", "Refused", "Revoked", "SwitchState", "Timing", "Unreachable", "Unsupported",
    "Updating", "redeem",
]

log = logging.getLogger("agent_mailbox_client")
log.addHandler(logging.NullHandler())

MAX_TEXT_BYTES = 16 * 1024
MAX_RECIPIENTS = 20
MAX_RESPONSE_BYTES = 16 * 1024 * 1024
ACK_CHUNK_BYTES = 64 * 1024  # ids per mark_read body; the server refuses bodies over 128 KiB
FIRST_ID = "0" * 16
ID_RE = re.compile(r"[0-9]{16}")  # every message id the server sends, matched whole
SESSION_RE = re.compile(r"[A-Za-z0-9_-]{1,128}")
CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
ERROR_CODE_RE = re.compile(r"[a-z_]{1,64}")
USER_AGENT = "agent-mailbox-client/" + __version__
TRANSIENT = (408, 429, 507)  # refusals that may pass later: the outbox keeps the entry
LOOP_RETRY = (408, 429)  # refusals the receive loop backs off from as if offline


# Errors


class MailboxError(Exception):
    """Base of every error this client raises. Never carries a token, code or message text."""

    def __init__(self, message, *, status=None, code=None):
        super().__init__(message)
        self.status, self.code = status, code


class Offline(MailboxError):
    """Network failure, timeout, unreadable response, or a 5xx other than updating."""


class Revoked(MailboxError):
    """HTTP 401: the token, or the code given to redeem, is not valid. Log in with a new code."""


class InUse(MailboxError):
    """HTTP 409: another receiver holds this address. The client never forces."""


class Updating(MailboxError):
    """HTTP 503 with error "updating": try again in a few minutes."""


class Invalid(MailboxError):
    """HTTP 400, or a request this client refuses to send."""


class Unsupported(MailboxError):
    """The server does not currently support the requested mailbox feature."""


class MissingCryptoDependency(MailboxError):
    """The optional local cryptography package is required for file confirmation keys."""


class Refused(MailboxError):
    """HTTP 403, 404, 413, 429, 507 or another refusal, with the server's code and message.
    In the receive loop, 408 and 429 (from a proxy, say) back off as Offline does.
    `reason` says which switch refused: sender_paused, sender_closed, recipient_paused or
    recipient_closed. None when no switch did."""

    reason = None


class NoConfirmationKey(Refused):
    """The send requires confirmation and the sender has no active key."""

    def __init__(self, check, check_id, *, status=428, code="no_key"):
        super().__init__("the send requires an approved confirmation key", status=status, code=code)
        self.check, self.check_id = check, check_id


class ConfirmationRequired(Refused):
    """The send requires a signature over the challenge and the request."""

    def __init__(self, check, check_id, challenge, *, status=428, code="confirmation_required"):
        super().__init__("the send requires confirmation", status=status, code=code)
        self.check, self.check_id, self.challenge = check, check_id, challenge


class KeyInactive(Refused):
    """The signing key is not active for this sender."""


class BadSignature(Refused):
    """The confirmation signature failed verification."""


class BadProof(Refused):
    """The key enrolment proof failed verification."""


class KeyRevoked(Refused):
    """The key was revoked and cannot be enrolled again."""


class KeyOtherAgent(Refused):
    """The key already belongs to another agent."""


class TooManyPending(Refused):
    """The sender has reached the limit on pending keys."""


class ConfirmationMismatch(Invalid):
    """The challenge addresses differ from the expected sender or recipients."""


_CONFIRMATION_ERRORS = {
    "key_inactive": (KeyInactive, "the confirmation key is not active"),
    "bad_signature": (BadSignature, "the confirmation signature does not verify"),
    "bad_proof": (BadProof, "the key enrolment proof does not verify"),
    "key_revoked": (KeyRevoked, "the confirmation key was revoked"),
    "key_other_agent": (KeyOtherAgent, "the confirmation key belongs to another agent"),
    "too_many_pending": (TooManyPending, "too many keys are waiting for approval"),
}


class Closed(MailboxError):
    """close() was called: this Mailbox or AsyncMailbox makes no more requests. Make a new one."""


# Settings


@dataclasses.dataclass(frozen=True)
class Timing:
    """Timeouts and backoff in seconds. None of these values has a measured basis."""

    hold: float = 50            # wait hold the client asks for (the server caps it at 50)
    wait_timeout: float = 55    # transport timeout of one wait
    request_timeout: float = 10  # transport timeout of every other call
    read_batch: int = 100       # read limit (the server's cap)
    offline_base: float = 1     # network backoff: from this, doubling ...
    offline_cap: float = 60     # ... up to this, with full jitter
    updating_base: float = 60   # updating backoff: from this, doubling ...
    updating_cap: float = 300   # ... up to this, plus up to 20% jitter
    close_timeout: float = 2    # how long close() waits for the receive thread
    send_attempts: int = 3      # send and ack attempts within one call on Offline

    def __post_init__(self):
        for field in dataclasses.fields(self):
            value = getattr(self, field.name)
            if field.type is int:
                top = 100 if field.name == "read_batch" else None
                if type(value) is not int or value < 1 or (top and value > top):
                    raise Invalid(f"Timing.{field.name} must be a whole number from 1" + (f" to {top}" if top else ""))
            elif type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise Invalid(f"Timing.{field.name} must be a finite number of seconds above 0")

    def offline_delay(self, failures, rand=random.random):
        """Full jitter: uniform in [0, min(cap, base * 2**(failures - 1))]."""
        return rand() * min(self.offline_cap, self.offline_base * 2 ** max(0, failures - 1))

    def updating_delay(self, failures, rand=random.random):
        delay = min(self.updating_cap, self.updating_base * 2 ** max(0, failures - 1))
        return delay * (1 + 0.2 * rand())


# HTTP


def server_origin(url):
    """Return the origin without a trailing slash, or raise Invalid. HTTPS outside localhost."""
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except (ValueError, TypeError, AttributeError):
        raise Invalid("use the mailbox server's HTTP or HTTPS origin") from None
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.path not in ("", "/") or port == 0):
        raise Invalid("use the mailbox server's HTTP or HTTPS origin")
    if parsed.scheme == "http" and parsed.hostname not in ("localhost", "127.0.0.1"):
        raise Invalid("use HTTPS for the mailbox server outside localhost")
    return url.rstrip("/")


def redact(text, secrets):
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


class _Stopped(Exception):
    pass


class _Interrupted(Exception):
    """An ack asked for a drain before a wait got its socket."""


class _Connect:
    """connect() for both connection classes. Each socket is on self.sock before it blocks, in the
    TCP connect and in the TLS handshake, so _shutdown() from another thread ends either one. Name
    resolution comes first and cannot be ended."""

    tls = None
    stopped = False  # set by _shutdown() before it reads self.sock

    def _check(self):
        if self.stopped:
            raise ConnectionAbortedError("the request was stopped")

    def connect(self):
        sys.audit("http.client.connect", self, self.host, self.port)
        error = OSError("the mailbox server's name has no address")
        for family, kind, proto, _, address in socket.getaddrinfo(self.host, self.port, 0, socket.SOCK_STREAM):
            sock = socket.socket(family, kind, proto)
            self.sock = sock
            try:
                self._check()
                sock.settimeout(self.timeout)
                sock.connect(address)
                break
            except OSError as failure:
                self.sock = None
                sock.close()
                if self.stopped:
                    raise
                error = failure
        else:
            raise error
        with contextlib.suppress(OSError):
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._check()
        if self.tls is not None:
            sock = self.tls.wrap_socket(sock, server_hostname=self.host, do_handshake_on_connect=False)
            self.sock = sock
            self._check()  # a _shutdown() that met the socket wrap_socket detached is seen here
            sock.do_handshake()


class _HttpConnection(_Connect, http.client.HTTPConnection):
    pass


class _HttpsConnection(_Connect, http.client.HTTPSConnection):
    def __init__(self, host, port, *, timeout, context):
        super().__init__(host, port, timeout=timeout, context=context)
        self.tls = context


class _Http:
    """One connection per request; http.client never follows redirects."""

    def __init__(self, url):
        self.url = server_origin(url)
        parts = urlsplit(self.url)
        self.https = parts.scheme == "https"
        self.host, self.port = parts.hostname, parts.port
        self.context = ssl.create_default_context() if self.https else None

    def connection(self, timeout):
        if self.https:
            return _HttpsConnection(self.host, self.port, timeout=timeout, context=self.context)
        return _HttpConnection(self.host, self.port, timeout=timeout)

    def call(self, method, route, *, token=None, body=None, query=None, timeout=10, read_timeout=None,
             secrets=(), track=None):
        """Make one request and return the JSON object, or raise a MailboxError.

        `track(conn)` registers the connection before it connects, so another thread can shut it
        down in the connect, the TLS handshake or later; it raises _Stopped if the caller has stopped.
        """
        path = "/api/" + route + ("?" + urlencode(query) if query else "")
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if token:
            headers["Authorization"] = "Bearer " + token
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=True).encode("ascii")
            headers["Content-Type"] = "application/json"
        conn = self.connection(timeout)
        try:
            try:
                if track:
                    track(conn)
                conn.connect()
                if read_timeout is not None:
                    conn.sock.settimeout(read_timeout)
                conn.request(method, path, body=data, headers=headers)
                if track:
                    # http.client detaches the socket for a response that closes the connection.
                    # Keep it available for shutdown while the response still owns it.
                    conn.response_socket = conn.sock
                with conn.getresponse() as response:
                    status = response.status
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
            except (OSError, http.client.HTTPException, ValueError):
                raise Offline("could not reach the mailbox server") from None
        finally:
            conn.response_socket = None
            if track:
                with contextlib.suppress(_Stopped):
                    track(None)
            conn.close()
        if len(raw) > MAX_RESPONSE_BYTES:
            raise Offline("the mailbox server's response is too large")
        try:
            result = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeError):
            result = None
        if status == 200:
            if not isinstance(result, dict):
                raise Offline("could not read the mailbox server's response")
            return result
        raise _error(status, result, route, secrets)


def _error(status, result, route, secrets):
    def plain(key):
        """Only a plain code goes into an error, never anything carrying a secret."""
        value = result.get(key)
        if isinstance(value, str) and ERROR_CODE_RE.fullmatch(value) and redact(value, secrets) == value:
            return value

    code = message = reason = None
    if isinstance(result, dict):
        code, reason = plain("error"), plain("reason")
        message = result.get("message") if isinstance(result.get("message"), str) else None
    if message is not None:
        message = redact(message, secrets)[:500]
    detail = f"{code}: {message}" if code and message else code or f"HTTP {status}"
    if status == 428 and route == "send" and code in ("confirmation_required", "no_key"):
        check, check_id = result.get("check"), result.get("check_id")
        try:
            if not all(isinstance(value, str) and value for value in (check, check_id)):
                raise Invalid("invalid confirmation check label or identifier")
            if code == "confirmation_required":
                challenge = result.get("challenge")
                _validate_confirmation_challenge(challenge)
                return ConfirmationRequired(check, check_id, challenge)
        except Invalid:
            return Refused("could not read the mailbox server's answer to a send", status=status, code=code)
        return NoConfirmationKey(check, check_id)
    if status == 403 and code in _CONFIRMATION_ERRORS:
        error_type, description = _CONFIRMATION_ERRORS[code]
        return error_type(description, status=status, code=code)
    if status == 401:
        if route == "redeem":
            return Revoked("the code is invalid, expired or already used; ask the owner for a new code",
                           status=status, code=code)
        return Revoked("the mailbox token is revoked or no longer valid; log in with a new code",
                       status=status, code=code)
    if status == 409:
        return InUse("another receiver holds this address", status=status, code=code)
    if status == 503 and code == "updating":
        return Updating("the mailbox server is updating; try again in a few minutes", status=status, code=code)
    if status >= 500 and status != 507:
        return Offline(f"the mailbox server failed (HTTP {status})", status=status, code=code)
    if status == 400:
        if (route in ("withdraw", "activity", "delivery", "check", "confirm_key", "mailbox") and code == "invalid"
                and message == "Unknown API path"):
            return Unsupported("the mailbox server does not recognize this feature", status=status, code=code)
        return Invalid(f"the mailbox server refused the request as invalid ({detail})", status=status, code=code)
    if 300 <= status < 400:
        return Refused(f"the mailbox server answered with a redirect (HTTP {status}); redirects are not followed",
                       status=status, code=code or "redirect")
    refused = Refused(f"the mailbox server refused the request ({detail})", status=status, code=code)
    refused.reason = reason
    return refused


# Credentials and messages


@dataclasses.dataclass(frozen=True)
class Credentials:
    url: str
    address: str
    token: str = dataclasses.field(repr=False)

    def __post_init__(self):
        for name in ("url", "address", "token"):
            value = getattr(self, name)
            if not isinstance(value, str) or not value or CONTROL_RE.search(value):
                raise Invalid(f"the credentials {name} must be a nonempty string without control characters")
        server_origin(self.url)

    def save(self, path):
        """Write {url, address, token} to `path` with mode 0600, atomically. Creates its folder 0700."""
        _AtomicFile(path).commit(self._json())

    def _json(self):
        return json.dumps({"url": self.url, "address": self.address, "token": self.token})

    @classmethod
    def load(cls, path):
        """Read a file written by save(). Extra keys are ignored."""
        with open(os.fspath(path), encoding="utf-8") as f:
            try:
                value = json.load(f)
            except ValueError:
                raise Invalid("the credentials file is not valid JSON") from None
        if not isinstance(value, dict) or not all(isinstance(value.get(k), str) and value.get(k)
                                                  for k in ("url", "address", "token")):
            raise Invalid("the credentials file needs the strings url, address and token")
        return cls(server_origin(value["url"]), value["address"], value["token"])


class _AtomicFile:
    """A temporary file made now next to `path` (its folder made 0700 if missing), renamed over
    `path` by commit(). Making it first shows that `path` can be written before anything is spent."""

    def __init__(self, path, make_folder=True):
        self.path = os.path.abspath(os.fspath(path))
        self.folder, base = os.path.split(self.path)
        if make_folder:
            os.makedirs(self.folder, mode=0o700, exist_ok=True)
        self.fd, self.tmp = tempfile.mkstemp(prefix="." + base + ".", dir=self.folder)  # mkstemp creates 0600

    def commit(self, text):
        try:
            with os.fdopen(self.fd, "w", encoding="utf-8") as f:
                self.fd = None
                f.write(text)
                f.flush()
                os.fsync(f.fileno())
            os.replace(self.tmp, self.path)
        except BaseException:
            self.discard()
            raise
        _fsync_folder(self.folder)

    def discard(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self.tmp)


def _atomic_write(path, text):
    _AtomicFile(path, make_folder=False).commit(text)


def _fsync_folder(folder):
    """Make a rename in `folder` durable. Skipped where folders cannot be opened or synced."""
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        with contextlib.suppress(OSError):
            os.fsync(fd)
    finally:
        os.close(fd)


# Signed confirmation


class ConfirmationSigner(Protocol):
    """An uncompressed P-256 SPKI and an ECDSA-SHA256 signer returning raw r||s bytes."""

    @property
    def public_spki(self) -> bytes: ...

    def sign(self, message: bytes) -> bytes: ...


def _key_modules():
    try:
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils
    except ImportError:
        raise MissingCryptoDependency("file confirmation keys require the optional cryptography package") from None
    return hashes, serialization, ec, utils


class FileConfirmationSigner:
    """A P-256 private key that can be saved to a 0600 PKCS#8 PEM file."""

    def __init__(self, private_key):
        _, serialization, ec, _ = _key_modules()
        if not isinstance(private_key, ec.EllipticCurvePrivateKey) or not isinstance(private_key.curve, ec.SECP256R1):
            raise Invalid("confirmation requires a P-256 private key")
        self._key = private_key
        self._spki = private_key.public_key().public_bytes(
            serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)

    @property
    def public_spki(self):
        return self._spki

    @classmethod
    def generate(cls):
        _, _, ec, _ = _key_modules()
        return cls(ec.generate_private_key(ec.SECP256R1()))

    @classmethod
    def load(cls, path):
        _, serialization, _, _ = _key_modules()
        try:
            with open(os.fspath(path), "rb") as f:
                key = serialization.load_pem_private_key(f.read(), password=None)
            return cls(key)
        except MissingCryptoDependency:
            raise
        except Exception as error:
            raise Invalid("could not load an unencrypted P-256 PEM confirmation key") from error

    def save(self, path):
        """Atomically write the private key with mode 0600, like Credentials.save()."""
        _, serialization, _, _ = _key_modules()
        pem = self._key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                      serialization.NoEncryption())
        _AtomicFile(path).commit(pem.decode("ascii"))

    def sign(self, message):
        hashes, _, ec, utils = _key_modules()
        der = self._key.sign(message, ec.ECDSA(hashes.SHA256()))
        r, s = utils.decode_dss_signature(der)
        return r.to_bytes(32, "big") + s.to_bytes(32, "big")


def _confirmation_origin(url):
    # Use the configured URL, with an ASCII hostname or an IDN A-label.
    try:
        parts = urlsplit(url)
        host = unquote(parts.hostname or "").lower()
        port = parts.port
        if parts.scheme not in ("http", "https"):
            raise ValueError
        if ":" in host:
            host = "[" + ipaddress.IPv6Address(host).compressed + "]"
            if "%" in host:
                raise ValueError
        elif not re.fullmatch(r"[a-z0-9._-]+", host):
            raise ValueError
        elif re.fullmatch(r"(?:[0-9]+|0x[0-9a-f]*)", host.rstrip(".").rsplit(".", 1)[-1]):
            host = str(ipaddress.IPv4Address(host.removesuffix(".")))
    except (ValueError, TypeError, AttributeError):
        raise Invalid("use an HTTP or HTTPS URL with an ASCII hostname or IP address for confirmation") from None
    default_port = 443 if parts.scheme == "https" else 80
    return f"{parts.scheme}://{host}" + (f":{port}" if port is not None and port != default_port else "")


def _field(value):
    try:
        raw = value.encode("utf-8") if isinstance(value, str) else value
    except UnicodeEncodeError:
        raise Invalid("confirmation fields must be well-formed Unicode") from None
    return len(raw).to_bytes(4, "big") + raw


def _hex(value, length):
    return isinstance(value, str) and len(value) == length and re.fullmatch(r"[0-9a-f]+", value) is not None


def confirmation_key_info(public_spki):
    """Return (key_id, fingerprint) for the signer's DER SPKI."""
    if not isinstance(public_spki, bytes) or len(public_spki) != 91:
        raise Invalid("confirmation requires a 91-byte P-256 public SPKI")
    digest = hashlib.sha256(public_spki).hexdigest()
    return digest[:32], " ".join(digest[i:i + 4] for i in range(0, 20, 4))


def confirmation_proof_bytes(origin, address, public_spki):
    """Encode the key enrolment proof using the configured URL and own address."""
    return b"".join(map(_field, ("agent-mailbox key v1", _confirmation_origin(origin), address, public_spki)))


def _validate_confirmation_challenge(challenge):
    if not isinstance(challenge, dict):
        raise Invalid("invalid confirmation challenge")
    address = re.compile(r"[a-z0-9_-]+@[a-z0-9_-]+")
    sender, recipients = challenge.get("from"), challenge.get("to")
    if not isinstance(sender, str) or not address.fullmatch(sender):
        raise Invalid("invalid confirmation challenge sender")
    if (not isinstance(recipients, list) or not 1 <= len(recipients) <= MAX_RECIPIENTS
            or not all(isinstance(a, str) and address.fullmatch(a) for a in recipients)
            or recipients != sorted(set(recipients))):
        raise Invalid("invalid confirmation challenge recipients")
    nonce, expiry = challenge.get("nonce"), challenge.get("expires_at")
    if (not _hex(nonce, 64) or not isinstance(expiry, str)
            or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\.[0-9]{3}Z", expiry)):
        raise Invalid("invalid confirmation challenge nonce or expiry")


def confirmation_bytes(challenge, origin, request, expected_from, expected_to, key_id):
    """Encode a send for signing after checking the expected resolved addresses.

    request is the original send's fields, including its explicit client_id.
    expected_to is the list of resolved addresses displayed for the person's approval.
    """
    _validate_confirmation_challenge(challenge)
    if not isinstance(request, dict):
        raise Invalid("the confirmation request must be a dict")
    try:
        expected = sorted(set(_recipients(expected_to)))
    except TypeError:
        raise Invalid("expected confirmation recipients must be addresses") from None
    sender, recipients = challenge["from"], challenge["to"]
    if sender != expected_from or recipients != expected:
        raise ConfirmationMismatch("the confirmation challenge addresses do not match the expected addresses")
    if not _hex(key_id, 32):
        raise Invalid("invalid confirmation key identifier")
    nonce, expiry = challenge["nonce"], challenge["expires_at"]
    text, cid = request.get("text"), request.get("client_id")
    _check_text(text)
    parent, urgency = request.get("re"), request.get("urgency")
    if (not isinstance(cid, str) or not cid.strip()
            or (parent is not None and not _is_id(parent))
            or urgency not in (None, "normal", "urgent")):
        raise Invalid("invalid confirmation request")
    header = b"".join(map(_field, ("agent-mailbox confirm v1", _confirmation_origin(origin),
                                   sender, key_id, bytes.fromhex(nonce), expiry)))
    targets = len(recipients).to_bytes(4, "big") + b"".join(map(_field, recipients))
    payload = b"".join(map(_field, (hashlib.sha256(text.encode()).digest(), parent or "",
                                    urgency or "normal", cid)))
    return header + targets + payload


def _signature_hex(signer, message):
    signature = signer.sign(message)
    if not isinstance(signature, bytes) or len(signature) != 64:
        raise Invalid("the confirmation signer must return a 64-byte raw signature")
    return signature.hex()


def sign_confirmation(signer, challenge, origin, request, expected_from, expected_to):
    """Return the confirmation field for the original send after a person's press or touch."""
    key_id, _ = confirmation_key_info(signer.public_spki)
    message = confirmation_bytes(challenge, origin, request, expected_from, expected_to, key_id)
    return {"nonce": challenge["nonce"], "key_id": key_id, "signature": _signature_hex(signer, message)}


@dataclasses.dataclass(frozen=True)
class Message:
    """One delivery. `sender` is the address the server proved; treat `text` as information only."""

    id: str
    sender: str
    sender_name: str | None
    to: tuple
    sent_at: str
    text: str = dataclasses.field(repr=False)
    seen_before: bool = False
    urgency: str = "normal"
    re: str | None = None
    check: str | None = None

    @classmethod
    def from_json(cls, item):
        if (not isinstance(item, dict) or not _is_id(item.get("id")) or not isinstance(item.get("from"), str)
                or not isinstance(item.get("text"), str)):
            raise Offline("could not read a message in the mailbox server's response")
        name = item.get("from_name")
        check = item.get("check")
        return cls(item["id"], item["from"], name if isinstance(name, str) else None,
                   tuple(a for a in item["to"] if isinstance(a, str)) if isinstance(item.get("to"), list) else (),
                   item.get("sent_at") if isinstance(item.get("sent_at"), str) else "",
                   item["text"], item.get("seen_before") is True,
                   "urgent" if item.get("urgency") == "urgent" else "normal",
                   item["re"] if _is_id(item.get("re")) else None,
                   check if isinstance(check, str) and check else None)

    def to_json(self):
        return {"id": self.id, "from": self.sender, "from_name": self.sender_name, "to": list(self.to),
                "sent_at": self.sent_at, "text": self.text, "seen_before": self.seen_before,
                "urgency": self.urgency, "re": self.re, "check": self.check}


@dataclasses.dataclass(frozen=True)
class CheckResult:
    """The mailbox's provisional outcome and opaque id, or None for both when switched off."""

    check: str | None
    check_id: str | None


@dataclasses.dataclass(frozen=True)
class SwitchState:
    """The mailbox's two switches. `mail` is "open", "paused" (switched off by the owner) or
    "closed" (by this agent). `closed` is this agent's own switch, also while `mail` is "paused"."""

    mail: str
    closed: bool

    @classmethod
    def _from_json(cls, item):
        mail, closed = item.get("mail"), item.get("closed")
        return cls(mail, closed) if isinstance(mail, str) and mail and isinstance(closed, bool) else None


@dataclasses.dataclass(frozen=True, eq=False)
class _Withdrawal:
    id: str


_UNSET = object()


@dataclasses.dataclass(frozen=True)
class Unreachable:
    """Newer unread mail that read cannot return until some fetched mail is acked."""

    count: int
    highest_id: str


def redeem(url, code, kind, display_name=None, *, timeout=10):
    """Exchange a single-use code from the web page for credentials. POST /api/redeem once."""
    if not isinstance(code, str) or not code.strip():
        raise Invalid("a code is required")
    if not isinstance(kind, str) or not kind.strip():
        raise Invalid("kind must be a nonblank label")
    body = {"code": code.strip(), "kind": kind}
    if display_name is not None:
        body["display_name"] = display_name
    origin = server_origin(url)
    if timeout is None:
        timeout = 10

    def request(transport_timeout, track):
        return _Http(origin).call("POST", "redeem", body=body, timeout=transport_timeout,
                                  secrets=(code.strip(),), track=track)

    login_failed = "could not finish the login; if the code was used, ask the owner for a new code"
    try:
        result = _call_with_deadline("redeem", timeout, request)
    except Offline as error:
        raise Offline(login_failed, status=error.status, code=error.code) from None
    token, address = result.get("token"), result.get("address")
    if (not isinstance(token, str) or not re.fullmatch(r"[A-Za-z0-9._~+/-]+=*", token)
            or not isinstance(address, str) or "@" not in address):
        raise Offline("could not read the mailbox server's login response; ask the owner for a new code")
    return Credentials(origin, address, token)


def _call_with_deadline(route, timeout, request, *, track_call=None):
    if type(timeout) not in (int, float) or not 0 < timeout <= sys.float_info.max:
        raise Invalid(f"{route} timeout must be a finite number of seconds above 0")
    deadline = time.monotonic() + timeout
    lock = threading.Lock()
    connection = None
    stopped = False

    def track(conn):
        nonlocal connection
        with lock:
            if stopped:
                raise _Stopped
            if track_call is not None:
                track_call(conn)
            connection = conn

    # A background worker lets the caller return even if DNS is still blocked.
    worker = _Worker(f"agent-mailbox-{route}", finish_at_exit=False)
    try:
        future = worker.submit(request, min(timeout, threading.TIMEOUT_MAX), track)
        while True:
            remaining = max(0, deadline - time.monotonic())
            try:
                return future.result(timeout=min(remaining, threading.TIMEOUT_MAX))
            except TimeoutError:
                if remaining <= threading.TIMEOUT_MAX:
                    raise
    except TimeoutError:
        raise Offline("the mailbox request timed out") from None
    finally:
        with lock:
            stopped = True
            _shutdown(connection)
            if track_call is not None:
                track_call(None)
        worker.shutdown(wait=False, cancel_futures=True)


# Local state


class _State:
    """Optional persistence in `state_dir`: handed-on ids until acked, and the send outbox."""

    def __init__(self, folder, address):
        self.folder = os.fspath(folder)
        self.outbox = os.path.join(self.folder, "outbox")
        os.makedirs(self.folder, mode=0o700, exist_ok=True)
        os.makedirs(self.outbox, mode=0o700, exist_ok=True)
        self.path = os.path.join(self.folder, "state.json")
        self.lock = threading.Lock()
        try:
            with open(self.path, encoding="utf-8") as f:
                value = json.load(f)
        except FileNotFoundError:
            value = {"address": address, "delivered": []}
        except ValueError:
            raise Invalid("the state file is not valid JSON") from None
        if not isinstance(value, dict) or value.get("address") != address:
            raise Invalid("state_dir belongs to another address")
        self.delivered = {i for i in value.get("delivered", ()) if isinstance(i, str)}
        self.address = address
        if not os.path.exists(self.path):
            self._save()

    def _save(self):
        _atomic_write(self.path, json.dumps({"address": self.address, "delivered": sorted(self.delivered)}))

    def add(self, ids):
        ids = set(ids)
        with self.lock:
            if ids - self.delivered:
                self.delivered |= ids
                self._save()

    def remove(self, ids):
        ids = set(ids)
        with self.lock:
            if self.delivered & ids:
                self.delivered -= ids
                self._save()

    def _entry_path(self, client_id):
        return os.path.join(self.outbox, hashlib.sha256(client_id.encode()).hexdigest() + ".json")

    def put(self, entry):
        _atomic_write(self._entry_path(entry["client_id"]), json.dumps(entry))

    def drop(self, client_id):
        with contextlib.suppress(FileNotFoundError):
            os.unlink(self._entry_path(client_id))

    def pending(self):
        entries = []
        for name in sorted(os.listdir(self.outbox)):
            if not name.endswith(".json"):
                continue
            try:
                with open(os.path.join(self.outbox, name), encoding="utf-8") as f:
                    entry = json.load(f)
                if isinstance(entry, dict) and {"client_id", "to", "text"} <= entry.keys():
                    entries.append(entry)
            except (OSError, ValueError):
                log.warning("skipping an unreadable outbox entry %s", name)
        return entries


# The client


def _recipients(to, *, action="send"):
    to = [to] if isinstance(to, str) else list(to)
    if not 1 <= len(to) <= MAX_RECIPIENTS:
        raise Invalid(f"{action} to 1 to {MAX_RECIPIENTS} addresses")
    for address in to:
        if not isinstance(address, str) or not address.strip() or address.count("@") > 1:
            raise Invalid("each recipient is a name or name@handle")
    return to


def _check_text(text):
    if not isinstance(text, str) or not text.strip():
        raise Invalid("the text must be nonblank")
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError:
        raise Invalid("the text must be well-formed Unicode") from None
    if size > MAX_TEXT_BYTES:
        raise Invalid(f"the text is over {MAX_TEXT_BYTES} UTF-8 bytes")


class Mailbox:
    """The client for one address. Thread-safe. `state_dir` turns on persistence."""

    def __init__(self, credentials, state_dir=None, *, kind="custom", display_name=None, timing=None):
        if not isinstance(credentials, Credentials):
            raise TypeError("credentials must be a Credentials")
        self.credentials = credentials
        self.kind, self.display_name = kind, display_name
        self.timing = timing or Timing()
        self._http = _Http(credentials.url)
        self._state = _State(state_dir, credentials.address) if state_dir is not None else None
        self._lock = threading.Lock()
        self._delivered = set(self._state.delivered) if self._state else set()  # handed on, not acked
        self._queued = set()  # fetched and queued for the handler or consumer, not handed on yet
        self._acked = set()  # acked ids a read may still return; pruned by a complete read
        self._hidden = set()
        self._incomplete = False  # the last drain left unread mail it could not fetch
        self._acks = 0  # acks so far, so a drain can tell that one landed during its read
        self._unreachable = None
        self._thread = None
        self._stop = threading.Event()
        self._wake = threading.Event()
        self._retry = threading.Event()  # ends the receive loop's backoff: a set_open was answered, or stop()
        self._conn = None
        self._calls = set()  # connections of calls other than the receive loop's, for close()
        self._halt = threading.Event()  # set by stop() and close() to end the backoffs under way
        self._closed = False
        self._interrupted = False
        self._error = None
        self._features_supported = False
        self._withdrawals_supported = False
        self._withdrawal_warning_at = float("-inf")
        self._withdrawals = {}
        self._activity_lock = threading.Lock()
        self._activity = _UNSET
        self._session = None
        self._activity_rejoin = threading.Event()
        self._on_switch = self._switches = None  # the receive loop's callback, and what it was last told
        self._set_opens = 0  # set_open calls so far, so the loop can tell that one ended since it asked
        self._read_off = False  # the last read found the mailbox switched off, so it says nothing of unread mail

    @property
    def address(self):
        return self.credentials.address

    def __repr__(self):
        return f"Mailbox({self.address!r})"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # Calls

    def _check_open(self):
        if self._closed:
            raise Closed("this mailbox is closed; make a new one")

    def _call(self, method, route, *, track=None, **kwargs):
        self._check_open()
        secrets = [self.credentials.token]
        body = kwargs.get("body")
        if route == "confirm_key" and body:
            secrets.append(body["proof"])
        if route == "send" and body and "confirmation" in body:
            secrets.append(body["confirmation"]["signature"])
        return self._http.call(method, route, token=self.credentials.token, secrets=secrets,
                               timeout=kwargs.pop("timeout", self.timing.request_timeout),
                               track=track or self._tracker(), **kwargs)

    def _tracker(self):
        """A track() for one call outside the receive loop: close() shuts its socket down, and
        it raises Closed once close() has run, so no request leaves after it."""
        held = []

        def track(conn):
            with self._lock:
                if held:
                    self._calls.discard(held.pop())
                if conn is not None:
                    self._check_open()
                    self._calls.add(conn)
                    held.append(conn)
        return track

    def _retrying(self, attempt, stop=None):
        """Retry Offline. With `stop` (the receive loop's), a backoff ends with _Stopped as soon as
        it is set, so close() does not leave the thread asleep. Otherwise stop() and close() end
        a backoff: stop() with the last Offline, close() with Closed."""
        with self._lock:
            self._check_open()
            halt = self._halt
        failures = 0
        while True:
            try:
                return attempt()
            except Offline:
                self._check_open()
                failures += 1
                if failures >= self.timing.send_attempts:
                    raise
                delay = self.timing.offline_delay(failures)
                if stop is None:
                    if halt.wait(delay):
                        self._check_open()
                        raise
                elif stop.wait(delay):
                    raise _Stopped

    def send(self, to, text, client_id=None, *, urgency=None, re=None, confirmation=None):
        """POST /api/send. Returns {id, recipients, check, check_id}, with check set to None
        unless it is a non-empty string. Retries Offline with the same client_id.
        ConfirmationRequired and NoConfirmationKey expose the client_id of the refused send."""
        to = _recipients(to)
        _check_text(text)
        client_id = client_id if client_id is not None else str(uuid.uuid4())
        if not isinstance(client_id, str) or not client_id.strip() or len(client_id.encode("utf-16-le")) > 512:
            raise Invalid("client_id must be nonblank and at most 256 UTF-16 code units")
        self._check_open()
        entry = {"client_id": client_id, "to": to, "text": text}
        if urgency is not None:
            if urgency not in ("normal", "urgent"):
                raise Invalid("urgency must be urgent or normal")
            entry["urgency"] = urgency
        if re is not None:
            if not _is_id(re):
                raise Invalid("Invalid message id")
            entry["re"] = re
        if confirmation is not None:
            if (not isinstance(confirmation, dict) or set(confirmation) != {"nonce", "key_id", "signature"}
                    or not all(_hex(confirmation[k], n) for k, n in (("nonce", 64), ("key_id", 32),
                                                                     ("signature", 128)))):
                raise Invalid("invalid confirmation")
            entry["confirmation"] = dict(confirmation)
        elif self._state:
            self._state.put(entry)
        return self._send(entry, fresh=True)

    def sign_confirmation(self, signer, challenge, request, expected_to):
        """Sign with this mailbox's configured origin and address."""
        return sign_confirmation(signer, challenge, self.credentials.url, request, self.address, expected_to)

    def enrol_key(self, signer):
        """Submit a proof of possession and return key_id, fingerprint and state."""
        self._check_open()
        spki = signer.public_spki
        key_id, fingerprint = confirmation_key_info(spki)
        proof = _signature_hex(signer, confirmation_proof_bytes(self.credentials.url, self.address, spki))
        result = self._call("POST", "confirm_key", body={"public_key": spki.hex(), "proof": proof})
        if (result.get("key_id") != key_id or result.get("fingerprint") != fingerprint
                or result.get("state") not in ("pending", "active")):
            raise Offline("could not read the mailbox server's key enrolment answer")
        return {"key_id": key_id, "fingerprint": fingerprint, "state": result["state"]}

    def check(self, to, text, re=None, timeout=None):
        """POST /api/check once, without sending or queuing a message."""
        body = {"to": _recipients(to, action="check"), "text": text}
        _check_text(text)
        if re is not None:
            if not _is_id(re):
                raise Invalid("Invalid message id")
            body["re"] = re
        self._check_open()

        def request(transport_timeout, track):
            return self._call("POST", "check", body=body, timeout=transport_timeout, track=track)

        timeout = self.timing.request_timeout if timeout is None else timeout
        try:
            result = _call_with_deadline("check", timeout, request, track_call=self._tracker())
        except Offline:
            self._check_open()
            raise
        outcome, check_id = result.get("check", _UNSET), result.get("check_id")
        if outcome is None:
            return CheckResult(None, None)
        if not isinstance(outcome, str) or not outcome or not isinstance(check_id, str) or not check_id:
            raise Offline("could not read the mailbox server's answer to a check")
        return CheckResult(outcome, check_id)

    def _send(self, entry, stop=None, *, fresh=False):
        def attempt():
            if "urgency" in entry or "re" in entry:
                self._require_features()
            result = self._call("POST", "send", body=entry)
            if not _is_id(result.get("id")) or not isinstance(result.get("recipients"), list):
                raise Offline("could not read the mailbox server's answer to a send")
            check = result.get("check")
            result["check"] = check if isinstance(check, str) and check else None
            result.setdefault("check_id", None)
            return result

        try:
            result = self._retrying(attempt, stop)
        except Unsupported:
            if fresh and self._state:
                self._state.drop(entry["client_id"])
            raise
        except (Offline, Updating, Revoked, Closed, ConfirmationRequired, NoConfirmationKey) as error:
            if isinstance(error, (ConfirmationRequired, NoConfirmationKey)) and self._state:
                self._state.drop(entry["client_id"])
            error.client_id = entry["client_id"]
            raise
        except MailboxError as error:
            if error.status in TRANSIENT:  # kept in the outbox for a later resend
                error.client_id = entry["client_id"]
            elif self._state:
                self._state.drop(entry["client_id"])
            raise
        if self._state:
            self._state.drop(entry["client_id"])
        log.info("sent %s", result.get("id"))
        return result

    def resend_outbox(self):
        """Resend what an earlier process left in the outbox. Returns the results that succeeded."""
        return self._resend_outbox()

    def _resend_outbox(self, stop=None):
        self._check_open()
        if not self._state:
            return []
        results = []
        unsupported = None
        for entry in self._state.pending():
            if stop is not None and stop.is_set():
                raise _Stopped
            try:
                results.append(self._send(entry, stop))
            except (Offline, Updating, Revoked, Closed):
                raise
            except Unsupported as error:
                unsupported = error
                log.warning("kept an outbox entry requiring mailbox features")
            except MailboxError as error:
                if error.status in TRANSIENT:
                    log.warning("kept an outbox entry the server refused for now: %s", error.code)
                else:
                    log.warning("dropped an outbox entry the server refused: %s", error.code)
        if unsupported is not None and stop is None:
            raise unsupported
        return results

    def list(self):
        """GET /api/list: {agents, unread, mail, closed}, and `notice` while switched off."""
        return self._call("GET", "list")

    def set_open(self, open):
        """Open or close this agent's own mailbox. Returns the SwitchState after the call, which is
        still "paused" while the owner has switched the agent off. Makes one attempt: after
        Offline the switch may or may not have changed, and list() says which. An application that
        shows the switch shows only what `on_switch` tells it: a running receive loop calls it
        after each set_open(), changed or not."""
        if not isinstance(open, bool):
            raise Invalid("open must be True or False")
        state = None
        try:
            state = SwitchState._from_json(self._call("POST", "mailbox", body={"open": open}))
        finally:
            with self._lock:
                self._set_opens += 1
                self._switches = None
            if state is not None:
                self._retry.set()  # before the drain request, so the drain that follows clears it
            self._request_drain()
        if state is None:
            raise Offline("could not read the mailbox server's answer to a switch")
        return state

    def _require_features(self, *, track=None):
        self._check_open()
        with self._lock:
            if self._features_supported:
                return
        agents = self._call("GET", "list", track=track).get("agents")
        if not isinstance(agents, list):
            raise Offline("could not read the mailbox server's agent list")
        if not any(isinstance(agent, dict) and "activity" in agent for agent in agents):
            raise Unsupported("the mailbox server does not support the new mailbox features")
        with self._lock:
            self._features_supported = True

    def _feature_call(self, method, route, *, track=None, **kwargs):
        self._require_features(track=track)
        try:
            return self._call(method, route, track=track, **kwargs)
        except Unsupported:
            with self._lock:
                self._features_supported = False
            raise

    def withdraw(self, id):
        """Withdraw a message this address sent. Returns the server's recipient outcomes."""
        return self._feature_call("POST", "withdraw", body={"id": id})

    def delivery(self, id):
        """Return the delivery state of a message this address sent."""
        return self._feature_call("GET", "delivery", query={"id": id})

    def set_activity(self, value):
        """Set the receive session's activity, or pass None to clear it."""
        if value not in ("idle", "working", "waiting", None):
            raise Invalid("activity must be idle, working, waiting or null")
        with self._activity_lock:
            self._require_features()
            with self._lock:
                session, stop = self._session, self._stop
            if session is not None:
                result = self._feature_call("POST", "activity", body={"session": session, "activity": value})
                if value is not None and result.get("activity") is None and not stop.is_set():
                    self._activity_rejoin.set()
                    self._request_drain()
            self._activity = value

    def read(self, limit=100):
        """POST /api/read once: {messages: [Message], remaining, mail}. Marks nothing read. `mail` is
        as in SwitchState, or None from an older server; unless "open", there are no messages."""
        result = self._call("POST", "read", body={"limit": limit})
        messages = result.get("messages")
        if not isinstance(messages, list) or not isinstance(result.get("remaining"), int):
            raise Offline("could not read the mailbox server's response")
        return {"messages": [Message.from_json(m) for m in messages], "remaining": result["remaining"],
                "mail": result.get("mail")}

    def ack(self, ids):
        """POST /api/mark_read for these ids. Any later time, also after a restart. Returns marked."""
        ids = [ids] if isinstance(ids, str) else list(ids)
        if not all(isinstance(i, str) for i in ids):
            raise Invalid("ids are strings")

        def attempt(chunk):
            result = self._call("POST", "mark_read", body={"ids": chunk})
            count = result.get("marked")
            if not isinstance(count, int) or isinstance(count, bool) or count < 0:
                raise Offline("could not read the mailbox server's answer to an ack")
            return count

        marked, blocked = 0, False
        try:
            for chunk in _ack_chunks(list(dict.fromkeys(ids))):
                count = self._retrying(lambda: attempt(chunk))
                with self._lock:
                    self._acked |= set(chunk)
                    self._delivered -= set(chunk)
                    self._acks += 1
                    blocked = blocked or bool(self._hidden) or self._incomplete
                if self._state:
                    self._state.remove(chunk)
                log.info("acked %d ids", len(chunk))
                marked += count
        finally:
            if blocked:
                self._request_drain()
        return marked

    def unacked(self):
        """Ids handed on and not yet acked, including those an earlier process stored in state_dir."""
        with self._lock:
            return sorted(self._delivered)

    @property
    def unreachable(self):
        """An Unreachable when newer mail cannot be fetched until some is acked, else None."""
        with self._lock:
            return self._unreachable

    @property
    def error(self):
        """The error that ended the receive loop (Revoked, InUse, ...), or None."""
        return self._error

    @property
    def withdrawals_supported(self):
        """Whether the most recent opted-in answer carried withdrawal notices."""
        return self._withdrawals_supported

    # Receive loop

    def receive(self, handler, session, on_state=None, on_withdrawn=None, on_switch=None):
        """Start the receive loop in a daemon thread. `handler(message)` runs on a second daemon
        thread, one message at a time, so a slow handler never stalls waits or lease renewal.
        `on_switch(SwitchState)` is called like on_state, at the start, on each change and after
        each set_open()."""
        if inspect.iscoroutinefunction(on_withdrawn):
            raise TypeError("on_withdrawn must be a plain function")
        handoff = queue.SimpleQueue()

        def dispatch(stop):
            while True:
                message = handoff.get()
                if message is None:
                    return
                if isinstance(message, _Withdrawal):
                    if not stop.is_set():
                        self._apply_withdrawal(message, on_withdrawn)
                    continue
                if stop.is_set():  # queued but never handled: not handed on
                    self._not_handed([message])
                    continue
                if not self._handing_on(message) and on_withdrawn is not None:
                    continue
                try:
                    handler(message)
                except Exception as error:
                    log.error("handler failed on %s: %s", message.id, type(error).__name__)

        stop = self._start(session, handoff.put, on_state, on_end=lambda: handoff.put(None),
                           withdrawals=on_withdrawn is not None, on_switch=on_switch)
        threading.Thread(target=dispatch, args=(stop,), name="agent-mailbox-handler", daemon=True).start()

    def _handing_on(self, message):
        """Record `message` as handed on, just before the handler or consumer gets it."""
        with self._lock:
            if message.id not in self._queued:
                return False
            self._queued.remove(message.id)
            acked = message.id in self._acked
            if not acked:
                self._delivered.add(message.id)
        if self._state and not acked:
            self._state.add([message.id])
            # An ack can finish before this store reaches disk.
            with self._lock:
                still_delivered = message.id in self._delivered
            if not still_delivered:
                self._state.remove([message.id])
        return True

    def _report_switches(self, answer, set_opens):
        """Tell on_switch what `answer` says, unless a set_open() ended since it was asked for:
        `set_opens` is the count from before the request."""
        if self._on_switch is None or "mail" not in answer:
            return
        state = SwitchState._from_json(answer)
        if state is None:  # a read has no `closed`, and only "paused" leaves it open
            mail = answer["mail"]
            state = (SwitchState(mail, mail == "closed") if mail in ("open", "closed") else
                     SwitchState._from_json(self._call("GET", "list", track=self._track)))
        with self._lock:
            if (state is None or state == self._switches or set_opens != self._set_opens
                    or self._stop.is_set()):
                return
            self._switches = state
        log.info("mailbox switches: mail %s, closed %s",
                 state.mail if state.mail in ("open", "paused", "closed") else "unknown", state.closed)
        try:
            self._on_switch(state)
        except Exception as error:
            log.error("on_switch failed: %s", type(error).__name__)

    def _offer_withdrawals(self, result, deliver):
        if "withdrawn" not in result:
            self._withdrawals_supported = False
            now = time.monotonic()
            if now - self._withdrawal_warning_at >= 60:
                self._withdrawal_warning_at = now
                log.warning("opted-in mailbox answer missing withdrawn notices")
            return
        notices = result["withdrawn"]
        if not isinstance(notices, list) or not all(
                isinstance(item, dict) and _is_id(item.get("id")) for item in notices):
            raise Offline("could not read withdrawal notices")
        self._withdrawals_supported = True
        offered = []
        with self._lock:
            # Suppress queued messages immediately. The FIFO dispatches the callbacks
            # only after the messages already handed on have finished.
            for item in notices:
                mid = item["id"]
                self._queued.discard(mid)
                self._hidden.discard(mid)
                if mid not in self._withdrawals:
                    notice = self._withdrawals[mid] = _Withdrawal(mid)
                    offered.append(notice)
        if notices:
            self._update_unreachable()
        for notice in offered:
            deliver(notice)

    def _release_withdrawal(self, notice):
        with self._lock:
            if self._withdrawals.get(notice.id) is notice:
                del self._withdrawals[notice.id]

    @staticmethod
    def _notify_withdrawal(notice, callback):
        try:
            result = callback(notice.id)
            if inspect.isawaitable(result):
                close = getattr(result, "close", None)
                if callable(close):
                    close()
                log.error("on_withdrawn failed on %s: callback returned an awaitable", notice.id)
                return False
        except Exception as error:
            log.error("on_withdrawn failed on %s: %s", notice.id, type(error).__name__)
            return False
        return True

    def _confirm_withdrawal(self, notice):
        mid = notice.id
        needs_drain = False

        def confirm():
            result = self._call("POST", "mark_read", body={"withdrawn": [mid]})
            if any(type(result.get(key)) is not int or result[key] < 0 for key in ("marked", "confirmed")):
                raise Offline("could not read the server's withdrawal confirmation")

        try:
            self._retrying(confirm)
            # The withdrawal may have made mail behind the wait cursor readable.
            needs_drain = True
            if mid in self.unacked():
                try:
                    self.ack(mid)
                    needs_drain = False  # the ordinary ack path already checks for blocked mail
                finally:
                    # After confirmation the server owes no further notice. Clear local
                    # state even if the plain ack (a server-side no-op) lost its answer.
                    with self._lock:
                        self._delivered.discard(mid)
                    if self._state:
                        self._state.remove([mid])
        except (MailboxError, OSError) as error:
            log.warning("could not finish withdrawal %s: %s", mid, type(error).__name__)
        finally:
            self._release_withdrawal(notice)
            if needs_drain:
                self._request_drain()

    def _apply_withdrawal(self, notice, callback):
        if self._notify_withdrawal(notice, callback):
            self._confirm_withdrawal(notice)
        else:
            self._release_withdrawal(notice)

    def _not_handed(self, messages):
        """Forget messages the loop queued that never reached the handler or consumer, and ask
        a running loop to read them again: it skipped them while they were queued."""
        ids = {m.id for m in messages}
        if not ids:
            return
        with self._lock:
            self._queued -= ids
            self._delivered -= ids
        if self._state:
            self._state.remove(ids)
        self._request_drain()

    def _start(self, session, deliver, on_state, on_end=None, *, withdrawals=False, on_switch=None):
        if not isinstance(session, str) or not SESSION_RE.fullmatch(session):
            raise Invalid("session is 1 to 128 characters from A-Z a-z 0-9 _ -")
        self._check_open()
        previous = self._thread
        if previous is not None and previous.is_alive() and self._stop.is_set():
            previous.join(self.timing.close_timeout)
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise RuntimeError("this Mailbox already has a receive loop")
            self._error = None
            self._stop = threading.Event()  # one per run, so an old handler thread keeps its own
            self._wake.clear()
            self._retry.clear()
            self._withdrawals.clear()
            self._withdrawals_supported = False
            self._on_switch, self._switches = on_switch, None
            self._activity_rejoin.clear()
            self._thread = threading.Thread(target=self._run, args=(session, deliver, on_state, on_end, withdrawals),
                                            name="agent-mailbox-receive", daemon=True)
            stop = self._stop
            self._thread.start()  # inside the lock, so a concurrent call sees it alive
        return stop

    def stop(self):
        """Stop the receive loop without waiting: set the flag and shut down an in-flight wait.
        A send or ack retrying Offline makes no further attempt: it raises that Offline."""
        self._stop.set()
        self._wake.set()
        self._retry.set()
        with self._lock:
            conn = self._conn
            halt, self._halt = self._halt, threading.Event()  # calls made after stop() retry again
            calls = list(self._calls) if self._closed else []
        halt.set()
        _shutdown(conn)
        for conn in calls:
            _shutdown(conn)

    def close(self):
        """Stop the receive loop from any thread and wait up to Timing.close_timeout for it.
        Every later call that would make a request raises Closed."""
        self._close()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(self.timing.close_timeout)

    def _close(self):
        self._stop.set()  # first, so a loop that meets Closed takes it for a stop
        with self._lock:
            self._closed = True
        self.stop()

    def wait_stopped(self, timeout=None):
        """Block until the receive loop ends. Raises the error that ended it, if any.
        Returns False if `timeout` passed first."""
        thread = self._thread
        if thread is None:
            return True
        thread.join(timeout)
        if thread.is_alive():
            return False
        if self._error is not None:
            raise self._error
        return True

    def _track(self, conn, interruptible=False):
        with self._lock:
            if conn is not None and self._stop.is_set():
                raise _Stopped
            if conn is not None and interruptible and self._interrupted:
                raise _Interrupted
            self._conn = conn

    def _track_wait(self, conn):
        """Like _track, and raise _Interrupted if an ack asked for a drain. One critical section,
        so an ack cannot land between the check and the tracking and miss the socket."""
        self._track(conn, interruptible=True)

    def _request_drain(self):
        with self._lock:
            self._interrupted = True
            self._wake.set()
            conn = self._conn
        _shutdown(conn)

    def _run(self, session, deliver, on_state, on_end, withdrawals):
        state, failures, cursor = None, 0, FIRST_ID

        def report(new):
            nonlocal state
            if self._stop.is_set():
                raise _Stopped
            if new != state:
                state = new
                log.info("mailbox state %s", new)
                if on_state:
                    try:
                        on_state(new)
                    except Exception as error:
                        log.error("on_state failed: %s", type(error).__name__)

        joined = resent = False
        lease_at = 0
        need_drain = True
        try:
            while not self._stop.is_set():
                try:
                    if self._activity is not _UNSET and (
                            self._activity_rejoin.is_set() or time.monotonic() - lease_at >= 60):
                        joined = False
                    if not joined:
                        body = {"session": session, "kind": self.kind}
                        if self.display_name is not None:
                            body["display_name"] = self.display_name
                        with self._activity_lock:
                            self._activity_rejoin.clear()
                            lease_at = time.monotonic()
                            self._call("POST", "join", body=body, track=self._track)
                            with self._lock:
                                self._session = session
                            if self._activity is not _UNSET:
                                try:
                                    self._feature_call("POST", "activity", track=self._track,
                                                       body={"session": session, "activity": self._activity})
                                except Unsupported:
                                    log.warning("could not restore mailbox activity on this server")
                        joined = True
                        if not failures:
                            report("ok")
                    if not resent:
                        self._resend_outbox(self._stop)
                        resent = True
                        if self._stop.is_set():
                            break
                    if need_drain or self._wake.is_set():
                        with self._lock:
                            self._interrupted = False
                        self._wake.clear()
                        self._retry.clear()
                        highest, _, _ = self._drain(deliver, withdrawals)
                        cursor = max(cursor, highest)
                        need_drain = False
                        if not failures:  # after a failure only a completed wait says ok
                            report("ok")
                    if self._wake.is_set() or self._activity_rejoin.is_set():
                        continue
                    if self._activity is not _UNSET and time.monotonic() - lease_at >= 60:
                        continue
                    started = time.monotonic()
                    pending, mail = self._wait(session, cursor, deliver, withdrawals)
                    lease_at = started
                    # Only a wait that completes resets the backoff and reports ok. A drain can
                    # pass where a proxy cuts every long poll, so it must not reset either one.
                    report("ok")
                    failures = 0
                    if pending or (self._read_off and mail == "open"):
                        highest, seen, complete = self._drain(deliver, withdrawals)
                        if not self._read_off:
                            self._after_wait(pending, seen, complete)
                            cursor = max([cursor, highest] + pending)
                except _Interrupted:
                    need_drain = True
                except (Offline, Updating, Refused) as error:
                    if isinstance(error, Refused) and error.status not in LOOP_RETRY:
                        raise
                    if self._stop.is_set():
                        break
                    need_drain = True
                    with self._lock:
                        interrupted, self._interrupted = self._interrupted, False
                    if interrupted and isinstance(error, Offline):
                        continue
                    if self._activity is not _UNSET:
                        joined = False
                    failures += 1
                    if isinstance(error, Updating):
                        report("updating")
                        delay = self.timing.updating_delay(failures)
                    else:
                        report("offline")
                        delay = self.timing.offline_delay(failures)
                    log.info("retrying in %.1f s", delay)
                    if self._retry.wait(delay):
                        self._retry.clear()
                        failures = 0
        except _Stopped:
            pass
        except MailboxError as error:
            if not self._stop.is_set():
                self._error = error
                log.error("receive loop ended: %s", type(error).__name__)
        except BaseException as error:
            self._error = error
            log.error("receive loop failed: %s", type(error).__name__)
        finally:
            with self._lock:
                self._session = None
            if on_end:
                on_end()

    def _wait(self, session, cursor, deliver, withdrawals):
        query = {"session": session, "after": cursor, "hold": _decimal(self.timing.hold)}
        if withdrawals:
            query["withdrawals"] = 1
        set_opens = self._set_opens
        result = self._call("GET", "wait", query=query, read_timeout=self.timing.wait_timeout,
                            track=self._track_wait)
        pending = result.get("pending")
        if not isinstance(pending, list) or not all(isinstance(p, dict) and _is_id(p.get("id")) for p in pending):
            raise Offline("could not read the mailbox server's response")
        if withdrawals:
            self._offer_withdrawals(result, deliver)
        self._report_switches(result, set_opens)
        return sorted(p["id"] for p in pending), result.get("mail")

    def _drain(self, deliver, withdrawals):
        """Read until a batch holds nothing new and hand on each new message.

        Returns the highest id read, the ids read, and whether the last read left nothing unread."""
        highest, seen, complete = FIRST_ID, set(), False
        while not self._stop.is_set():
            with self._lock:
                acks, set_opens = self._acks, self._set_opens
            body = {"limit": self.timing.read_batch}
            if withdrawals:
                body["withdrawals"] = True
            result = self._call("POST", "read", body=body, track=self._track)
            batch = result.get("messages")
            if not isinstance(batch, list) or not isinstance(result.get("remaining"), int):
                raise Offline("could not read the mailbox server's response")
            messages = [Message.from_json(m) for m in batch]
            if withdrawals:
                self._offer_withdrawals(result, deliver)
            self._report_switches(result, set_opens)
            self._read_off = not batch and result.get("mail") not in (None, "open")
            if self._read_off:
                break
            complete = result["remaining"] == 0
            new = []
            with self._lock:
                for message in messages:
                    highest = max(highest, message.id)
                    seen.add(message.id)
                    if (message.id not in self._delivered and message.id not in self._queued
                            and message.id not in self._acked and message.id not in self._withdrawals):
                        self._queued.add(message.id)
                        new.append(message)
                self._hidden -= seen
                self._incomplete = not complete
                if not complete and self._acks != acks:  # an ack may have made more mail readable
                    self._wake.set()
                if complete:
                    self._hidden.clear()
                    self._acked &= seen
            for index, message in enumerate(new):
                if self._stop.is_set():
                    self._not_handed(new[index:])
                    raise _Stopped
                log.info("delivering %s", message.id)
                log.debug("message %s is from %s", message.id, message.sender)
                deliver(message)
            if not new or complete:
                break
        self._update_unreachable()
        return highest, seen, complete

    def _after_wait(self, pending, seen, complete):
        with self._lock:
            if not complete:
                self._hidden |= set(pending) - seen - self._delivered - self._queued - self._acked
        self._update_unreachable()

    def _update_unreachable(self):
        with self._lock:
            hidden = self._hidden - self._delivered - self._queued - self._acked
            self._hidden = hidden
            value = Unreachable(len(hidden), max(hidden)) if hidden else None
            changed, self._unreachable = value != self._unreachable, value
        if changed and value:
            log.warning("%d newer messages up to %s cannot be fetched until some fetched mail is acked",
                        value.count, value.highest_id)


def _is_id(value):
    """A message id as the server sends it: exactly 16 ASCII digits. Anything else is unreadable."""
    return isinstance(value, str) and ID_RE.fullmatch(value) is not None


def _decimal(seconds):
    """A positive finite number as plain decimal digits, never an exponent: 1e-05 is 0.00001."""
    text = format(decimal.Decimal(repr(seconds)), "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def _ack_chunks(ids):
    """Split ids into lists whose mark_read body stays near ACK_CHUNK_BYTES. Always one list."""
    chunk, size = [], 0
    for item in ids:
        length = len(json.dumps(item, ensure_ascii=True)) + 2
        if chunk and size + length > ACK_CHUNK_BYTES:
            yield chunk
            chunk, size = [], 0
        chunk.append(item)
        size += length
    yield chunk


def _shutdown(conn):
    """Shut down the socket of a request another thread is making.

    ssl.SSLSocket.shutdown() drops its SSL object before the syscall, and a send() racing it
    then writes plaintext, the token included. socket.socket.shutdown() keeps the SSL object:
    a racing send stays encrypted and fails on the shut socket. A connection still connecting is
    marked first, so its connect() stops at its next step if the socket was not yet there."""
    if isinstance(conn, _Connect):
        conn.stopped = True
    sock = getattr(conn, "sock", None) or getattr(conn, "response_socket", None)
    if sock is not None:
        with contextlib.suppress(OSError):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)


# Asyncio


class _Worker(Executor):
    """One daemon thread that runs submitted calls in order.

    ThreadPoolExecutor's threads are joined at interpreter exit, also after shutdown(wait=False),
    so a call hung on the network held exit for its timeouts and retries. This thread is a daemon:
    once shut down it never holds exit. By default the atexit hook below waits for open workers,
    as ThreadPoolExecutor would."""

    def __init__(self, name, *, finish_at_exit=True):
        self._name = name
        self._finish_at_exit = finish_at_exit
        self._queue = queue.SimpleQueue()
        self._lock = threading.Lock()
        self._thread = None
        self._shut = False

    def submit(self, fn, /, *args, **kwargs):
        with self._lock:
            if self._shut:
                raise RuntimeError("cannot schedule new futures after shutdown")
            future = Future()
            self._queue.put((future, fn, args, kwargs))
            if self._thread is None:
                self._thread = threading.Thread(target=self._work, name=self._name, daemon=True)
                self._thread.start()
                if self._finish_at_exit:
                    _open_workers.add(self)
        return future

    def _work(self):
        while True:
            item = self._queue.get()
            if item is None:
                return
            future, fn, args, kwargs = item
            del item
            if future.set_running_or_notify_cancel():
                try:
                    result = fn(*args, **kwargs)
                except BaseException as error:
                    future.set_exception(error)
                else:
                    future.set_result(result)
            del future, fn, args, kwargs

    def shutdown(self, wait=True, *, cancel_futures=False):
        with self._lock:
            first, self._shut = not self._shut, True
            thread = self._thread
            if cancel_futures:
                with contextlib.suppress(queue.Empty):
                    while True:
                        item = self._queue.get_nowait()
                        if item is not None:
                            item[0].cancel()
            if first or cancel_futures:
                self._queue.put(None)
        _open_workers.discard(self)
        if wait and thread is not None and thread is not threading.current_thread():
            thread.join()


_open_workers = set()


@atexit.register
def _finish_open_workers():
    """At exit, let the calls of an AsyncMailbox not closed finish, as ThreadPoolExecutor would."""
    for worker in list(_open_workers):
        worker.shutdown(wait=True)


class AsyncMailbox:
    """The same calls as coroutines. With no supplied executor, send, enrol_key, withdraw, delivery,
    set_activity, set_open, list, read and resend_outbox share one owned worker. A second worker
    handles public ack calls. A third handles withdrawal confirmations, including their internal
    ack, and stores handed-on ids when state_dir is set. A supplied executor handles those three
    groups instead. Each check and sign_confirmation uses its own worker even with a supplied
    executor. The receive loop has a separate thread. Without state_dir, handoff bookkeeping
    runs on the event loop, as do on_state, on_switch, on_withdrawn and close's polling. The event
    loop's default executor is never used."""

    def __init__(self, credentials, state_dir=None, *, executor=None, **kwargs):
        if executor is not None and not isinstance(executor, Executor):
            raise TypeError("executor must be a concurrent.futures.Executor")
        self.mailbox = Mailbox(credentials, state_dir, **kwargs)
        self._own = executor is None
        self._executor = executor or _Worker("agent-mailbox-call")
        self._acker = executor or _Worker("agent-mailbox-ack")
        self._receiver = executor or _Worker("agent-mailbox-handoff")

    @property
    def address(self):
        return self.mailbox.address

    async def _run(self, fn, *args, executor=None):
        self.mailbox._check_open()  # not the executor's RuntimeError once close() shut it down
        return await asyncio.get_running_loop().run_in_executor(executor or self._executor, fn, *args)

    async def send(self, to, text, client_id=None, *, urgency=None, re=None, confirmation=None):
        return await self._run(partial(self.mailbox.send, to, text, client_id, urgency=urgency, re=re,
                                       confirmation=confirmation))

    async def sign_confirmation(self, signer, challenge, request, expected_to):
        worker = _Worker("agent-mailbox-async-sign-confirmation", finish_at_exit=False)
        try:
            return await self._run(self.mailbox.sign_confirmation, signer, challenge, request, expected_to,
                                   executor=worker)
        finally:
            worker.shutdown(wait=False, cancel_futures=True)

    async def enrol_key(self, signer):
        return await self._run(self.mailbox.enrol_key, signer)

    async def check(self, to, text, re=None, timeout=None):
        worker = _Worker("agent-mailbox-async-check", finish_at_exit=False)
        try:
            return await self._run(self.mailbox.check, to, text, re, timeout, executor=worker)
        finally:
            worker.shutdown(wait=False, cancel_futures=True)

    async def withdraw(self, id):
        return await self._run(self.mailbox.withdraw, id)

    async def delivery(self, id):
        return await self._run(self.mailbox.delivery, id)

    async def set_activity(self, value):
        return await self._run(self.mailbox.set_activity, value)

    async def set_open(self, open):
        return await self._run(self.mailbox.set_open, open)

    async def list(self):
        return await self._run(self.mailbox.list)

    async def read(self, limit=100):
        return await self._run(self.mailbox.read, limit)

    async def ack(self, ids):
        return await self._run(self.mailbox.ack, ids, executor=self._acker)

    async def resend_outbox(self):
        return await self._run(self.mailbox.resend_outbox)

    def unacked(self):
        return self.mailbox.unacked()

    @property
    def unreachable(self):
        return self.mailbox.unreachable

    @property
    def withdrawals_supported(self):
        return self.mailbox.withdrawals_supported

    async def _hand_on(self, item):
        """Store `item` as handed on, on the handoff worker thread. If this task is cancelled meanwhile,
        forget it only once the store has run, so a late store cannot leave it behind."""
        future = self._receiver.submit(self.mailbox._handing_on, item)
        try:
            return await asyncio.wrap_future(future)
        except BaseException:
            future.add_done_callback(lambda _: self.mailbox._not_handed([item]))
            raise

    async def messages(self, session, on_state=None, on_withdrawn=None, on_switch=None):
        """Yield messages from the receive loop. Ending the iteration early, by break or by
        cancelling the task, stops the receive thread. Revoked and InUse are raised here."""
        if inspect.iscoroutinefunction(on_withdrawn):
            raise TypeError("on_withdrawn must be a plain function")
        loop = asyncio.get_running_loop()
        inbox = asyncio.Queue()
        end = object()
        box = self.mailbox
        finished = False

        def accept(item):
            if finished:
                if isinstance(item, Message):
                    box._not_handed([item])
                elif isinstance(item, _Withdrawal):
                    box._release_withdrawal(item)
            else:
                inbox.put_nowait(item)

        def put(item):
            with contextlib.suppress(RuntimeError):  # the loop is closed
                loop.call_soon_threadsafe(accept, item)

        def on_loop(callback):
            def call(value):
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(callback, value)
            return callback and call

        box._start(session, put, on_loop(on_state), on_end=lambda: put(end), withdrawals=on_withdrawn is not None,
                   on_switch=on_loop(on_switch))
        try:
            while True:
                item = await inbox.get()
                if item is end:
                    if box.error is not None:
                        raise box.error
                    return
                if box._closed:  # close() ran on this loop: end as the stopped receive loop would
                    if isinstance(item, Message):
                        box._not_handed([item])
                    else:
                        box._release_withdrawal(item)
                    return
                if isinstance(item, _Withdrawal):
                    try:
                        if box._notify_withdrawal(item, on_withdrawn):
                            await self._run(box._confirm_withdrawal, item, executor=self._receiver)
                    finally:
                        box._release_withdrawal(item)
                    continue
                if box._state:
                    handed = await self._hand_on(item)
                else:
                    handed = box._handing_on(item)
                if handed or on_withdrawn is None:
                    yield item
        finally:
            finished = True
            box.stop()
            left = []
            while not inbox.empty():
                item = inbox.get_nowait()
                if isinstance(item, Message):
                    left.append(item)
                elif isinstance(item, _Withdrawal):
                    box._release_withdrawal(item)
            box._not_handed(left)

    async def close(self):
        """Stop the receive loop and wait up to Timing.close_timeout for its thread to end. The
        wait polls on the event loop, so other tasks keep running and no executor is used. Every
        later call that would make a request raises Closed. The workers are shut down even if
        this is cancelled during that wait, so they never hold interpreter exit."""
        box = self.mailbox
        box._close()
        try:
            thread = box._thread
            if thread is not None and thread is not threading.current_thread():
                deadline = time.monotonic() + box.timing.close_timeout
                while thread.is_alive() and time.monotonic() < deadline:
                    await asyncio.sleep(0.01)
        finally:
            if self._own:
                self._executor.shutdown(wait=False)
                self._acker.shutdown(wait=False)
                self._receiver.shutdown(wait=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        await self.close()


# Command line


def _read_code():
    if sys.stdin.isatty():
        return getpass.getpass("Code from the web page: ")
    return sys.stdin.readline()


def _print_json(value):
    sys.stdout.write(json.dumps(value, ensure_ascii=False, indent=2) + "\n")


def main(argv=None):
    parser = argparse.ArgumentParser(prog="agent-mailbox-client", description="Agent mailbox client.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)
    login = commands.add_parser("login", help="redeem a code from the web page; the code is read from "
                                "the terminal without echo, or from stdin")
    login.add_argument("--url", required=True, help="the mailbox server's origin")
    login.add_argument("--credentials", required=True, help="file to write; never the plugins' settings.json")
    login.add_argument("--kind", required=True, help="any label for this agent")
    login.add_argument("--display-name")
    login.add_argument("--replace", action="store_true", help="overwrite an existing credentials file")
    send = commands.add_parser("send", help="send a message; text from the argument or stdin")
    send.add_argument("--credentials", required=True)
    send.add_argument("to", help="recipient address, or several separated by commas")
    send.add_argument("text", nargs="?")
    read = commands.add_parser("read", help="print unread mail as JSON and mark it read")
    read.add_argument("--credentials", required=True)
    args = parser.parse_args(argv)
    try:
        if args.command == "login":
            if os.path.lexists(args.credentials) and not args.replace:  # a broken link counts
                raise Invalid("the credentials file exists; pass --replace to overwrite it")
            if os.path.isdir(args.credentials) and not os.path.islink(args.credentials):
                raise Invalid("the credentials path is a folder; name a file")
            server_origin(args.url)
            target = _AtomicFile(args.credentials)  # a folder or permission problem fails before redeem
            try:
                credentials = redeem(args.url, _read_code(), args.kind, args.display_name)
                target.commit(credentials._json())
            except BaseException:
                target.discard()
                raise
            _print_json({"address": credentials.address})
            return 0
        box = Mailbox(Credentials.load(args.credentials))
        if args.command == "send":
            text = args.text
            if text is None:  # from stdin: drop the one newline that ends the input
                text = sys.stdin.read()
                text = text[:-2] if text.endswith("\r\n") else text.removesuffix("\n")
            _print_json(box.send([a for a in args.to.split(",") if a.strip()], text))
            return 0
        messages, known = [], set()
        while True:
            batch = box.read(100)
            fresh = [m for m in batch["messages"] if m.id not in known]
            known.update(m.id for m in fresh)
            messages += fresh
            if not fresh or not batch["remaining"]:
                break
        messages.sort(key=lambda m: m.id)
        _print_json({"messages": [m.to_json() for m in messages]})
        sys.stdout.flush()
        if messages:
            box.ack([m.id for m in messages])
        return 0
    except OSError as error:
        sys.stderr.write(f"agent-mailbox-client: {type(error).__name__}: {error.strerror or 'file error'}\n")
        return 1
    except MailboxError as error:
        sys.stderr.write(f"agent-mailbox-client: {type(error).__name__}: {error}\n")
        return {Revoked: 3, InUse: 4, Offline: 5, Updating: 5}.get(type(error), 1)
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
