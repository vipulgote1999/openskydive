import os
import time
import unittest
from unittest.mock import patch

from openskydive.redact import (
    MARK,
    MAX_SCAN,
    SECURE_WINDOW,
    configured_secrets,
    is_sensitive_window_title,
    redact,
    redact_window_context,
    remember_env,
)


class TestRedact(unittest.TestCase):
    def test_configured_env_key_scrubbed(self):
        key = "sk-live-abcdefghijklmnop1234"
        with patch.dict(os.environ, {"OPENAI_API_KEY": key}, clear=True):
            self.assertEqual(
                redact(f"upstream rejected key {key} (HTTP 401)"),
                f"upstream rejected key {MARK} (HTTP 401)",
            )

    def test_suffix_env_key_scrubbed(self):
        secret = "srv-token-abcdefgh1234"
        with patch.dict(os.environ, {"MY_SERVICE_TOKEN": secret}, clear=True):
            self.assertIn(secret, configured_secrets())
            self.assertEqual(redact(f"leaked {secret}"), f"leaked {MARK}")

    def test_remember_env_scrubbed(self):
        secret = "remembered-secret-value"
        with patch.dict(os.environ, {"CUSTOM_VAR_FOR_REDACT": secret}, clear=True):
            remember_env("CUSTOM_VAR_FOR_REDACT")
            self.assertIn(secret, configured_secrets())
            self.assertEqual(redact(f"value {secret}!"), f"value {MARK}!")

    def test_extra_value_scrubbed(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                redact("authorization failed: hunter2-secret", extra=("hunter2-secret",)),
                f"authorization failed: {MARK}",
            )

    def test_longest_first_overlap(self):
        longer = "supersecret-tail-1234"
        shorter = "supersecret"
        with patch.dict(
            os.environ,
            {"ALPHA_SECRET": longer, "BETA_SECRET": shorter},
            clear=True,
        ):
            self.assertEqual(
                redact(f"token={longer} end"),
                f"token={MARK} end",
            )
            # extra shorter value must not eat a prefix of the env longer one
            self.assertEqual(
                redact(f"token {longer}", extra=(shorter,)),
                f"token {MARK}",
            )

    def test_authorization_bearer_and_basic(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                redact("Authorization: Bearer abcdefghijklmnop"),
                f"Authorization: Bearer {MARK}",
            )
            self.assertEqual(
                redact("authorization: Basic dXNlcjpwYXNzd29yZA=="),
                f"authorization: Basic {MARK}",
            )
            self.assertEqual(
                redact('{"Authorization": "Bearer abcdef123456"}'),
                f'{{"Authorization": "Bearer {MARK}"}}',
            )

    def test_url_credentials(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(
                redact("proxy http://alice:s3cr3t@proxy.example:8080/path failed"),
                f"proxy http://{MARK}@proxy.example:8080/path failed",
            )
            self.assertEqual(
                redact("https://host/path?next=https://u:p@other.example/x"),
                f"https://host/path?next=https://{MARK}@other.example/x",
            )

    def test_query_params_and_signed_url(self):
        with patch.dict(os.environ, {}, clear=True):
            cases = [
                ("https://api.example/v1?key=plainvalue123&x=1",
                 f"https://api.example/v1?key={MARK}&x=1"),
                ("https://api.example/v1?api_key=plainvalue123&x=1",
                 f"https://api.example/v1?api_key={MARK}&x=1"),
                ("https://api.example/v1?access_token=plainvalue123&x=1",
                 f"https://api.example/v1?access_token={MARK}&x=1"),
                ("https://api.example/v1?token=plainvalue123&x=1",
                 f"https://api.example/v1?token={MARK}&x=1"),
                ("https://api.example/v1?secret=plainvalue123&x=1",
                 f"https://api.example/v1?secret={MARK}&x=1"),
                ("https://api.example/v1?signature=plainvalue123&x=1",
                 f"https://api.example/v1?signature={MARK}&x=1"),
                ("https://api.example/v1?sig=plainvalue123&x=1",
                 f"https://api.example/v1?sig={MARK}&x=1"),
                ("https://bucket.s3.example/obj?X-Amz-Signature=deadbeef1234&X-Amz-Expires=60",
                 f"https://bucket.s3.example/obj?X-Amz-Signature={MARK}&X-Amz-Expires=60"),
            ]
            for text, expected in cases:
                self.assertEqual(redact(text), expected, text)

    def test_key_shaped_tokens(self):
        with patch.dict(os.environ, {}, clear=True):
            tokens = [
                "sk-proj-abcdefgh12345678",
                "sk-ant-api03-abcdefgh123456",
                "sk-or-v1-abcdefgh12345678",
                "xoxb-1234567890-abcdefgh",
                "AIzaSyA1234567890abcdef",
                "vck_1234567890abcdef",
                "ghp_1234567890abcdef",
                "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.signature123",
            ]
            for token in tokens:
                self.assertEqual(redact(f"leaked {token} end"), f"leaked {MARK} end", token)

    def test_generic_assignments(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(redact("api_key=abcdef123456"), f"api_key={MARK}")
            self.assertEqual(redact("x-api-key: abcdef123456"), f"x-api-key: {MARK}")
            self.assertEqual(redact("password=hunter2"), f"password={MARK}")

    def test_labelled_credentials_redacted(self):
        with patch.dict(os.environ, {}, clear=True):
            cases = [
                ("private_key=abcdef123456", f"private_key={MARK}"),
                ('"private_key": "abcdef123456"',
                 f'"private_key": "{MARK}"'),
                ("secret_key=abcdef123456", f"secret_key={MARK}"),
                ("secret_access_key=abcdef123456",
                 f"secret_access_key={MARK}"),
                ("auth_token=abcdef123456", f"auth_token={MARK}"),
                ("session_token=abcdef123456", f"session_token={MARK}"),
                ("X-Auth-Token: abcdef123456",
                 f"X-Auth-Token: {MARK}"),
                ("PRIVATE-TOKEN: glpat-abcdef123456",
                 f"PRIVATE-TOKEN: {MARK}"),
                ("AWS_ACCESS_KEY_ID=AKIAIOSFODNN7EXAMPLE",
                 f"AWS_ACCESS_KEY_ID={MARK}"),
                ("aws_secret_access_key = "
                 "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
                 f"aws_secret_access_key = {MARK}"),
                ("leaked AKIAIOSFODNN7EXAMPLE end",
                 f"leaked {MARK} end"),
                ("Cookie: sessionid=abcdef123456; csrf=xyz789",
                 f"Cookie: {MARK}"),
                ('"Set-Cookie": "sid=abcdef123456; Path=/"',
                 f'"Set-Cookie": "{MARK}"'),
            ]
            for text, expected in cases:
                self.assertEqual(redact(text), expected, text)

    def test_labelled_credentials_min_length_and_prose(self):
        with patch.dict(os.environ, {}, clear=True):
            for text in [
                "password is too short",
                "password=abc",
                "auth_token=12345",
                "private_key=short",
                "secret_key: 12345",
                "Cookie: short",
            ]:
                self.assertEqual(redact(text), text, text)

    def test_pem_private_key_blocks_redacted(self):
        blocks = [
            "-----BEGIN PRIVATE KEY-----\n"
            "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7\n"
            "-----END PRIVATE KEY-----",
            "-----BEGIN RSA PRIVATE KEY-----\n"
            "MIIEowIBAAKCAQEA\n"
            "-----END RSA PRIVATE KEY-----",
            "-----BEGIN EC PRIVATE KEY-----\n"
            "MHcCAQEEIabcdef\n"
            "-----END EC PRIVATE KEY-----",
            "-----BEGIN OPENSSH PRIVATE KEY-----\n"
            "b3BlbnNzaC1rZXktdjEAAAA\n"
            "-----END OPENSSH PRIVATE KEY-----",
            "-----BEGIN ENCRYPTED PRIVATE KEY-----\n"
            "MIIFDjBABgkqhkiG9w0BBQ0w\n"
            "-----END ENCRYPTED PRIVATE KEY-----",
            "-----BEGIN PGP PRIVATE KEY BLOCK-----\n"
            "lQOYBF1234567890abcdef\n"
            "-----END PGP PRIVATE KEY BLOCK-----",
        ]
        with patch.dict(os.environ, {}, clear=True):
            for block in blocks:
                self.assertEqual(redact(f"before\n{block}\nafter"),
                                 f"before\n{MARK}\nafter", block)
            combined = (f"first {blocks[0]} middle {blocks[1]} last")
            self.assertEqual(redact(combined),
                             f"first {MARK} middle {MARK} last")
            truncated = (
                "provider error:\n"
                "-----BEGIN OPENSSH PRIVATE KEY-----\n"
                "b3BlbnNzaC1rZXktdjEAAAA")
            self.assertEqual(redact(truncated),
                             f"provider error:\n{MARK}")
            cert = ("-----BEGIN CERTIFICATE-----\n"
                    "MIIBszCCAVugAwIBAgIJ\n"
                    "-----END CERTIFICATE-----")
            self.assertEqual(redact(cert), cert)

    def test_safe_text_unchanged(self):
        safe = [
            "request failed: HTTP 429 rate limit",
            "click at 42,77",
            "sk-learn docs",
            "short words: a b c d",
            "path /v1/models/gemini-2 returned 404",
            "the password policy is strict",
            "password is too short",
            "retry after 30s (attempt 2)",
        ]
        with patch.dict(os.environ, {}, clear=True):
            for text in safe:
                self.assertEqual(redact(text), text, text)

    def test_data_urls_and_base64_unchanged(self):
        data = (
            "data:image/png;base64,"
            "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8"
        )
        html = f'<img src="{data}" alt="pixel">'
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(redact(html), html)
            self.assertEqual(redact(data), data)

    def test_short_env_and_extra_values_ignored(self):
        with patch.dict(
            os.environ,
            {"OPENAI_API_KEY": "short", "TINY_TOKEN": "1234567"},
            clear=True,
        ):
            self.assertEqual(configured_secrets(), [])
            self.assertEqual(redact("short 1234567"), "short 1234567")
            self.assertEqual(redact("short value", extra=("short", "1234567")),
                             "short value")

    def test_non_string_and_empty(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "long-secret-key"}, clear=True):
            self.assertEqual(redact(""), "")
            self.assertIsNone(redact(None))
            self.assertEqual(redact(b"long-secret-key"), b"long-secret-key")
            self.assertEqual(redact(12345), 12345)
            self.assertEqual(redact([]), [])
            self.assertEqual(redact("long-secret-key", extra=("bad", None, 42)),
                             MARK)

    def test_sensitive_window_title_detection_is_conservative(self):
        sensitive = [
            "Password",
            "Enter password",
            "passcode prompt",
            "Passphrase",
            "Change Password - Settings",
            "Sign in",
            "Sign In — Google",
            "Sign-in",
            "Log in to Slack",
            "login",
            "Log-In",
            "Authentication Required",
            "Authenticate",
            "Credentials",
            "Credential Manager",
            "Secret",
        ]
        safe = [
            "",
            "Untitled Document",
            "Passenger",
            "Secretary - Notes",
            "Logging in production",
            "Catalog initial",
            "Word",
            "Sign",
            "The passwordless future",
            "github.com/org/repo",
            None,
            42,
        ]
        for title in sensitive:
            self.assertTrue(is_sensitive_window_title(title), title)
        for title in safe:
            self.assertFalse(is_sensitive_window_title(title), title)

    def test_window_context_masks_sensitive_and_redacts_secrets(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertEqual(redact_window_context("Password"), SECURE_WINDOW)
            self.assertEqual(redact_window_context("Sign in"), SECURE_WINDOW)
            self.assertEqual(
                redact_window_context("Leaked sk-proj-abcdefgh12345678"),
                f"Leaked {MARK}",
            )
            ctx = {
                "title": "Enter password",
                "app": "Firefox",
                "url": "https://user:pass@example.com/?token=abc123",
                "nested": ["Log in", "Terminal - sk-proj-abcdefgh12345678"],
                "count": 3,
            }
            out = redact_window_context(ctx)
            self.assertEqual(out["title"], SECURE_WINDOW)
            self.assertEqual(out["app"], "Firefox")
            self.assertEqual(out["url"],
                             f"https://{MARK}@example.com/?token={MARK}")
            self.assertEqual(out["nested"],
                             [SECURE_WINDOW, f"Terminal - {MARK}"])
            self.assertEqual(out["count"], 3)
            self.assertEqual(
                redact_window_context(("Password", "Editor")),
                (SECURE_WINDOW, "Editor"),
            )
            self.assertEqual(
                redact_window_context("secret-value-12345",
                                      extra=("secret-value-12345",)),
                SECURE_WINDOW,
            )
            # Sensitive title text (even if it looks like a secret) is hidden.
            self.assertEqual(
                redact_window_context("Password sk-proj-abcdefgh12345678"),
                SECURE_WINDOW,
            )
            # Existing redact semantics remain intact.
            self.assertEqual(redact("https://h/?token=abc123"),
                             f"https://h/?token={MARK}")
            self.assertEqual(redact("plain text"), "plain text")

    def test_truncated_large_input_performance(self):
        with patch.dict(os.environ, {"OPENAI_API_KEY": "long-secret-key"}, clear=True):
            secret_at_end = "x" * MAX_SCAN + " long-secret-key"
            out = redact(secret_at_end)
            self.assertLessEqual(len(out), MAX_SCAN)
            self.assertNotIn("long-secret-key", out)
            self.assertEqual(out, "x" * MAX_SCAN)

            noise = "https://user:pass@host.example/path?token=abc123&key=xyz " * 3000
            started = time.perf_counter()
            result = redact(noise)
            elapsed = time.perf_counter() - started
            self.assertLessEqual(len(result), MAX_SCAN * 2)
            self.assertNotIn("pass@host.example", result)
            self.assertNotIn("token=abc123", result)
            self.assertNotIn("key=xyz", result)
            self.assertLess(elapsed, 2.0)


if __name__ == "__main__":
    unittest.main()
