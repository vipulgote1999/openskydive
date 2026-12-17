import queue
import unittest

from openskydive.stop import (
    ChannelMonitor, Decision, EOF, ESC_WINDOW_S, EscEscDetector, EVENT_TAG,
    FREEFALL_WINDOW_S, GlobalShortcut, HeldInput, InputArbiter, KillSwitch,
    REASON, Signal, STOP, STOP_REASON, STOP_SHORTCUT_DESCRIPTION,
    STOP_SHORTCUT_ID, UserEvent, bound_trigger, call_session_stop,
    deliver_handle_key, is_agent_tagged, record_stop, shortcut_activated,
    stop_events, valid_timestamp,
)


class TestConstantsAndUserEvent(unittest.TestCase):
    def test_constants(self):
        self.assertEqual(EVENT_TAG, 0x05C7D1FE)
        self.assertEqual(STOP_REASON, "Esc pressed twice")
        self.assertEqual(REASON, STOP_REASON)
        self.assertEqual(ESC_WINDOW_S, 0.8)
        self.assertEqual(FREEFALL_WINDOW_S, 1.0)
        self.assertEqual(
            STOP_SHORTCUT_DESCRIPTION,
            "Stop OpenSkydive (everything it is doing)")

    def test_user_event_fields_and_t_alias(self):
        e = UserEvent(kind="key_down", key="Escape", timestamp=12.5,
                      source="x11", tag=EVENT_TAG)
        self.assertEqual((e.kind, e.key, e.timestamp, e.source, e.tag),
                         ("key_down", "Escape", 12.5, "x11", EVENT_TAG))
        self.assertEqual(e.t, 12.5)
        d = UserEvent("mouse_down", timestamp=1.0)
        self.assertEqual((d.key, d.source, d.tag), ("", "", 0))

    def test_is_agent_tagged(self):
        tagged = UserEvent("key_down", "Escape", 1.0, "xtest", EVENT_TAG)
        plain = UserEvent("key_down", "Escape", 1.0, "user", 0)
        self.assertTrue(is_agent_tagged(tagged))
        self.assertTrue(is_agent_tagged(EVENT_TAG))
        self.assertTrue(is_agent_tagged({"tag": EVENT_TAG}))
        self.assertFalse(is_agent_tagged(plain))
        self.assertFalse(is_agent_tagged(0))
        self.assertFalse(is_agent_tagged(False))
        self.assertFalse(is_agent_tagged(None))
        self.assertFalse(is_agent_tagged("not-a-tag"))

    def test_valid_timestamp(self):
        self.assertTrue(valid_timestamp(0))
        self.assertTrue(valid_timestamp(1.5))
        for bad in (-0.1, float("nan"), float("inf"), float("-inf"),
                    True, False, None, "1.0"):
            self.assertFalse(valid_timestamp(bad), repr(bad))

    def test_stop_events(self):
        evs = stop_events(4.0)
        self.assertEqual(len(evs), 2)
        self.assertTrue(all(e.kind == "key_down" and e.key == "Escape"
                            and e.timestamp == 4.0 and e.tag == 0
                            for e in evs))
        # invalid timestamps are clamped safely instead of poisoning
        for bad in (float("nan"), float("inf"), -1.0):
            evs = stop_events(bad)
            self.assertEqual([e.timestamp for e in evs], [0.0, 0.0])


