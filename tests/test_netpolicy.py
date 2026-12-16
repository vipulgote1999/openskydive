import socket
import unittest
from unittest import mock

from openskydive.netpolicy import (
    URLPolicyError,
    validate_local_provider_url,
    validate_loopback_url,
    validate_realtime_ws_url,
)


def _addr(ip, port=8765, family=socket.AF_INET):
    sockaddr = (ip, port)
    if family == socket.AF_INET6:
        sockaddr = (ip, port, 0, 0)
    return (family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", sockaddr)


class TestValidateLoopbackURL(unittest.TestCase):
    def test_allowed_schemes(self):
        parsed = validate_loopback_url("ws://127.0.0.1:8765/ws")
        self.assertEqual((parsed.hostname, parsed.port), ("127.0.0.1", 8765))
        for url in (
            "wss://127.0.0.1:8765/ws",
            "http://127.0.0.1:8765/",
            "https://127.0.0.1:8765/",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError) as cm:
                    validate_loopback_url(url)
                self.assertIn("scheme", str(cm.exception))
        validate_loopback_url(
            "http://127.0.0.1:18080/v1/systemone",
            allowed_schemes=("http", "https"),
        )
        validate_loopback_url(
            "https://127.0.0.1:18080/v1/systemone",
            allowed_schemes=("http", "https"),
        )
        with self.assertRaises(URLPolicyError):
            validate_loopback_url(
                "ws://127.0.0.1:18080/",
                allowed_schemes=("http", "https"),
            )

    def test_userinfo_rejected_before_network(self):
        urls = (
            "ws://alice:supersecretpw@127.0.0.1:8765/ws",
            "ws://alice@127.0.0.1:8765/ws",
            "ws://@127.0.0.1:8765/ws",
            "ws://alice:pw@[::1]:8765/ws",
            "ws://alice:pw@localhost:8765/ws",
        )
        with mock.patch("openskydive.netpolicy.socket.getaddrinfo",
                        side_effect=AssertionError("must reject before resolve")):
            for url in urls:
                with self.subTest(url=url):
                    with self.assertRaises(URLPolicyError) as cm:
                        validate_loopback_url(url)
                    self.assertIn("credentials", str(cm.exception))
                    self.assertNotIn("supersecretpw", str(cm.exception))
        # Explicit opt-out still validates the rest of the URL.
        parsed = validate_loopback_url(
            "ws://alice:pw@127.0.0.1:8765/ws", reject_userinfo=False)
        self.assertEqual(parsed.hostname, "127.0.0.1")

    def test_ipv4_and_ipv6_loopback_accepted(self):
        for url, host in (
            ("ws://127.0.0.1:8765/ws", "127.0.0.1"),
            ("ws://127.1.2.3:8765/ws", "127.1.2.3"),
            ("ws://[::1]:8765/ws", "::1"),
            ("ws://127.0.0.1/ws", "127.0.0.1"),
        ):
            with self.subTest(url=url):
                parsed = validate_loopback_url(url)
                self.assertEqual(parsed.hostname, host)

    def test_non_loopback_private_and_public_rejected(self):
        for url in (
            "ws://192.168.1.10:8765/ws",
            "ws://10.0.0.5:8765/ws",
            "ws://172.16.0.1:8765/ws",
            "ws://203.0.113.10:8765/ws",
            "ws://8.8.8.8:8765/ws",
            "ws://0.0.0.0:8765/ws",
            "ws://[2001:db8::1]:8765/ws",
            "ws://[fe80::1]:8765/ws",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError) as cm:
                    validate_loopback_url(url)
                self.assertIn("loopback", str(cm.exception))
                self.assertNotIn(url, str(cm.exception))

    def test_localhost_resolves_and_all_addresses_must_be_loopback(self):
        parsed = validate_loopback_url("ws://localhost:8765/ws")
        self.assertEqual(parsed.hostname, "localhost")

        with mock.patch(
            "openskydive.netpolicy.socket.getaddrinfo",
            return_value=[_addr("127.0.0.1"), _addr("::1", family=socket.AF_INET6)],
        ) as resolve:
            validate_loopback_url("ws://localhost:8765/ws")
            resolve.assert_called_once()

        with mock.patch(
            "openskydive.netpolicy.socket.getaddrinfo",
            return_value=[_addr("192.168.1.20")],
        ):
            with self.assertRaises(URLPolicyError) as cm:
                validate_loopback_url("ws://localhost:8765/ws")
            self.assertIn("loopback", str(cm.exception))

        # Mixed loopback + non-loopback answers are not loopback-only.
        with mock.patch(
            "openskydive.netpolicy.socket.getaddrinfo",
            return_value=[_addr("127.0.0.1"), _addr("10.1.2.3")],
        ):
            with self.assertRaises(URLPolicyError):
                validate_loopback_url("ws://localhost:8765/ws")

        with mock.patch(
            "openskydive.netpolicy.socket.getaddrinfo",
            side_effect=socket.gaierror("failed"),
        ):
            with self.assertRaises(URLPolicyError) as cm:
                validate_loopback_url("ws://localhost:8765/ws")
            self.assertIn("resolve", str(cm.exception))

    def test_bad_ports_rejected(self):
        for url in (
            "ws://127.0.0.1:0/ws",
            "ws://127.0.0.1:65536/ws",
            "ws://127.0.0.1:99999/ws",
            "ws://127.0.0.1:-1/ws",
            "ws://127.0.0.1:abc/ws",
            "ws://127.0.0.1:1.5/ws",
            "ws://127.0.0.1:/ws",
            "ws://[::1]:/ws",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError) as cm:
                    validate_loopback_url(url)
                self.assertIn("port", str(cm.exception))
        for url in ("ws://127.0.0.1:1/ws", "ws://127.0.0.1:65535/ws"):
            validate_loopback_url(url)

    def test_missing_scheme_host_and_malformed_urls(self):
        for url in (
            "",
            None,
            123,
            b"ws://127.0.0.1/ws",
            "127.0.0.1:8765/ws",
            "//127.0.0.1:8765/ws",
            "ws://",
            "ws://:8765/ws",
            "ws:///ws",
            "ws://[::1/ws",
            "ws://127.0.0.1:8765/ws\nInjected: yes",
            "not a url",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError):
                    validate_loopback_url(url)

    def test_require_loopback_false_allows_non_loopback(self):
        parsed = validate_loopback_url(
            "ws://203.0.113.10:8765/ws", require_loopback=False)
        self.assertEqual(parsed.hostname, "203.0.113.10")
        with self.assertRaises(URLPolicyError):
            validate_loopback_url(
                "ws://user:pw@203.0.113.10:8765/ws",
                require_loopback=False,
            )

    def test_errors_never_echo_credentials_query_or_token(self):
        secret_url = (
            "ws://alice:supersecretpw@127.0.0.1:9/ws"
            "?token=tok-abcdef123#frag-secret"
        )
        with self.assertRaises(URLPolicyError) as cm:
            validate_loopback_url(secret_url)
        text = str(cm.exception)
        for leaked in (
            "alice",
            "supersecretpw",
            "tok-abcdef123",
            "frag-secret",
            secret_url,
        ):
            self.assertNotIn(leaked, text)
        # A malformed URL carrying credentials is also redacted.
        with self.assertRaises(URLPolicyError) as cm:
            validate_loopback_url("ws://alice:supersecretpw@[::1")
        self.assertNotIn("supersecretpw", str(cm.exception))
        self.assertIsInstance(cm.exception, ValueError)


class TestValidateLocalProviderURL(unittest.TestCase):
    def test_loopback_http_https_accepted(self):
        for url in (
            "http://127.0.0.1:11435",
            "http://127.0.0.1:18080/v1/systemone",
            "https://localhost:11435/api",
            "http://[::1]:18080/v1/systemone",
        ):
            with self.subTest(url=url):
                validate_local_provider_url(url)

    def test_remote_wss_userinfo_and_secret_rejection(self):
        for url in (
            "http://203.0.113.10:11435/api",
            "https://10.0.0.5/api",
            "http://localhost.evil.example/api",
            "ws://127.0.0.1:8765/ws",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError):
                    validate_local_provider_url(url)
        with self.assertRaises(URLPolicyError) as cm:
            validate_local_provider_url(
                "http://user:hunter2secret@127.0.0.1:9/api?token=querysecret99"
            )
        text = str(cm.exception)
        self.assertNotIn("hunter2secret", text)
        self.assertNotIn("querysecret99", text)
        self.assertIn("credentials", text)


class TestValidateRealtimeWSURL(unittest.TestCase):
    def test_loopback_ws_accepted(self):
        for url in (
            "ws://127.0.0.1:8765/ws",
            "ws://[::1]:8765/ws",
            "ws://localhost:8765/ws",
        ):
            with self.subTest(url=url):
                validate_realtime_ws_url(url)

    def test_wss_loopback_rejected(self):
        for url in (
            "wss://127.0.0.1:8765/ws",
            "wss://localhost:8765/ws",
            "wss://[::1]:8765/ws",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError) as cm:
                    validate_realtime_ws_url(url)
                self.assertIn("ws://", str(cm.exception))

    def test_remote_requires_wss(self):
        validate_realtime_ws_url("wss://203.0.113.10/ws")
        validate_realtime_ws_url("wss://api.openai.com/v1/realtime")
        with self.assertRaises(URLPolicyError) as cm:
            validate_realtime_ws_url("ws://203.0.113.10/ws")
        self.assertIn("wss://", str(cm.exception))

    def test_remote_wss_allowed_when_dns_uncertain(self):
        with mock.patch(
            "openskydive.netpolicy.socket.getaddrinfo",
            side_effect=socket.gaierror("offline"),
        ):
            validate_realtime_ws_url("wss://realtime.example.invalid/ws")
            with self.assertRaises(URLPolicyError) as cm:
                validate_realtime_ws_url("ws://realtime.example.invalid/ws")
            self.assertIn("resolve", str(cm.exception))

    def test_userinfo_always_rejected_without_leak(self):
        for url in (
            "ws://alice:supersecretpw@127.0.0.1:8765/ws?token=tok-abcdef123",
            "wss://alice:supersecretpw@203.0.113.10/ws?token=tok-abcdef123",
            "wss://tokenuser@api.openai.com/v1/realtime",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError) as cm:
                    validate_realtime_ws_url(url)
                text = str(cm.exception)
                self.assertIn("credentials", text)
                for leaked in (
                    "alice",
                    "supersecretpw",
                    "tok-abcdef123",
                    "tokenuser",
                ):
                    self.assertNotIn(leaked, text)

    def test_malformed_scheme_host_and_port_rejected(self):
        for url in (
            "",
            "127.0.0.1:8765",
            "http://127.0.0.1:8765/ws",
            "ws://",
            "ws://:8765/ws",
            "ws://127.0.0.1:0/ws",
            "ws://127.0.0.1:99999/ws",
            "ws://127.0.0.1:abc/ws",
            "wss://203.0.113.10:/ws",
        ):
            with self.subTest(url=url):
                with self.assertRaises(URLPolicyError):
                    validate_realtime_ws_url(url)


if __name__ == "__main__":
    unittest.main()
