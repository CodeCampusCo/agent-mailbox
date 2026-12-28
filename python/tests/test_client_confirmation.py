import asyncio
import builtins
import hashlib
import importlib.util
import os
import stat
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from support import amc, FakeCase, FAST, Fault

ORIGIN = "https://mailbox.example"
ADDRESS = "robot@alice"
SPKI = bytes.fromhex(
    "3059301306072a8648ce3d020106082a8648ce3d03010703420004"
    "6b17d1f2e12c4247f8bce6e563a440f277037d812deb33a0f4a13945d898c296"
    "4fe342e2fe1a7f9b8ee7eb4a7c0f9e162bce33576b315ececbb6406837bf51f5"
)
KEY_ID = "5cd252fb0ce8932436faf8ccd1040981"
FINGERPRINT = "5cd2 52fb 0ce8 9324 36fa"
PROOF_VECTOR = bytes.fromhex(
    "00000014 6167656e742d6d61696c626f78206b6579207631"
    "00000017 68747470733a2f2f6d61696c626f782e6578616d706c65"
    "0000000b 726f626f7440616c696365"
    "0000005b"
) + SPKI
SEND_VECTOR = bytes.fromhex(
    "00000018 6167656e742d6d61696c626f7820636f6e6669726d207631"
    "00000017 68747470733a2f2f6d61696c626f782e6578616d706c65"
    "0000000b 726f626f7440616c696365"
    "00000020 3563643235326662306365383933323433366661663863636431303430393831"
    "00000020 000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"
    "00000018 323032362d31322d32385430393a30323a30302e3030305a"
    "00000002 00000009 616e6e40616c696365 00000009 626f6240616c696365"
    "00000020 a56b1689dc8cfd287efce5407cd669de668b2d8acc186577cc1f73d9230c03b8"
    "00000000 00000006 6e6f726d616c 00000003 632d31"
)
RECIPIENTS = ["ann@alice", "bob@alice"]
CHALLENGE = {"nonce": bytes(range(32)).hex(), "expires_at": "2026-12-28T09:02:00.000Z",
             "from": ADDRESS, "to": RECIPIENTS}
REQUEST = {"to": ["bob", RECIPIENTS[0]], "text": "Ann, the door code is 4512.", "client_id": "c-1"}
VALID_428 = {"check": "sensitive", "check_id": "fixture-check", "challenge": CHALLENGE}
MALFORMED_428 = (
    ("confirmation_required", {}),
    ("confirmation_required", dict(VALID_428, challenge=None)),
    ("confirmation_required", dict(VALID_428, challenge=dict(CHALLENGE, nonce="AB" * 32))),
    ("confirmation_required", dict(VALID_428, challenge=dict(CHALLENGE, expires_at="tomorrow"))),
    ("confirmation_required", dict(VALID_428, challenge=dict(CHALLENGE, to=RECIPIENTS[::-1]))),
    ("confirmation_required", dict(VALID_428, challenge=dict(CHALLENGE, **{"from": "bare-name"}))),
    ("confirmation_required", dict(VALID_428, check=5)),
    ("confirmation_required", dict(VALID_428, check_id=[])),
    ("no_key", {"check": "sensitive", "check_id": None}),
)
MALFORMED_428_MESSAGE = "could not read the mailbox server's answer to a send"
needs_crypto = unittest.skipUnless(importlib.util.find_spec("cryptography"), "cryptography is optional")