class TestKillSwitch(unittest.TestCase):
    def test_default_window_08(self):
        k = KillSwitch()
        self.assertFalse(k.on_escape(1.0))
        self.assertFalse(k.on_escape(1.9))  # 0.9s later: outside 0.8s
        self.assertFalse(k.stopped)
        self.assertTrue(k.on_escape(2.5))   # 0.6s later
        self.assertTrue(k.stopped)
        self.assertEqual(k.reason, STOP_REASON)

    def test_freefall_window_10_configurable(self):
        k = KillSwitch(window_s=1.0)
        self.assertFalse(k.on_escape(1.0))
        self.assertTrue(k.on_escape(1.9))
        self.assertEqual(k.reason, STOP_REASON)
        with self.assertRaises(ValueError):
            KillSwitch(window_s=-1.0)
        with self.assertRaises(ValueError):
            KillSwitch(window_s=float("nan"))
        with self.assertRaises(ValueError):
            KillSwitch(window_s=True)

    def test_invalid_timestamps_ignored(self):
        k = KillSwitch()
        self.assertFalse(k.on_escape(10.0))
        for bad in (-1.0, float("nan"), float("inf"), float("-inf"),
                    True, "11"):
            self.assertFalse(k.on_escape(bad))
        # the valid first press at 10.0 is still intact
        self.assertTrue(k.on_escape(10.5))

    def test_out_of_order_ignored(self):
        k = KillSwitch()
        self.assertFalse(k.on_escape(10.0))
        self.assertFalse(k.on_escape(9.0))   # stale, ignored
        self.assertFalse(k.on_escape(8.5))   # stale, ignored
        self.assertTrue(k.on_escape(10.6))

    def test_same_timestamp_counts_as_double(self):
        k = KillSwitch()
        self.assertFalse(k.on_escape(5.0))
        self.assertTrue(k.on_escape(5.0))

    def test_source_and_reason_latch(self):
        k = KillSwitch()
        self.assertFalse(k.on_escape(1.0, source="user"))
        self.assertTrue(k.on_escape(1.2, source="x11"))
        self.assertEqual(k.source, "x11")
        k.trigger("other reason", source="later")
        self.assertEqual(k.reason, STOP_REASON)  # first reason wins
        k.reset()
        self.assertFalse(k.stopped)
        self.assertIsNone(k.reason)
        self.assertEqual(k.source, "")

    def test_feed_ignores_agent_tag_and_non_escape_resets(self):
        k = KillSwitch()
        self.assertFalse(k.feed("Escape", now=1.0, tag=EVENT_TAG))
        self.assertFalse(k.feed("Escape", now=1.1, tag=EVENT_TAG))
        self.assertFalse(k.stopped)
        self.assertFalse(k.feed("Escape", now=2.0))
        self.assertFalse(k.feed("a", now=2.1))   # resets
        self.assertFalse(k.feed("Escape", now=2.2))
        self.assertFalse(k.stopped)
        self.assertTrue(k.feed("Escape", now=2.3))
        self.assertTrue(k.stopped)


class TestEscEscDetector(unittest.TestCase):
    def test_default_08_and_non_escape_reset(self):
        d = EscEscDetector()
        self.assertEqual(d.window, 0.8)
        self.assertFalse(d.feed("Escape", now=1.0))
        self.assertFalse(d.feed("a", now=1.1))
        self.assertFalse(d.feed("Escape", now=1.2))
        self.assertTrue(d.feed("Escape", now=1.5))

    def test_configurable_10s_window(self):
        d = EscEscDetector(window=1.0)
        self.assertFalse(d.feed("Escape", now=1.0))
        self.assertTrue(d.feed("Escape", now=1.95))

    def test_window_boundaries(self):
        d = EscEscDetector(window=1.0)
        self.assertFalse(d.feed("esc", now=1.0))
        self.assertTrue(d.feed("ESC", now=2.0))   # inclusive boundary
        self.assertFalse(d.feed("Escape", now=2.0))
        self.assertFalse(d.feed("Escape", now=3.01))  # >1s apart
        self.assertTrue(d.feed("Escape", now=3.5))   # within 1s of 3.01

    def test_invalid_and_out_of_order_timestamps(self):
        d = EscEscDetector(window=0.8)
        self.assertFalse(d.feed("Escape", now=-1.0))
        self.assertFalse(d.feed("Escape", now=float("nan")))
        self.assertFalse(d.feed("Escape", now=float("inf")))
        self.assertFalse(d.feed("Escape", now=10.0))
        self.assertFalse(d.feed("Escape", now=9.0))   # stale ignored
        self.assertTrue(d.feed("Escape", now=10.5))
        self.assertEqual(d.last_source, "")
        self.assertFalse(d.feed("Escape", now=True))

    def test_agent_tag_ignored_without_disturbing(self):
        d = EscEscDetector()
        self.assertFalse(d.feed("Escape", now=1.0, source="user",
                                tag=EVENT_TAG))
        self.assertFalse(d.feed("Escape", now=1.1, source="user",
                                tag=EVENT_TAG))
        self.assertFalse(d.feed("Escape", now=2.0, source="user"))
        self.assertFalse(d.feed("Escape", now=2.1, source="xtest",
                                tag=EVENT_TAG))
        self.assertTrue(d.feed("Escape", now=2.2, source="x11"))
        self.assertEqual(d.last_source, "x11")

    def test_observe_user_event_and_stop_events(self):
        d = EscEscDetector()
        evs = stop_events(7.0)
        self.assertFalse(d.observe(evs[0]))
        self.assertTrue(d.observe(evs[1]))

    def test_invalid_window_rejected(self):
        with self.assertRaises(ValueError):
            EscEscDetector(window=-0.1)
        with self.assertRaises(ValueError):
            EscEscDetector(window=float("inf"))
        self.assertEqual(EscEscDetector(window=0.0).window, 0.0)


