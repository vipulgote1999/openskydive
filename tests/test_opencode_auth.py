import json
import os
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from openskydive.opencode_auth import load_opencode_go_key


def make_db(path: Path, rows, *, mode=0o600):
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(str(path))
    try:
        conn.execute(
            "CREATE TABLE credential ("
            "id TEXT, integration_id TEXT, label TEXT, value TEXT, "
            "connector_id TEXT, method_id TEXT, active INTEGER, "
            "time_created INTEGER, time_updated INTEGER)")
        for idx, (integration_id, value, active) in enumerate(rows, 1):
            if not isinstance(value, str):
                value = json.dumps(value)
            conn.execute(
                "INSERT INTO credential VALUES (?, ?, ?, ?, NULL, NULL, ?, ?, ?)",
                (f"id-{idx}", integration_id, "test", value,
                 active, idx, idx))
        conn.commit()
    finally:
        conn.close()
    os.chmod(path, mode)
    return path


class TestOpenCodeAuth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.db = self.dir / "opencode.db"
        self._saved_opt = os.environ.pop("OPENSKYDIVE_NO_OPENCODE_AUTH", None)

    def tearDown(self):
        if self._saved_opt is None:
            os.environ.pop("OPENSKYDIVE_NO_OPENCODE_AUTH", None)
        else:
            os.environ["OPENSKYDIVE_NO_OPENCODE_AUTH"] = self._saved_opt
        self.tmp.cleanup()

    def _oauth(self, token="tok-oauth-123456", expires=None, **extra):
        now = time.time()
        expires = now + 3600 if expires is None else expires
        data = {"type": "oauth", "access": token, "refresh": "refresh-secret",
                "expires": expires}
        data.update(extra)
        return data

    def test_valid_oauth_preferred_over_static_key(self):
        make_db(self.db, [
            ("opencode-go", {"type": "key", "key": "static-key-123456"}, 1),
            ("opencode", self._oauth("oauth-token-abcdef"), 1),
        ])
        result = load_opencode_go_key(self.db)
        self.assertEqual(result, (
            "oauth-token-abcdef", "opencode-auth:opencode.oauth"))

    def test_expired_oauth_falls_back_to_static_key(self):
        now = time.time()
        make_db(self.db, [
            ("opencode", self._oauth(expires=now - 3600), 1),
            ("opencode-go", {"type": "key", "key": "static-key-123456"}, 1),
        ])
        result = load_opencode_go_key(self.db, now=now)
        self.assertEqual(result, (
            "static-key-123456", "opencode-auth:opencode-go.key"))

    def test_expired_oauth_without_static_key_returns_none(self):
        now = time.time()
        make_db(self.db, [
            ("opencode", self._oauth(expires=now - 3600), 1),
        ])
        self.assertIsNone(load_opencode_go_key(self.db, now=now))

    def test_near_expiry_skew(self):
        now = time.time()
        make_db(self.db, [
            ("opencode", self._oauth(token="near-token-123456",
                                     expires=now - 30), 1),
            ("opencode-go", {"type": "key", "key": "static-key-123456"}, 1),
        ])
        result = load_opencode_go_key(self.db, now=now)
        self.assertEqual(result[0], "near-token-123456")
        make_db(self.db, [
            ("opencode", self._oauth(token="near-token-123456",
                                     expires=now - 120), 1),
        ])
        self.assertIsNone(load_opencode_go_key(self.db, now=now))

    def test_expires_seconds_and_milliseconds(self):
        now = time.time()
        make_db(self.db, [
            ("opencode", self._oauth(token="sec-token-123456",
                                     expires=now + 3600), 1),
        ])
        self.assertEqual(load_opencode_go_key(self.db, now=now)[0],
                         "sec-token-123456")
        make_db(self.db, [
            ("opencode", self._oauth(token="ms-token-123456",
                                     expires=(now + 3600) * 1000), 1),
        ])
        self.assertEqual(load_opencode_go_key(self.db, now=now)[0],
                         "ms-token-123456")

    def test_inactive_row_and_bad_shapes_return_none(self):
        now = time.time()
        cases = [
            [("opencode", self._oauth(), 0)],
            [("opencode", "not json", 1)],
            [("opencode", json.dumps(["not", "dict"]), 1)],
            [("opencode", {"type": "oauth", "expires": now + 3600}, 1)],
            [("opencode", {"type": "key", "key": "not-oauth"}, 1)],
            [("opencode", {"type": "oauth", "access": "tok\nbad",
                           "expires": now + 3600}, 1)],
            [("opencode-go", {"type": "key", "key": ""}, 1)],
            [("opencode-go", {"type": "key", "key": "x" * 9000}, 1)],
            [("other", {"type": "key", "key": "other-key-123456"}, 1)],
        ]
        for idx, rows in enumerate(cases):
            with self.subTest(case=idx):
                db = self.dir / f"bad-{idx}.db"
                make_db(db, rows)
                self.assertIsNone(load_opencode_go_key(db, now=now))

    def test_missing_file_and_missing_table_return_none(self):
        self.assertIsNone(load_opencode_go_key(self.dir / "nope.db"))
        conn = sqlite3.connect(str(self.db))
        try:
            conn.execute("CREATE TABLE unrelated (x INTEGER)")
            conn.commit()
        finally:
            conn.close()
        os.chmod(self.db, 0o600)
        self.assertIsNone(load_opencode_go_key(self.db))

    def test_insecure_permissions_symlink_and_owner_rejected(self):
        make_db(self.db, [("opencode", self._oauth(), 1)], mode=0o644)
        self.assertIsNone(load_opencode_go_key(self.db))
        os.chmod(self.db, 0o600)
        link = self.dir / "link.db"
        link.symlink_to(self.db)
        self.assertIsNone(load_opencode_go_key(link))
        # Wrong owner via mocked lstat.
        real_lstat = os.lstat
        def fake_lstat(path):
            st = real_lstat(path)
            if Path(path) == self.db:
                class Stat:
                    pass
                fake = Stat()
                for attr in dir(st):
                    if attr.startswith("st_"):
                        try:
                            setattr(fake, attr, getattr(st, attr))
                        except Exception:
                            pass
                fake.st_uid = st.st_uid + 1
                fake.st_mode = st.st_mode
                return fake
            return st
        with mock.patch("openskydive.opencode_auth.os.lstat",
                        side_effect=fake_lstat):
            self.assertIsNone(load_opencode_go_key(self.db))

    def test_opt_out_returns_none_without_opening_database(self):
        make_db(self.db, [("opencode", self._oauth(), 1)])
        os.environ["OPENSKYDIVE_NO_OPENCODE_AUTH"] = "1"
        with mock.patch("openskydive.opencode_auth.sqlite3.connect",
                        side_effect=AssertionError("must not open")) as conn:
            self.assertIsNone(load_opencode_go_key(self.db))
        conn.assert_not_called()

    def test_default_path_resolution_and_corrupt_db_do_not_raise(self):
        bad = self.dir / "corrupt.db"
        bad.write_bytes(b"not a sqlite database")
        os.chmod(bad, 0o600)
        self.assertIsNone(load_opencode_go_key(bad))
        with mock.patch.dict(os.environ,
                             {"XDG_DATA_HOME": str(self.dir / "data")}):
            self.assertIsNone(load_opencode_go_key())

    def test_loader_does_not_log_or_print_token(self):
        token = "tok-super-secret-value"
        make_db(self.db, [("opencode", self._oauth(token), 1)])
        import io
        from contextlib import redirect_stderr, redirect_stdout
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            result = load_opencode_go_key(self.db)
        self.assertEqual(result[0], token)
        self.assertNotIn(token, out.getvalue())
        self.assertNotIn(token, err.getvalue())
        self.assertNotIn(token, result[1])
        self.assertNotIn("tok-", result[1])


if __name__ == "__main__":
    unittest.main()
