"""Offline access policy checks. Only the round trip needs full scrypt work."""

from dataclasses import FrozenInstanceError
import hashlib
import json
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import make_mocked_request

import app_access as access
import app_sessions


WID = "1a" * 12
OTHER = "2b" * 12


class AppAccessTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.state / (WID + ".access")

    def test_real_scrypt_exact_unicode_and_private_output(self):
        password = "  café " + secrets.token_hex(8) + " \U0001F426 "
        with patch("app_access.hashlib.scrypt", wraps=hashlib.scrypt) as derive:
            access.set_password(self.state, WID, password)
            policy = access.read(self.state, WID)
            derive.assert_called_once_with(password.encode(), salt=policy.salt, n=131072, r=8,
                                           p=1, dklen=32, maxmem=256 * 1024 * 1024)
        self.assertEqual(policy.mode, "password")
        self.assertTrue(access.verify(policy, password))
        self.assertFalse(access.verify(policy, password.strip()))
        self.assertNotIn(password, self.path.read_text())
        for value in (password, policy.salt.hex(), policy.digest.hex(), repr(policy.digest)):
            self.assertNotIn(value, repr(policy))
        if os.name == "posix":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)
        with self.assertRaises(FrozenInstanceError):
            policy.mode = "builtin"

    def test_changes_invalidate_sessions_without_changing_other_apps(self):
        password = secrets.token_urlsafe(24)
        access.set_builtin(self.state, OTHER)
        independent = access.read(self.state, OTHER)
        with patch("app_access._derive", return_value=b"x" * 32):
            access.set_password(self.state, WID, password)
            first = access.read(self.state, WID)
            access.set_password(self.state, WID, password)
            second = access.read(self.state, WID)
        self.assertNotEqual(first.salt, second.salt)
        access.set_builtin(self.state, WID)
        third = access.read(self.state, WID)
        access.set_builtin(self.state, WID)
        fourth = access.read(self.state, WID)
        self.assertEqual(len({p.revision for p in (first, second, third, fourth)}), 4)
        self.assertEqual(access.mode(self.state, WID), "builtin")
        self.assertFalse(access.verify(fourth, password))
        self.assertNotIn("digest", self.path.read_text())
        self.assertEqual(access.read(self.state, OTHER), independent)

    def test_password_bounds_and_no_owner_fallback(self):
        secret = secrets.token_urlsafe(32)
        path = self.state / "public-password"
        path.write_bytes(secret.encode() + b"\n")
        path.chmod(0o600)
        self.assertEqual(access.mode(self.state, WID), "unset")
        self.assertFalse(access.verify(access.read(self.state, WID), secret))
        with patch("app_access._derive", return_value=b"x" * 32) as derive:
            for bad in (None, "", "a" * 14, "a" * 129, " \u2003" * 10, secret,
                        secret + "\x00", secret + "\n", secret + "\x85", secret + "\ud800"):
                with self.assertRaises(ValueError):
                    access.set_password(self.state, WID, bad)
            derive.assert_not_called()
            self.assertFalse(self.path.exists())
            for valid in ("\U0001F642" * 15, "é" * 128, " " + secret + " "):
                access.set_password(self.state, WID, valid)
                self.assertEqual(derive.call_args.args[0], valid.encode())

    def test_explicit_public_mode_has_no_credentials_and_is_isolated(self):
        access.set_builtin(self.state, OTHER)
        independent = access.read(self.state, OTHER)
        password = secrets.token_urlsafe(24)
        with patch("app_access._derive", return_value=b"x" * 32):
            access.set_password(self.state, WID, password)
        previous = access.read(self.state, WID)
        access.set_public(self.state, WID)
        public = access.read(self.state, WID)
        self.assertEqual(public.mode, "public")
        self.assertNotEqual(public.revision, previous.revision)
        self.assertFalse(access.verify(public, password))
        self.assertEqual(json.loads(self.path.read_text()), {"mode": "public", "revision": public.revision})
        self.assertEqual(access.read(self.state, OTHER), independent)
        self.path.write_text(json.dumps({"mode": "public", "revision": public.revision, "salt": "legacy"}))
        self.assertEqual(access.read(self.state, WID), access.UNSET)

    def test_invalid_ids_and_malformed_files_deny_access(self):
        for bad_id in ("../" + WID, WID + "/x", "g" * 24, WID[:-1], WID + "\n", None):
            for action in (access.mode, access.read, access.set_builtin, access.set_public):
                with self.assertRaises(ValueError):
                    action(self.state, bad_id)
            with self.assertRaises(ValueError):
                access.set_password(self.state, bad_id, secrets.token_urlsafe(24))
        access.set_builtin(self.state, WID)
        original = self.path.read_text()
        for data in ("", "[]", "null", "{", '{"mode":"builtin"}',
                     '{"mode":"password",' + original[1:],
                     original.replace("builtin", "password"), original.replace("builtin", "unknown"),
                     original[:-1] + ',"password":"invalid"}',
                     json.dumps({"mode": "builtin", "revision": ["unexpected"]})):
            self.path.write_text(data)
            self.assertEqual(access.mode(self.state, WID), "unset")

    def test_failed_replace_preserves_prior_revision_and_cleans_up_temp(self):
        access.set_builtin(self.state, WID)
        original = self.path.read_bytes()
        with patch("app_access.os.replace", side_effect=OSError), self.assertRaises(OSError):
            access.set_builtin(self.state, WID)
        self.assertEqual(self.path.read_bytes(), original)
        self.assertEqual(list(self.state.iterdir()), [self.path])

    @unittest.skipUnless(os.name == "posix", "requires POSIX file permissions")
    def test_refuse_unsafe_files_and_linked_directory(self):
        access.set_builtin(self.state, WID)
        saved = self.path.read_bytes()
        other = self.state / "other"
        self.path.rename(other)
        for create in (self.path.symlink_to, self.path.hardlink_to):
            create(other)
            self.assertEqual(access.mode(self.state, WID), "unset")
            with self.assertRaises(ValueError):
                access.set_builtin(self.state, WID)
            self.path.unlink()
            self.assertEqual(other.read_bytes(), saved)
        other.rename(self.path)
        link = self.state / "linked"
        link.symlink_to(self.state, target_is_directory=True)
        self.assertEqual(access.mode(link, WID), "unset")
        with self.assertRaises(ValueError):
            access.set_builtin(link, WID)
        (self.state / "public-password").symlink_to(self.path)
        with self.assertRaises(ValueError):
            access.set_password(self.state, WID, secrets.token_urlsafe(24))
        self.path.chmod(0o644)
        self.assertEqual(access.mode(self.state, WID), "unset")