class TestInputArbiter(unittest.TestCase):
    def test_decision_aliases_and_strings(self):
        self.assertEqual(Decision.Ignore, Decision.IGNORE)
        self.assertIs(Decision.Ignore, Decision.IGNORE)
        self.assertIs(Decision.KillAll, Decision.KILL_ALL)
        self.assertEqual(Decision.Interrupt, "interrupt")
        self.assertEqual(str(Decision.IGNORE), "ignore")
        self.assertEqual(str(Decision.KILL_ALL), "kill_all")

    def test_agent_tagged_events_ignored(self):
        a = InputArbiter()
        for kind, key in (("key_down", "Escape"), ("mouse_down", ""),
                          ("scroll", ""), ("mouse_move", "")):
            e = UserEvent(kind, key, 1.0, "xtest", EVENT_TAG)
            self.assertEqual(a.observe(e, True), Decision.IGNORE)
        # even two tagged Escapes never kill
        for t in (1.0, 1.1):
            e = UserEvent("key_down", "Escape", t, "xtest", EVENT_TAG)
            self.assertEqual(a.observe(e, True), Decision.IGNORE)
        self.assertFalse(a.stopped)

    def test_single_escape_interrupts_only_when_busy(self):
        a = InputArbiter()
        e = UserEvent("key_down", "Escape", 1.0, "user")
        self.assertEqual(a.observe(e, False), Decision.IGNORE)
        a.reset()
        self.assertEqual(a.observe(e, True), Decision.INTERRUPT)
        self.assertFalse(a.stopped)

    def test_double_escape_kills_all(self):
        a = InputArbiter()
        e1 = UserEvent("key_down", "Escape", 2.0, "user")
        e2 = UserEvent("key_down", "Escape", 2.4, "x11")
        self.assertEqual(a.observe(e1, True), Decision.INTERRUPT)
        self.assertEqual(a.observe(e2, True), Decision.KILL_ALL)
        self.assertTrue(a.stopped)
        self.assertEqual(a.reason, STOP_REASON)
        self.assertEqual(a.source, "x11")
        a.reset()
        self.assertFalse(a.stopped)

    def test_bad_or_out_of_order_escape_timestamps(self):
        a = InputArbiter()
        for bad in (-1.0, float("nan"), float("inf")):
            e = UserEvent("key_down", "Escape", bad, "user")
            self.assertEqual(a.observe(e, True), Decision.IGNORE)
        self.assertFalse(a.stopped)
        a.reset()
        self.assertEqual(a.observe(UserEvent("key_down", "Escape", 5.0), True),
                         Decision.INTERRUPT)
        # Stale event is not a kill; single Esc while busy still interrupts.
        self.assertEqual(a.observe(UserEvent("key_down", "Escape", 4.0), True),
                         Decision.INTERRUPT)
        self.assertEqual(a.observe(UserEvent("key_down", "Escape", 5.3), True),
                         Decision.KILL_ALL)

    def test_other_input_rules(self):
        a = InputArbiter()
        keydown = UserEvent("key_down", "a", 1.0)
        mouse = UserEvent("mouse_down", "", 1.0)
        scroll = UserEvent("scroll", "", 1.0)
        keyup = UserEvent("key_up", "", 1.0)
        for ev in (keydown, mouse, scroll):
            self.assertEqual(a.observe(ev, True), Decision.INTERRUPT)
            self.assertEqual(a.observe(ev, False), Decision.IGNORE)
        self.assertEqual(a.observe(keyup, True), Decision.IGNORE)
        self.assertEqual(a.observe(UserEvent("mouse_up"), True), Decision.IGNORE)

    def test_mouse_moves_require_three_within_window(self):
        a = InputArbiter()
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.0), True),
                         Decision.IGNORE)
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.1), True),
                         Decision.IGNORE)
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.2), True),
                         Decision.INTERRUPT)
        a.reset()
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.0), True),
                         Decision.IGNORE)
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.2), True),
                         Decision.IGNORE)
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.4), True),
                         Decision.IGNORE)  # 1.0 aged out (>0.25)
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.5), True),
                         Decision.IGNORE)  # only 1.2,1.4,1.5 -> third? 1.2 aged 0.3
        self.assertEqual(a.observe(UserEvent("mouse_move", "", 1.6), True),
                         Decision.INTERRUPT)  # 1.4,1.5,1.6

    def test_monitor_dead_event_kills_all(self):
        a = InputArbiter()
        self.assertEqual(a.observe(UserEvent("monitor_dead", "", 1.0), False),
                         Decision.KILL_ALL)
        self.assertTrue(a.stopped)
        self.assertIn("monitor", a.reason)

    def test_stop_events_drive_kill_all(self):
        a = InputArbiter()
        decisions = [a.observe(e, True) for e in stop_events(3.0)]
        self.assertEqual(decisions, [Decision.INTERRUPT, Decision.KILL_ALL])

    def test_custom_fallback_window(self):
        a = InputArbiter(window_s=1.0)
        self.assertEqual(a.observe(UserEvent("key_down", "Escape", 1.0), True),
                         Decision.INTERRUPT)
        self.assertEqual(a.observe(UserEvent("key_down", "Escape", 1.9), True),
                         Decision.KILL_ALL)


