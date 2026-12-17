import unittest

from openskydive.actions import (
    Action, MAX_WAIT_PATH_CHARS, MAX_WAIT_TITLE_CHARS,
)


class TestWaitActionConditions(unittest.TestCase):
    def test_wait_without_conditions_keeps_seconds_only(self):
        action = Action("wait", {"seconds": 2})
        self.assertEqual(action.kind, "wait")
        self.assertEqual(action.args, {"seconds": 2})
        self.assertEqual(action.to_dict(), {"kind": "wait", "seconds": 2})

    def test_wait_accepts_declarative_conditions(self):
        action = Action("wait", {
            "seconds": 2.5,
            "until_window_title": "Save As",
            "until_window_gone": "Progress",
            "until_file_exists": "/tmp/opencode/out.odp",
            "until_file_min_bytes": 1,
            "until_file_gone": "/tmp/opencode/old.odp",
        })
        self.assertEqual(action.args["until_window_title"], "Save As")
        self.assertEqual(action.args["until_file_exists"],
                         "/tmp/opencode/out.odp")
        self.assertEqual(action.args["until_file_min_bytes"], 1)

    def test_wait_conditions_parse_from_dict_and_json(self):
        action = Action.from_dict({
            "kind": "wait",
            "seconds": 1.5,
            "until_window_title": "Document Viewer",
        })
        self.assertEqual(action.args["until_window_title"], "Document Viewer")
        action = Action.from_json(
            '{"kind":"wait","seconds":1,"until_file_exists":"/tmp/x"}')
        self.assertEqual(action.args["until_file_exists"], "/tmp/x")

    def test_wait_window_condition_validation(self):
        cases = [
            ({"until_window_title": 3}, TypeError),
            ({"until_window_gone": None}, TypeError),
            ({"until_window_title": ""}, ValueError),
            ({"until_window_title": "   "}, ValueError),
            ({"until_window_gone": "\n"}, ValueError),
            ({"until_window_title": "bad\x00title"}, ValueError),
            ({"until_window_title": "x" * (MAX_WAIT_TITLE_CHARS + 1)},
             ValueError),
        ]
        for args, exc_type in cases:
            with self.subTest(args=args):
                with self.assertRaises(exc_type):
                    Action("wait", {"seconds": 1, **args})

    def test_wait_file_condition_validation(self):
        cases = [
            ({"until_file_exists": 7}, TypeError),
            ({"until_file_gone": []}, TypeError),
            ({"until_file_exists": ""}, ValueError),
            ({"until_file_gone": "   "}, ValueError),
            ({"until_file_exists": "/tmp/bad\x00path"}, ValueError),
            ({"until_file_gone": "/tmp/bad\npath"}, ValueError),
            ({"until_file_exists": "x" * (MAX_WAIT_PATH_CHARS + 1)},
             ValueError),
        ]
        for args, exc_type in cases:
            with self.subTest(args=args):
                with self.assertRaises(exc_type):
                    Action("wait", {"seconds": 1, **args})

    def test_wait_min_bytes_validation(self):
        for bad in (True, 1.5, "4", None):
            with self.subTest(bad=bad):
                with self.assertRaises(TypeError):
                    Action("wait", {
                        "seconds": 1,
                        "until_file_exists": "/tmp/x",
                        "until_file_min_bytes": bad,
                    })
        with self.assertRaises(ValueError):
            Action("wait", {
                "seconds": 1,
                "until_file_exists": "/tmp/x",
                "until_file_min_bytes": -1,
            })
        with self.assertRaises(ValueError):
            Action("wait", {
                "seconds": 1,
                "until_file_min_bytes": 1,
            })

    def test_wait_rejects_unknown_until_key(self):
        with self.assertRaises(ValueError):
            Action("wait", {"seconds": 1, "until_process_exits": "foo"})

    def test_wait_seconds_bounds_still_enforced(self):
        with self.assertRaises(ValueError):
            Action("wait", {"seconds": -1})
        with self.assertRaises(ValueError):
            Action("wait", {"seconds": 11})


if __name__ == "__main__":
    unittest.main()
