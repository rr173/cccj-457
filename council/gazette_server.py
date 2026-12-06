"""HTTP layer for the independent local 公报簿 (gazette registry).

Run as a **separate process** from the council service::

    python3 gazette_server.py --host 127.0.0.1 --port 8090 \\
        --state gazette_state.json

The state file is written atomically after every committed write, so the
gazette can be killed and restarted (on the same or another port after
reconfiguring the council) without losing records.

Fault injection (local simulation only, bound to loopback): arm
``POST /admin/faults`` with ``{"fault":"drop_response","target":"inclusion",
"times":1}``; the next matching write commits and persists, then the TCP
connection is closed without an HTTP response -- exactly a lost receipt after
the registry already收录.  Faults live in memory and are cleared by a restart.
"""

from __future__ import annotations

import json
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

from gazette_core import GazetteError, GazetteService

INDEX = {
    "service": "local simulated gazette registry (公报簿)",
    "note": "independent process; one current issue per case; all writes keyed by draft_id",
    "endpoints": [
        "GET  /health",
        "GET  /",
        "POST /gazette/inclusions            {draft_id,case_id,body,motion_sources,"
        "expected_previous_issue_no?}",
        "POST /gazette/withdrawals           {draft_id,case_id?,reason?}",
        "GET  /gazette/drafts                list draft outcomes",
        "GET  /gazette/drafts/{draft_id}    authoritative draft state "
        "(included/withdrawn/unknown)",
        "GET  /gazette/cases/{case_id}       current issue + history summaries",
        "GET  /gazette/cases/{case_id}/current",
        "GET  /gazette/cases/{case_id}/issues",
        "GET  /gazette/cases/{case_id}/issues/{issue_no}   old issues stay queryable",
        "GET  /gazette/issues/{issue_no}",
        "POST /admin/faults                  arm response-loss simulation",
        "GET  /admin/faults",
        "POST /admin/faults/clear",
        "GET  /admin/state                   persisted registry audit view",
    ],
}


class FaultBox:
    """Tiny in-memory fault queue used to simulate lost HTTP receipts."""

    def __init__(self):
        self.items = []
        self.lock = threading.Lock()

    def arm(self, payload):
        mode = str(payload.get("fault", payload.get("mode", "drop_response")))
        if mode != "drop_response":
            raise GazetteError(400, "bad_fault",
                                "only fault 'drop_response' is supported")
        target = str(payload.get("target", "any"))
        times = payload.get("times", 1)
        if isinstance(times, bool) or not isinstance(times, int) or times < 1:
            raise GazetteError(400, "bad_fault", "times must be a positive integer")
        with self.lock:
            self.items.append({"mode": mode, "target": target, "remaining": times})
            return self.status_locked()

    def clear(self):
        with self.lock:
            self.items = []
            return {"armed": []}

    def status(self):
        with self.lock:
            return self.status_locked()

    def status_locked(self):
        return {"armed": [dict(f) for f in self.items]}

    def take(self, tag):
        """Consume one matching fault; return the mode or None."""
        with self.lock:
            for f in self.items:
                if f["mode"] == "drop_response" and f["remaining"] > 0 \
                        and f["target"] in ("any", tag):
                    f["remaining"] -= 1
                    mode = f["mode"]
                    if f["remaining"] <= 0:
                        self.items.remove(f)
                    return mode
        return None