class TestHeldInput(unittest.TestCase):
    def test_hold_release_callbacks_and_idempotence(self):
        calls = []
        h = HeldInput()
        h.hold_key("ctrl", lambda: calls.append("ctrl-up"))
        h.hold_key("c", lambda name: calls.append(f"key:{name}"))
        h.hold_button(1, lambda kind, name: calls.append(f"{kind}:{name}"))
        self.assertEqual(h.keys, ["ctrl", "c"])
        self.assertEqual(h.buttons, [1])
        self.assertEqual(h.let_go(),
                         [("button", 1), ("key", "c"), ("key", "ctrl")])
        self.assertEqual(calls, ["button:1", "key:c", "ctrl-up"])
        self.assertEqual(h.let_go(), [])
        self.assertEqual(h.let_go(), [])
        self.assertEqual(calls, ["button:1", "key:c", "ctrl-up"])

    def test_individual_release_and_aliases(self):
        h = HeldInput()
        calls = []
        h.hold_key("shift", lambda: calls.append("shift"))
        self.assertFalse(h.release_key("missing"))
        self.assertTrue(h.key_up("shift"))
        self.assertEqual(calls, ["shift"])
        self.assertFalse(h.release_key("shift"))
        h.mouse_down(3, lambda: calls.append("mouse3"))
        self.assertTrue(h.mouse_up(3))
        self.assertEqual(h.held, [])
        h.key_down("alt", lambda: calls.append("alt"))
        self.assertEqual(h.let_go(), [("key", "alt")])

    def test_callback_failure_does_not_stop_cleanup(self):
        calls = []
        h = HeldInput()
        h.hold_key("a", lambda: (_ for _ in ()).throw(OSError("boom")))
        h.hold_key("b", lambda: calls.append("b"))
        self.assertEqual(h.let_go(), [("key", "b"), ("key", "a")])
        self.assertEqual(calls, ["b"])
        self.assertEqual(len(h.last_errors), 1)
        self.assertIsInstance(h.last_errors[0], OSError)
        self.assertEqual(h.let_go(), [])

    def test_duplicate_hold_does_not_duplicate_release(self):
        calls = []
        h = HeldInput()
        h.hold_key("ctrl", lambda: calls.append("first"))
        h.hold_key("ctrl", lambda: calls.append("second"))
        self.assertEqual(h.let_go(), [("key", "ctrl")])
        self.assertEqual(calls, ["second"])
        self.assertEqual(h.let_go(), [])


