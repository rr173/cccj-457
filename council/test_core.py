"""Unit tests for the evidence / guarantee logic in core.py."""

import itertools
import unittest

from core import DISPLAYING as D, EMPTY as E, Evidence, check_window


def ev(groups):
    """groups: list of (gid, lo, hi, {board: state})."""
    return Evidence({gid: {"lo": lo, "hi": hi, "changes": changes, "version": 1}
                     for gid, lo, hi, changes in groups})


def brute_min_count(groups, boards, minute):
    """Reference: enumerate every feasible minute assignment."""
    gids = sorted(groups)
    best = None
    ranges = [range(groups[g]["lo"], groups[g]["hi"] + 1) for g in gids]
    for combo in itertools.product(*ranges):
        t = dict(zip(gids, combo))
        ok = True
        for b in {b for g in groups.values() for b in g["changes"]}:
            chain = sorted(g for g in gids if b in groups[g]["changes"])
            for u, v in zip(chain, chain[1:]):
                if t[u] >= t[v]:
                    ok = False
        if not ok:
            continue
        count = 0
        for b in boards:
            state = E
            for g in sorted(g for g in gids if b in groups[g]["changes"]):
                if t[g] <= minute:
                    state = groups[g]["changes"][b]
            count += 1 if state == D else 0
        if best is None or count < best:
            best = count
    return best if best is not None else 0


def check_witness(groups, boards, minute, count, witness):
    """The witness must be feasible and attain `count` at `minute`."""
    for g, tg in witness.items():
        assert groups[g]["lo"] <= tg <= groups[g]["hi"], (g, tg)
    for b in {b for g in groups.values() for b in g["changes"]}:
        chain = sorted(g for g in groups if b in groups[g]["changes"])
        for u, v in zip(chain, chain[1:]):
            assert witness[u] < witness[v], (u, v, witness)
    got = 0
    for b in boards:
        state = E
        for g in sorted(g for g in groups if b in groups[g]["changes"]):
            if witness[g] <= minute:
                state = groups[g]["changes"][b]
        got += 1 if state == D else 0
    assert got == count, (got, count, witness, minute)


class FeasibilityTest(unittest.TestCase):
    def test_empty_is_feasible(self):
        self.assertTrue(ev([]).feasible())

    def test_strictly_increasing_per_board(self):
        # same board: group 2 cannot be at minute 4 if group 1 is at 5
        bad = ev([(1, 5, 5, {"A": D}), (2, 4, 4, {"A": E})])
        self.assertFalse(bad.feasible())
        self.assertEqual(bad.conflicts(), [2])

    def test_independent_boards_do_not_constrain(self):
        good = ev([(1, 5, 5, {"A": D}), (2, 4, 4, {"B": D})])
        self.assertTrue(good.feasible())

    def test_chain_through_shared_board(self):
        # g1(A) < g2(A,B) < g3(B): g3 needs minute >= 3
        bad = ev([(1, 1, 1, {"A": D}), (2, 1, 2, {"A": E, "B": D}), (3, 1, 2, {"B": E})])
        self.assertFalse(bad.feasible())
        good = ev([(1, 1, 1, {"A": D}), (2, 1, 2, {"A": E, "B": D}), (3, 1, 3, {"B": E})])
        self.assertTrue(good.feasible())


class MinCountTest(unittest.TestCase):
    def test_single_group(self):
        e = ev([(1, 2, 4, {"A": D})])
        self.assertEqual(e.min_count_at(["A"], 1)[0], 0)   # too early
        self.assertEqual(e.min_count_at(["A"], 3)[0], 0)   # may not have happened yet
        self.assertEqual(e.min_count_at(["A"], 4)[0], 1)   # must have happened

    def test_coupled_boards(self):
        # g1: A up; g2: A down + B up; g3: B down.  At minute 6 the best an
        # adversary can do is 1 (g2 cannot be both <=6 and >6).
        groups = {1: {"lo": 1, "hi": 5, "changes": {"A": D}, "version": 1},
                  2: {"lo": 6, "hi": 10, "changes": {"A": E, "B": D}, "version": 1},
                  3: {"lo": 1, "hi": 10, "changes": {"B": E}, "version": 1}}
        e = Evidence(groups)
        count, witness = e.min_count_at(["A", "B"], 6)
        self.assertEqual(count, 1)
        check_witness(groups, ["A", "B"], 6, count, witness)

    def test_bruteforce_crosscheck(self):
        scenarios = [
            {1: {"lo": 1, "hi": 4, "changes": {"A": D}, "version": 1},
             2: {"lo": 2, "hi": 5, "changes": {"A": E, "B": D}, "version": 1},
             3: {"lo": 3, "hi": 6, "changes": {"B": E}, "version": 1}},
            {1: {"lo": 0, "hi": 3, "changes": {"A": D, "B": D}, "version": 1},
             2: {"lo": 1, "hi": 4, "changes": {"B": E, "C": D}, "version": 1},
             3: {"lo": 2, "hi": 5, "changes": {"A": E}, "version": 1},
             4: {"lo": 0, "hi": 6, "changes": {"C": E}, "version": 1}},
            {1: {"lo": 2, "hi": 2, "changes": {"A": D}, "version": 1},
             2: {"lo": 3, "hi": 3, "changes": {"A": E}, "version": 1},
             3: {"lo": 4, "hi": 4, "changes": {"A": D}, "version": 1}},
        ]
        for groups in scenarios:
            e = Evidence(groups)
            self.assertTrue(e.feasible())
            all_boards = sorted({b for g in groups.values() for b in g["changes"]})
            for minute in range(0, 8):
                count, witness = e.min_count_at(all_boards, minute)
                want = brute_min_count(groups, all_boards, minute)
                self.assertEqual(count, want, (minute, count, want))
                check_witness(groups, all_boards, minute, count, witness)


class WindowTest(unittest.TestCase):
    def test_window(self):
        # A up in [2,4], B up in [3,5]; both provably up only from minute 5.
        e = ev([(1, 2, 4, {"A": D}), (2, 3, 5, {"B": D})])
        district = {"boards": ["A", "B"], "min_boards": 2, "required_minutes": 3}
        self.assertIsNotNone(check_window(e, district, 7 - 3, 7 - 1))   # T=7 fails
        self.assertIsNone(check_window(e, district, 8 - 3, 8 - 1))      # T=8 ok

    def test_window_before_opening_counts_empty(self):
        e = ev([(1, 2, 2, {"A": D})])
        district = {"boards": ["A"], "min_boards": 1, "required_minutes": 5}
        failure = check_window(e, district, -2, 2)   # window reaches before start=0
        self.assertIsNotNone(failure)
        self.assertLess(failure["minute"], 2)

    def test_empty_window_and_zero_threshold(self):
        e = ev([])
        self.assertIsNone(check_window(e, {"boards": ["A"], "min_boards": 1,
                                           "required_minutes": 3}, 5, 4))
        self.assertIsNone(check_window(e, {"boards": ["A"], "min_boards": 0,
                                           "required_minutes": 3}, 0, 10))


if __name__ == "__main__":
    unittest.main()