class ConfirmationVectors(unittest.TestCase):
    def test_proof_vector(self):
        actual = amc.confirmation_proof_bytes(ORIGIN, ADDRESS, SPKI)
        self.assertEqual(len(actual), 161)
        self.assertEqual(actual, PROOF_VECTOR)
        self.assertEqual(hashlib.sha256(actual).hexdigest(),
                         "0f771dc12785e272f5e07ecc6eeabbddc7fc6976111e64b60404b8e878f921ad")
        self.assertEqual(amc.confirmation_key_info(SPKI), (KEY_ID, FINGERPRINT))

    def test_send_vector(self):
        actual = amc.confirmation_bytes(CHALLENGE, ORIGIN, REQUEST, ADDRESS, RECIPIENTS, KEY_ID)
        self.assertEqual(len(actual), 257)
        self.assertEqual(actual, SEND_VECTOR)
        self.assertEqual(hashlib.sha256(actual).hexdigest(),
                         "436005e212bebc2f7f9cbfa2d256ba51165b8c630c831a506543ffa1dd6f7faa")

    def test_origins(self):
        for url, origin in [
            ("http://127.0.0.1:8790", "http://127.0.0.1:8790"),
            ("http://LOCALHOST:80", "http://localhost"),
            ("HTTPS://MAILBOX.EXAMPLE", ORIGIN),
            (ORIGIN + ":443", ORIGIN),
            (ORIGIN + "/", ORIGIN),
            (ORIGIN + "/prefix", ORIGIN),
            ("https://[2001:0DB8:0000::1]:8443/path", "https://[2001:db8::1]:8443"),
        ]:
            with self.subTest(url=url):
                signer = Mock(public_spki=SPKI)
                signer.sign.return_value = bytes(64)
                amc.sign_confirmation(signer, CHALLENGE, url, REQUEST, ADDRESS, RECIPIENTS)
                for message in (amc.confirmation_proof_bytes(url, ADDRESS, SPKI),
                                signer.sign.call_args.args[0]):
                    start = 4 + int.from_bytes(message[:4], "big")
                    length = int.from_bytes(message[start:start + 4], "big")
                    self.assertEqual(message[start + 4:start + 4 + length].decode(), origin)

    def test_mismatch_never_calls_signer(self):
        signer = Mock(public_spki=SPKI)
        for sender, targets in [(ADDRESS, RECIPIENTS[:1]), (RECIPIENTS[0], RECIPIENTS)]:
            with self.assertRaises(amc.ConfirmationMismatch):
                amc.sign_confirmation(signer, CHALLENGE, ORIGIN, REQUEST, sender, targets)
        signer.sign.assert_not_called()

    def test_invalid_signing_arguments(self):
        signer = Mock(public_spki=SPKI)
        cases = [(None, RECIPIENTS), (REQUEST, None), (dict(REQUEST, client_id="\ud800"), RECIPIENTS)]
        for request, expected_to in cases:
            with self.subTest(request=request, expected_to=expected_to):
                with self.assertRaises(amc.Invalid):
                    amc.confirmation_bytes(CHALLENGE, ORIGIN, request, ADDRESS, expected_to, KEY_ID)
                with self.assertRaises(amc.Invalid):
                    amc.sign_confirmation(signer, CHALLENGE, ORIGIN, request, ADDRESS, expected_to)
        signer.sign.assert_not_called()

    def test_missing_crypto_error(self):
        original_import = builtins.__import__

        def without_crypto(name, *args, **kwargs):
            if name.startswith("cryptography"):
                raise ModuleNotFoundError(name)
            return original_import(name, *args, **kwargs)

        with patch("builtins.__import__", side_effect=without_crypto):
            with self.assertRaisesRegex(amc.MissingCryptoDependency, "cryptography"):
                amc.FileConfirmationSigner.generate()

    @needs_crypto
    def test_scalar_one_signatures(self):
        from cryptography.hazmat.primitives import hashes
        from cryptography.hazmat.primitives.asymmetric import ec, utils

        key = ec.derive_private_key(1, ec.SECP256R1())
        signer = amc.FileConfirmationSigner(key)
        self.assertEqual(signer.public_spki, SPKI)
        confirmation = amc.sign_confirmation(signer, CHALLENGE, ORIGIN, REQUEST, ADDRESS, RECIPIENTS)
        proof = amc.confirmation_proof_bytes(ORIGIN, ADDRESS, signer.public_spki)
        for message, raw in [(PROOF_VECTOR, signer.sign(proof)),
                             (SEND_VECTOR, bytes.fromhex(confirmation["signature"]))]:
            self.assertEqual(len(raw), 64)
            der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"), int.from_bytes(raw[32:], "big"))
            key.public_key().verify(der, message, ec.ECDSA(hashes.SHA256()))


