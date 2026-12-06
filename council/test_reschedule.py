"""End-to-end tests for linked hearing-seat rescheduling.

Covers session registration, initial seat issuance preconditions and global
capacity / representative-time guarantees, invitation validation and the
universal outcome-combination check, group consensus answers, rejection,
deadline expiry, district-reopen voiding, replay semantics and restart.
"""

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from server import make_server


class RescheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="council-rs-test-")
        self.state = os.path.join(self.tmp, "state.json")
        self.httpd, self.app = make_server("127.0.0.1", 0, self.state)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- HTTP helpers -----------------------------------------------------

    def call(self, method, path, body=None):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)

    def post(self, path, body):
        status, out, headers = self.call("POST", path, body)
        return status, out, headers

    def get(self, path):
        status, out, _ = self.call("GET", path)
        return status, out

    def clock(self, minute, op_id=None):
        body = {"minute": minute}
        if op_id:
            body["op_id"] = op_id
        return self.post("/clock", body)

    # -- world builders ----------------------------------------------------

    def open_case(self, cid="case-1"):
        status, out, _ = self.post("/cases", {
            "op_id": "open-" + cid, "case_id": cid,
            "notice_text": "听证联动测试公示", "start_minute": 0,
            "boards": ["A", "B"],
            "districts": [
                {"district_id": "D1", "boards": ["A", "B"], "min_boards": 2,
                 "required_minutes": 2},
                {"district_id": "D2", "boards": ["A", "B"], "min_boards": 2,
                 "required_minutes": 2},
            ]})
        self.assertEqual(status, 201, out)
        self.clock(5)
        for gid, board in ((1, "A"), (2, "B")):
            status, out, _ = self.post("/cases/%s/reports" % cid, {
                "op_id": "rep-%s-%d" % (cid, gid), "group_id": gid,
                "lo": 1, "hi": 2, "changes": {board: "displaying"}})
            self.assertEqual(status, 201, out)
        status, out, _ = self.post("/cases/%s/stops" % cid,
                                   {"op_id": "stop-D1", "district_id": "D1"})
        self.assertEqual(status, 201, out)
        status, out, _ = self.post("/cases/%s/stops" % cid,
                                   {"op_id": "stop-D2", "district_id": "D2"})
        self.assertEqual(status, 201, out)
        return out["credential"]["cred_id"]

    def add_sessions(self, cid="case-1", specs=None):
        if specs is None:
            specs = [
                ("H1", 20, 30, 2), ("H2", 40, 50, 2),
                ("H3", 60, 70, 2), ("H4", 30, 40, 2),
                ("H5", 45, 55, 5), ("H6", 20, 30, 5),
            ]
        for sid, lo, hi, cap in specs:
            status, out, _ = self.post("/cases/%s/sessions" % cid, {
                "op_id": "ses-" + sid, "session_id": sid,
                "start_minute": lo, "end_minute": hi, "capacity": cap})
            self.assertEqual(status, 201, out)

    def accept_paper(self, pid, district="D1", minute=4, cid="case-1"):
        status, out, _ = self.post("/cases/%s/papers" % cid, {
            "op_id": "paper-op-" + pid, "paper_id": pid,
            "district_id": district, "minute": minute})
        self.assertIn(status, (201, 200), out)
        return out

    def issue_seat(self, seat_id, pid, rep, session, cid="case-1", op_id=None):
        return self.post("/cases/%s/seats" % cid, {
            "op_id": op_id or ("seat-op-" + seat_id),
            "seat_id": seat_id, "paper_id": pid,
            "representative_id": rep, "session_id": session})

    def make_invitation(self, iid, seat_ids, plans, deadline=15, cid="case-1",
                        op_id=None):
        return self.post("/cases/%s/invitations" % cid, {
            "op_id": op_id or ("inv-op-" + iid), "invitation_id": iid,
            "seat_ids": seat_ids, "deadline": deadline, "plans": plans})

    def answer(self, iid, rep, choice, cid="case-1", op_id=None):
        return self.post("/cases/%s/invitations/%s/answers" % (cid, iid), {
            "op_id": op_id or ("ans-op-%s-%s-%s" % (iid, rep, choice)),
            "representative_id": rep, "choice": choice})

    def swap_plan(self, name, mapping):
        return {"plan_id": name, "assignments": mapping}

    # -- initial seat issuance --------------------------------------------

    def test_session_registration_and_duplicates(self):
        self.open_case()
        status, out, _ = self.post("/cases/case-1/sessions", {
            "op_id": "s1", "session_id": "H1",
            "start_minute": 20, "end_minute": 30, "capacity": 2})
        self.assertEqual(status, 201, out)
        self.assertEqual(out["session"]["confirmed_count"], 0)
        # duplicate session id
        status, out, _ = self.post("/cases/case-1/sessions", {
            "op_id": "s1b", "session_id": "H1",
            "start_minute": 20, "end_minute": 30, "capacity": 2})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "session_exists")
        # bad interval / capacity
        status, out, _ = self.post("/cases/case-1/sessions", {
            "op_id": "sbad", "session_id": "HB",
            "start_minute": 30, "end_minute": 20, "capacity": 2})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_session_interval")
        status, out, _ = self.post("/cases/case-1/sessions", {
            "op_id": "scap", "session_id": "HC",
            "start_minute": 20, "end_minute": 30, "capacity": 0})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_capacity")
        status, out = self.get("/cases/case-1/sessions/H1")
        self.assertEqual(status, 200)
        self.assertEqual(out["session_id"], "H1")

    def test_initial_seat_preconditions(self):
        # Fresh case with NO stop: a paper accepted before... here all papers
        # are entered at minute 4 and the district never stopped.
        status, case, _ = self.post("/cases", {
            "op_id": "open-nostop", "case_id": "nostop",
            "start_minute": 0, "boards": ["A"],
            "districts": [{"district_id": "D", "boards": ["A"],
                           "min_boards": 1, "required_minutes": 1}]})
        self.assertEqual(status, 201, case)
        self.clock(5)
        self.post("/cases/nostop/sessions", {
            "op_id": "ns-h1", "session_id": "H1",
            "start_minute": 20, "end_minute": 30, "capacity": 2})
        self.post("/cases/nostop/papers", {
            "op_id": "ns-p1", "paper_id": "P1", "district_id": "D", "minute": 4})
        # district collecting -> initial seat refused
        status, out, _ = self.post("/cases/nostop/seats", {
            "op_id": "ns-seat1", "seat_id": "S1", "paper_id": "P1",
            "representative_id": "R1", "session_id": "H1"})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "district_not_stopped")

        # Main world: stopped district, but session already started.
        self.open_case()
        self.add_sessions(specs=[("HLATE", 5, 15, 2)])  # start == now -> started
        self.accept_paper("P1")
        status, out, _ = self.issue_seat("S1", "P1", "R1", "HLATE")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "session_started")
        self.assertEqual(out["session_id"], "HLATE")

        # unknown paper / session (register the standard sessions first)
        self.add_sessions()
        status, out, _ = self.issue_seat("SX", "NOPE", "R1", "H1")
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_paper")
        status, out, _ = self.issue_seat("SX", "P1", "R1", "NOPE")
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_session")

        # paper rejected by a stop cannot hold a seat
        status, out, _ = self.post("/cases/case-1/papers", {
            "op_id": "paper-rej", "paper_id": "PREJ",
            "district_id": "D1", "minute": 5})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "collection_stopped")
        status, out, _ = self.issue_seat("SREJ", "PREJ", "R9", "H1")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "paper_not_accepted")

        # happy issuance + duplicate content under another op
        status, out, _ = self.issue_seat("S1", "P1", "R1", "H1")
        self.assertEqual(status, 201, out)
        self.assertTrue(out["duplicate"] is False)
        status, out, headers = self.issue_seat("S1", "P1", "R1", "H1",
                                              op_id="seat-op-S1-replay")
        # different op_id but same domain content -> domain duplicate, 200
        self.assertEqual(status, 200, out)
        self.assertTrue(out["duplicate"])
        # same seat id different content -> conflict
        status, out, _ = self.issue_seat("S1", "P1", "R2", "H2",
                                         op_id="seat-op-S1-change")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "seat_id_conflict")
        # one paper cannot bind two seats
        self.accept_paper("P2")
        status, out, _ = self.issue_seat("S2", "P2", "R2", "H1")
        self.assertEqual(status, 201, out)
        status, out, _ = self.issue_seat("S2B", "P2", "R3", "H2",
                                         op_id="seat-op-S2B")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "paper_already_seated")

    def test_capacity_and_back_to_back_rep_rules(self):
        self.open_case()
        self.add_sessions()
        for pid in ("P1", "P2", "P3", "P4"):
            self.accept_paper(pid)
        # H6 has capacity 5; put R1 in H6 [20,30]
        status, out, _ = self.issue_seat("S1", "P1", "R1", "H6")
        self.assertEqual(status, 201, out)
        # same representative, overlapping session H1 [20,30] -> time clash
        status, out, _ = self.issue_seat("S2", "P2", "R1", "H1",
                                         op_id="seat-S2")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "seat_commit_conflict")
        self.assertEqual(out["conflicting_representatives"], ["R1"])
        # back-to-back H4 [30,40] touches H6 end 30 -> allowed
        status, out, _ = self.issue_seat("S2", "P2", "R1", "H4",
                                         op_id="seat-S2")
        self.assertEqual(status, 201, out)
        # capacity: H1 cap 2; fill S3, S4 then a third seat refused
        status, out, _ = self.issue_seat("S3", "P3", "R3", "H1")
        self.assertEqual(status, 201, out)
        status, out, _ = self.issue_seat("S4", "P4", "R4", "H1")
        self.assertEqual(status, 201, out)
        self.accept_paper("P5")
        status, out, _ = self.issue_seat("S5", "P5", "R5", "H1",
                                         op_id="seat-S5")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "seat_commit_conflict")
        self.assertIn("H1", out["conflicting_sessions"])
        # query reveals current session + original
        status, out = self.get("/cases/case-1/seats/S1")
        self.assertEqual(status, 200)
        self.assertEqual(out["session_id"], "H6")
        self.assertEqual(out["original_session_id"], "H6")
        self.assertEqual(out["representative_id"], "R1")
        self.assertEqual(len(out["history"]), 1)

    def test_representative_id_is_universal_across_cases(self):
        self.open_case("case-1")
        self.add_sessions(cid="case-1", specs=[("HA", 20, 30, 5)])
        self.accept_paper("P1", cid="case-1")
        status, out, _ = self.issue_seat("S1", "P1", "R-Uni", "HA", cid="case-1")
        self.assertEqual(status, 201, out)

        # second case with its own stopped district and overlapping hearing
        status, out, _ = self.post("/cases", {
            "op_id": "open-case-2", "case_id": "case-2", "start_minute": 0,
            "boards": ["X"],
            "districts": [{"district_id": "DX", "boards": ["X"],
                           "min_boards": 1, "required_minutes": 1}]})
        self.assertEqual(status, 201, out)
        self.clock(6)
        status, out, _ = self.post("/cases/case-2/reports", {
            "op_id": "c2-rep-1", "group_id": 1, "lo": 1, "hi": 2,
            "changes": {"X": "displaying"}})
        self.assertEqual(status, 201, out)
        status, out, _ = self.post("/cases/case-2/stops",
                                   {"op_id": "c2-stop", "district_id": "DX"})
        self.assertEqual(status, 201, out)
        self.post("/cases/case-2/sessions", {
            "op_id": "c2-hb", "session_id": "HB",
            "start_minute": 25, "end_minute": 35, "capacity": 5})
        self.post("/cases/case-2/papers", {
            "op_id": "c2-p1", "paper_id": "Q1", "district_id": "DX", "minute": 4})
        # overlapping [25,35) vs [20,30) for the same universal rep -> refuse
        status, out, _ = self.post("/cases/case-2/seats", {
            "op_id": "c2-s1", "seat_id": "T1", "paper_id": "Q1",
            "representative_id": "R-Uni", "session_id": "HB"})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "seat_commit_conflict")
        self.assertEqual(out["conflicting_representatives"], ["R-Uni"])
        # back-to-back across cases: HC [30,40] touches HA end 30 -> allowed
        self.post("/cases/case-2/sessions", {
            "op_id": "c2-hc", "session_id": "HC",
            "start_minute": 30, "end_minute": 40, "capacity": 5})
        status, out, _ = self.post("/cases/case-2/seats", {
            "op_id": "c2-s2", "seat_id": "T2", "paper_id": "Q1",
            "representative_id": "R-Uni", "session_id": "HC"})
        self.assertEqual(status, 201, out)
        status, out = self.get("/representatives/R-Uni/occupancy")
        self.assertEqual(status, 200)
        sessions = {(s["case_id"], s["session_id"]) for s in out["seats"]}
        self.assertIn(("case-1", "HA"), sessions)
        self.assertIn(("case-2", "HC"), sessions)

    # -- invitation validation --------------------------------------------

    def _world_with_four_seats(self):
        self.open_case()
        self.add_sessions()
        for pid, rep, seat, sess in [
                ("P1", "R1", "S1", "H1"), ("P2", "R2", "S2", "H1"),
                ("P3", "R3", "S3", "H2"), ("P4", "R4", "S4", "H2")]:
            self.accept_paper(pid)
            status, out, _ = self.issue_seat(seat, pid, rep, sess)
            self.assertEqual(status, 201, out)

    def test_invitation_request_validation(self):
        self._world_with_four_seats()
        # unknown seat
        status, out, _ = self.make_invitation("Ibad1", ["S1", "GHOST"], [
            self.swap_plan("A", {"S1": "H2", "GHOST": "H2"})])
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_seat")
        # empty seat list
        status, out, _ = self.make_invitation("Ibad2", [], [
            self.swap_plan("A", {})])
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_seat_ids")
        # deadline already reached / not after now
        status, out, _ = self.make_invitation("Ibad3", ["S1"], [
            self.swap_plan("A", {"S1": "H2"})], deadline=5)
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_deadline")
        # deadline not strictly before an involved original start (H1 at 20)
        status, out, _ = self.make_invitation("Ibad4", ["S1"], [
            self.swap_plan("A", {"S1": "H2"})], deadline=20)
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_deadline")
        self.assertEqual(out["session_id"], "H1")
        # deadline after target start too
        status, out, _ = self.make_invitation("Ibad5", ["S1"], [
            self.swap_plan("A", {"S1": "H2"})], deadline=40)
        self.assertEqual(status, 400)
        # plan missing an assignment
        status, out, _ = self.post("/cases/case-1/invitations", {
            "op_id": "ibad6", "invitation_id": "Ibad6", "seat_ids": ["S1", "S2"],
            "deadline": 15,
            "plans": [{"plan_id": "A", "assignments": {"S1": "H2"}}]})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "missing_assignment")
        # unknown target session
        status, out, _ = self.make_invitation("Ibad7", ["S1"], [
            self.swap_plan("A", {"S1": "ZZZ"})])
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_session")
        # duplicate plan id
        status, out, _ = self.post("/cases/case-1/invitations", {
            "op_id": "ibad8", "invitation_id": "Ibad8", "seat_ids": ["S1"],
            "deadline": 15,
            "plans": [{"plan_id": "A", "assignments": {"S1": "H2"}},
                      {"plan_id": "A", "assignments": {"S1": "H1"}}]})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "duplicate_plan")
        # reserved reject plan id
        status, out, _ = self.make_invitation("Ibad9", ["S1"], [
            self.swap_plan("reject", {"S1": "H2"})])
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_plan_id")
        # happy invitation
        status, out, _ = self.make_invitation("I1", ["S1", "S2", "S3", "S4"], [
            self.swap_plan("swap", {"S1": "H2", "S2": "H2",
                                    "S3": "H1", "S4": "H1"})])
        self.assertEqual(status, 201, out)
        # duplicate invitation id
        status, out, _ = self.make_invitation("I1", ["S1"], [
            self.swap_plan("A", {"S1": "H1"})], op_id="inv-op-I1-again")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "invitation_exists")
        # same seat in a second pending invitation
        status, out, _ = self.make_invitation("I2", ["S1"], [
            self.swap_plan("A", {"S1": "H3"})], op_id="inv-op-I2")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "seat_already_invited")
        self.assertEqual(out["invitation_id"], "I1")

    def test_invitation_requires_all_districts_stopped(self):
        # Case with one stopped and one collecting district; seat in the
        # collecting district can never be issued initially either, so build
        # the scenario via a district whose stop is later invalidated.
        self.open_case()
        self.add_sessions()
        self.accept_paper("P1", district="D1")
        self.accept_paper("P2", district="D2")
        self.issue_seat("S1", "P1", "R1", "H1")
        self.issue_seat("S2", "P2", "R2", "H1")
        # invalidate D2's stop by revoking group 2 (board B); both districts
        # share the same evidence groups, but D1 needs A+B too... revoke g2
        # breaks BOTH D1 and D2 proofs (both require 2 of A,B).
        status, out, _ = self.post("/cases/case-1/corrections", {
            "op_id": "rev-g2", "group_id": 2, "action": "revoke"})
        self.assertEqual(status, 200, out)
        self.assertIn(2, out["invalidated_credentials"])
        # issuing an invitation now is refused: involved districts not stopped
        status, out, _ = self.make_invitation("Idead", ["S1", "S2"], [
            self.swap_plan("A", {"S1": "H2", "S2": "H2"})])
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "district_not_stopped")
        self.assertIn("D1", out["not_stopped_districts"])
        self.assertIn("D2", out["not_stopped_districts"])

    # -- the universal feasibility guarantee ------------------------------

    def test_two_full_sessions_whole_group_swap_is_issuable_and_fulfils(self):
        self._world_with_four_seats()
        # Both H1 and H2 are exactly full (2/2).  One invitation moves the
        # whole group across in a single plan: every outcome keeps <= cap.
        plan = self.swap_plan("cross", {"S1": "H2", "S2": "H2",
                                        "S3": "H1", "S4": "H1"})
        status, out, _ = self.make_invitation("I-swap",
                                              ["S1", "S2", "S3", "S4"], [plan],
                                              deadline=15)
        self.assertEqual(status, 201, out)
        inv = out["invitation"]
        self.assertEqual(inv["status"], "pending")
        self.assertEqual(set(inv["plans"][0]["assignments"]),
                         {"S1", "S2", "S3", "S4"})

        # not all answered -> stays pending; mixed choices block consensus
        status, out, _ = self.answer("I-swap", "R1", "cross")
        self.assertEqual(status, 200, out)
        self.assertFalse(out["fulfilled"])
        status, out, _ = self.answer("I-swap", "R2", "cross")
        self.assertFalse(out["fulfilled"])
        status, out, _ = self.answer("I-swap", "R3", "cross")
        self.assertFalse(out["fulfilled"])
        status, out, _ = self.answer("I-swap", "R4", "cross",
                                     op_id="ans-final")
        self.assertEqual(status, 200, out)
        self.assertTrue(out["fulfilled"], out)
        self.assertEqual(out["plan_id"], "cross")
        moved = {(s["seat_id"], s["from_session_id"], s["to_session_id"])
                 for s in out["settlement"]}
        self.assertEqual(moved, {("S1", "H1", "H2"), ("S2", "H1", "H2"),
                                 ("S3", "H2", "H1"), ("S4", "H2", "H1")})

        # actual query results: current sessions and original seats
        status, s1 = self.get("/cases/case-1/seats/S1")
        self.assertEqual(s1["session_id"], "H2")
        self.assertEqual(s1["original_session_id"], "H1")
        self.assertEqual(s1["pending_invitation_id"], None)
        self.assertEqual([h["kind"] for h in s1["history"]],
                         ["issued", "reschedule"])
        self.assertEqual(s1["history"][1]["invitation_id"], "I-swap")
        status, h1 = self.get("/cases/case-1/sessions/H1")
        self.assertEqual(h1["confirmed_count"], 2)
        self.assertEqual({s["seat_id"] for s in h1["seats"]}, {"S3", "S4"})
        status, h2 = self.get("/cases/case-1/sessions/H2")
        self.assertEqual({s["seat_id"] for s in h2["seats"]}, {"S1", "S2"})
        # invitation outcome is queryable with answers
        status, inv = self.get("/cases/case-1/invitations/I-swap")
        self.assertEqual(inv["status"], "fulfilled")
        self.assertEqual(inv["chosen_plan_id"], "cross")
        self.assertEqual(set(inv["answers"]), {"R1", "R2", "R3", "R4"})
        self.assertEqual(len(inv["answer_log"]), 4)
        # answering a closed invitation is refused
        status, out, _ = self.answer("I-swap", "R1", "cross", op_id="late")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "invitation_closed")

    def test_capacity_conflict_rejects_whole_invitation_naming_session(self):
        self.open_case()
        self.add_sessions()
        self.accept_paper("P1")
        self.accept_paper("P3")
        self.accept_paper("P4")
        # H1 cap2 holds S1; H2 cap2 is exactly full with S3,S4 (stable).
        self.issue_seat("S1", "P1", "R1", "H1")
        self.issue_seat("S3", "P3", "R3", "H2")
        self.issue_seat("S4", "P4", "R4", "H2")
        # Moving S1 into full H2 -> worst H2 usage = 2 fixed + 1 promise = 3
        status, out, _ = self.make_invitation("I-over", ["S1"], [
            self.swap_plan("move", {"S1": "H2"})])
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "reschedule_conflict")
        self.assertIn("H2", out["conflicting_sessions"])
        self.assertEqual(out["capacity_conflicts"][0]["worst_usage"], 3)
        # nothing was stored
        status, lst = self.get("/cases/case-1/invitations")
        self.assertEqual(lst["invitations"], [])

        # A plan with partial in-place retention (S1 stays H1, S2 moves H3)
        # is feasible together with the full stable H2.
        self.accept_paper("P2")
        self.issue_seat("S2", "P2", "R2", "H1")
        status, out, _ = self.make_invitation("I-ok", ["S1", "S2"], [
            self.swap_plan("split", {"S1": "H1", "S2": "H3"})], deadline=15)
        self.assertEqual(status, 201, out)

    def test_new_seat_must_honour_pending_destination_promise(self):
        # H1 cap 2 has one stable seat SA.  A pending invitation may move S1
        # (currently H3) INTO H1 under its plan.  A second stable seat into H1
        # must be refused even though H1 currently has room.
        self.open_case()
        self.add_sessions(specs=[("H1", 20, 30, 2), ("H3", 60, 70, 2)])
        for pid in ("PA", "P1", "PB"):
            self.accept_paper(pid)
        status, out, _ = self.issue_seat("SA", "PA", "RA", "H1")
        self.assertEqual(status, 201, out)
        status, out, _ = self.issue_seat("S1", "P1", "R1", "H3")
        self.assertEqual(status, 201, out)
        status, out, _ = self.make_invitation("I-promise", ["S1"], [
            self.swap_plan("to-H1", {"S1": "H1"})], deadline=15)
        self.assertEqual(status, 201, out)
        # current H1 occupancy is just SA (1/2), but the promise reserves S1
        status, out, _ = self.issue_seat("SB", "PB", "RB", "H1",
                                         op_id="seat-SB")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "seat_commit_conflict")
        self.assertIn("H1", out["conflicting_sessions"])
        # routing the new seat to H3 (S1's keep/original worst case there is 1)
        self.accept_paper("PC")
        status, out, _ = self.issue_seat("SC", "PC", "RC", "H3",
                                         op_id="seat-SC")
        self.assertEqual(status, 201, out)

    def test_representative_time_guarantee_across_outcomes(self):
        self.open_case()
        self.add_sessions(specs=[
            ("A", 20, 30, 5), ("B", 40, 50, 5), ("C", 45, 55, 5),
            ("D", 50, 60, 5), ("E", 60, 70, 5)])
        for pid in ("P0", "P1", "P2"):
            self.accept_paper(pid)
        # R1 already has a stable seat in D [50,60].
        self.issue_seat("S0", "P0", "R1", "D")
        # Invitation for S1 (original A [20,30]) proposing D [50,60] clashes
        # with the stable seat -> refused.
        self.issue_seat("S1", "P1", "R1", "A")
        status, out, _ = self.make_invitation("I-clash", ["S1"], [
            self.swap_plan("to-D", {"S1": "D"})], deadline=15)
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "reschedule_conflict")
        self.assertEqual(out["conflicting_representatives"], ["R1"])
        # Back-to-back target E [60,70] touches D end 60 -> issuable and the
        # consensus swap is executable without a clash.
        status, out, _ = self.make_invitation("I-ok", ["S1"], [
            self.swap_plan("to-E", {"S1": "E"})], deadline=15)
        self.assertEqual(status, 201, out)
        status, out, _ = self.answer("I-ok", "R1", "to-E")
        self.assertEqual(status, 200, out)
        self.assertTrue(out["fulfilled"], out)
        status, occ = self.get("/representatives/R1/occupancy")
        self.assertEqual({s["session_id"] for s in occ["seats"]}, {"D", "E"})

        # Two independent pending invitations: a combination of their plans
        # clashes for the same representative even though each invitation is
        # valid on its own against the confirmed seats.
        status, out, _ = self.post("/cases/case-1/sessions", {
            "op_id": "ses-F", "session_id": "F",
            "start_minute": 70, "end_minute": 80, "capacity": 5})
        self.assertEqual(status, 201, out)
        self.accept_paper("P3")
        self.accept_paper("P4")
        self.issue_seat("T1", "P3", "R2", "A")          # A [20,30]
        self.issue_seat("T2", "P4", "R2", "F")          # F [70,80]
        status, out, _ = self.make_invitation("J1", ["T1"], [
            self.swap_plan("to-B", {"T1": "B"})], deadline=15)
        self.assertEqual(status, 201, out)
        # J2 candidate: keep F or move to B.  J1 may independently choose B,
        # so the combo (J1=to-B, J2=to-B) books R2 twice in B -> refuse J2.
        status, out, _ = self.make_invitation("J2", ["T2"], [
            self.swap_plan("to-B", {"T2": "B"}),
            self.swap_plan("stay-F", {"T2": "F"})], deadline=15,
            op_id="inv-op-J2")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "reschedule_conflict")
        self.assertEqual(out["conflicting_representatives"], ["R2"])
        status, lst = self.get("/cases/case-1/invitations")
        self.assertIn("J1", [i["invitation_id"] for i in lst["invitations"]])
        self.assertNotIn("J2", [i["invitation_id"] for i in lst["invitations"]])

    def test_multi_invitation_combo_capacity_is_safe_when_independent(self):
        # H1 cap 3: stable X + two invited seats whose worst outcomes each use
        # at most 1 in H1; sum of maxima stays within capacity.
        self.open_case()
        self.add_sessions(specs=[("H1", 20, 30, 3), ("H2", 40, 50, 3),
                                  ("H3", 60, 70, 3)])
        for pid in ("PX", "P1", "P2"):
            self.accept_paper(pid)
        self.issue_seat("X", "PX", "RX", "H1")
        self.issue_seat("S1", "P1", "R1", "H2")
        self.issue_seat("S2", "P2", "R2", "H3")
        status, out, _ = self.make_invitation("I1", ["S1"], [
            self.swap_plan("into-H1", {"S1": "H1"})], deadline=15)
        self.assertEqual(status, 201, out)
        # I2's keep is H3; its plan also moves into H1. Worst H1 = X fixed 1
        # + max(I1: keep H2=0/plan=1) + max(I2: keep H3=0/plan=1) = 3 = cap.
        status, out, _ = self.make_invitation("I2", ["S2"], [
            self.swap_plan("into-H1", {"S2": "H1"})], deadline=15,
            op_id="inv-I2")
        self.assertEqual(status, 201, out)
        # One more such promise would make worst H1 = 4 > 3.
        self.accept_paper("P3")
        self.issue_seat("S3", "P3", "R3", "H3")
        status, out, _ = self.make_invitation("I3", ["S3"], [
            self.swap_plan("into-H1", {"S3": "H1"})], deadline=15,
            op_id="inv-I3")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "reschedule_conflict")
        self.assertIn("H1", out["conflicting_sessions"])

    # -- answers, changes, rejection --------------------------------------

    def test_answers_change_and_unanimity_then_replay(self):
        self._world_with_four_seats()
        plans = [
            self.swap_plan("A", {"S1": "H2", "S2": "H2", "S3": "H1", "S4": "H1"}),
            self.swap_plan("B", {"S1": "H1", "S2": "H2", "S3": "H2", "S4": "H1"}),
        ]
        status, out, _ = self.make_invitation("Ivote",
                                              ["S1", "S2", "S3", "S4"], plans,
                                              deadline=15)
        self.assertEqual(status, 201, out)
        # R1,R2,R3 choose A; R4 chooses B -> no consensus
        for rep, choice, op in [("R1", "A", "a1"), ("R2", "A", "a2"),
                                ("R3", "A", "a3"), ("R4", "B", "a4-b")]:
            status, out, _ = self.answer("Ivote", rep, choice, op_id=op)
            self.assertEqual(status, 200, out)
            self.assertFalse(out["fulfilled"], out)
        status, inv = self.get("/cases/case-1/invitations/Ivote")
        self.assertEqual(inv["status"], "pending")
        self.assertEqual(inv["answers"]["R4"]["choice"], "B")
        self.assertEqual(len(inv["answer_log"]), 4)
        # R4 changes to A before the deadline -> unanimity -> fulfil plan A
        status, out, headers = self.answer("Ivote", "R4", "A", op_id="a4-a")
        self.assertEqual(status, 200, out)
        self.assertTrue(out["fulfilled"], out)
        self.assertEqual(out["plan_id"], "A")
        # re-sending the earlier R4-B answer (same op_id + same content)
        # replays the original non-fulfilled result
        status, replay, headers = self.answer("Ivote", "R4", "B", op_id="a4-b")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertFalse(replay["fulfilled"])
        # the change op also replays the fulfilled result
        status, replay2, headers2 = self.answer("Ivote", "R4", "A", op_id="a4-a")
        self.assertEqual(headers2.get("X-Idempotent-Replay"), "true")
        self.assertTrue(replay2["fulfilled"])
        # final state reflects plan A: S1->H2 (A), S2->H2, S3->H1, S4->H1
        status, s1 = self.get("/cases/case-1/seats/S1")
        self.assertEqual(s1["session_id"], "H2")
        status, s2 = self.get("/cases/case-1/seats/S2")
        self.assertEqual(s2["session_id"], "H2")
        status, s3 = self.get("/cases/case-1/seats/S3")
        self.assertEqual(s3["session_id"], "H1")

    def test_answer_from_outsider_and_bad_choice(self):
        self._world_with_four_seats()
        self.make_invitation("I1", ["S1", "S2"], [
            self.swap_plan("A", {"S1": "H3", "S2": "H3"})], deadline=15)
        status, out, _ = self.answer("I1", "R9", "A")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "representative_not_participant")
        status, out, _ = self.answer("I1", "R1", "NOPE")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_choice")
        self.assertEqual(out["valid_choices"], ["A", "reject"])

    def test_rejection_voids_invitation_and_frees_seats_for_new_one(self):
        self._world_with_four_seats()
        plan = self.swap_plan("cross", {"S1": "H2", "S2": "H2",
                                        "S3": "H1", "S4": "H1"})
        self.make_invitation("I1", ["S1", "S2", "S3", "S4"], [plan], deadline=15)
        # R1 rejects -> whole invitation void immediately
        status, out, headers = self.answer("I1", "R1", "reject", op_id="rej1")
        self.assertEqual(status, 200, out)
        self.assertTrue(out["voided"])
        self.assertEqual(out["void_reason"], "representative_rejected")
        status, inv = self.get("/cases/case-1/invitations/I1")
        self.assertEqual(inv["status"], "voided")
        self.assertEqual(inv["void_reason"], "representative_rejected")
        self.assertEqual(inv["void_detail"]["representative_id"], "R1")
        self.assertEqual(inv["answers"]["R1"]["choice"], "reject")
        # all seats keep their confirmed original sessions
        for seat, sess in (("S1", "H1"), ("S2", "H1"), ("S3", "H2"), ("S4", "H2")):
            status, s = self.get("/cases/case-1/seats/%s" % seat)
            self.assertEqual(s["session_id"], sess)
            self.assertIsNone(s["pending_invitation_id"])
        # answers to the dead invitation are refused
        status, out, _ = self.answer("I1", "R2", "cross", op_id="late-ans")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "invitation_closed")
        # replay of the rejection returns the void result
        status, replay, headers = self.answer("I1", "R1", "reject", op_id="rej1")
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual(replay["invitation"]["status"], "voided")
        # the same seats can be invited again; old answers do not carry over
        status, out, _ = self.make_invitation("I2",
                                              ["S1", "S2", "S3", "S4"], [plan],
                                              deadline=16, op_id="inv-I2")
        self.assertEqual(status, 201, out)
        self.assertEqual(out["invitation"]["answers"], {})
        status, inv2 = self.get("/cases/case-1/invitations/I2")
        self.assertEqual(inv2["status"], "pending")
        # this time everyone agrees and the swap completes
        for rep in ("R1", "R2", "R3", "R4"):
            status, out, _ = self.answer("I2", rep, "cross",
                                         op_id="i2-" + rep)
        self.assertTrue(out["fulfilled"], out)
        status, s1 = self.get("/cases/case-1/seats/S1")
        self.assertEqual(s1["session_id"], "H2")

    # -- deadline expiry ---------------------------------------------------

    def test_deadline_expiry_voids_and_is_persisted(self):
        self._world_with_four_seats()
        self.make_invitation("Itime", ["S1", "S2"], [
            self.swap_plan("A", {"S1": "H3", "S2": "H3"})], deadline=15)
        # minute 14: deadline not reached
        status, out, _ = self.clock(14, op_id="clk-14")
        self.assertEqual(out["voided_invitations"], [])
        status, inv = self.get("/cases/case-1/invitations/Itime")
        self.assertEqual(inv["status"], "pending")
        # minute 15 == deadline -> clock reaches it -> void in the same commit
        status, out, _ = self.clock(15, op_id="clk-15")
        self.assertEqual([v["invitation_id"] for v in out["voided_invitations"]],
                         ["Itime"])
        status, inv = self.get("/cases/case-1/invitations/Itime")
        self.assertEqual(inv["status"], "voided")
        self.assertEqual(inv["void_reason"], "deadline_reached")
        self.assertEqual(inv["void_detail"]["deadline"], 15)
        # seats retained
        status, s1 = self.get("/cases/case-1/seats/S1")
        self.assertEqual(s1["session_id"], "H1")
        # cannot answer an expired invitation
        status, out, _ = self.answer("Itime", "R1", "A")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "invitation_closed")
        # clock cannot go backwards
        status, out, _ = self.clock(10)
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "clock_backward")

    # -- district reopening via evidence correction ------------------------

    def test_district_reopen_voids_invitation_and_restop_allows_new_one(self):
        self.open_case()
        self.add_sessions()
        for pid, rep, seat, sess in [("P1", "R1", "S1", "H1"),
                                     ("P2", "R2", "S2", "H1")]:
            self.accept_paper(pid)
            self.issue_seat(seat, pid, rep, sess)
        self.make_invitation("Iopen", ["S1", "S2"], [
            self.swap_plan("A", {"S1": "H2", "S2": "H2"})], deadline=15)
        # evidence correction revokes board B group -> D1 stop fails proof
        status, out, _ = self.post("/cases/case-1/corrections", {
            "op_id": "fix-revoke-b", "group_id": 2, "action": "revoke"})
        self.assertEqual(status, 200, out)
        self.assertIn("Iopen", out["voided_invitations"])
        status, inv = self.get("/cases/case-1/invitations/Iopen")
        self.assertEqual(inv["status"], "voided")
        self.assertEqual(inv["void_reason"], "district_reopened")
        self.assertEqual(inv["void_detail"]["district_id"], "D1")
        status, st = self.get("/cases/case-1/districts/D1/status")
        self.assertEqual(st["state"], "collecting")
        # seats unchanged
        status, s1 = self.get("/cases/case-1/seats/S1")
        self.assertEqual(s1["session_id"], "H1")
        # while collecting, a new invitation is refused
        status, out, _ = self.make_invitation("Inew-bad", ["S1", "S2"], [
            self.swap_plan("A", {"S1": "H2", "S2": "H2"})], deadline=16,
            op_id="inv-Inew-bad")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "district_not_stopped")
        # re-add board B evidence and re-stop D1
        status, out, _ = self.post("/cases/case-1/reports", {
            "op_id": "rep-b-new", "group_id": 3, "lo": 1, "hi": 2,
            "changes": {"B": "displaying"}})
        self.assertEqual(status, 201, out)
        status, out, _ = self.post("/cases/case-1/stops",
                                   {"op_id": "stop-D1-again", "district_id": "D1"})
        self.assertEqual(status, 201, out)
        # new invitation after re-stop works; old answers cannot be reused
        status, out, _ = self.make_invitation("Inew", ["S1", "S2"], [
            self.swap_plan("A", {"S1": "H2", "S2": "H2"})], deadline=18,
            op_id="inv-Inew")
        self.assertEqual(status, 201, out)
        self.assertEqual(out["invitation"]["answer_log"], [])
        status, out, _ = self.answer("Inew", "R1", "A")
        self.assertEqual(status, 200, out)
        self.assertFalse(out["fulfilled"])
        status, out, _ = self.answer("Inew", "R2", "A")
        self.assertTrue(out["fulfilled"], out)
        status, s1 = self.get("/cases/case-1/seats/S1")
        self.assertEqual(s1["session_id"], "H2")
        # completed reschedule survives another evidence change elsewhere?
        # A further correction that reopens D1 must not undo the swap.
        status, out, _ = self.post("/cases/case-1/corrections", {
            "op_id": "fix-revoke-a", "group_id": 1, "action": "revoke"})
        self.assertEqual(status, 200, out)
        status, s1 = self.get("/cases/case-1/seats/S1")
        self.assertEqual(s1["session_id"], "H2")
        status, inv = self.get("/cases/case-1/invitations/Inew")
        self.assertEqual(inv["status"], "fulfilled")

    # -- restart persistence ----------------------------------------------

    def test_pending_invitation_survives_restart_and_can_be_answered(self):
        self._world_with_four_seats()
        plan = self.swap_plan("cross", {"S1": "H2", "S2": "H2",
                                        "S3": "H1", "S4": "H1"})
        status, out, _ = self.make_invitation("Ipersist",
                                              ["S1", "S2", "S3", "S4"], [plan],
                                              deadline=15)
        self.assertEqual(status, 201, out)
        # one answer before restart
        status, out, _ = self.answer("Ipersist", "R1", "cross")
        self.assertEqual(status, 200, out)

        # restart the server on the same state file
        self.httpd.shutdown()
        self.httpd.server_close()
        httpd2, app2 = make_server("127.0.0.1", 0, self.state)
        port2 = httpd2.server_address[1]
        t2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        t2.start()
        try:
            def call2(method, path, body=None):
                url = "http://127.0.0.1:%d%s" % (port2, path)
                data = None if body is None else json.dumps(body).encode()
                req = urllib.request.Request(
                    url, data=data, method=method,
                    headers={"Content-Type": "application/json"})
                try:
                    with urllib.request.urlopen(req) as resp:
                        return resp.status, json.loads(resp.read().decode())
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode())

            status, inv = call2("GET", "/cases/case-1/invitations/Ipersist")
            self.assertEqual(status, 200)
            self.assertEqual(inv["status"], "pending")
            self.assertEqual(inv["answers"]["R1"]["choice"], "cross")
            status, s1 = call2("GET", "/cases/case-1/seats/S1")
            self.assertEqual(s1["session_id"], "H1")
            # idempotent replay of the original create survives restart
            status, replayed = call2("POST", "/cases/case-1/invitations", {
                "op_id": "inv-op-Ipersist", "invitation_id": "Ipersist",
                "seat_ids": ["S1", "S2", "S3", "S4"], "deadline": 15,
                "plans": [plan]})
            self.assertEqual(status, 201)
            self.assertEqual(replayed["invitation"]["invitation_id"], "Ipersist")
            # finish the group after restart
            for rep in ("R2", "R3", "R4"):
                status, out = call2("POST",
                                    "/cases/case-1/invitations/Ipersist/answers",
                                    {"op_id": "post-restart-" + rep,
                                     "representative_id": rep, "choice": "cross"})
                self.assertEqual(status, 200, out)
            self.assertTrue(out["fulfilled"], out)
            status, s1 = call2("GET", "/cases/case-1/seats/S1")
            self.assertEqual(s1["session_id"], "H2")
        finally:
            httpd2.shutdown()
            httpd2.server_close()


    def test_path_aliases_and_generated_ids(self):
        self.open_case()
        # /hearings is an alias for /sessions
        status, out, _ = self.post("/cases/case-1/hearings", {
            "op_id": "alias-h1", "session_id": "HA",
            "start_minute": 20, "end_minute": 30, "capacity": 2})
        self.assertEqual(status, 201, out)
        status, lst = self.get("/cases/case-1/hearings")
        self.assertEqual(status, 200)
        self.assertIn("HA", [s["session_id"] for s in lst["sessions"]])
        status, detail = self.get("/cases/case-1/hearings/HA")
        self.assertEqual(status, 200)
        self.assertEqual(detail["session_id"], "HA")

        # paper .../representative alias with an auto-generated seat id
        self.accept_paper("PA")
        status, out, _ = self.post("/cases/case-1/papers/PA/representative", {
            "op_id": "alias-rep", "representative_id": "RA", "session_id": "HA"})
        self.assertEqual(status, 201, out)
        self.assertTrue(out["generated_seat_id"])
        seat_a = out["seat"]["seat_id"]
        self.assertTrue(seat_a.startswith("SEAT-"))

        # second seat fills HA (cap 2)
        self.accept_paper("PB")
        status, out, _ = self.post("/cases/case-1/seats", {
            "op_id": "alias-seat-b", "seat_id": "SB", "paper_id": "PB",
            "representative_id": "RB", "session_id": "HA"})
        self.assertEqual(status, 201, out)
        self.post("/cases/case-1/sessions", {
            "op_id": "alias-hb", "session_id": "HB",
            "start_minute": 40, "end_minute": 50, "capacity": 2})

        # /reschedules alias for invitations
        status, out, _ = self.post("/cases/case-1/reschedules", {
            "op_id": "alias-inv", "invitation_id": "IR",
            "seat_ids": [seat_a, "SB"], "deadline": 15,
            "plans": [{"plan_id": "move",
                       "assignments": {seat_a: "HB", "SB": "HB"}}]})
        self.assertEqual(status, 201, out)
        status, lst = self.get("/cases/case-1/reschedules")
        self.assertIn("IR", [i["invitation_id"] for i in lst["invitations"]])
        # /reschedules/.../replies alias for answers; two distinct reps
        status, out, _ = self.post(
            "/cases/case-1/reschedules/IR/replies",
            {"op_id": "alias-ans-ra", "representative_id": "RA", "choice": "move"})
        self.assertEqual(status, 200, out)
        self.assertFalse(out["fulfilled"])
        status, out, _ = self.post(
            "/cases/case-1/reschedules/IR/replies",
            {"op_id": "alias-ans-rb", "representative_id": "RB", "choice": "move"})
        self.assertEqual(status, 200, out)
        self.assertTrue(out["fulfilled"], out)
        status, inv = self.get("/cases/case-1/reschedules/IR")
        self.assertEqual(inv["status"], "fulfilled")

        # auto-generated invitation id works on the canonical route too
        status, out, _ = self.post("/cases/case-1/invitations", {
            "op_id": "auto-inv", "seat_ids": [seat_a, "SB"], "deadline": 30,
            "plans": [{"plan_id": "stay",
                       "assignments": {seat_a: "HB", "SB": "HB"}}]})
        self.assertEqual(status, 201, out)
        self.assertTrue(out["invitation"]["invitation_id"].startswith("INV-"))

    def test_one_representative_two_back_to_back_seats_in_one_invitation(self):
        self.open_case()
        self.add_sessions(specs=[
            ("H1", 20, 30, 5), ("H4", 30, 40, 5),
            ("H2", 40, 50, 5), ("H5", 50, 60, 5)])
        self.accept_paper("P1")
        self.accept_paper("P2")
        status, out, _ = self.issue_seat("S1", "P1", "R1", "H1")
        self.assertEqual(status, 201, out)
        # H1 ends at 30 == H4 starts at 30: same rep back-to-back is allowed
        status, out, _ = self.issue_seat("S2", "P2", "R1", "H4",
                                         op_id="seat-S2-multi")
        self.assertEqual(status, 201, out)
        status, out, _ = self.make_invitation("Imulti", ["S1", "S2"], [
            self.swap_plan("move", {"S1": "H2", "S2": "H5"})], deadline=15)
        self.assertEqual(status, 201, out)
        # R1 is the sole participant (one answer covers both seats)
        status, out, _ = self.answer("Imulti", "R1", "move")
        self.assertEqual(status, 200, out)
        self.assertTrue(out["fulfilled"], out)
        self.assertEqual(len(out["settlement"]), 2)
        status, occ = self.get("/representatives/R1/occupancy")
        self.assertEqual({(s["seat_id"], s["session_id"]) for s in occ["seats"]},
                         {("S1", "H2"), ("S2", "H5")})


if __name__ == "__main__":
    unittest.main()
