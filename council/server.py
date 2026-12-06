"""HTTP layer for the council backend (stdlib only).

Run:  python3 server.py --host 127.0.0.1 --port 8080 --state council_state.json
"""

from __future__ import annotations

import json
import os
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from core import DomainError, Service

INDEX = {
    "service": "council notice / collection backend",
    "endpoints": [
        "POST /cases",
        "GET  /cases",
        "GET  /cases/{case_id}",
        "POST /cases/{case_id}/reports",
        "POST /cases/{case_id}/corrections",
        "GET  /cases/{case_id}/evidence",
        "POST /cases/{case_id}/stops",
        "GET  /cases/{case_id}/stops",
        "GET  /cases/{case_id}/stops/{cred_id}",
        "POST /cases/{case_id}/papers",
        "GET  /cases/{case_id}/papers",
        "GET  /cases/{case_id}/papers/{paper_id}",
        "POST /cases/{case_id}/papers/{paper_id}/seat",
        "GET  /cases/{case_id}/districts",
        "GET  /cases/{case_id}/districts/{district_id}/status",
        "POST /cases/{case_id}/sessions",
        "GET  /cases/{case_id}/sessions",
        "GET  /cases/{case_id}/sessions/{session_id}",
        "POST /cases/{case_id}/seats",
        "GET  /cases/{case_id}/seats",
        "GET  /cases/{case_id}/seats/{seat_id}",
        "POST /cases/{case_id}/invitations",
        "GET  /cases/{case_id}/invitations",
        "GET  /cases/{case_id}/invitations/{invitation_id}",
        "POST /cases/{case_id}/invitations/{invitation_id}/answers",
        "GET  /representatives/{representative_id}/occupancy",
        "POST /cases/{case_id}/motions",
        "GET  /cases/{case_id}/motions",
        "GET  /cases/{case_id}/motions/{motion_id}",
        "POST /cases/{case_id}/motions/{motion_id}/delegations",
        "POST /cases/{case_id}/motions/{motion_id}/delegations/withdraw",
        "POST /cases/{case_id}/motions/{motion_id}/votes",
        "POST /cases/{case_id}/motions/{motion_id}/seal",
        "GET  /cases/{case_id}/motions/{motion_id}/seal",
        "GET  /cases/{case_id}/motions/{motion_id}/result",
        "POST /cases/{case_id}/sessions/{session_id}/motions",
        "GET  /cases/{case_id}/sessions/{session_id}/motions",
        "POST /cases/{case_id}/publications/drafts",
        "GET  /cases/{case_id}/publications/drafts",
        "GET  /cases/{case_id}/publications/drafts/{draft_id}",
        "POST /cases/{case_id}/publications/drafts/{draft_id}/send",
        "POST /cases/{case_id}/publications/drafts/{draft_id}/continue",
        "POST /cases/{case_id}/publications/drafts/{draft_id}/withdraw",
        "POST /clock",
        "GET  /clock",
    ],
}