class PublicSessionTests(unittest.IsolatedAsyncioTestCase):
    async def test_public_access_skips_login_and_expires_when_policy_changes(self):
        state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("app_sessions.routes._read", return_value={"8700": WID}))
        stopped = self.enterContext(patch("app_sessions.workers.is_stopped", return_value=False))
        sessions = app_sessions.AppSessions(state, public=True)
        request = make_mocked_request("GET", "/apps/demo/api/tasks")
        args = (request, "8700", "/apps/demo/")
        with self.assertRaises(web.HTTPForbidden):
            await sessions.authorize(*args)
        access.set_public(state, WID)
        session = await sessions.authorize(*args)
        self.assertIsInstance(session, app_sessions.Session)
        self.assertIs(sessions.current(session.sid, "8700"), session)
        with self.assertRaises(web.HTTPNotFound):
            await sessions.authorize(*args, action="login")
        stopped.return_value = True
        with self.assertRaises(web.HTTPServiceUnavailable):
            await sessions.authorize(*args)
        stopped.return_value = False
        with patch("app_access._derive", return_value=b"x" * 32):
            access.set_password(state, WID, secrets.token_urlsafe(24))
        self.assertIsNone(sessions.current(session.sid, "8700"))
        with self.assertRaises(web.HTTPUnauthorized):
            await sessions.authorize(*args)
