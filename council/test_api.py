"""End-to-end tests over HTTP, including restart persistence and idempotency."""

import json
import os
import shutil
import tempfile
import threading
import unittest
import urllib.error
import urllib.request

from server import make_server


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="council-test-")
        cls.state = os.path.join(cls.tmp, "state.json")
        cls.httpd, cls.app = make_server("127.0.0.1", 0, cls.state)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def call(self, method, path, body=None):
        url = "http://127.0.0.1:%d%s" % (self.port, path)
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8")), dict(resp.headers)
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8")), dict(e.headers)

    def post(self, path, body):
        status, out, _ = self.call("POST", path, body)
        return status, out

    def get(self, path):
        status, out, _ = self.call("GET", path)
        return status, out

    def test_full_story(self):
        # open a case: boards A,B,C; two districts
        status, case = self.post("/cases", {
            "op_id": "open-1", "case_id": "case-1", "notice_text": "道路拓宽方案公示",
            "start_minute": 0, "boards": ["A", "B", "C"],
            "districts": [
                {"district_id": "north", "boards": ["A", "B"], "min_boards": 2,
                 "required_minutes": 3},
                {"district_id": "south", "boards": ["B", "C"], "min_boards": 1,
                 "required_minutes": 2},
            ]})
        self.assertEqual(status, 201, case)

        # idempotent replay of the open
        status, again, headers = self.call("POST", "/cases", {
            "op_id": "open-1", "case_id": "case-1", "notice_text": "道路拓宽方案公示",
            "start_minute": 0, "boards": ["A", "B", "C"],
            "districts": [
                {"district_id": "north", "boards": ["A", "B"], "min_boards": 2,
                 "required_minutes": 3},
                {"district_id": "south", "boards": ["B", "C"], "min_boards": 1,
                 "required_minutes": 2}]})
        self.assertEqual(status, 201)
        self.assertEqual(again, case)
        self.assertEqual(headers.get("X-Idempotent-Replay"), "true")

        # same op_id, different request -> conflict
        status, out = self.post("/cases", {"op_id": "open-1", "case_id": "case-2",
                                           "start_minute": 0, "boards": ["Z"],
                                           "districts": []})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "op_id_conflict")

        # advance the clock to 5 and file reports
        self.post("/clock", {"minute": 5})
        status, out = self.post("/cases/case-1/reports", {
            "op_id": "rep-1", "group_id": 1, "lo": 2, "hi": 4, "changes": {"A": "displaying"}})
        self.assertEqual(status, 201, out)
        status, out = self.post("/cases/case-1/reports", {
            "op_id": "rep-2", "group_id": 2, "lo": 3, "hi": 5, "changes": {"B": "displaying"}})
        self.assertEqual(status, 201, out)

        # contradictory report: group 3 on board A must come after group 1 (>=3) but
        # its interval only allows minute 2 -> rejected as a whole
        status, out = self.post("/cases/case-1/reports", {
            "op_id": "rep-bad", "group_id": 3, "lo": 0, "hi": 2, "changes": {"A": "empty"}})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "evidence_contradiction")

        # too early to stop north: window [2,4] cannot guarantee 2 boards
        status, out = self.post("/cases/case-1/stops", {"op_id": "stop-early",
                                                        "district_id": "north"})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "display_not_guaranteed")
        self.assertIn("witness_schedule", out)
        self.assertIn("failing_minute", out)
        # witness schedule must be a feasible assignment
        ws = {int(g): t for g, t in out["witness_schedule"].items()}
        for g, tg in ws.items():
            self.assertTrue({1: (2, 4), 2: (3, 5)}[g][0] <= tg <= {1: (2, 4), 2: (3, 5)}[g][1])

        # move to minute 10, add board C, then stop both districts
        self.post("/clock", {"minute": 10})
        status, out = self.post("/cases/case-1/reports", {
            "op_id": "rep-3", "group_id": 3, "lo": 6, "hi": 8, "changes": {"C": "displaying"}})
        self.assertEqual(status, 201, out)

        status, out = self.post("/cases/case-1/stops", {"op_id": "stop-north",
                                                        "district_id": "north"})
        self.assertEqual(status, 201, out)
        cred_north = out["credential"]
        self.assertEqual(cred_north["window"], [7, 9])
        self.assertEqual(cred_north["issue_minute"], 10)

        # applying again keeps the current credential
        status, out = self.post("/cases/case-1/stops", {"op_id": "stop-north-2",
                                                        "district_id": "north"})
        self.assertEqual(status, 200)
        self.assertTrue(out["already_stopped"])
        self.assertEqual(out["credential"]["cred_id"], cred_north["cred_id"])

        status, out = self.post("/cases/case-1/stops", {"op_id": "stop-south",
                                                        "district_id": "south"})
        self.assertEqual(status, 201, out)

        # public status query
        status, out = self.get("/cases/case-1/districts/north/status")
        self.assertEqual(out["state"], "stopped")

        # papers: one received before the stop (minute 9) is accepted
        status, out = self.post("/cases/case-1/papers", {
            "op_id": "paper-1", "paper_id": "P-1", "district_id": "north", "minute": 9})
        self.assertEqual(status, 201, out)
        # one received at/after the stop minute (10) is rejected
        status, out = self.post("/cases/case-1/papers", {
            "op_id": "paper-2", "paper_id": "P-2", "district_id": "north", "minute": 10})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "collection_stopped")
        # same paper id with different content is refused
        status, out = self.post("/cases/case-1/papers", {
            "op_id": "paper-2b", "paper_id": "P-1", "district_id": "north", "minute": 8})
        self.assertEqual(status, 409)
        self.assertEqual(out["error"], "paper_id_conflict")
        # replaying the accepted entry returns the original result
        status, out = self.post("/cases/case-1/papers", {
            "op_id": "paper-1", "paper_id": "P-1", "district_id": "north", "minute": 9})
        self.assertEqual(status, 201)

        # a correction that revokes group 2 (board B) breaks north's proof
        status, out = self.post("/cases/case-1/corrections", {
            "op_id": "fix-1", "group_id": 2, "action": "revoke"})
        self.assertEqual(status, 200, out)
        self.assertIn(cred_north["cred_id"], out["invalidated_credentials"])

        # north is collecting again; south (boards B,C) is unaffected?  south needs
        # 1 of {B,C} for 2 minutes; C alone still guarantees it from minute 8.
        status, out = self.get("/cases/case-1/districts/north/status")
        self.assertEqual(out["state"], "collecting")
        status, out = self.get("/cases/case-1/districts/south/status")
        self.assertEqual(out["state"], "stopped")

        # the stop record shows the invalidation reason
        status, out = self.get("/cases/case-1/stops/%d" % cred_north["cred_id"])
        self.assertEqual(out["status"], "invalidated")
        self.assertEqual(out["invalidation"]["reason"], "evidence_changed")

        # the previously rejected paper can now be entered (coverage voided)
        status, out = self.post("/cases/case-1/papers", {
            "op_id": "paper-2-retry", "paper_id": "P-2", "district_id": "north", "minute": 10})
        self.assertEqual(status, 201, out)
        self.assertEqual(out["paper"]["status"], "accepted")
        self.assertIsNotNone(out["paper"]["first_accepted"])

        # first successful registration is queryable
        status, out = self.get("/cases/case-1/papers/P-2")
        self.assertEqual(out["status"], "accepted")
        self.assertEqual(out["first_accepted"]["op_id"], "paper-2-retry")
        self.assertTrue(any(a["result"] == "rejected" for a in out["attempts"]))

        # past stop records are queryable
        status, out = self.get("/cases/case-1/stops")
        self.assertEqual(len(out["stops"]), 2)

        # invalidated credential stays invalid even when provable again: re-add
        # board B evidence, north must apply afresh
        status, out = self.post("/cases/case-1/reports", {
            "op_id": "rep-4", "group_id": 4, "lo": 3, "hi": 5, "changes": {"B": "displaying"}})
        self.assertEqual(status, 201, out)
        status, out = self.get("/cases/case-1/stops/%d" % cred_north["cred_id"])
        self.assertEqual(out["status"], "invalidated")
        status, out = self.get("/cases/case-1/districts/north/status")
        self.assertEqual(out["state"], "collecting")

    def test_restart_persistence(self):
        # state from test_full_story is on disk; a fresh service must see it
        httpd2, app2 = make_server("127.0.0.1", 0, self.state)
        port2 = httpd2.server_address[1]
        t = threading.Thread(target=httpd2.serve_forever, daemon=True)
        t.start()
        try:
            url = "http://127.0.0.1:%d/cases/case-1/districts/south/status" % port2
            with urllib.request.urlopen(url) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(out["state"], "stopped")
            url = "http://127.0.0.1:%d/clock" % port2
            with urllib.request.urlopen(url) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            self.assertEqual(out["now"], 10)
            # idempotency survives the restart too
            req = urllib.request.Request(
                "http://127.0.0.1:%d/cases" % port2,
                data=json.dumps({"op_id": "open-1", "case_id": "case-1",
                                 "notice_text": "道路拓宽方案公示", "start_minute": 0,
                                 "boards": ["A", "B", "C"],
                                 "districts": [
                                     {"district_id": "north", "boards": ["A", "B"],
                                      "min_boards": 2, "required_minutes": 3},
                                     {"district_id": "south", "boards": ["B", "C"],
                                      "min_boards": 1, "required_minutes": 2}]}).encode(),
                method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req) as resp:
                self.assertEqual(resp.status, 201)
                self.assertEqual(resp.headers.get("X-Idempotent-Replay"), "true")
        finally:
            httpd2.shutdown()
            httpd2.server_close()


if __name__ == "__main__":
    unittest.main()
