import threading
import time
import unittest
from unittest.mock import patch

from openskydive.server_lifecycle import ServerIdleManager, port_ready


class FakeSystemd:
    def __init__(self):
        self.active = False
        self.calls = []
        self.fail_start = False
        self.ready = True

    def runner(self, action):
        self.calls.append(action)
        if action == "start":
            if self.fail_start:
                return False
            self.active = True
        elif action == "stop":
            self.active = False
        return True

    def is_active(self):
        return self.active

    def is_ready(self):
        return self.active and self.ready


class TestServerIdleManager(unittest.TestCase):
    def _mgr(self, fake, **kw):
        owned = kw.pop("owned", True)
        clock = kw.pop("clock", None) or [0.0]
        clock_fn = kw.pop("clock_fn", None)
        mgr = ServerIdleManager(
            service="dexter-test.service",
            idle_s=kw.pop("idle_s", 60.0),
            poll_s=kw.pop("poll_s", 0.01),
            runner=fake.runner, is_active=fake.is_active,
            available=lambda: True,
            ready=fake.is_ready,
            clock=clock_fn or (lambda: clock[0]),
            log=lambda _m: None,
            min_load_gpu_mb=kw.pop("min_load_gpu_mb", 0),
            memory_free_mb=kw.pop("memory_free_mb", lambda: 8192.0),
            gpu_free_mb=kw.pop("gpu_free_mb", lambda: 9999.0),
            **kw)
        if owned:
            mgr._started_by_us = True
        return mgr, clock

    def test_ensure_loaded_starts_when_inactive(self):
        fake = FakeSystemd()
        mgr, _ = self._mgr(fake)
        self.assertTrue(mgr.ensure_loaded(timeout_s=2.0))
        self.assertEqual(fake.calls, ["start"])
        self.assertTrue(fake.active)

    def test_ensure_loaded_noop_when_already_active(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, _ = self._mgr(fake)
        self.assertTrue(mgr.ensure_loaded(timeout_s=2.0))
        self.assertEqual(fake.calls, [])
        self.assertTrue(fake.active)

    def test_ensure_loaded_returns_early_when_service_exits(self):
        # If the service starts then immediately dies (e.g. another app's
        # idle monitor stops it), ensure_loaded must not block for the full
        # timeout waiting for a port that will never open.
        import time as _time

        class DyingSystemd(FakeSystemd):
            def is_active(self):
                return False  # dies immediately after start

        fake = DyingSystemd()
        mgr, _ = self._mgr(fake)
        t0 = _time.monotonic()
        self.assertFalse(mgr.ensure_loaded(timeout_s=30.0))
        self.assertLess(_time.monotonic() - t0, 5.0)

    def test_ensure_loaded_start_failure_returns_false(self):
        fake = FakeSystemd()
        fake.fail_start = True
        mgr, _ = self._mgr(fake)
        self.assertFalse(mgr.ensure_loaded(timeout_s=1.0))
        self.assertEqual(fake.calls, ["start"])

    def test_unavailable_manager_is_noop(self):
        fake = FakeSystemd()
        mgr = ServerIdleManager(
            service="x", idle_s=60, runner=fake.runner,
            is_active=fake.is_active, available=lambda: False,
            ready=fake.is_ready, log=lambda _m: None)
        self.assertFalse(mgr.ensure_loaded(timeout_s=1.0))
        self.assertEqual(fake.calls, [])

    def test_ensure_loaded_tracks_whether_this_process_started_service(self):
        fake = FakeSystemd()
        mgr, _ = self._mgr(fake, owned=False)
        self.assertFalse(mgr._started_by_us)
        self.assertTrue(mgr.ensure_loaded(timeout_s=2.0))
        self.assertTrue(mgr._started_by_us)
        # Another manager seeing an already-active service must not claim
        # ownership (so its app-exit hook won't stop another app's server).
        other = FakeSystemd()
        other.active = True
        mgr2, _ = self._mgr(other, owned=False)
        self.assertTrue(mgr2.ensure_loaded(timeout_s=2.0))
        self.assertFalse(mgr2._started_by_us)

    def test_idle_check_unloads_after_timeout(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, clock = self._mgr(fake, idle_s=60.0)
        mgr.touch()
        clock[0] = 30.0
        self.assertFalse(mgr.check_idle())
        self.assertTrue(fake.active)
        clock[0] = 60.0
        self.assertTrue(mgr.check_idle())
        self.assertFalse(fake.active)
        self.assertEqual(fake.calls, ["stop"])

    def test_idle_does_not_stop_service_started_by_another_process(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, clock = self._mgr(fake, idle_s=60.0, owned=False)
        mgr.touch()
        clock[0] = 500.0
        self.assertFalse(mgr.check_idle())
        self.assertTrue(fake.active)

    def test_touch_resets_idle_timer(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, clock = self._mgr(fake, idle_s=60.0)
        mgr.touch()
        clock[0] = 50.0
        mgr.touch()
        clock[0] = 100.0
        self.assertFalse(mgr.check_idle())
        self.assertTrue(fake.active)
        clock[0] = 111.0
        self.assertTrue(mgr.check_idle())

    def test_idle_zero_disables_offload(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, clock = self._mgr(fake, idle_s=0)
        mgr.touch()
        clock[0] = 10_000.0
        self.assertFalse(mgr.check_idle())
        self.assertTrue(fake.active)

    def test_ensure_loaded_again_after_idle_unload(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, clock = self._mgr(fake, idle_s=60.0)
        mgr.touch()
        clock[0] = 61.0
        self.assertTrue(mgr.check_idle())
        self.assertFalse(fake.active)
        clock[0] = 62.0
        self.assertTrue(mgr.ensure_loaded(timeout_s=2.0))
        self.assertTrue(fake.active)
        self.assertEqual(fake.calls, ["stop", "start"])

    def test_monitor_thread_unloads_in_background(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, _ = self._mgr(fake, idle_s=0.05, poll_s=0.01,
                           clock_fn=time.monotonic)
        mgr.touch()
        mgr.start_monitor()
        try:
            deadline = time.monotonic() + 3.0
            while fake.active and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            mgr.shutdown(stop_service=False)
        self.assertFalse(fake.active)
        self.assertIn("stop", fake.calls)

    def test_shutdown_stops_service_and_monitor(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, _ = self._mgr(fake, idle_s=60.0)
        mgr.touch()
        mgr.start_monitor()
        mgr.shutdown()
        self.assertFalse(fake.active)
        self.assertIn("stop", fake.calls)

    def test_memory_pressure_unloads_when_system_ram_low(self):
        fake = FakeSystemd()
        fake.active = True
        mgr = ServerIdleManager(
            service="x", idle_s=60, poll_s=0.01,
            runner=fake.runner, is_active=fake.is_active,
            available=lambda: True, ready=fake.is_ready,
            clock=lambda: 0.0, log=lambda _m: None,
            min_memory_mb=1024, min_gpu_mb=0,
            memory_free_mb=lambda: 500.0,
            gpu_free_mb=lambda: 2000.0)
        self.assertTrue(mgr.check_memory_pressure())
        self.assertFalse(fake.active)
        self.assertEqual(fake.calls, ["stop"])

    def test_memory_pressure_noop_when_enough_memory(self):
        fake = FakeSystemd()
        fake.active = True
        mgr = ServerIdleManager(
            service="x", idle_s=60, poll_s=0.01,
            runner=fake.runner, is_active=fake.is_active,
            available=lambda: True, ready=fake.is_ready,
            clock=lambda: 0.0, log=lambda _m: None,
            min_memory_mb=1024, min_gpu_mb=512,
            memory_free_mb=lambda: 4096.0,
            gpu_free_mb=lambda: 2000.0)
        self.assertFalse(mgr.check_memory_pressure())
        self.assertTrue(fake.active)

    def test_memory_pressure_unloads_when_gpu_vram_low(self):
        fake = FakeSystemd()
        fake.active = True
        mgr = ServerIdleManager(
            service="x", idle_s=60, poll_s=0.01,
            runner=fake.runner, is_active=fake.is_active,
            available=lambda: True, ready=fake.is_ready,
            clock=lambda: 0.0, log=lambda _m: None,
            min_memory_mb=1024, min_gpu_mb=512,
            memory_free_mb=lambda: 4096.0,
            gpu_free_mb=lambda: 100.0)
        self.assertTrue(mgr.check_memory_pressure())
        self.assertFalse(fake.active)

    def test_memory_pressure_zero_thresholds_disable(self):
        fake = FakeSystemd()
        fake.active = True
        mgr = ServerIdleManager(
            service="x", idle_s=60, poll_s=0.01,
            runner=fake.runner, is_active=fake.is_active,
            available=lambda: True, ready=fake.is_ready,
            clock=lambda: 0.0, log=lambda _m: None,
            min_memory_mb=0, min_gpu_mb=0,
            memory_free_mb=lambda: 1.0, gpu_free_mb=lambda: 1.0)
        self.assertFalse(mgr.check_memory_pressure())
        self.assertTrue(fake.active)

    def test_monitor_unloads_on_memory_pressure_before_idle(self):
        fake = FakeSystemd()
        fake.active = True
        mgr = ServerIdleManager(
            service="x", idle_s=3600, poll_s=0.01,
            runner=fake.runner, is_active=fake.is_active,
            available=lambda: True, ready=fake.is_ready,
            clock=time.monotonic, log=lambda _m: None,
            min_memory_mb=1024, min_gpu_mb=0,
            memory_free_mb=lambda: 100.0,
            gpu_free_mb=lambda: 9999.0)
        mgr.touch()
        mgr.start_monitor()
        try:
            deadline = time.monotonic() + 3.0
            while fake.active and time.monotonic() < deadline:
                time.sleep(0.01)
        finally:
            mgr.shutdown(stop_service=False)
        self.assertFalse(fake.active)

    def test_idle_skips_while_instruction_is_busy(self):
        fake = FakeSystemd()
        fake.active = True
        mgr, clock = self._mgr(fake, idle_s=60.0)
        mgr.begin()
        clock[0] = 500.0
        self.assertFalse(mgr.check_idle())
        self.assertTrue(fake.active)
        mgr.end()  # restarts the idle timer (last_activity=500)
        clock[0] = 561.0
        self.assertTrue(mgr.check_idle())
        self.assertFalse(fake.active)

    def test_idle_unload_restores_after_app_activity(self):
        # idle unload stops the service; ensure_loaded starts it again
        # (reload-on-demand), which is the next instruction path.
        fake = FakeSystemd()
        fake.active = True
        mgr, clock = self._mgr(fake, idle_s=60.0)
        mgr.touch()
        clock[0] += 61.0
        self.assertTrue(mgr.check_idle())
        self.assertFalse(fake.active)
        self.assertTrue(mgr.ensure_loaded(timeout_s=2.0))
        self.assertTrue(fake.active)
        self.assertEqual(fake.calls, ["stop", "start"])

    def test_ensure_loaded_refuses_when_gpu_memory_too_low(self):
        fake = FakeSystemd()
        mgr, _ = self._mgr(fake, min_load_gpu_mb=3000,
                           gpu_free_mb=lambda: 415.0)
        self.assertFalse(mgr.ensure_loaded(timeout_s=1.0))
        self.assertEqual(fake.calls, [])  # never started, no OOM loop
        self.assertFalse(fake.active)

    def test_status_text_reports_load_idle_memory_and_blocked(self):
        fake = FakeSystemd()
        mgr, clock = self._mgr(fake, idle_s=60.0)
        mgr.ensure_loaded(timeout_s=2.0)
        self.assertEqual((mgr.status_text, mgr.status_kind),
                         ("model loaded", "loaded"))
        mgr.touch()
        clock[0] = 61.0
        mgr.check_idle()
        self.assertIn("idle 60s", mgr.status_text)
        self.assertEqual(mgr.status_kind, "idle-unloaded")

        fake.active = True
        mgr.min_gpu_mb = 512
        mgr.min_memory_mb = 1024
        mgr._mem_free = lambda: 500.0
        mgr._gpu_free = lambda: 4096.0
        mgr.check_memory_pressure()
        self.assertIn("low", mgr.status_text.lower())
        self.assertEqual(mgr.status_kind, "memory-unloaded")

        fake.active = False
        mgr._gpu_free = lambda: 600.0
        mgr.min_load_gpu_mb = 3000
        mgr.ensure_loaded(timeout_s=1.0)
        self.assertIn("not loaded", mgr.status_text)
        self.assertIn("low GPU memory", mgr.status_text)
        self.assertEqual(mgr.status_kind, "blocked")

    def test_port_ready_refuses_closed_port(self):
        self.assertFalse(port_ready("ws://127.0.0.1:9/ws", timeout=0.2))

    def test_port_ready_accepts_listening_socket(self):
        import socket
        srv = socket.socket()
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        port = srv.getsockname()[1]
        try:
            self.assertTrue(port_ready(f"ws://127.0.0.1:{port}/ws",
                                       timeout=0.5))
        finally:
            srv.close()



class TestPortReadyPolicy(unittest.TestCase):
    def test_rejects_non_loopback_wss_userinfo_and_bad_urls_without_connect(self):
        bad_urls = (
            "ws://203.0.113.10:8765/ws",
            "ws://192.168.1.10:8765/ws",
            "wss://127.0.0.1:8765/ws",
            "ws://alice:supersecretpw@127.0.0.1:8765/ws",
            "ws://127.0.0.1:0/ws",
            "ws://127.0.0.1:99999/ws",
            "ws://127.0.0.1:abc/ws",
            "http://127.0.0.1:8765/ws",
            "127.0.0.1:8765",
            "",
        )
        for url in bad_urls:
            with self.subTest(url=url):
                with patch(
                    "openskydive.server_lifecycle.socket.create_connection",
                    side_effect=AssertionError("must not connect"),
                ) as connect:
                    self.assertFalse(port_ready(url, timeout=0.1))
                connect.assert_not_called()

    def test_port_ready_uses_validated_loopback_host_and_port(self):
        class FakeConn:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with patch(
            "openskydive.server_lifecycle.socket.create_connection",
            return_value=FakeConn(),
        ) as connect:
            self.assertTrue(port_ready("ws://localhost:18765/ws",
                                       timeout=0.5))
        connect.assert_called_once_with(("localhost", 18765), timeout=0.5)


if __name__ == "__main__":
    unittest.main()
