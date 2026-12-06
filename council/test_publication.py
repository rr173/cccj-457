"""End-to-end tests for decision publication (决定刊发) with the independent
gazette registry.

Both the council service (``server.py``) and the gazette (``gazette_server.py``)
run as in-process HTTP servers on ephemeral ports with fresh JSON state files,
so the cross-process protocol, persistence and restart behaviour are exercised
over real HTTP.  One extra test runs ``demo_publication.py`` as a real pair of
subprocesses and checks its final marker.

Covered rules:

* draft preparation binds draft id -> case + sealed-passed motions + public
  body + expected predecessor (empty for the first issue); motion gates;
  same-id/different-content conflict;
* inclusion allocates ``GZ-{case}-{seq:03d}``, stores body / motion sources /
  previous issue, moves the per-case current pointer; reader history and
  by-number lookup keep old issues;
* predecessor matching: correction chain; two drafts on the same predecessor
  have exactly one winner (``previous_issue_mismatch`` for the loser);
* withdrawal tombstone blocks later/late sends at both services; withdrawing an
  already-included draft reports the original issue number;
* lost receipt (fault drops the response after commit) -> council shows
  ``pending_verification``; restarted council continues by draft id and recovers
  the same issue; gazette restart independently keeps records; gazette down
  then recover replays the idempotent inclusion;
* linearisability of concurrent inclusion vs withdrawal at the gazette and at
  the council edge;
* the rerunnable subprocess demo exits 0 and prints DEMO_OK with the same issue.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from gazette_server import make_gazette_server
from server import make_server

HERE = os.path.dirname(os.path.abspath(__file__))


class Http:
    def __init__(self, port, timeout=15):
        self.port = port
        self.base = "http://127.0.0.1:%d" % port
        self.timeout = timeout

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                obj = json.loads(raw) if raw else {}
            except ValueError:
                obj = {"error": "bad_json", "message": raw[:300]}
            return e.code, obj, dict(e.headers)

    def post(self, path, body):
        status, obj, _ = self.call("POST", path, body)
        return status, obj

    def get(self, path):
        status, obj, _ = self.call("GET", path)
        return status, obj


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="council-pub-test-")
        self.gz_state = os.path.join(self.tmp, "gazette.json")
        self.co_state = os.path.join(self.tmp, "council.json")
        self.gz_httpd, self.gz_app = make_gazette_server(
            "127.0.0.1", 0, self.gz_state)
        self.gz_port = self.gz_httpd.server_address[1]
        self.gz_thread = threading.Thread(target=self.gz_httpd.serve_forever,
                                         daemon=True)
        self.gz_thread.start()
        self.gz = Http(self.gz_port)
        self.gz_url = "http://127.0.0.1:%d" % self.gz_port

        self.co_httpd, self.co_app = make_server(
            "127.0.0.1", 0, self.co_state, gazette_url=self.gz_url)
        self.co_port = self.co_httpd.server_address[1]
        self.co_thread = threading.Thread(target=self.co_httpd.serve_forever,
                                          daemon=True)
        self.co_thread.start()
        self.co = Http(self.co_port)

    def tearDown(self):
        for httpd in (self.co_httpd, self.gz_httpd):
            try:
                httpd.shutdown()
            except Exception:
                pass
            try:
                httpd.server_close()
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- server restarts -----------------------------------------------------

    def restart_gazette(self, same_port=True):
        self.gz_httpd.shutdown()
        self.gz_httpd.server_close()
        port = self.gz_port if same_port else 0
        self.gz_httpd, self.gz_app = make_gazette_server(
            "127.0.0.1", port, self.gz_state)
        if not same_port:
            self.gz_port = self.gz_httpd.server_address[1]
            self.gz_url = "http://127.0.0.1:%d" % self.gz_port
        self.gz_thread = threading.Thread(target=self.gz_httpd.serve_forever,
                                          daemon=True)
        self.gz_thread.start()
        self.gz = Http(self.gz_port)

    def restart_council(self, same_port=True):
        self.co_httpd.shutdown()
        self.co_httpd.server_close()
        port = self.co_port if same_port else 0
        self.co_httpd, self.co_app = make_server(
            "127.0.0.1", port, self.co_state, gazette_url=self.gz_url)
        if not same_port:
            self.co_port = self.co_httpd.server_address[1]
        self.co_thread = threading.Thread(target=self.co_httpd.serve_forever,
                                         daemon=True)
        self.co_thread.start()
        self.co = Http(self.co_port)

    # -- world builder ------------------------------------------------------

    def build_world(self, cid="case-pub", n=1, sid="H", start=20, end=40):
        status, out = self.co.post("/cases", {
            "op_id": "open-" + cid, "case_id": cid,
            "notice_text": "决定刊发测试案", "start_minute": 0,
            "boards": ["A"],
            "districts": [{"district_id": "D", "boards": ["A"],
                           "min_boards": 1, "required_minutes": 1}]})
        self.assertEqual(status, 201, out)
        self.co.post("/clock", {"minute": 5})
        status, out = self.co.post("/cases/%s/reports" % cid, {
            "op_id": "rep-" + cid, "group_id": 1, "lo": 1, "hi": 2,
            "changes": {"A": "displaying"}})
        self.assertEqual(status, 201, out)
        status, out = self.co.post("/cases/%s/stops" % cid,
                                   {"op_id": "stop-" + cid, "district_id": "D"})
        self.assertEqual(status, 201, out)
        status, out = self.co.post("/cases/%s/sessions" % cid, {
            "op_id": "ses-" + cid, "session_id": sid, "start_minute": start,
            "end_minute": end, "capacity": max(n, 1)})
        self.assertEqual(status, 201, out)
        for i in range(1, n + 1):
            pid, seat, rep = "P%d" % i, "S%d" % i, "R%d" % i
            status, out = self.co.post("/cases/%s/papers" % cid, {
                "op_id": "paper-%s-%d" % (cid, i), "paper_id": pid,
                "district_id": "D", "minute": 4})
            self.assertIn(status, (200, 201), out)
            status, out = self.co.post("/cases/%s/seats" % cid, {
                "op_id": "seat-%s-%d" % (cid, i), "seat_id": seat,
                "paper_id": pid, "representative_id": rep, "session_id": sid})
            self.assertEqual(status, 201, out)
        self.co.post("/clock", {"minute": start})
        return cid

    def open_motion(self, cid, mid="M-1", quorum=1, text="是否通过正式决定"):
        status, out = self.co.post("/cases/%s/motions" % cid, {
            "op_id": "open-" + mid, "motion_id": mid, "session_id": "H",
            "title": mid + "标题", "text": text, "quorum": quorum})
        self.assertEqual(status, 201, out)
        return out["motion"]

    def vote(self, cid, mid, rep, entries, op=None):
        return self.co.post("/cases/%s/motions/%s/votes" % (cid, mid), {
            "op_id": op or ("vote-" + mid + "-" + rep),
            "voter_representative_id": rep,
            "votes": [{"seat_id": s, "choice": ch} for s, ch in entries]})

    def seal(self, cid, mid, op=None):
        return self.co.post("/cases/%s/motions/%s/seal" % (cid, mid),
                            {"op_id": op or ("seal-" + mid)})

    def make_passed_motion(self, cid="case-pub", mid="M-1", n=1):
        self.build_world(cid=cid, n=n)
        self.open_motion(cid, mid=mid, quorum=1)
        entries = [("S%d" % i, "yes") for i in range(1, n + 1)]
        status, out = self.vote(cid, mid, "R1", entries, op="vote-" + mid)
        self.assertEqual(status, 201, out)
        self.co.post("/clock", {"minute": 40})
        status, seal_out = self.seal(cid, mid)
        self.assertEqual(status, 200, seal_out)
        self.assertTrue(seal_out["result"]["passed"], seal_out["result"])
        return cid

    # -- publication helpers ------------------------------------------------

    def draft_path(self, cid, did, action=None):
        p = "/cases/%s/publications/drafts/%s" % (cid, did)
        return p + ("/" + action if action else "")

    def prepare_draft(self, cid, did, motion_ids=("M-1",), expected=None,
                      body=None, op=None, extra=None):
        payload = {"op_id": op or ("draft-op-" + did), "draft_id": did,
                   "motion_ids": list(motion_ids),
                   "body": body or ("公开正文-" + did),
                   "expected_previous_issue_no": expected}
        if extra:
            payload.update(extra)
        return self.co.post("/cases/%s/publications/drafts" % cid, payload)

    def send_draft(self, cid, did, op=None):
        return self.co.post(self.draft_path(cid, did, "send"),
                            {"op_id": op or ("send-op-" + did)})

    def continue_draft(self, cid, did, op):
        return self.co.post(self.draft_path(cid, did, "continue"), {"op_id": op})

    def withdraw_draft(self, cid, did, op, reason=None):
        body = {"op_id": op}
        if reason:
            body["reason"] = reason
        return self.co.post(self.draft_path(cid, did, "withdraw"), body)

    def draft_detail(self, cid, did):
        return self.co.get(self.draft_path(cid, did))

    # -- tests --------------------------------------------------------------

    def test_happy_path_first_publication_and_reader_queries(self):
        cid = self.make_passed_motion(cid="happy-case")

        status, out = self.prepare_draft(cid, "D-1", expected=None)
        self.assertEqual(status, 201, out)
        self.assertEqual(out["draft"]["status"], "prepared")
        self.assertIsNone(out["draft"]["content"]["expected_previous_issue_no"])

        status, sent = self.send_draft(cid, "D-1")
        self.assertEqual(status, 200, sent)
        self.assertEqual(sent["result"], "published")
        self.assertEqual(sent["issue_no"], "GZ-happy-case-001")

        # Council draft records the same formal number and the full issue.
        status, detail = self.draft_detail(cid, "D-1")
        self.assertEqual(status, 200)
        self.assertEqual(detail["draft"]["status"], "published")
        self.assertEqual(detail["draft"]["issue_no"], "GZ-happy-case-001")
        self.assertEqual(detail["draft"]["issue"]["body"], "公开正文-D-1")
        self.assertEqual(
            [s["motion_id"] for s in detail["draft"]["issue"]["motion_sources"]],
            ["M-1"])
        self.assertIsNone(detail["draft"]["issue"]["previous_issue_no"])

        # Case query shows draft handling status.
        status, case_view = self.co.get("/cases/%s" % cid)
        self.assertEqual(status, 200)
        pubs = {d["draft_id"]: d for d in case_view["publication_drafts"]}
        self.assertEqual(pubs["D-1"]["status"], "published")
        self.assertEqual(pubs["D-1"]["status_zh"], "已收录")
        self.assertEqual(pubs["D-1"]["issue_no"], "GZ-happy-case-001")

        # Readers query the gazette: current, history and by-number lookup.
        status, cur = self.gz.get("/gazette/cases/%s/current" % cid)
        self.assertEqual(status, 200, cur)
        self.assertEqual(cur["current_issue_no"], "GZ-happy-case-001")
        status, overview = self.gz.get("/gazette/cases/%s" % cid)
        self.assertEqual(status, 200)
        self.assertEqual([i["issue_no"] for i in overview["issues"]],
                         ["GZ-happy-case-001"])
        status, issue = self.gz.get(
            "/gazette/cases/%s/issues/GZ-happy-case-001" % cid)
        self.assertEqual(status, 200)
        self.assertEqual(issue["draft_id"], "D-1")
        self.assertEqual(issue["status"], "current")

        # Gazette-side replay of the same inclusion (same bound fingerprint
        # and source snapshots) returns the same issue.
        status, replay = self.gz.post("/gazette/inclusions", {
            "draft_id": "D-1", "case_id": cid, "body": "公开正文-D-1",
            "motion_sources": detail["draft"]["motion_sources"],
            "expected_previous_issue_no": None,
            "content_fingerprint": detail["draft"]["content_fingerprint"]})
        self.assertEqual(status, 200, replay)
        self.assertTrue(replay["already_included"])
        self.assertEqual(replay["issue_no"], "GZ-happy-case-001")

        # Council op-id replay returns the stored success with replay header.
        status, _, headers = self.co.call(
            "POST", self.draft_path(cid, "D-1", "send"),
            {"op_id": "send-op-D-1"})
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")

    def test_draft_binding_and_motion_gates(self):
        cid = self.build_world(cid="gate-case", n=2)
        # One passed motion (quorum 1, R1's S1 yes), one failed sealed motion
        # (quorum 2 but only one participating seat), one unsealed motion.
        self.open_motion(cid, mid="M-OK", quorum=1)
        status, out = self.vote(cid, "M-OK", "R1", [("S1", "yes")])
        self.assertEqual(status, 201, out)
        self.open_motion(cid, mid="M-FAIL", quorum=2)
        status, out = self.vote(cid, "M-FAIL", "R1", [("S1", "yes")])
        self.assertEqual(status, 201, out)
        self.open_motion(cid, mid="M-OPEN", quorum=1)
        self.co.post("/clock", {"minute": 40})
        status, ok_seal = self.seal(cid, "M-OK")
        self.assertEqual(status, 200)
        self.assertTrue(ok_seal["result"]["passed"])
        status, fail_seal = self.seal(cid, "M-FAIL")
        self.assertEqual(status, 200)
        self.assertFalse(fail_seal["result"]["passed"])

        # Unknown motion.
        status, out = self.prepare_draft(cid, "D-X1", motion_ids=("M-NOPE",))
        self.assertEqual(status, 404)
        self.assertEqual(out["error"], "no_such_motion")

        # Unsealed motion.
        status, out = self.prepare_draft(cid, "D-X2", motion_ids=("M-OPEN",))
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "motion_not_sealed")

        # Sealed but not passed.
        status, out = self.prepare_draft(cid, "D-X3", motion_ids=("M-FAIL",))
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "motion_not_passed")

        # A list mixing a good and a bad motion is rejected whole.
        status, out = self.prepare_draft(
            cid, "D-X4", motion_ids=("M-OK", "M-FAIL"))
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "motion_not_passed")

        # Empty motion list / empty body.
        status, out = self.prepare_draft(cid, "D-X5", motion_ids=())
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_motion_ids")
        status, out = self.prepare_draft(cid, "D-X6", body="   ")
        self.assertEqual(status, 400)
        self.assertEqual(out["error"], "bad_public_body")

        # Same draft id + same content is a duplicate returning the same draft.
        status, d1 = self.prepare_draft(cid, "D-BIND", motion_ids=("M-OK",),
                                        body="绑定正文", expected=None,
                                        op="draft-bind-1")
        self.assertEqual(status, 201)
        status, d1b = self.prepare_draft(cid, "D-BIND", motion_ids=("M-OK",),
                                         body="绑定正文", expected=None,
                                         op="draft-bind-2")
        self.assertEqual(status, 200)
        self.assertTrue(d1b["duplicate"])
        self.assertEqual(d1b["draft"]["content_fingerprint"],
                         d1["draft"]["content_fingerprint"])

        # Same draft id bound to different content is a conflict.
        status, out = self.prepare_draft(cid, "D-BIND", motion_ids=("M-OK",),
                                        body="不同正文", expected=None,
                                        op="draft-bind-3")
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "draft_id_conflict")

        # Omitted draft id is auto-generated per case and usable by number.
        status, out = self.co.post(
            "/cases/%s/publications/drafts" % cid,
            {"op_id": "draft-auto", "motion_ids": ["M-OK"], "body": "自动号"})
        self.assertEqual(status, 201, out)
        self.assertEqual(out["draft"]["draft_id"], "DRAFT-1")

    def test_predecessor_match_correction_chain_and_sibling_race(self):
        cid = self.make_passed_motion(cid="chain-case")
        status, d1 = self.prepare_draft(cid, "D-1", expected=None)
        self.assertEqual(status, 201, d1)
        status, s1 = self.send_draft(cid, "D-1")
        self.assertEqual(status, 200, s1)
        i1 = "GZ-chain-case-001"
        self.assertEqual(s1["issue_no"], i1)

        # Correction draft bound to the current issue -> new issue 002.
        status, d2 = self.prepare_draft(cid, "D-2", expected=i1,
                                         body="更正正文")
        self.assertEqual(status, 201, d2)
        status, s2 = self.send_draft(cid, "D-2")
        self.assertEqual(status, 200, s2)
        i2 = "GZ-chain-case-002"
        self.assertEqual(s2["issue_no"], i2)

        # The old issue is superseded but still queryable by its original number
        # with its full saved body/sources/predecessor.
        status, old = self.gz.get("/gazette/cases/%s/issues/%s" % (cid, i1))
        self.assertEqual(status, 200)
        self.assertEqual(old["status"], "superseded")
        self.assertEqual(old["superseded_by"], i2)
        self.assertEqual(old["body"], "公开正文-D-1")

        # D-1 keeps its one original issue even though that issue is superseded.
        status, d1get = self.draft_detail(cid, "D-1")
        self.assertEqual(d1get["draft"]["issue_no"], i1)

        # Two different drafts based on the same predecessor i2: exactly one
        # can be included.
        for did in ("D-A", "D-B"):
            status, out = self.prepare_draft(cid, did, expected=i2,
                                             body="兄弟草稿 " + did)
            self.assertEqual(status, 201, out)
        status, a = self.send_draft(cid, "D-A")
        self.assertEqual(status, 200, a)
        i3 = "GZ-chain-case-003"
        self.assertEqual(a["issue_no"], i3)

        status, b = self.send_draft(cid, "D-B")
        self.assertEqual(status, 409)
        self.assertEqual(b["error"], "previous_issue_mismatch")
        self.assertEqual(b["expected_previous_issue_no"], i2)
        self.assertEqual(b["actual_current_issue_no"], i3)
        self.assertEqual(b["current_issue"]["issue_no"], i3)

        # Loser draft is confirmed previous_mismatch on the council side.
        status, bget = self.draft_detail(cid, "D-B")
        self.assertEqual(status, 200)
        self.assertEqual(bget["draft"]["status"], "previous_mismatch")
        self.assertEqual(bget["draft"]["mismatch"]["actual_current_issue_no"], i3)

        # A first-publication draft (empty bound predecessor) after the case
        # already has a current issue is also a mismatch.
        status, d0 = self.prepare_draft(cid, "D-0", expected=None)
        self.assertEqual(status, 201, d0)
        status, s0 = self.send_draft(cid, "D-0")
        self.assertEqual(status, 409)
        self.assertEqual(s0["error"], "previous_issue_mismatch")
        self.assertEqual(s0["actual_current_issue_no"], i3)

        # Final reader chain: 001 -> 002 -> 003, current is 003.
        status, overview = self.gz.get("/gazette/cases/%s" % cid)
        self.assertEqual([i["issue_no"] for i in overview["issues"]],
                         [i1, i2, i3])
        self.assertEqual(overview["current_issue_no"], i3)

    def test_withdraw_before_send_blocks_late_send(self):
        cid = self.make_passed_motion(cid="wd-case")
        status, d1 = self.prepare_draft(cid, "D-PUB", expected=None)
        self.assertEqual(status, 201, d1)
        status, pub = self.send_draft(cid, "D-PUB")
        self.assertEqual(status, 200, pub)
        cur = pub["issue_no"]

        status, dw = self.prepare_draft(cid, "D-W", expected=cur,
                                        body="拟撤回")
        self.assertEqual(status, 201, dw)
        status, w = self.withdraw_draft(cid, "D-W", "wd-1", reason="重写")
        self.assertEqual(status, 200, w)
        self.assertEqual(w["result"], "withdrawn")
        self.assertTrue(w["withdrawal_confirmed"])

        # Repeated withdrawal is idempotent.
        status, w2 = self.withdraw_draft(cid, "D-W", "wd-2")
        self.assertEqual(status, 200, w2)
        self.assertTrue(w2["already_confirmed"])

        # Later council send (new op) is rejected.
        status, late = self.send_draft(cid, "D-W", op="send-after-wd")
        self.assertEqual(status, 409)
        self.assertEqual(late["error"], "draft_withdrawn")

        # The gazette itself blocks a late direct inclusion too.
        status, gi = self.gz.post("/gazette/inclusions", {
            "draft_id": "D-W", "case_id": cid, "body": "拟撤回",
            "motion_sources": [{"motion_id": "M-1"}],
            "expected_previous_issue_no": cur})
        self.assertEqual(status, 409)
        self.assertEqual(gi["error"], "draft_withdrawn")

        # Continue reports the withdrawn terminal result.
        status, cont = self.continue_draft(cid, "D-W", "cont-wd")
        self.assertEqual(status, 200)
        self.assertEqual(cont["result"], "withdrawn")
        self.assertTrue(cont["terminal"])

        # No issue was allocated for the withdrawn draft.
        status, gd = self.gz.get("/gazette/drafts/D-W")
        self.assertEqual(gd["state"], "withdrawn")
        status, overview = self.gz.get("/gazette/cases/%s" % cid)
        self.assertNotIn("D-W", [i["draft_id"] for i in overview["issues"]])

    def test_withdraw_already_included_reports_issue(self):
        cid = self.make_passed_motion(cid="wdpub-case")
        status, d1 = self.prepare_draft(cid, "D-1", expected=None)
        self.assertEqual(status, 201, d1)
        status, sent = self.send_draft(cid, "D-1")
        self.assertEqual(status, 200, sent)
        issue_no = sent["issue_no"]

        # Withdrawal request on an included draft is answered with the issue.
        status, w = self.withdraw_draft(cid, "D-1", "wd-pub-1")
        self.assertEqual(status, 200, w)
        self.assertEqual(w["result"], "already_published")
        self.assertFalse(w["withdrawal_confirmed"])
        self.assertFalse(w["withdrawable"])
        self.assertEqual(w["issue_no"], issue_no)
        self.assertEqual(w["issue"]["issue_no"], issue_no)

        # The draft stays published and still retrievable.
        status, detail = self.draft_detail(cid, "D-1")
        self.assertEqual(detail["draft"]["status"], "published")
        self.assertEqual(detail["draft"]["issue_no"], issue_no)

        # The gazette withdrawal endpoint itself reports already_included.
        status, gw = self.gz.post("/gazette/withdrawals",
                                  {"draft_id": "D-1", "case_id": cid})
        self.assertEqual(status, 409)
        self.assertEqual(gw["error"], "draft_already_included")
        self.assertEqual(gw["issue_no"], issue_no)

        # No withdrawal tombstone was created: a repeated inclusion replay
        # still returns the same issue.
        status, replay = self.gz.post("/gazette/inclusions", {
            "draft_id": "D-1", "case_id": cid, "body": "公开正文-D-1",
            "motion_sources": detail["draft"]["motion_sources"],
            "expected_previous_issue_no": None,
            "content_fingerprint": detail["draft"]["content_fingerprint"]})
        self.assertEqual(status, 200)
        self.assertEqual(replay["issue_no"], issue_no)

    def test_lost_receipt_then_council_restart_continue_same_issue(self):
        cid = self.make_passed_motion(cid="lost-case")
        status, d = self.prepare_draft(cid, "D-LOST", expected=None,
                                       body="收录后应答丢失")
        self.assertEqual(status, 201, d)

        # Arm a one-shot response drop on the inclusion route.
        status, arm = self.gz.post("/admin/faults",
                                   {"fault": "drop_response", "target": "inclusion",
                                    "times": 1})
        self.assertEqual(status, 200, arm)
        self.assertEqual(arm["armed"][0]["remaining"], 1)

        # Send: the gazette commits + persists then closes without a reply;
        # the council records 待核实 instead of claiming success/failure.
        status, sent = self.send_draft(cid, "D-LOST", op="send-lost-1")
        self.assertEqual(status, 202, sent)
        self.assertEqual(sent["result"], "pending_verification")
        self.assertEqual(sent["draft"]["status"], "pending_verification")
        self.assertEqual(sent["draft"]["pending_operation"], "send")
        self.assertTrue(
            any(a["outcome"] == "outcome_unknown"
                for a in sent["draft"]["attempts"]))

        # The gazette really did include the draft before dropping the receipt.
        status, gd = self.gz.get("/gazette/drafts/D-LOST")
        self.assertEqual(status, 200)
        self.assertEqual(gd["state"], "included")
        issue_no = "GZ-lost-case-001"
        self.assertEqual(gd["issue_no"], issue_no)

        # Restart the COUNCIL service only, same state file and gazette URL,
        # same port; the pending draft survives the restart.
        self.restart_council(same_port=True)
        status, detail = self.draft_detail(cid, "D-LOST")
        self.assertEqual(status, 200)
        self.assertEqual(detail["draft"]["status"], "pending_verification")

        # The restarted clerk continues with the original draft number and
        # recovers the very same formal issue.
        status, cont = self.continue_draft(cid, "D-LOST", "continue-after-restart")
        self.assertEqual(status, 200, cont)
        self.assertEqual(cont["result"], "published")
        self.assertTrue(cont["verified"])
        self.assertEqual(cont["issue_no"], issue_no)

        # Subsequent continuation is terminal and stable.
        status, cont2 = self.continue_draft(cid, "D-LOST", "continue-again")
        self.assertEqual(status, 200)
        self.assertEqual(cont2["result"], "published")
        self.assertEqual(cont2["issue_no"], issue_no)

        status, case_view = self.co.get("/cases/%s" % cid)
        summ = [x for x in case_view["publication_drafts"]
                if x["draft_id"] == "D-LOST"][0]
        self.assertEqual(summ["status"], "published")
        self.assertEqual(summ["issue_no"], issue_no)

        # Fault queue is exhausted and the gazette is otherwise healthy.
        status, faults = self.gz.get("/admin/faults")
        self.assertEqual(faults["armed"], [])

    def test_resend_after_lost_receipt_without_restart_recovers(self):
        cid = self.make_passed_motion(cid="resend-case")
        status, _ = self.prepare_draft(cid, "D-RS", expected=None)
        self.assertEqual(status, 201)
        self.gz.post("/admin/faults",
                     {"fault": "drop_response", "target": "inclusion", "times": 1})

        status, first = self.send_draft(cid, "D-RS", op="send-rs-1")
        self.assertEqual(status, 202)
        self.assertEqual(first["result"], "pending_verification")

        # The window clerk resends with a new op id while the service stays up:
        # the idempotent inclusion returns the already committed issue.
        status, second = self.send_draft(cid, "D-RS", op="send-rs-2")
        self.assertEqual(status, 200, second)
        self.assertEqual(second["result"], "published")
        self.assertTrue(second["already_included"])
        self.assertEqual(second["issue_no"], "GZ-resend-case-001")

        status, gd = self.gz.get("/gazette/drafts/D-RS")
        self.assertEqual(gd["issue_no"], "GZ-resend-case-001")
        status, overview = self.gz.get("/gazette/cases/%s" % cid)
        self.assertEqual([i["issue_no"] for i in overview["issues"]],
                         ["GZ-resend-case-001"])

    def test_withdraw_after_lost_send_discovers_included_issue(self):
        """Receipt lost on send (gazette committed); the window then applies to
        withdraw.  The withdrawal response must surface the existing issue and
        reconcile the draft to published instead of creating a tombstone."""
        cid = self.make_passed_motion(cid="wdisc-case")
        status, _ = self.prepare_draft(cid, "D-WDISC", expected=None)
        self.assertEqual(status, 201)
        self.gz.post("/admin/faults",
                     {"fault": "drop_response", "target": "inclusion", "times": 1})
        status, sent = self.send_draft(cid, "D-WDISC", op="send-wdisc-1")
        self.assertEqual(status, 202)
        self.assertEqual(sent["result"], "pending_verification")
        issue_no = "GZ-wdisc-case-001"

        status, w = self.withdraw_draft(cid, "D-WDISC", "withdraw-wdisc-1")
        self.assertEqual(status, 200, w)
        self.assertEqual(w["result"], "already_published")
        self.assertFalse(w["withdrawal_confirmed"])
        self.assertEqual(w["issue_no"], issue_no)

        status, detail = self.draft_detail(cid, "D-WDISC")
        self.assertEqual(detail["draft"]["status"], "published")
        self.assertEqual(detail["draft"]["issue_no"], issue_no)
        self.assertEqual(detail["draft"]["confirmed"]["via"],
                         "withdrawal_response_indicates_included")

        # No withdrawal tombstone exists; the draft is the one current issue.
        status, gd = self.gz.get("/gazette/drafts/D-WDISC")
        self.assertEqual(gd["state"], "included")
        status, gw = self.gz.post("/gazette/withdrawals",
                                  {"draft_id": "D-WDISC", "case_id": cid})
        self.assertEqual(gw["error"], "draft_already_included")

    def test_withdrawal_receipt_lost_then_continue_confirms_withdrawn(self):
        cid = self.make_passed_motion(cid="wdlost-case")
        status, _ = self.prepare_draft(cid, "D-WL", expected=None)
        self.assertEqual(status, 201)
        self.gz.post("/admin/faults",
                     {"fault": "drop_response", "target": "withdrawal", "times": 1})

        status, w = self.withdraw_draft(cid, "D-WL", "wd-wl-1")
        self.assertEqual(status, 202, w)
        self.assertEqual(w["result"], "pending_verification")
        self.assertEqual(w["draft"]["pending_operation"], "withdraw")

        # The withdrawal tombstone was committed before the response was dropped.
        status, gd = self.gz.get("/gazette/drafts/D-WL")
        self.assertEqual(gd["state"], "withdrawn")

        # Continue verifies the authoritative outcome and settles the draft.
        status, cont = self.continue_draft(cid, "D-WL", "cont-wl-1")
        self.assertEqual(status, 200, cont)
        self.assertEqual(cont["result"], "withdrawn")
        self.assertTrue(cont["verified"])
        status, detail = self.draft_detail(cid, "D-WL")
        self.assertEqual(detail["draft"]["status"], "withdrawn")

        # A late send still cannot succeed.
        status, late = self.send_draft(cid, "D-WL", op="send-wl-late")
        self.assertEqual(status, 409)
        self.assertEqual(late["error"], "draft_withdrawn")

    def test_withdraw_while_gazette_down_then_continue_replays_withdrawal(self):
        cid = self.make_passed_motion(cid="wddown-case")
        status, _ = self.prepare_draft(cid, "D-WD", expected=None)
        self.assertEqual(status, 201)

        self.gz_httpd.shutdown()
        self.gz_httpd.server_close()
        status, w = self.withdraw_draft(cid, "D-WD", "wd-wd-1")
        self.assertEqual(status, 202, w)
        self.assertEqual(w["result"], "pending_verification")

        self.restart_gazette(same_port=True)
        status, gd = self.gz.get("/gazette/drafts/D-WD")
        self.assertEqual(gd["state"], "unknown")

        # Continue sees no gazette record and replays the pending withdrawal.
        status, cont = self.continue_draft(cid, "D-WD", "cont-wd-1")
        self.assertEqual(status, 200, cont)
        self.assertEqual(cont["result"], "withdrawn")
        status, gd2 = self.gz.get("/gazette/drafts/D-WD")
        self.assertEqual(gd2["state"], "withdrawn")

    def test_gazette_independent_restart_keeps_records(self):
        cid = self.make_passed_motion(cid="gzrestart-case")
        status, _ = self.prepare_draft(cid, "D-1", expected=None)
        status, sent = self.send_draft(cid, "D-1")
        self.assertEqual(status, 200, sent)
        issue_no = sent["issue_no"]

        # Restart the gazette process-equivalent (new HTTP server, same state).
        self.restart_gazette(same_port=True)
        status, cur = self.gz.get("/gazette/cases/%s/current" % cid)
        self.assertEqual(status, 200, cur)
        self.assertEqual(cur["current_issue_no"], issue_no)
        status, gd = self.gz.get("/gazette/drafts/D-1")
        self.assertEqual(gd["state"], "included")
        self.assertEqual(gd["issue_no"], issue_no)

        # Council continuation against the restarted gazette settles the
        # already-confirmed local draft without allocating anything new.
        status, cont = self.continue_draft(cid, "D-1", "cont-after-gz-restart")
        self.assertEqual(status, 200)
        self.assertEqual(cont["result"], "published")
        self.assertEqual(cont["issue_no"], issue_no)

    def test_gazette_unreachable_then_continue_replays_inclusion(self):
        cid = self.make_passed_motion(cid="down-case")
        status, _ = self.prepare_draft(cid, "D-DOWN", expected=None)

        # Gazettes is fully stopped: the send cannot even reach it.
        self.gz_httpd.shutdown()
        self.gz_httpd.server_close()
        status, sent = self.send_draft(cid, "D-DOWN", op="send-while-down")
        self.assertEqual(status, 202, sent)
        self.assertEqual(sent["result"], "pending_verification")

        # Bring the gazette back with the same persisted state (nothing landed).
        self.restart_gazette(same_port=True)
        status, gd = self.gz.get("/gazette/drafts/D-DOWN")
        self.assertEqual(gd["state"], "unknown")

        # Continue finds the draft unknown and replays the idempotent inclusion.
        status, cont = self.continue_draft(cid, "D-DOWN", "cont-after-gz-up")
        self.assertEqual(status, 200, cont)
        self.assertEqual(cont["result"], "published")
        self.assertEqual(cont["issue_no"], "GZ-down-case-001")

    def test_concurrent_inclusion_and_withdrawal_one_winner(self):
        # At the gazette boundary many interleaved inclusion/withdrawal pairs
        # for the same fresh draft must each end with exactly one outcome.
        outcomes = []
        for i in range(12):
            cid = "race-case-%02d" % i
            did = "D-RACE-%02d" % i
            barrier = threading.Barrier(2)

            def incl():
                barrier.wait()
                return self.gz.call("POST", "/gazette/inclusions", {
                    "draft_id": did, "case_id": cid, "body": "race body",
                    "motion_sources": [{"motion_id": "M-1"}],
                    "expected_previous_issue_no": None})

            def wd():
                barrier.wait()
                return self.gz.call("POST", "/gazette/withdrawals",
                                   {"draft_id": did, "case_id": cid})

            with ThreadPoolExecutor(max_workers=2) as ex:
                f_in = ex.submit(incl)
                f_wd = ex.submit(wd)
                (si, oi, _), (sw, ow, _) = f_in.result(), f_wd.result()

            incl_won = si == 201 and oi.get("included") is True
            wd_won = sw == 201 and ow.get("withdrawn") is True
            incl_blocked = si == 409 and oi.get("error") == "draft_withdrawn"
            wd_blocked = sw == 409 and ow.get("error") == "draft_already_included"
            self.assertTrue(
                (incl_won and wd_blocked) or (wd_won and incl_blocked),
                "bad race outcome: incl=%s/%s wd=%s/%s" % (si, oi, sw, ow))

            status, gd = self.gz.get("/gazette/drafts/%s" % did)
            if incl_won:
                self.assertEqual(gd["state"], "included")
                self.assertEqual(gd["issue_no"], "GZ-%s-001" % cid)
                status, overview = self.gz.get("/gazette/cases/%s" % cid)
                self.assertEqual(overview["current_issue_no"],
                                 "GZ-%s-001" % cid)
                outcomes.append("included")
            else:
                self.assertEqual(gd["state"], "withdrawn")
                status, overview = self.gz.get("/gazette/cases/%s" % cid)
                self.assertEqual(overview["issue_count"], 0)
                outcomes.append("withdrawn")

        # Both branches must actually have been exercised across the iterations.
        self.assertIn("included", outcomes)
        self.assertIn("withdrawn", outcomes)

    def test_council_send_and_withdraw_interleave_consistent(self):
        cid = self.make_passed_motion(cid="crace-case")
        status, _ = self.prepare_draft(cid, "D-CRACE", expected=None)
        self.assertEqual(status, 201)

        results = {}

        def do_send():
            results["send"] = self.send_draft(cid, "D-CRACE", op="crace-send")

        def do_withdraw():
            results["wd"] = self.withdraw_draft(cid, "D-CRACE", "crace-wd")

        t1 = threading.Thread(target=do_send)
        t2 = threading.Thread(target=do_withdraw)
        t1.start(); t2.start()
        t1.join(); t2.join()

        status, detail = self.draft_detail(cid, "D-CRACE")
        final = detail["draft"]["status"]
        status, gd = self.gz.get("/gazette/drafts/D-CRACE")
        if final == "published":
            self.assertEqual(gd["state"], "included")
            self.assertEqual(detail["draft"]["issue_no"], gd["issue_no"])
            # The withdrawal call must have been told it was already included.
            wd_status, wd_body = results["wd"]
            self.assertIn(wd_body.get("result"),
                          ("already_published", "withdrawn"))
        elif final == "withdrawn":
            self.assertEqual(gd["state"], "withdrawn")
            send_status, send_body = results["send"]
            self.assertEqual(send_status, 409)
            self.assertEqual(send_body["error"], "draft_withdrawn")
        else:  # pragma: no cover
            self.fail("unexpected final draft status %s" % final)


class DemoScriptTest(unittest.TestCase):
    """Run the documented rerunnable example as real subprocesses."""

    def test_demo_publication_script(self):
        proc = subprocess.run(
            [sys.executable, os.path.join(HERE, "demo_publication.py")],
            cwd=HERE, capture_output=True, text=True, timeout=300)
        self.assertEqual(
            proc.returncode, 0,
            "demo failed:\nSTDOUT tail:\n%s\nSTDERR tail:\n%s"
            % (proc.stdout[-6000:], proc.stderr[-3000:]))
        self.assertIn("DEMO_OK draft=D-LOST issue=GZ-pub-demo-001", proc.stdout)
        self.assertIn("续办确认 published", proc.stdout)
        self.assertIn("查回的正式刊号与回执丢失前公报簿分配的完全一致", proc.stdout)


if __name__ == "__main__":
    unittest.main(verbosity=2)
