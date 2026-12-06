"""End-to-end tests for motion voting with delegation chains.

Covers: frozen per-motion rosters and quorum validation; chain routing and
whole-batch authorisation; cycle rejection; ballot invalidation when an old
delegation edge is changed/withdrawn (including the same-tail reroute and
tail-forward cases); vote replacement and single-seat changes; same-minute
submission ordering; session-end gating with seal still available; sealed
snapshot retrieval; per-motion independence; idempotent replay and restart
persistence.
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


class MotionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="council-motion-test-")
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
        return self.call("POST", path, body)

    def get(self, path):
        status, out, _ = self.call("GET", path)
        return status, out

    def clock(self, minute, op_id=None):
        body = {"minute": minute}
        if op_id:
            body["op_id"] = op_id
        return self.post("/clock", body)

    # -- world builder ----------------------------------------------------

    def build_world(self, n=6, session_id="H1", start=20, end=45, capacity=10,
                    cid="case-1", advance_to=None):
        status, out, _ = self.post("/cases", {
            "op_id": "open-" + cid, "case_id": cid,
            "notice_text": "动议表决测试公示", "start_minute": 0,
            "boards": ["A", "B"],
            "districts": [{"district_id": "D1", "boards": ["A", "B"],
                           "min_boards": 2, "required_minutes": 2}]})
        self.assertEqual(status, 201, out)
        self.clock(5)
        for gid, board in ((1, "A"), (2, "B")):
            status, out, _ = self.post("/cases/%s/reports" % cid, {
                "op_id": "rep-%s-%d" % (cid, gid), "group_id": gid,
                "lo": 1, "hi": 2, "changes": {board: "displaying"}})
            self.assertEqual(status, 201, out)
        status, out, _ = self.post("/cases/%s/stops" % cid,
                                   {"op_id": "stop-" + cid, "district_id": "D1"})
        self.assertEqual(status, 201, out)
        status, out, _ = self.post("/cases/%s/sessions" % cid, {
            "op_id": "ses-" + session_id, "session_id": session_id,
            "start_minute": start, "end_minute": end, "capacity": capacity})
        self.assertEqual(status, 201, out)
        seats = []
        for i in range(1, n + 1):
            pid = "P%d" % i
            seat = "S%d" % i
            rep = "R%d" % i
            status, out, _ = self.post("/cases/%s/papers" % cid, {
                "op_id": "paper-op-%s" % pid, "paper_id": pid,
                "district_id": "D1", "minute": 4})
            self.assertIn(status, (200, 201), out)
            status, out, _ = self.post("/cases/%s/seats" % cid, {
                "op_id": "seat-op-%s" % seat, "seat_id": seat,
                "paper_id": pid, "representative_id": rep,
                "session_id": session_id})
            self.assertEqual(status, 201, out)
            seats.append({"seat_id": seat, "representative_id": rep, "paper_id": pid})
        self.clock(start if advance_to is None else advance_to)
        self.cid = cid
        self.sid = session_id
        self.seats = seats
        return seats

    def open_motion(self, mid="M1", quorum=5, text="关于道路拓宽的动议",
                    session_id=None, op_id=None, **extra):
        body = {"op_id": op_id or ("motion-op-" + mid), "motion_id": mid,
                "session_id": session_id or self.sid, "text": text, "quorum": quorum}
        body.update(extra)
        return self.post("/cases/%s/motions" % self.cid, body)

    def delegation(self, mid, rep, target, op_id=None, path=None):
        body = {"op_id": op_id or ("del-op-%s-%s-%s" % (mid, rep, target)),
                "representative_id": rep}
        if target is not None:
            body["to_representative_id"] = target
        route = path or ("/cases/%s/motions/%s/delegations" % (self.cid, mid))
        return self.post(route, body)

    def withdraw(self, mid, rep, op_id=None):
        return self.post(
            "/cases/%s/motions/%s/delegations/withdraw" % (self.cid, mid),
            {"op_id": op_id or ("wd-op-%s-%s" % (mid, rep)),
             "representative_id": rep})

    def vote(self, mid, voter, entries, op_id=None, path=None):
        return self.post(path or "/cases/%s/motions/%s/votes" % (self.cid, mid), {
            "op_id": op_id or ("vote-op-%s-%s" % (mid, voter)),
            "voter_representative_id": voter, "votes": entries})

    def seal(self, mid, op_id=None, path=None):
        return self.post(path or "/cases/%s/motions/%s/seal" % (self.cid, mid),
                         {"op_id": op_id or ("seal-op-" + mid)})

    def motion(self, mid):
        return self.get("/cases/%s/motions/%s" % (self.cid, mid))

    # -- opening / roster / quorum -----------------------------------------

    def test_open_freezes_roster_and_validates_quorum(self):
        seats = self.build_world(n=6)
        status, out, _ = self.open_motion("M1", quorum=5)
        self.assertEqual(status, 201, out)
        m = out["motion"]
        self.assertEqual(m["status"], "open")
        self.assertEqual(m["roster_size"], 6)
        self.assertEqual([r["seat_id"] for r in m["roster"]],
                         ["S1", "S2", "S3", "S4", "S5", "S6"])
        self.assertEqual([r["representative_id"] for r in m["roster"]],
                         ["R1", "R2", "R3", "R4", "R5", "R6"])
        self.assertEqual(m["quorum"], 5)
        self.assertEqual(m["current_minute"], 20)
        self.assertTrue(m["voting_open"])
        self.assertEqual(m["tally"]["quorum_gap"], 5)
        self.assertFalse(m["tally"]["quorum_reached"])
        # second motion on the same session gets its own frozen copy
        status, out2, _ = self.open_motion("M2", quorum=1, op_id="motion-op-M2")
        self.assertEqual(status, 201, out2)
        # duplicate motion id
        status, out, _ = self.open_motion("M1", quorum=1, op_id="motion-dup")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "motion_exists")
        # quorum out of [1, roster_size]
        for bad in (0, 7, -1):
            status, out, _ = self.open_motion("Mq%d" % bad, quorum=bad,
                                              op_id="motion-q-%d" % bad)
            self.assertEqual(status, 400, (bad, out))
            self.assertEqual(out["error"], "bad_quorum")
        # missing text / quorum
        status, out, _ = self.post("/cases/%s/motions" % self.cid, {
            "op_id": "motion-no-text", "motion_id": "MX", "session_id": self.sid,
            "quorum": 2})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_motion_text")
        status, out, _ = self.post("/cases/%s/motions" % self.cid, {
            "op_id": "motion-no-q", "motion_id": "MY", "session_id": self.sid,
            "text": "x"})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "missing_field")
        # unknown session / case
        status, out, _ = self.open_motion("MZ", session_id="NOPE",
                                          op_id="motion-bad-sess")
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_session")
        status, out, _ = self.post("/cases/no-case/motions", {
            "op_id": "motion-no-case", "motion_id": "MZ",
            "session_id": self.sid, "text": "x", "quorum": 1})
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_case")
        # list + session-nested listing
        status, lst = self.get("/cases/%s/motions" % self.cid)
        self.assertEqual(status, 200)
        self.assertEqual({m["motion_id"] for m in lst["motions"]},
                         {"M1", "M2"})
        status, lst2 = self.get("/cases/%s/sessions/%s/motions" % (self.cid, self.sid))
        self.assertEqual(status, 200)
        self.assertEqual(len(lst2["motions"]), 2)
        # opening through the session-nested POST route (session from path)
        status, out, _ = self.post(
            "/cases/%s/sessions/%s/motions" % (self.cid, self.sid),
            {"op_id": "motion-nested", "motion_id": "M3",
             "text": "嵌套场次路径开设", "quorum": 1})
        self.assertEqual(status, 201, out)
        self.assertEqual(out["motion"]["session_id"], self.sid)
        status, lst3 = self.get("/cases/%s/sessions/%s/motions" % (self.cid, self.sid))
        self.assertEqual({m["motion_id"] for m in lst3["motions"]},
                         {"M1", "M2", "M3"})

    def test_open_requires_session_in_progress_and_nonempty_roster(self):
        # session starts at 30; the world clock is held at 20 -> not started
        self.build_world(n=2, session_id="HLATE", start=30, end=45, advance_to=20)
        status, out, _ = self.open_motion("MEarly", quorum=1,
                                          session_id="HLATE")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "session_not_started")
        self.assertEqual(out["start_minute"], 30)
        # advance past the end -> opening refused as session_ended
        self.clock(45, op_id="clk-end")
        status, out, _ = self.open_motion("MLate", quorum=1,
                                          session_id="HLATE", op_id="motion-late")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "session_ended")
        # a session with no confirmed seats -> empty roster
        status, out, _ = self.post("/cases/%s/sessions" % self.cid, {
            "op_id": "ses-empty", "session_id": "HEMPTY",
            "start_minute": 10, "end_minute": 50, "capacity": 5})
        self.assertEqual(status, 201, out)
        status, out, _ = self.open_motion("MEmpty", quorum=1,
                                          session_id="HEMPTY", op_id="motion-empty")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "empty_roster")

    # -- chains, voting, tally --------------------------------------------

    def test_chain_delegation_voting_and_quorum_rule(self):
        self.build_world(n=6)
        status, out, _ = self.open_motion("M1", quorum=5)
        self.assertEqual(status, 201, out)
        # R1 -> R2 -> R3 (tail R3); R4 -> R5 (tail R5); R6 stays own tail
        for rep, target, op in [("R1", "R2", "d-r1"), ("R2", "R3", "d-r2"),
                                 ("R4", "R5", "d-r4")]:
            status, out, _ = self.delegation("M1", rep, target, op_id=op)
            self.assertEqual(status, 200, out)
        status, m = self.motion("M1")
        auth = {a["seat_id"]: a for a in m["seat_authority"]}
        self.assertEqual(auth["S1"]["delegation_route"], ["R1", "R2", "R3"])
        self.assertEqual(auth["S1"]["current_tail_representative_id"], "R3")
        self.assertEqual(auth["S2"]["delegation_route"], ["R2", "R3"])
        self.assertEqual(auth["S3"]["delegation_route"], ["R3"])
        self.assertEqual(auth["S4"]["current_tail_representative_id"], "R5")
        self.assertEqual(auth["S6"]["current_tail_representative_id"], "R6")

        # R3 casts three original seats in one batch (Chinese labels accepted)
        status, out, _ = self.vote("M1", "R3", [
            {"seat_id": "S1", "choice": "赞成"},
            {"seat_id": "S2", "choice": "反对"},
            {"seat_id": "S3", "choice": "yes"}], op_id="v-r3")
        self.assertEqual(status, 201, out)
        t = out["tally"]
        self.assertEqual((t["participating"], t["yes"], t["no"], t["abstain"]),
                         (3, 2, 1, 0))
        # R5 casts S4 yes + S5 abstain; R6 casts S6 yes
        status, out, _ = self.vote("M1", "R5", [
            {"seat_id": "S4", "choice": "yes"},
            {"seat_id": "S5", "choice": "abstain"}], op_id="v-r5")
        self.assertEqual(status, 201, out)
        status, out, _ = self.vote("M1", "R6", [
            {"seat_id": "S6", "choice": "赞成"}], op_id="v-r6")
        self.assertEqual(status, 201, out)
        t = out["tally"]
        self.assertEqual(t["roster_size"], 6)
        self.assertEqual(t["participating"], 6)       # abstention counts
        self.assertEqual((t["yes"], t["no"], t["abstain"]), (4, 1, 1))
        self.assertEqual(t["quorum_gap"], 0)
        self.assertTrue(t["quorum_reached"])
        self.assertTrue(t["passed"])                  # 6 >= 5 and 4 > 1
        # every seat maps to exactly one counted ballot
        self.assertEqual(sum(1 for s in t["seats"] if s["counted"]), 6)

    def test_quorum_threshold_and_yes_must_exceed_no(self):
        self.build_world(n=4)
        self.open_motion("M1", quorum=3)
        # only two seats vote: quorum 3 not reached
        self.vote("M1", "R1", [{"seat_id": "S1", "choice": "yes"}], op_id="v1")
        self.vote("M1", "R2", [{"seat_id": "S2", "choice": "no"}], op_id="v2")
        status, m = self.motion("M1")
        t = m["tally"]
        self.assertEqual(t["participating"], 2)
        self.assertEqual(t["quorum_gap"], 1)
        self.assertFalse(t["quorum_reached"])
        self.assertFalse(t["passed"])
        # third participating seat is an abstention -> quorum reached; yes(1) == no(1)
        self.vote("M1", "R3", [{"seat_id": "S3", "choice": "abstain"}], op_id="v3")
        status, m = self.motion("M1")
        t = m["tally"]
        self.assertEqual(t["participating"], 3)
        self.assertEqual(t["quorum_gap"], 0)
        self.assertTrue(t["quorum_reached"])
        self.assertFalse(t["passed"])                 # yes 1 not > no 1
        # change S3 to yes (single-seat change) -> passes
        status, out, _ = self.vote("M1", "R3", [
            {"seat_id": "S3", "choice": "yes"}], op_id="v3-change")
        self.assertEqual(status, 201, out)
        self.assertEqual(out["replaced_ballot_ids"], ["VOT-0003"])
        self.assertTrue(out["tally"]["passed"])
        # S4 never voted -> not participating, gap stays 0 because quorum met
        self.assertEqual(out["tally"]["not_participating"], 1)

    # -- delegation validation and cycles ----------------------------------

    def test_delegation_request_validation(self):
        self.build_world(n=4)
        self.open_motion("M1", quorum=2)
        # representative not in roster
        status, out, _ = self.delegation("M1", "R9", "R1", op_id="d-bad-rep")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "representative_not_in_roster")
        # target not in roster
        status, out, _ = self.delegation("M1", "R1", "R9", op_id="d-bad-target")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "delegate_not_in_roster")
        # self delegation
        status, out, _ = self.delegation("M1", "R1", "R1", op_id="d-self")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "self_delegation")
        # unknown motion
        status, out, _ = self.delegation("MX", "R1", "R2", op_id="d-no-motion")
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_motion")
        # happy establish
        status, out, _ = self.delegation("M1", "R1", "R2", op_id="d1")
        self.assertEqual(status, 200, out)
        self.assertEqual(out["action"], "establish")
        self.assertTrue(out["changed"])
        edge_id = out["delegation"]["edge_id"]
        # same target under a new op is a no-op (no new incarnation)
        status, out2, _ = self.delegation("M1", "R1", "R2", op_id="d1-again")
        self.assertEqual(status, 200, out2)
        self.assertFalse(out2["changed"])
        self.assertEqual(out2["delegation"]["edge_id"], edge_id)
        # withdraw of a delegation that does not exist
        status, out, _ = self.withdraw("M1", "R3", op_id="wd-none")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "delegation_not_found")
        # explicit null target on the upsert route also withdraws
        status, out, _ = self.post(
            "/cases/case-1/motions/M1/delegations",
            {"op_id": "d-null-wd", "representative_id": "R1",
             "to_representative_id": None})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["action"], "withdraw")
        status, m = self.motion("M1")
        self.assertEqual(m["delegations"], [])
        self.assertEqual([e["action"] for e in m["delegation_log"]],
                         ["establish", "withdraw"])

    def test_cycle_change_rejected_whole_and_nothing_written(self):
        self.build_world(n=6)
        self.open_motion("M1", quorum=2)
        # chain R1 -> R2 -> R3
        self.delegation("M1", "R1", "R2", op_id="d1")
        self.delegation("M1", "R2", "R3", op_id="d2")
        # R3 -> R1 closes a cycle R1->R2->R3->R1
        status, out, _ = self.delegation("M1", "R3", "R1", op_id="d-cycle")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "delegation_cycle")
        self.assertEqual(out["cycle_path"], ["R3", "R1", "R2", "R3"])
        # self cycle via change of R3 to itself is blocked earlier (self_delegation)
        status, out, _ = self.delegation("M1", "R3", "R3", op_id="d-self2")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "self_delegation")
        # trying to reroute R2 -> R1 also cycles (R1 -> R2)
        status, out, _ = self.delegation("M1", "R2", "R1", op_id="d-cycle2")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "delegation_cycle")
        self.assertEqual(out["cycle_path"], ["R2", "R1", "R2"])
        # nothing was written: graph and log unchanged
        status, m = self.motion("M1")
        self.assertEqual({e["from_representative_id"]: e["to_representative_id"]
                          for e in m["delegations"]},
                         {"R1": "R2", "R2": "R3"})
        self.assertEqual([e["action"] for e in m["delegation_log"]],
                         ["establish", "establish"])
        # the rejected op_id is not consumed: same op_id with valid content works
        status, out, _ = self.delegation("M1", "R3", "R4", op_id="d-cycle")
        self.assertEqual(status, 200, out)
        self.assertEqual(out["action"], "establish")

    # -- invalidation semantics -------------------------------------------

    def test_withdraw_one_edge_invalidates_only_route_ballots(self):
        self.build_world(n=6)
        self.open_motion("M1", quorum=5)
        self.delegation("M1", "R1", "R2", op_id="d1")
        self.delegation("M1", "R2", "R3", op_id="d2")
        self.delegation("M1", "R4", "R5", op_id="d4")
        # R3 is tail for S1 (R1), S2 (R2) and its own S3
        status, out, _ = self.vote("M1", "R3", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S2", "choice": "no"},
            {"seat_id": "S3", "choice": "yes"}], op_id="v-r3")
        self.assertEqual(status, 201, out)
        ballots_by_seat = {b["seat_id"]: b for b in out["ballots"]}
        bid_s1 = ballots_by_seat["S1"]["ballot_id"]
        bid_s2 = ballots_by_seat["S2"]["ballot_id"]
        bid_s3 = ballots_by_seat["S3"]["ballot_id"]
        # R5 / R6 votes keep the council at six participating
        self.vote("M1", "R5", [{"seat_id": "S4", "choice": "yes"},
                                {"seat_id": "S5", "choice": "abstain"}], op_id="v-r5")
        self.vote("M1", "R6", [{"seat_id": "S6", "choice": "yes"}], op_id="v-r6")
        status, m = self.motion("M1")
        self.assertEqual(m["tally"]["participating"], 6)

        # withdraw the middle edge R2 -> R3
        status, out, _ = self.withdraw("M1", "R2", op_id="wd-r2r3")
        self.assertEqual(status, 200, out)
        self.assertEqual(sorted(out["invalidated_ballot_ids"]),
                         sorted([bid_s1, bid_s2]))
        t = out["tally"]
        # S3 (R3's own right), S4/S5 (R5 chain), S6 (R6) survive = 4
        self.assertEqual(t["participating"], 4)
        self.assertEqual((t["yes"], t["no"], t["abstain"]), (3, 0, 1))
        self.assertEqual(t["quorum_gap"], 1)
        self.assertFalse(t["passed"])

        status, m = self.motion("M1")
        states = {b["ballot_id"]: b for b in m["ballots"]}
        self.assertEqual(states[bid_s1]["state"], "invalid")
        self.assertEqual(states[bid_s1]["invalid_reason"], "delegation_withdrawn")
        self.assertEqual(states[bid_s1]["invalidated_by"]["from_representative_id"], "R2")
        self.assertEqual(states[bid_s2]["state"], "invalid")
        self.assertEqual(states[bid_s3]["state"], "valid")
        # per-seat view now shows R2 as the new tail for S1/S2
        auth = {a["seat_id"]: a for a in m["seat_authority"]}
        self.assertEqual(auth["S1"]["current_tail_representative_id"], "R2")
        self.assertEqual(auth["S2"]["current_tail_representative_id"], "R2")
        self.assertEqual(auth["S3"]["current_tail_representative_id"], "R3")

        # re-establishing the identical route with a NEW incarnation must NOT
        # revive the old ballots; a fresh vote is required
        status, out, _ = self.delegation("M1", "R2", "R3", op_id="d2-restore")
        self.assertEqual(status, 200, out)
        self.assertNotEqual(out["delegation"]["edge_id"], "E-3")
        status, m = self.motion("M1")
        states = {b["ballot_id"]: b for b in m["ballots"]}
        self.assertEqual(states[bid_s1]["state"], "invalid")
        self.assertEqual(states[bid_s2]["state"], "invalid")
        self.assertEqual(m["tally"]["participating"], 4)
        # R3 can vote again under the restored route for S1 only (single seat)
        status, out, _ = self.vote("M1", "R3", [
            {"seat_id": "S1", "choice": "yes"}], op_id="v-s1-new")
        self.assertEqual(status, 201, out)
        self.assertEqual(out["tally"]["participating"], 5)
        self.assertEqual(out["tally"]["quorum_gap"], 0)
        self.assertTrue(out["tally"]["passed"])

    def test_change_edge_invalidates_even_when_same_person_stays_tail(self):
        self.build_world(n=3)
        self.open_motion("M1", quorum=2)
        # A=R1 -> B=R2 -> C=R3
        self.delegation("M1", "R1", "R2", op_id="d1")
        self.delegation("M1", "R2", "R3", op_id="d2")
        status, out, _ = self.vote("M1", "R3", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S2", "choice": "no"},
            {"seat_id": "S3", "choice": "yes"}], op_id="v-c")
        self.assertEqual(status, 201, out)
        s1_bid = out["ballots"][0]["ballot_id"]
        # reroute R1 directly to R3: C remains the actual voter/tail for S1,
        # but the old edge R1->R2 is gone -> the S1 ballot dies anyway
        status, out, _ = self.delegation("M1", "R1", "R3", op_id="d-reroute")
        self.assertEqual(status, 200, out)
        self.assertIn(s1_bid, out["invalidated_ballot_ids"])
        status, m = self.motion("M1")
        states = {b["ballot_id"]: b for b in m["ballots"]}
        self.assertEqual(states[s1_bid]["state"], "invalid")
        self.assertEqual(states[s1_bid]["invalid_reason"], "delegation_changed")
        # S2 (path R2->R3) and S3 (own) unaffected
        self.assertEqual(m["tally"]["participating"], 2)
        # fresh vote by R3 under the new direct route is accepted
        status, out, _ = self.vote("M1", "R3", [
            {"seat_id": "S1", "choice": "yes"}], op_id="v-s1-reroute")
        self.assertEqual(status, 201, out)
        self.assertTrue(out["tally"]["quorum_reached"])

    def test_tail_forwarding_kills_ballots_it_cast(self):
        self.build_world(n=3)
        self.open_motion("M1", quorum=2)
        self.delegation("M1", "R1", "R2", op_id="d1")
        # R2 is tail for S1 (via R1) and S2 (own); R3 independent
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S2", "choice": "yes"}], op_id="v-r2")
        self.assertEqual(status, 201, out)
        ids = [b["ballot_id"] for b in out["ballots"]]
        # R2 forwards the rights in hand to R3 -> both ballots fail
        status, out, _ = self.delegation("M1", "R2", "R3", op_id="d2-tail")
        self.assertEqual(status, 200, out)
        self.assertEqual(sorted(out["invalidated_ballot_ids"]), sorted(ids))
        status, m = self.motion("M1")
        for bid in ids:
            b = next(x for x in m["ballots"] if x["ballot_id"] == bid)
            self.assertEqual(b["state"], "invalid")
            self.assertEqual(b["invalid_reason"], "tail_forwarded")
        self.assertEqual(m["tally"]["participating"], 0)
        # now R3 is tail for S1/S2 and can re-cast the whole batch
        status, out, _ = self.vote("M1", "R3", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S2", "choice": "abstain"}], op_id="v-r3-new")
        self.assertEqual(status, 201, out)
        self.assertEqual(out["tally"]["participating"], 2)
        self.assertEqual(out["tally"]["abstain"], 1)

    # -- batch validation / replacement / ordering ------------------------

    def test_batch_authorization_is_atomic(self):
        self.build_world(n=4)
        self.open_motion("M1", quorum=2)
        self.delegation("M1", "R1", "R2", op_id="d1")   # tail R2 for S1/S2? no: R2 owns S2
        # R2 is tail of S1 (R1->R2) and S2 (own); R3/R4 independent
        # batch mixes an authorized seat S1 with an unauthorized S3 (R3 tail)
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S3", "choice": "no"}], op_id="v-mixed")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "vote_not_authorized")
        self.assertEqual(out["voter_representative_id"], "R2")
        unauthorized = {u["seat_id"]: u for u in out["unauthorized"]}
        self.assertIn("S3", unauthorized)
        self.assertEqual(unauthorized["S3"]["current_tail_representative_id"], "R3")
        # nothing written
        status, m = self.motion("M1")
        self.assertEqual(m["ballots"], [])
        self.assertEqual(m["batches"], [])
        self.assertEqual(m["tally"]["participating"], 0)
        # unknown seat / bad choice / duplicate seat / empty list
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S9", "choice": "yes"}], op_id="v-bad-seat")
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_motion_seat")
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "maybe"}], op_id="v-bad-choice")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_vote_choice")
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S1", "choice": "no"}], op_id="v-dup")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "duplicate_vote_seat")
        status, out, _ = self.post(
            "/cases/case-1/motions/M1/votes",
            {"op_id": "v-empty", "voter_representative_id": "R2", "votes": []})
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_votes")
        # a failed batch op_id can be reused after fixing the request
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "yes"}], op_id="v-mixed")
        self.assertEqual(status, 201, out)

    def test_replacement_marks_old_ballot_and_single_seat_change(self):
        self.build_world(n=3)
        self.open_motion("M1", quorum=2)
        # no delegations: each representative votes their own seat
        status, out, _ = self.vote("M1", "R1", [
            {"seat_id": "S1", "choice": "yes"}], op_id="v-first-s1")
        self.assertEqual(status, 201, out)
        old_s1 = out["ballots"][0]["ballot_id"]
        status, out2, _ = self.vote("M1", "R2", [
            {"seat_id": "S2", "choice": "yes"}], op_id="v-first-s2")
        self.assertEqual(status, 201, out2)
        old_s2 = out2["ballots"][0]["ballot_id"]
        # change only S1 to no (a one-seat batch); S2 is untouched
        status, out3, _ = self.vote("M1", "R1", [
            {"seat_id": "S1", "choice": "no"}], op_id="v-change-s1")
        self.assertEqual(status, 201, out3)
        self.assertEqual(out3["replaced_ballot_ids"], [old_s1])
        status, m = self.motion("M1")
        states = {b["ballot_id"]: b for b in m["ballots"]}
        self.assertEqual(states[old_s1]["state"], "replaced")
        self.assertEqual(states[old_s1]["replaced_by_ballot_id"],
                         m["seat_latest"]["S1"])
        self.assertEqual(states[old_s2]["state"], "valid")
        self.assertEqual(m["seat_latest"]["S2"], old_s2)
        t = m["tally"]
        self.assertEqual((t["yes"], t["no"]), (1, 1))   # S2 yes, S1 no
        self.assertEqual(t["participating"], 2)
        # replay of the original S1 batch returns the original response
        status, replay, headers = self.vote("M1", "R1", [
            {"seat_id": "S1", "choice": "yes"}], op_id="v-first-s1")
        self.assertEqual(status, 201)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
        self.assertEqual([b["ballot_id"] for b in replay["ballots"]], [old_s1])
        # same op_id different payload -> conflict
        status, out, _ = self.vote("M1", "R1", [
            {"seat_id": "S1", "choice": "no"}], op_id="v-first-s1")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "op_id_conflict")

    def test_same_minute_order_decides_authorization_and_effect(self):
        self.build_world(n=2)
        self.clock(21)
        self.open_motion("M1", quorum=1)   # all events at minute 21
        self.delegation("M1", "R1", "R2", op_id="d1")
        # vote before the withdrawal is valid at cast
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "yes"}], op_id="v-before")
        self.assertEqual(status, 201, out)
        bid = out["ballots"][0]["ballot_id"]
        # withdraw later in the same minute -> the ballot dies by order
        status, out, _ = self.withdraw("M1", "R1", op_id="wd1")
        self.assertEqual(status, 200, out)
        self.assertIn(bid, out["invalidated_ballot_ids"])
        # a vote submitted after the withdrawal by R2 is no longer authorised
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "yes"}], op_id="v-after")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "vote_not_authorized")
        # the principal R1 can vote its own seat directly
        status, out, _ = self.vote("M1", "R1", [
            {"seat_id": "S1", "choice": "abstain"}], op_id="v-r1-own")
        self.assertEqual(status, 201, out)
        status, m = self.motion("M1")
        # event order within the same minute: open seq=1, establish seq=2,
        # first vote seq=3, withdraw seq=4, own re-vote seq=5
        self.assertEqual(m["delegation_log"][0]["seq"], 2)
        self.assertEqual(m["delegation_log"][0]["action"], "establish")
        self.assertEqual(m["ballots"][0]["cast_seq"], 3)
        self.assertEqual(m["delegation_log"][1]["seq"], 4)
        self.assertEqual(m["delegation_log"][1]["action"], "withdraw")
        self.assertLess(m["delegation_log"][0]["seq"], m["ballots"][0]["cast_seq"])
        self.assertLess(m["ballots"][0]["cast_seq"], m["delegation_log"][1]["seq"])
        self.assertEqual(m["tally"]["participating"], 1)
        self.assertEqual(m["tally"]["abstain"], 1)

    # -- session end, sealing, snapshots ----------------------------------

    def test_session_end_gates_writes_but_seal_remains(self):
        self.build_world(n=3, end=25)
        self.open_motion("M1", quorum=2)
        self.vote("M1", "R1", [{"seat_id": "S1", "choice": "yes"}], op_id="v1")
        self.clock(25, op_id="clk-end")      # end minute reached (half-open)
        status, out, _ = self.delegation("M1", "R2", "R3", op_id="d-late")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "session_ended")
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S2", "choice": "yes"}], op_id="v-late")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "session_ended")
        # sealing still works at/after the end
        status, seal_resp, headers = self.seal("M1")
        self.assertEqual(status, 200, seal_resp)
        self.assertFalse(seal_resp["already_sealed"])
        self.assertEqual(seal_resp["result"]["participating"], 1)
        self.assertTrue(seal_resp["seal"]["roster"])
        # further writes are refused because sealed
        status, err_out, _ = self.vote("M1", "R1", [
            {"seat_id": "S1", "choice": "no"}], op_id="v-after-seal")
        self.assertEqual(status, 409)
        self.assertEqual(err_out["error"], "motion_sealed")
        status, err_out, _ = self.delegation("M1", "R2", "R3", op_id="d-after-seal")
        self.assertEqual(status, 409)
        self.assertEqual(err_out["error"], "motion_sealed")
        # sealing again with a new op returns the frozen seal
        status, out2, _ = self.seal("M1", op_id="seal-again")
        self.assertEqual(status, 200)
        self.assertTrue(out2["already_sealed"])
        self.assertEqual(out2["seal"]["sealed_seq"], seal_resp["seal"]["sealed_seq"])
        # seal / result endpoints and detail agree
        status, seal = self.get("/cases/case-1/motions/M1/seal")
        self.assertEqual(status, 200)
        self.assertEqual(seal["result"], seal_resp["result"])
        status, result = self.get("/cases/case-1/motions/M1/result")
        self.assertEqual(status, 200)
        self.assertTrue(result["sealed"])
        self.assertEqual(result["result"], seal_resp["result"])
        status, m = self.motion("M1")
        self.assertEqual(m["status"], "sealed")
        self.assertEqual(m["tally"], seal_resp["result"])
        # seal bundle records counted and excluded ballots with basis
        counted = [s for s in seal["result"]["seats"] if s["counted"]]
        excluded = [s for s in seal["result"]["seats"] if not s["counted"]]
        self.assertEqual([s["seat_id"] for s in counted], ["S1"])
        self.assertEqual({s["seat_id"] for s in excluded}, {"S2", "S3"})
        self.assertEqual(len(seal["ballots"]), 1)
        self.assertEqual(seal["roster"], m["roster"])

    def test_seal_preserves_invalidated_and_replaced_records(self):
        self.build_world(n=3)
        self.open_motion("M1", quorum=2)
        self.delegation("M1", "R1", "R2", op_id="d1")
        # R2 is tail for S1 (R1 -> R2) and for its own S2
        status, out, _ = self.vote("M1", "R2", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S2", "choice": "yes"}], op_id="v-r2")
        self.assertEqual(status, 201, out)
        ids = [b["ballot_id"] for b in out["ballots"]]
        # replace S2 with no (old S2 ballot -> replaced)
        status, out2, _ = self.vote("M1", "R2", [
            {"seat_id": "S2", "choice": "no"}], op_id="v-s2-change")
        self.assertEqual(status, 201, out2)
        self.assertEqual(out2["replaced_ballot_ids"], [ids[1]])
        # withdraw R1->R2 kills the S1 ballot whose route used that edge
        status, out, _ = self.withdraw("M1", "R1", op_id="wd-r1")
        self.assertEqual(status, 200, out)
        self.assertIn(ids[0], out["invalidated_ballot_ids"])
        status, out, _ = self.seal("M1")
        self.assertEqual(status, 200, out)
        seal = out["seal"]
        states = {b["ballot_id"]: b["state"] for b in seal["ballots"]}
        self.assertEqual(states[ids[0]], "invalid")       # S1 killed by withdrawal
        self.assertEqual(states[ids[1]], "replaced")       # old S2 replaced
        # newest S2 ballot (no) is counted; S1 excluded
        t = seal["result"]
        self.assertEqual(t["participating"], 1)
        self.assertEqual(t["no"], 1)
        self.assertFalse(t["passed"])                      # quorum 2 not reached
        seat_s1 = next(s for s in t["seats"] if s["seat_id"] == "S1")
        self.assertEqual(seat_s1["excluded_reason"], "invalid")
        seat_s2 = next(s for s in t["seats"] if s["seat_id"] == "S2")
        self.assertTrue(seat_s2["counted"])
        self.assertEqual(seat_s2["choice"], "no")

    # -- independence, aliases, restart ------------------------------------

    def test_two_motions_have_independent_state_and_aliases_work(self):
        self.build_world(n=3)
        self.open_motion("M1", quorum=2)
        self.open_motion("M2", quorum=1, op_id="motion-op-M2", text="第二项动议")
        self.delegation("M1", "R1", "R2", op_id="d-m1")
        self.vote("M1", "R2", [{"seat_id": "S1", "choice": "yes"}], op_id="v-m1")
        # M2 has no delegations: R1 votes its own seat
        status, out, _ = self.post(
            "/cases/case-1/motions/M2/ballots",
            {"op_id": "v-m2-alias", "voter_representative_id": "R1",
             "votes": [{"seat_id": "S1", "choice": "abstain"}]})
        self.assertEqual(status, 201, out)
        self.assertEqual(out["tally"]["abstain"], 1)
        status, m1 = self.motion("M1")
        status, m2 = self.motion("M2")
        self.assertEqual(len(m1["delegations"]), 1)
        self.assertEqual(m2["delegations"], [])
        self.assertEqual(m1["tally"]["yes"], 1)
        self.assertEqual(m2["tally"]["abstain"], 1)
        # proxy alias for delegation + close alias for seal
        status, out, _ = self.post(
            "/cases/case-1/motions/M2/proxies",
            {"op_id": "d-m2-alias", "representative_id": "R2",
             "to_representative_id": "R3"})
        self.assertEqual(status, 200, out)
        status, out, _ = self.post(
            "/cases/case-1/motions/M2/close", {"op_id": "seal-m2-alias"})
        self.assertEqual(status, 200, out)
        self.assertEqual(out["result"]["participating"], 1)
        status, seal = self.get("/cases/case-1/motions/M2/seal")
        self.assertEqual(status, 200)
        self.assertEqual(seal["motion_id"], "M2")

    def test_restart_preserves_motion_and_allows_continuation(self):
        self.build_world(n=6)
        self.open_motion("M1", quorum=5)
        self.delegation("M1", "R1", "R2", op_id="d1")
        self.delegation("M1", "R2", "R3", op_id="d2")
        self.vote("M1", "R3", [
            {"seat_id": "S1", "choice": "yes"},
            {"seat_id": "S2", "choice": "no"},
            {"seat_id": "S3", "choice": "yes"}], op_id="v-r3")
        self.withdraw("M1", "R2", op_id="wd-r2")
        # seal a second motion before restart
        self.open_motion("M2", quorum=1, op_id="motion-op-M2")
        self.vote("M2", "R6", [{"seat_id": "S6", "choice": "yes"}], op_id="v-m2")
        self.seal("M2", op_id="seal-m2")

        # restart the server on the same state file
        self.httpd.shutdown()
        self.httpd.server_close()
        httpd2, _ = make_server("127.0.0.1", 0, self.state)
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
                        return resp.status, json.loads(resp.read().decode()), dict(resp.headers)
                except urllib.error.HTTPError as e:
                    return e.code, json.loads(e.read().decode()), dict(e.headers)

            status, m1, _ = call2("GET", "/cases/case-1/motions/M1")
            self.assertEqual(status, 200)
            self.assertEqual(m1["status"], "open")
            self.assertEqual(len(m1["ballots"]), 3)
            self.assertEqual(m1["tally"]["participating"], 1)   # only S3 survives
            self.assertEqual(m1["tally"]["quorum_gap"], 4)
            # the withdrawal op replays from the persisted op log
            status, replay, headers = call2(
                "POST", "/cases/case-1/motions/M1/delegations/withdraw",
                {"op_id": "wd-r2", "representative_id": "R2"})
            self.assertEqual(status, 200)
            self.assertEqual(headers.get("X-Idempotent-Replay"), "true")
            self.assertEqual(len(replay["invalidated_ballot_ids"]), 2)
            # continue handling after restart: R2 re-votes S1 under R1->R2
            status, out, _ = call2(
                "POST", "/cases/case-1/motions/M1/votes",
                {"op_id": "v-s1-after-restart", "voter_representative_id": "R2",
                 "votes": [{"seat_id": "S1", "choice": "yes"}]})
            self.assertEqual(status, 201, out)
            self.assertEqual(out["tally"]["participating"], 2)
            # sealed M2 is retrievable with the same conclusion and basis
            status, seal, _ = call2("GET", "/cases/case-1/motions/M2/seal")
            self.assertEqual(status, 200)
            self.assertTrue(seal["result"]["passed"])
            self.assertEqual(seal["result"]["yes"], 1)
            self.assertEqual(len(seal["roster"]), 6)
            status, m2, _ = call2("GET", "/cases/case-1/motions/M2")
            self.assertEqual(m2["status"], "sealed")
            # replay the M2 seal op after restart
            status, replay_seal, headers2 = call2(
                "POST", "/cases/case-1/motions/M2/seal", {"op_id": "seal-m2"})
            self.assertEqual(status, 200)
            self.assertEqual(headers2.get("X-Idempotent-Replay"), "true")
            self.assertEqual(replay_seal["seal"]["result"], seal["result"])
        finally:
            httpd2.shutdown()
            httpd2.server_close()

    def test_concurrent_votes_commit_one_consistent_state(self):
        self.build_world(n=6)
        self.open_motion("M1", quorum=6)
        results = []

        def cast(i):
            status, out, _ = self.vote(
                "M1", "R%d" % i,
                [{"seat_id": "S%d" % i, "choice": "yes"}],
                op_id="concurrent-v%d" % i)
            results.append((i, status, out.get("tally", {}).get("participating")))

        threads = [threading.Thread(target=cast, args=(i,)) for i in range(1, 7)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(s for _i, s, _p in results), [201] * 6, results)
        status, m = self.motion("M1")
        self.assertEqual(len(m["ballots"]), 6)
        self.assertEqual(m["tally"]["participating"], 6)
        self.assertEqual(m["tally"]["yes"], 6)
        self.assertTrue(m["tally"]["passed"])       # quorum 6 and 6 > 0
        # every persisted batch has a distinct commit order seq
        seqs = sorted(b["seq"] for b in m["batches"])
        self.assertEqual(seqs, [2, 3, 4, 5, 6, 7])


if __name__ == "__main__":
    unittest.main()