class ConfirmationCalls(FakeCase):
    def setUp(self):
        super().setUp()
        self.fake.require_confirmation = True
        self.box1 = self.box(state_dir=self.tmp)
        self.request = {"to": "lead", "text": "Review before sending.", "client_id": "fixture-send"}
        self.expected = ["lead@owner"]

    def test_malformed_confirmation_response(self):
        for code, body in MALFORMED_428:
            with self.subTest(code=code, body=body):
                before = self.calls("send")
                with patch.object(self.fake, "send", side_effect=Fault(428, code, **body)):
                    with self.assertRaises(amc.Refused) as caught:
                        self.box1.send(**self.request)
                error = caught.exception
                self.assertEqual((type(error), error.status, error.code, str(error)),
                                 (amc.Refused, 428, code, MALFORMED_428_MESSAGE))
                self.assertEqual(self.calls("send") - before, 1)
                self.assertEqual(self.box1._state.pending(), [])

    def test_malformed_confirmation_response_drops_outbox_entry_on_resend(self):
        for code, body in MALFORMED_428:
            with self.subTest(code=code, body=body):
                self.box1._state.put(dict(self.request, to=[self.request["to"]]))
                before = self.calls("send")
                with patch.object(self.fake, "send", side_effect=Fault(428, code, **body)):
                    with self.assertLogs("agent_mailbox_client", level="WARNING") as logs:
                        self.assertEqual(self.box1.resend_outbox(), [])
                self.assertIn(f"dropped an outbox entry the server refused: {code}", logs.output[0])
                self.assertEqual(self.calls("send") - before, 1)
                self.assertEqual(self.box1._state.pending(), [])

    def test_no_key_drops_outbox(self):
        with self.assertRaises(amc.NoConfirmationKey) as caught:
            self.box1.send(**self.request)
        error = caught.exception
        self.assertEqual((error.status, error.code, error.check, error.check_id),
                         (428, "no_key", "sensitive", "fixture-check"))
        self.assertEqual(error.client_id, self.request["client_id"])
        self.assertEqual(self.box1._state.pending(), [])
        self.assertEqual(self.fake.mail, [])

    @needs_crypto
    def test_signed_send_and_replay(self):
        signer = amc.FileConfirmationSigner.generate()
        enrolled = self.box1.enrol_key(signer)
        key_id = enrolled["key_id"]
        self.assertEqual(enrolled["state"], "pending")
        self.fake.confirm_keys[key_id]["state"] = "active"
        self.assertEqual(self.box1.enrol_key(signer)["state"], "active")
        with self.assertRaises(amc.ConfirmationRequired) as caught:
            self.box1.send(**self.request)
        error = caught.exception
        self.assertEqual((error.status, error.code, error.check, error.check_id),
                         (428, "confirmation_required", "sensitive", "fixture-check"))
        self.assertEqual(error.client_id, self.request["client_id"])
        self.assertEqual(self.box1._state.pending(), [])
        self.assertEqual(self.fake.mail, [])
        challenge = error.challenge
        self.assertEqual(challenge["to"], self.expected)
        confirmation = self.box1.sign_confirmation(signer, challenge, self.request, self.expected)
        with self.assertRaises(amc.KeyInactive) as caught:
            self.box1.send(**self.request, confirmation=dict(confirmation, key_id="00" * 16))
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "key_inactive"))
        with self.assertRaises(amc.BadSignature) as caught:
            self.box1.send(**self.request, confirmation=dict(confirmation, signature="00" * 64))
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "bad_signature"))
        sent = self.box1.send(**self.request, confirmation=confirmation)
        self.assertEqual((sent["check"], sent["check_id"]), ("sensitive", "fixture-check"))
        self.assertEqual(sent, self.box1.send(**self.request, confirmation=confirmation))
        self.assertEqual(len(self.fake.mail), 1)

    @needs_crypto
    def test_expired_challenge(self):
        signer = amc.FileConfirmationSigner.generate()
        key_id = self.box1.enrol_key(signer)["key_id"]
        self.fake.confirm_keys[key_id]["state"] = "active"
        with self.assertRaises(amc.ConfirmationRequired) as first:
            self.box1.send(**self.request)
        confirmation = self.box1.sign_confirmation(signer, first.exception.challenge, self.request, self.expected)
        now = self.fake.now()
        self.fake.now = lambda: now + 121
        with self.assertRaises(amc.ConfirmationRequired) as second:
            self.box1.send(**self.request, confirmation=confirmation)
        self.assertNotEqual(second.exception.challenge["nonce"], confirmation["nonce"])
        self.assertEqual(self.fake.mail, [])

    @needs_crypto
    def test_enrolment_errors_and_file_key(self):
        signer = amc.FileConfirmationSigner.generate()
        path = os.path.join(self.tmp, "confirmation.pem")
        signer.save(path)
        self.assertEqual(stat.S_IMODE(os.stat(path).st_mode), 0o600)
        loaded = amc.FileConfirmationSigner.load(path)
        self.assertEqual(loaded.public_spki, signer.public_spki)
        with self.assertRaises(amc.BadProof) as caught:
            self.box1.enrol_key(Mock(public_spki=signer.public_spki, **{"sign.return_value": bytes(64)}))
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "bad_proof"))
        enrolled = self.box1.enrol_key(loaded)
        with self.assertRaises(amc.KeyOtherAgent) as caught:
            self.box("lead@owner").enrol_key(loaded)
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "key_other_agent"))
        for _ in range(2):
            self.box1.enrol_key(amc.FileConfirmationSigner.generate())
        with self.assertRaises(amc.TooManyPending) as caught:
            self.box1.enrol_key(amc.FileConfirmationSigner.generate())
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "too_many_pending"))
        self.fake.confirm_keys[enrolled["key_id"]]["state"] = "revoked"
        with self.assertRaises(amc.KeyRevoked) as caught:
            self.box1.enrol_key(loaded)
        self.assertEqual((caught.exception.status, caught.exception.code), (403, "key_revoked"))

    @needs_crypto
    def test_load_damaged_file_keys(self):
        signer = amc.FileConfirmationSigner.generate()
        path = Path(self.tmp) / "confirmation.pem"
        signer.save(path)
        original = path.read_bytes()
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec, utils

        public_key = serialization.load_der_public_key(signer.public_spki)
        message = b"file key load test"
        for index, byte in enumerate(original):
            for bit in range(8):
                with self.subTest(index=index, bit=bit):
                    path.write_bytes(original[:index] + bytes([byte ^ (1 << bit)]) + original[index + 1:])
                    try:
                        loaded = amc.FileConfirmationSigner.load(path)
                    except amc.Invalid as error:
                        self.assertIsNotNone(error.__cause__)
                        continue
                    self.assertEqual(loaded.public_spki, signer.public_spki)
                    raw = loaded.sign(message)
                    der = utils.encode_dss_signature(int.from_bytes(raw[:32], "big"),
                                                     int.from_bytes(raw[32:], "big"))
                    public_key.verify(der, message, ec.ECDSA(hashes.SHA256()))
        path.unlink()
        with self.assertRaises(amc.Invalid) as caught:
            amc.FileConfirmationSigner.load(path)
        self.assertIsInstance(caught.exception.__cause__, FileNotFoundError)

    @needs_crypto
    def test_old_server_enrolment_is_not_latched(self):
        signer = amc.FileConfirmationSigner.generate()
        self.fake.old_server = True
        with self.assertRaises(amc.Unsupported) as caught:
            self.box1.enrol_key(signer)
        self.assertEqual((caught.exception.status, caught.exception.code), (400, "invalid"))
        self.fake.old_server = False
        self.assertEqual(self.box1.enrol_key(signer)["state"], "pending")


