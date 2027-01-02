import unittest

from sync import Failed, REDACTED, merge, plan


def server(name, **keys):
    return {"name": name, **keys}


class Plan(unittest.TestCase):
    def test_in_sync(self):
        self.assertEqual(plan({"a": {"b": 1}}, {"a": {"b": 1}}, {}), [])

    def test_sets_only_what_differs(self):
        self.assertEqual(
            plan({"a": {"b": 1, "c": 2}}, {"a": {"b": 1, "c": 3}}, {}),
            [{"op": "set", "key": "a.c", "value": 2}],
        )

    def test_true_is_not_one(self):
        self.assertEqual(len(plan({"a": True}, {"a": 1}, {})), 1)

    def test_live_only_keys_stay(self):
        live = {"a": 1, "old": {"x": REDACTED}, "s": [server("mine")]}
        self.assertEqual(plan({"a": 1}, live, {"a": 1}), [])

    def test_dropped_key_goes_only_if_git_set_it(self):
        live = {"t": {"ours": 1, "theirs": 2}}
        self.assertEqual(
            plan({"k": 1}, {"k": 1, **live}, {"k": 1, "t": {"ours": 1}}),
            [{"op": "remove", "key": "t.ours"}],
        )
        self.assertEqual(
            plan({"k": 1}, {"k": 1, **live}, {"k": 1, "t": {"ours": 1, "theirs": 2}}),
            [{"op": "remove", "key": "t"}],
        )

    def test_entries_match_by_name_not_position(self):
        live = {"s": [server("theirs"), server("b", x=1), server("a", x=1)]}
        self.assertEqual(
            plan({"s": [server("a", x=2), server("b", x=1)]}, live, {}),
            [{"op": "set", "key": "s[2].x", "value": 2}],
        )

    def test_entries_added_and_removed_in_a_safe_order(self):
        live = {"s": [server("a"), server("b"), server("c", x=1, y=1)]}
        was = {"s": [server("a"), server("b"), server("c", x=1, y=1)]}
        self.assertEqual(
            plan({"s": [server("c", x=2), server("d")]}, live, was),
            [
                {"op": "set", "key": "s[2].x", "value": 2},
                {"op": "insert", "array": "s", "entry": server("d")},
                {"op": "remove", "key": "s[2].y"},
                {"op": "remove", "key": "s[1]"},
                {"op": "remove", "key": "s[0]"},
            ],
        )

    def test_key_is_quoted(self):
        self.assertEqual(plan({"a.b": 1}, {}, {})[0]["key"], '"a.b"')

    def test_refuses_what_it_cannot_compare(self):
        with self.assertRaises(Failed):
            plan({"a": "x"}, {"a": REDACTED}, {})
        with self.assertRaises(Failed):
            plan({"s": [{"x": 1}]}, {"s": [{"x": 2}]}, {})


class Merge(unittest.TestCase):
    def test_private_joins_public(self):
        self.assertEqual(merge({"n": {"a": 1}}, {"n": {"b": 2}}), {"n": {"a": 1, "b": 2}})

    def test_a_key_in_both_is_refused(self):
        with self.assertRaises(Failed):
            merge({"n": 1}, {"n": 2})


if __name__ == "__main__":
    unittest.main()