class App:
    def __init__(self, service):
        self.svc = service
        self.lock = threading.Lock()
        self.routes = [
            ("GET", re.compile(r"^/$"), lambda body: (200, INDEX, {})),
            ("GET", re.compile(r"^/health$"), lambda body: (200, {"ok": True}, {})),
            ("POST", re.compile(r"^/clock$"), self.post_clock),
            ("GET", re.compile(r"^/clock$"), lambda body: (*self.svc.clock(), {})),
            ("POST", re.compile(r"^/cases$"), self.post_case),
            ("GET", re.compile(r"^/cases$"), lambda body: (*self.svc.list_cases(), {})),
            ("GET", re.compile(r"^/cases/([^/]+)$"),
             lambda body, cid: (*self.svc.case_detail(cid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/reports$"), self.post_report),
            ("POST", re.compile(r"^/cases/([^/]+)/corrections$"), self.post_correction),
            ("GET", re.compile(r"^/cases/([^/]+)/evidence$"),
             lambda body, cid: (*self.svc.evidence(cid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/stops$"), self.post_stop),
            ("GET", re.compile(r"^/cases/([^/]+)/stops$"),
             lambda body, cid: (*self.svc.list_stops(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/stops/(\d+)$"),
             lambda body, cid, cred: (*self.svc.stop_detail(cid, int(cred)), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/papers$"), self.post_paper),
            ("GET", re.compile(r"^/cases/([^/]+)/papers$"),
             lambda body, cid: (*self.svc.list_papers(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/papers/([^/]+)$"),
             lambda body, cid, pid: (*self.svc.paper_detail(cid, pid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/papers/([^/]+)/seat$"),
             self.post_paper_seat),
            ("POST", re.compile(r"^/cases/([^/]+)/papers/([^/]+)/representative$"),
             self.post_paper_representative),
            ("GET", re.compile(r"^/cases/([^/]+)/districts$"),
             lambda body, cid: (*self.svc.list_districts(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/districts/([^/]+)/status$"),
             lambda body, cid, did: (*self.svc.district_status(cid, did), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/sessions$"), self.post_session),
            ("GET", re.compile(r"^/cases/([^/]+)/sessions$"),
             lambda body, cid: (*self.svc.list_sessions(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/sessions/([^/]+)$"),
             lambda body, cid, sid: (*self.svc.session_detail(cid, sid), {})),
            # /hearings is an alias for /sessions
            ("POST", re.compile(r"^/cases/([^/]+)/hearings$"), self.post_session),
            ("GET", re.compile(r"^/cases/([^/]+)/hearings$"),
             lambda body, cid: (*self.svc.list_sessions(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/hearings/([^/]+)$"),
             lambda body, cid, sid: (*self.svc.session_detail(cid, sid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/seats$"), self.post_seat),
            ("GET", re.compile(r"^/cases/([^/]+)/seats$"),
             lambda body, cid: (*self.svc.list_seats(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/seats/([^/]+)$"),
             lambda body, cid, seat: (*self.svc.seat_detail(cid, seat), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/invitations$"),
             self.post_invitation),
            ("GET", re.compile(r"^/cases/([^/]+)/invitations$"),
             lambda body, cid: (*self.svc.list_invitations(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/invitations/([^/]+)$"),
             lambda body, cid, iid: (*self.svc.invitation_detail(cid, iid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/invitations/([^/]+)/answers$"),
             self.post_answer),
            ("POST", re.compile(r"^/cases/([^/]+)/invitations/([^/]+)/replies$"),
             self.post_answer),
            # /reschedules is an alias for /invitations
            ("POST", re.compile(r"^/cases/([^/]+)/reschedules$"),
             self.post_invitation),
            ("GET", re.compile(r"^/cases/([^/]+)/reschedules$"),
             lambda body, cid: (*self.svc.list_invitations(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/reschedules/([^/]+)$"),
             lambda body, cid, iid: (*self.svc.invitation_detail(cid, iid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/reschedules/([^/]+)/answers$"),
             self.post_answer),
            ("POST", re.compile(r"^/cases/([^/]+)/reschedules/([^/]+)/replies$"),
             self.post_answer),
            # -- motion votes with delegation chains ------------------------
            ("POST", re.compile(r"^/cases/([^/]+)/motions$"), self.post_motion),
            ("GET", re.compile(r"^/cases/([^/]+)/motions$"),
             lambda body, cid: (*self.svc.list_motions(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/motions/([^/]+)$"),
             lambda body, cid, mid: (*self.svc.motion_detail(cid, mid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/delegations/withdraw$"),
             self.post_motion_delegation_withdraw),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/delegations$"),
             self.post_motion_delegation),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/proxies/withdraw$"),
             self.post_motion_delegation_withdraw),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/proxies$"),
             self.post_motion_delegation),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/votes$"),
             self.post_motion_votes),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/ballots$"),
             self.post_motion_votes),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/seal$"),
             self.post_motion_seal),
            ("POST", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/close$"),
             self.post_motion_seal),
            ("GET", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/seal$"),
             lambda body, cid, mid: (*self.svc.motion_seal_detail(cid, mid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/motions/([^/]+)/result$"),
             lambda body, cid, mid: (*self.svc.motion_result(cid, mid), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/sessions/([^/]+)/motions$"),
             self.post_session_motion),
            ("GET", re.compile(r"^/cases/([^/]+)/sessions/([^/]+)/motions$"),
             lambda body, cid, sid: (*self.svc.list_motions(cid, session_id=sid), {})),
            # -- decision publication / gazette workflow -------------------
            ("POST", re.compile(r"^/cases/([^/]+)/publications/drafts$"),
             self.post_pub_draft),
            ("GET", re.compile(r"^/cases/([^/]+)/publications/drafts$"),
             lambda body, cid: (*self.svc.pub.list_drafts(cid), {})),
            ("GET", re.compile(r"^/cases/([^/]+)/publications/drafts/([^/]+)$"),
             lambda body, cid, did: (*self.svc.pub.draft_detail(cid, did), {})),
            ("POST", re.compile(r"^/cases/([^/]+)/publications/drafts/([^/]+)/send$"),
             self.post_pub_send),
            ("POST", re.compile(r"^/cases/([^/]+)/publications/drafts/([^/]+)/continue$"),
             self.post_pub_continue),
            ("POST", re.compile(r"^/cases/([^/]+)/publications/drafts/([^/]+)/withdraw$"),
             self.post_pub_withdraw),
            ("GET", re.compile(r"^/representatives/([^/]+)/occupancy$"),
             lambda body, rid: (*self.svc.representative_occupancy(rid), {})),
        ]

    def dispatch(self, method, path, body):
        for m, rx, fn in self.routes:
            if m != method:
                continue
            match = rx.match(path)
            if match:
                return fn(body, *match.groups())
        return 404, {"error": "not_found", "message": "no route for %s %s" % (method, path)}, {}

    # -- mutation wrapper: uniform idempotency on op_id --------------------

    def _mutation(self, path, body, fn):
        op_id = body.get("op_id")
        if op_id is None:
            raise DomainError(400, "op_id_required",
                              "mutating requests must carry an op_id")
        op_id = str(op_id)
        payload = {k: v for k, v in body.items() if k != "op_id"}
        fingerprint = json.dumps({"path": path, "payload": payload},
                                 sort_keys=True, ensure_ascii=False)
        status, out, replay = self.svc.run_idempotent(
            op_id, fingerprint, lambda: fn(payload, op_id))
        headers = {"X-Idempotent-Replay": "true"} if replay else {}
        return status, out, headers

    def post_case(self, body):
        return self._mutation("/cases", body, lambda p, op: self.svc.open_case(p))

    def post_report(self, body, cid):
        return self._mutation("/cases/%s/reports" % cid, body,
                              lambda p, op: self.svc.report(cid, p))

    def post_correction(self, body, cid):
        return self._mutation("/cases/%s/corrections" % cid, body,
                              lambda p, op: self.svc.correct(cid, p))

    def post_stop(self, body, cid):
        return self._mutation("/cases/%s/stops" % cid, body,
                              lambda p, op: self.svc.apply_stop(cid, p))

    def post_paper(self, body, cid):
        return self._mutation("/cases/%s/papers" % cid, body,
                              lambda p, op: self.svc.enter_paper(cid, p, op))

    def post_paper_seat(self, body, cid, pid):
        # Convenience alias: bind the seat directly from a paper path.
        return self._mutation("/cases/%s/papers/%s/seat" % (cid, pid), body,
                              lambda p, op: self.svc.register_seat(
                                  cid, dict(p, paper_id=pid)))

    def post_paper_representative(self, body, cid, pid):
        # Alternative naming for the same paper-bound representative/seat
        # registration (payload still carries representative_id/session_id).
        return self._mutation("/cases/%s/papers/%s/representative" % (cid, pid),
                              body,
                              lambda p, op: self.svc.register_seat(
                                  cid, dict(p, paper_id=pid)))

    def post_session(self, body, cid):
        return self._mutation("/cases/%s/sessions" % cid, body,
                              lambda p, op: self.svc.register_session(cid, p))

    def post_seat(self, body, cid):
        return self._mutation("/cases/%s/seats" % cid, body,
                              lambda p, op: self.svc.register_seat(cid, p))

    def post_invitation(self, body, cid):
        return self._mutation("/cases/%s/invitations" % cid, body,
                              lambda p, op: self.svc.create_invitation(cid, p))

    def post_answer(self, body, cid, iid):
        return self._mutation(
            "/cases/%s/invitations/%s/answers" % (cid, iid), body,
            lambda p, op: self.svc.answer_invitation(cid, iid, p, op))

    # -- motion votes ------------------------------------------------------

    def post_motion(self, body, cid):
        return self._mutation("/cases/%s/motions" % cid, body,
                              lambda p, op: self.svc.open_motion(cid, p))

    def post_session_motion(self, body, cid, sid):
        body = dict(body)
        body["session_id"] = sid          # path is authoritative
        return self._mutation("/cases/%s/sessions/%s/motions" % (cid, sid), body,
                              lambda p, op: self.svc.open_motion(cid, p))

    def post_motion_delegation(self, body, cid, mid):
        return self._mutation(
            "/cases/%s/motions/%s/delegations" % (cid, mid), body,
            lambda p, op: self.svc.update_delegation(cid, mid, p, op))

    def post_motion_delegation_withdraw(self, body, cid, mid):
        return self._mutation(
            "/cases/%s/motions/%s/delegations/withdraw" % (cid, mid), body,
            lambda p, op: self.svc.withdraw_delegation(cid, mid, p, op))

    def post_motion_votes(self, body, cid, mid):
        return self._mutation(
            "/cases/%s/motions/%s/votes" % (cid, mid), body,
            lambda p, op: self.svc.cast_votes(cid, mid, p, op))

    def post_motion_seal(self, body, cid, mid):
        return self._mutation(
            "/cases/%s/motions/%s/seal" % (cid, mid), body,
            lambda p, op: self.svc.seal_motion(cid, mid, p, op))

    # -- decision publication (决定刊发 / 续办 / 撤回) ----------------------

    def post_pub_draft(self, body, cid):
        return self._mutation("/cases/%s/publications/drafts" % cid, body,
                              lambda p, op: self.svc.pub.prepare_draft(cid, p, op))

    def post_pub_send(self, body, cid, did):
        return self._mutation(
            "/cases/%s/publications/drafts/%s/send" % (cid, did), body,
            lambda p, op: self.svc.pub.send_draft(cid, did, op))

    def post_pub_continue(self, body, cid, did):
        return self._mutation(
            "/cases/%s/publications/drafts/%s/continue" % (cid, did), body,
            lambda p, op: self.svc.pub.continue_draft(cid, did, op))

    def post_pub_withdraw(self, body, cid, did):
        return self._mutation(
            "/cases/%s/publications/drafts/%s/withdraw" % (cid, did), body,
            lambda p, op: self.svc.pub.withdraw_draft(cid, did, op, p))

    def post_clock(self, body):
        if body.get("op_id") is not None:
            return self._mutation("/clock", body, lambda p, op: self.svc.advance_clock(p))
        status, out = self.svc.advance_clock(body)
        return status, out, {}


class Handler(BaseHTTPRequestHandler):
    app = None  # bound by make_server

    def _handle(self, method):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b""
        body = {}
        if raw:
            try:
                body = json.loads(raw.decode("utf-8"))
            except ValueError:
                self._send(400, {"error": "bad_json", "message": "request body must be JSON"})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": "bad_json", "message": "JSON object expected"})
                return
        path = unquote(urlparse(self.path).path)
        with self.app.lock:                      # one committed state at a time
            try:
                status, obj, headers = self.app.dispatch(method, path, body)
            except DomainError as e:
                status, obj, headers = e.status, e.body(), {}
            except Exception as e:               # pragma: no cover
                status, obj, headers = 500, {"error": "internal", "message": str(e)}, {}
            if method == "POST":
                self.app.svc.save()
        self._send(status, obj, headers)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _send(self, status, obj, headers=None):
        data = json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_server(host, port, state_path, gazette_url=None):
    svc = Service(state_path, gazette_url=gazette_url)
    app = App(svc)
    handler = type("BoundHandler", (Handler,), {"app": app})
    return Server((host, port), handler), app


def main():
    import argparse

    parser = argparse.ArgumentParser(description="council notice / collection backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--state", default="council_state.json",
                        help="JSON state file (created on first write)")
    parser.add_argument("--gazette-url",
                        default=os.environ.get("COUNCIL_GAZETTE_URL",
                                               "http://127.0.0.1:8090"),
                        help="base URL of the independent gazette registry")
    parser.add_argument("--port-file", default=None,
                        help="write the actual bound port here (useful with --port 0)")
    args = parser.parse_args()
    httpd, app = make_server(args.host, args.port, args.state,
                             gazette_url=args.gazette_url)
    actual_port = httpd.server_address[1]
    if args.port_file:
        with open(args.port_file, "w", encoding="utf-8") as fh:
            fh.write(str(actual_port))
    print("council backend listening on http://%s:%d  (state=%s, now=%d, gazette=%s)"
          % (args.host, actual_port, args.state, app.svc.state["now"],
             app.svc.pub.client.base), flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