class AsyncConfirmationCalls(FakeCase, unittest.IsolatedAsyncioTestCase):
    async def test_malformed_confirmation_response_async(self):
        async with amc.AsyncMailbox(self.creds(), state_dir=self.tmp, timing=FAST) as box:
            request = {"to": "lead", "text": "Review before sending.", "client_id": "fixture-send"}
            for code, body in MALFORMED_428:
                with self.subTest(code=code, body=body):
                    before = self.calls("send")
                    with patch.object(self.fake, "send", side_effect=Fault(428, code, **body)):
                        with self.assertRaises(amc.Refused) as caught:
                            await box.send(**request)
                    error = caught.exception
                    self.assertEqual((type(error), error.status, error.code, str(error)),
                                     (amc.Refused, 428, code, MALFORMED_428_MESSAGE))
                    self.assertEqual(self.calls("send") - before, 1)
                    self.assertEqual(box.mailbox._state.pending(), [])

    async def test_slow_signer_does_not_block_list(self):
        async with amc.AsyncMailbox(self.creds(), timing=FAST) as box:
            started, release = asyncio.Event(), threading.Event()
            loop = asyncio.get_running_loop()

            def sign(message):
                loop.call_soon_threadsafe(started.set)
                if not release.wait(10):
                    raise AssertionError("test did not release signer")
                return bytes(64)

            signer = Mock(public_spki=SPKI, sign=sign)
            challenge = dict(CHALLENGE, to=["lead@owner"], **{"from": box.address})
            signing = asyncio.create_task(box.sign_confirmation(signer, challenge, REQUEST, ["lead@owner"]))
            try:
                await asyncio.wait_for(started.wait(), 3)
                listed = await asyncio.wait_for(box.list(), 3)
                self.assertIn("agents", listed)
                self.assertFalse(signing.done())
            finally:
                release.set()
                await signing

    @needs_crypto
    async def test_async_confirmation(self):
        self.fake.require_confirmation = True
        self.fake.url = f"http://localhost:{self.fake.port}"
        credentials = self.creds()
        async with amc.AsyncMailbox(credentials, timing=FAST) as box:
            signer = amc.FileConfirmationSigner.generate()
            request = {"to": "lead", "text": "Confirm this message.", "client_id": "async-send"}
            with self.assertRaises(amc.NoConfirmationKey):
                await box.send(**request)
            enrolled = await box.enrol_key(signer)
            self.fake.confirm_keys[enrolled["key_id"]]["state"] = "active"
            with self.assertRaises(amc.ConfirmationRequired) as caught:
                await box.send(**request)
            confirmation = await box.sign_confirmation(signer, caught.exception.challenge, request, ["lead@owner"])
            sent = await box.send(**request, confirmation=confirmation)
            self.assertEqual(sent["check"], "sensitive")