class TestChannelMonitor(unittest.TestCase):
    def test_idle_never_reports_stop(self):
        m = ChannelMonitor.idle()
        for _ in range(5):
            self.assertEqual(m.drain(), [])
        self.assertFalse(m.dead)
        self.assertIsNone(m.last_error)
        self.assertFalse(m.send(UserEvent("mouse_down")))

    def test_quiet_live_channel_never_stops(self):
        m = ChannelMonitor()
        for _ in range(5):
            self.assertEqual(m.drain(), [])
        self.assertFalse(m.dead)

    def test_user_events_pass_and_stop_signal_becomes_two_escapes(self):
        m, tx = ChannelMonitor.new(clock=lambda: 9.0)
        ev = UserEvent("mouse_down", "", 1.0, "user")
        self.assertTrue(tx.send(ev))
        self.assertEqual(m.drain(), [ev])
        tx.send(STOP)
        out = m.drain()
        self.assertEqual(len(out), 2)
        self.assertTrue(all(e.key == "Escape" and e.timestamp == 9.0
                            for e in out))
        self.assertEqual(m.drain(), [])

    def test_eof_reports_once_and_marks_dead(self):
        m, tx = ChannelMonitor.new(clock=lambda: 3.0)
        tx.close()
        out = m.drain()
        self.assertEqual(len(out), 2)
        self.assertTrue(m.dead)
        self.assertEqual(m.drain(), [])

    def test_oserror_channel_reports_stop_once(self):
        class DeadChannel:
            def get_nowait(self):
                raise BrokenPipeError("gone")
        m = ChannelMonitor(DeadChannel(), clock=lambda: 1.0)
        self.assertEqual(len(m.drain()), 2)
        self.assertEqual(m.drain(), [])  # reported once
        self.assertIn("gone", m.last_error)

    def test_closed_flag_on_generic_queue_reports_stop(self):
        class Ch:
            closed = True
            def get_nowait(self):
                raise queue.Empty
        m = ChannelMonitor(Ch(), clock=lambda: 1.0)
        self.assertEqual(len(m.drain()), 2)
        self.assertEqual(m.drain(), [])

    def test_eof_sentinel_and_signal(self):
        q = queue.Queue()
        q.put(EOF)
        m = ChannelMonitor(q)
        self.assertEqual(len(m.drain()), 2)
        m2 = ChannelMonitor(queue.Queue())
        m2.channel.put(Signal.STOP)
        self.assertEqual(len(m2.drain()), 2)


class TestGlobalShortcutHelpers(unittest.TestCase):
    def test_bound_trigger_pairs_dicts_objects(self):
        sid = STOP_SHORTCUT_ID
        self.assertEqual(bound_trigger([("other", "Ctrl+Q"), (sid, " Super+Escape ")]),
                         "Super+Escape")
        self.assertEqual(bound_trigger([{"id": sid, "trigger": "Ctrl+Alt+Esc"}]),
                         "Ctrl+Alt+Esc")
        self.assertEqual(
            bound_trigger([GlobalShortcut(trigger="LOGO+Escape")]),
            "LOGO+Escape")
        for bad in ([], [("other", "Ctrl+Q")], [(sid, "   ")], None):
            with self.assertRaises(ValueError):
                bound_trigger(bad)

    def test_global_shortcut_validation_and_request(self):
        sc = GlobalShortcut()
        self.assertIs(sc.validate(), sc)
        self.assertEqual(sc.binding_request(), {
            "id": STOP_SHORTCUT_ID,
            "description": "Stop OpenSkydive (everything it is doing)",
            "preferred_trigger": "LOGO+Escape",
        })
        for kwargs in ({"id": ""}, {"description": " "},
                       {"trigger": ""}, {"signal": "Deactivated"}):
            with self.assertRaises(ValueError):
                GlobalShortcut(**kwargs).validate()

    def test_matching_activated_only(self):
        sid = STOP_SHORTCUT_ID
        self.assertEqual(shortcut_activated(sid), Signal.STOP)
        self.assertEqual(shortcut_activated(sid, "Activated"), Signal.STOP)
        self.assertIsNone(shortcut_activated(sid, "Deactivated"))
        self.assertIsNone(shortcut_activated("other", "Activated"))
        self.assertIsNone(shortcut_activated(sid, "Activated", trigger="  "))
        self.assertEqual(shortcut_activated(sid, trigger="Super+Escape"),
                         Signal.STOP)
        sc = GlobalShortcut()
        self.assertTrue(sc.matches_activation("Activated", sid))
        self.assertFalse(sc.matches_activation("Activated", "other"))
        self.assertFalse(sc.matches_activation("Deactivated", sid))
        self.assertTrue(sc.is_activated(sid))
        self.assertFalse(sc.is_activated(sid, trigger=""))