class GazApp:
    def __init__(self, service):
        self.svc = service
        self.lock = threading.Lock()
        self.faults = FaultBox()
        self.routes = [
            ("GET", re.compile(r"^/$"), self.index, "index"),
            ("GET", re.compile(r"^/health$"), self.health, "health"),
            ("POST", re.compile(r"^/admin/faults/clear$"), self.fault_clear, "fault_admin"),
            ("POST", re.compile(r"^/admin/faults$"), self.fault_arm, "fault_admin"),
            ("GET", re.compile(r"^/admin/faults$"), self.fault_status, "fault_admin"),
            ("GET", re.compile(r"^/admin/state$"),
             lambda body: self.svc.admin_state(), "admin"),
            ("POST", re.compile(r"^/gazette/inclusions$"),
             self.post_inclusion, "inclusion"),
            ("POST", re.compile(r"^/gazette/withdrawals$"),
             self.post_withdrawal, "withdrawal"),
            ("GET", re.compile(r"^/gazette/drafts$"),
             lambda body: self.svc.list_drafts(), "draft_query"),
            ("GET", re.compile(r"^/gazette/drafts/([^/]+)$"),
             lambda body, did: self.svc.draft_status(did), "draft_query"),
            ("GET", re.compile(r"^/gazette/cases/([^/]+)/current$"),
             lambda body, cid: self._current(cid), "case_query"),
            ("GET", re.compile(r"^/gazette/cases/([^/]+)/issues/([^/]+)$"),
             lambda body, cid, no: self.svc.issue_detail(cid, no), "issue_query"),
            ("GET", re.compile(r"^/gazette/cases/([^/]+)/issues$"),
             lambda body, cid: self.svc.list_issues(cid), "case_query"),
            ("GET", re.compile(r"^/gazette/cases/([^/]+)$"),
             lambda body, cid: self.svc.case_overview(cid), "case_query"),
            ("GET", re.compile(r"^/gazette/issues/([^/]+)$"),
             lambda body, no: self.svc.issue_global(no), "issue_query"),
        ]

    # -- dispatch -----------------------------------------------------------

    def dispatch(self, method, path, body):
        for m, rx, fn, tag in self.routes:
            if m != method:
                continue
            match = rx.match(path)
            if match:
                status, obj = fn(body, *match.groups())
                return status, obj, {}, tag
        return 404, {"error": "not_found",
                     "message": "no route for %s %s" % (method, path)}, {}, None

    # -- handlers -----------------------------------------------------------

    def index(self, body):
        return 200, INDEX

    def health(self, body):
        return 200, {"ok": True, "service": "gazette",
                     "commit_seq": self.svc.state["commit_seq"]}

    def fault_arm(self, body):
        return 200, {"armed": self.faults.arm(body)["armed"]}

    def fault_status(self, body):
        return 200, self.faults.status()

    def fault_clear(self, body):
        return 200, self.faults.clear()

    def post_inclusion(self, body):
        return self.svc.submit_inclusion(body)

    def post_withdrawal(self, body):
        return self.svc.request_withdrawal(body)

    def _current(self, cid):
        overview = self.svc.case_overview(cid)[1]
        if overview["current"] is None:
            return 404, {"error": "no_current_issue",
                         "message": "case %r has no published decision yet" % cid,
                         "case_id": cid}
        return 200, {"case_id": cid, "current_issue_no": overview["current_issue_no"],
                     "issue": overview["current"]}


class Handler(BaseHTTPRequestHandler):
    app = None  # bound by make_gazette_server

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
                self._send(400, {"error": "bad_json",
                                 "message": "request body must be JSON"})
                return
            if not isinstance(body, dict):
                self._send(400, {"error": "bad_json", "message": "JSON object expected"})
                return
        path = unquote(urlparse(self.path).path)
        fault_tag = None
        with self.app.lock:
            try:
                status, obj, headers, tag = self.app.dispatch(method, path, body)
                fault_tag = tag
            except GazetteError as e:
                status, obj, headers = e.status, e.body(), {}
                fault_tag = None
            except Exception as e:  # pragma: no cover
                status, obj, headers = 500, {"error": "internal", "message": str(e)}, {}
                fault_tag = None
            if method == "POST":
                self.app.svc.save()
            fault = self.app.faults.take(fault_tag) if fault_tag else None
        if fault == "drop_response":
            # The registry already committed and persisted above; simulate the
            # receipt vanishing on the wire by closing without any response.
            self._drop_without_response()
            return
        self._send(status, obj, headers)

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def _drop_without_response(self):
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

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


class GazetteServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def make_gazette_server(host, port, state_path):
    svc = GazetteService(state_path)
    app = GazApp(svc)
    handler = type("BoundGazetteHandler", (Handler,), {"app": app})
    return GazetteServer((host, port), handler), app


def main():
    import argparse

    parser = argparse.ArgumentParser(description="local simulated gazette registry")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--state", default="gazette_state.json",
                        help="JSON state file (created on first write)")
    parser.add_argument("--port-file", default=None,
                        help="write the actual bound port here (useful with --port 0)")
    args = parser.parse_args()
    httpd, app = make_gazette_server(args.host, args.port, args.state)
    actual_port = httpd.server_address[1]
    if args.port_file:
        with open(args.port_file, "w", encoding="utf-8") as fh:
            fh.write(str(actual_port))
    print("gazette registry listening on http://%s:%d  (state=%s, commits=%d)"
          % (args.host, actual_port, args.state, app.svc.state["commit_seq"]),
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