class TestSessionKeyDelivery(unittest.TestCase):
    def test_legacy_and_new_handle_key_signatures(self):
        seen = []

        class Legacy:
            def handle_key(self, key):
                seen.append(("legacy", key))
                return False

        class New:
            def handle_key(self, key, source=None, tag=0):
                seen.append(("new", key, source, tag))
                return key == "Escape"

        self.assertFalse(deliver_handle_key(Legacy(), "Escape", source="s",
                                            tag=0))
        self.assertEqual(seen[-1], ("legacy", "Escape"))
        self.assertTrue(deliver_handle_key(New(), "Escape", source="x11",
                                           tag=1))
        self.assertEqual(seen[-1], ("new", "Escape", "x11", 1))
        self.assertFalse(deliver_handle_key(New(), "Escape", source="xtest",
                                            tag=EVENT_TAG))
        self.assertEqual(len(seen), 2)

    def test_record_stop_and_call_stop(self):
        class S:
            def __init__(self):
                self.stopped = False
            def stop(self):
                self.stopped = True

        s = S()
        record_stop(s, reason=STOP_REASON, source="keywatch")
        self.assertEqual(s.stop_reason, STOP_REASON)
        self.assertEqual(s.stop_source, "keywatch")
        self.assertEqual(s.last_stop_reason, STOP_REASON)
        self.assertTrue(call_session_stop(s))
        self.assertTrue(s.stopped)
        self.assertFalse(call_session_stop(object()))


class TestAgentEscapeEchoSuppression(unittest.TestCase):
    def setUp(self):
        from openskydive import stop as _stop
        self.stop = _stop
        _stop.reset_agent_escape_echoes()

    def tearDown(self):
        self.stop.reset_agent_escape_echoes()

    def test_agent_escape_presses_are_consumed_within_grace(self):
        self.stop.note_agent_escape_presses(2, now=100.0, grace_s=0.5)
        self.assertTrue(self.stop.consume_agent_escape_echo(now=100.1))
        self.assertTrue(self.stop.consume_agent_escape_echo(now=100.2))
        self.assertFalse(self.stop.consume_agent_escape_echo(now=100.3))
        # A later user Escape is not swallowed.
        self.stop.note_agent_escape_presses(1, now=100.0, grace_s=0.2)
        self.assertFalse(self.stop.consume_agent_escape_echo(now=101.0))

    def test_globalkey_ignores_agent_escape_echo_but_handles_user_escape(self):
        from openskydive import globalkey as _gk
        seen = []
        class Session:
            def handle_key(self, key):
                seen.append(key)
                return False
        w = object.__new__(_gk.GlobalGrabWatcher)
        w.source = "x11"
        w.session = Session()
        w._esc = EscEscDetector()
        self.stop.note_agent_escape_presses(2, now=self.stop.time.monotonic())
        self.assertFalse(w.handle_key("Escape"))
        self.assertFalse(w.handle_key("Escape"))
        self.assertEqual(seen, [])
        self.assertFalse(w.handle_key("Escape"))
        self.assertEqual(seen, ["Escape"])


if __name__ == "__main__":
    unittest.main()
