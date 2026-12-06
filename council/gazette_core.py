"""Core domain logic for the local simulated 公报簿 (gazette registry).

The gazette is an *independent* HTTP process with its own JSON state file; it
may be restarted separately from the council service.  For every case it keeps
exactly one *current* decision plus the full historical chain of issues.

An issue number is per case and monotonic: ``GZ-{case_id}-{seq:03d}``.  Every
inclusion request carries the draft id and the issue number the draft was
prepared against (``expected_previous_issue_no``; empty/None for the first
publication of a case).  Inclusion is possible only when that bound predecessor
equals the case's current issue at commit time:

* the first publication requires an empty current pointer;
* a correction draft must bind the issue that is current when the draft is
  made, and if another draft based on the same predecessor is committed first
  the bound number no longer matches and the whole request is rejected with
  ``previous_issue_mismatch`` -- so at most one of two sibling drafts wins;
* a winning inclusion stores the public body, the sealed motion sources and
  the previous issue number, allocates the new formal issue number and moves
  the current pointer; the old issue stays in the store and remains queryable
  by its original number (it is merely marked ``superseded``).

Inclusion and withdrawal are both keyed by ``draft_id`` and are linearised by
the service lock: a draft can end in exactly one of ``included`` /
``withdrawn``.  Retrying an inclusion for an already included draft returns the
same issue (the same draft never produces a second number, even after that
issue has been superseded).  A confirmed withdrawal tombstone blocks every
later (and every late) inclusion for the draft.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from datetime import datetime


class GazetteError(Exception):
    """A business-rule rejection; ``status`` is the HTTP status to use."""

    def __init__(self, status, code, message, details=None):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}

    def body(self):
        return {"error": self.code, "message": self.message, **self.details}


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------

def _req(payload, key):
    if key not in payload:
        raise GazetteError(400, "missing_field", "missing field %r" % key)
    return payload[key]


def _req_id(payload, key):
    value = _req(payload, key)
    if value is None or str(value).strip() == "":
        raise GazetteError(400, "missing_field", "field %r must be a non-empty id" % key)
    return str(value)


def normalize_expected(value):
    """A bound predecessor issue: ``None``/``""`` means first publication."""
    if value is None:
        return None
    text = str(value).strip()
    return text or None


def content_fingerprint(case_id, draft_id, body, motion_sources, expected):
    """Stable binding fingerprint of the draft's publication content."""
    canonical = json.dumps(
        {"draft_id": str(draft_id), "case_id": str(case_id), "body": body,
         "motion_sources": motion_sources,
         "expected_previous_issue_no": expected},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# persistence
# ---------------------------------------------------------------------------

def fresh_state():
    return {
        "version": 1,
        "commit_seq": 0,                 # global monotonic commit order
        "case_seq": {},                  # case_id -> per-case issue count
        "current": {},                   # case_id -> current issue_no
        "issues": {},                    # issue_no -> issue record
        "drafts": {},                    # draft_id -> submission record
        "withdrawals": {},               # draft_id -> confirmed tombstone
        "rejections": [],                # audit log of rejected inclusions
        "events": [],                    # audit log of commits
    }


def encode_state(state):
    # Everything is plain JSON-serialisable already; a shallow copy is enough
    # because the HTTP layer only reads/writes through service methods.
    return copy.deepcopy(state)


def decode_state(raw):
    state = fresh_state()
    for key in ("version", "commit_seq", "case_seq", "current", "issues",
                "drafts", "withdrawals", "rejections", "events"):
        if key in raw:
            state[key] = raw[key]
    return state


# ---------------------------------------------------------------------------
# the gazette service
# ---------------------------------------------------------------------------

class GazetteService:
    def __init__(self, path=None):
        self.path = path
        self.state = fresh_state()
        if path:
            self._load()

    # -- persistence ------------------------------------------------------

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return
        self.state = decode_state(raw)

    def save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(encode_state(self.state), fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    # -- views ------------------------------------------------------------

    @staticmethod
    def issue_view(issue):
        return copy.deepcopy(issue)

    def _next_commit_seq(self):
        self.state["commit_seq"] += 1
        return self.state["commit_seq"]

    # -- inclusion (送刊收录) ---------------------------------------------

    def submit_inclusion(self, payload):
        """Commit an inclusion, or return the existing issue for a replay.

        Returns ``(status, body)``.  Definitive rule rejections raise
        ``GazetteError`` (409 with a machine-readable ``error`` code).
        """
        draft_id = _req_id(payload, "draft_id")
        case_id = _req_id(payload, "case_id")
        body = _req(payload, "body")
        if not isinstance(body, str) or not body.strip():
            raise GazetteError(400, "bad_body", "public body 'body' must be a non-empty string")
        sources = _req(payload, "motion_sources")
        if not isinstance(sources, list) or not sources:
            raise GazetteError(400, "bad_motion_sources",
                               "motion_sources must be a non-empty list of sealed passed motions")
        for i, src in enumerate(sources):
            if not isinstance(src, dict) or not str(src.get("motion_id", "")).strip():
                raise GazetteError(400, "bad_motion_sources",
                                   "motion_sources[%d] must carry a motion_id" % i)
        expected = normalize_expected(payload.get(
            "expected_previous_issue_no",
            payload.get("expected_issue_no", payload.get("previous_issue_no"))))
        fp = payload.get("content_fingerprint") or content_fingerprint(
            case_id, draft_id, body, sources, expected)
        op_id = payload.get("client_op_id") or payload.get("op_id")

        drafts = self.state["drafts"]
        draft = drafts.get(draft_id)

        # Same draft id + same content is the natural idempotency key: a
        # lost receipt / retry must return the one original issue.
        if draft is not None:
            if draft.get("fingerprint") and draft["fingerprint"] != fp:
                raise GazetteError(
                    409, "draft_content_conflict",
                    "draft %r was already submitted with different content" % draft_id,
                    {"draft_id": draft_id})
            outcome = draft.get("outcome")
            if outcome and outcome["type"] == "included":
                issue = self.state["issues"][outcome["issue_no"]]
                return 200, {"included": True, "already_included": True,
                             "draft_id": draft_id, "case_id": case_id,
                             "issue_no": issue["issue_no"],
                             "issue": self.issue_view(issue)}
            if outcome and outcome["type"] == "withdrawn":
                wd = self.state["withdrawals"].get(draft_id) or {}
                raise GazetteError(
                    409, "draft_withdrawn",
                    "draft %r was withdrawn before inclusion; no issue can be "
                    "published for it" % draft_id,
                    {"draft_id": draft_id, "withdrawal": copy.deepcopy(wd)})

        # A confirmed withdrawal tombstone wins over any late inclusion.
        wd = self.state["withdrawals"].get(draft_id)
        if wd is not None:
            if draft is None:
                draft = self._new_draft_record(draft_id, case_id, fp, body, sources, expected)
                drafts[draft_id] = draft
            draft["outcome"] = {"type": "withdrawn", "commit_seq": wd["commit_seq"]}
            raise GazetteError(
                409, "draft_withdrawn",
                "draft %r has a confirmed withdrawal; later or late submissions "
                "cannot be included" % draft_id,
                {"draft_id": draft_id, "withdrawal": copy.deepcopy(wd)})

        # The bound predecessor must equal the case's current issue now.
        current_no = self.state["current"].get(case_id)
        if expected != current_no:
            self._record_rejection(draft_id, case_id, expected, current_no, op_id,
                                   reason="previous_issue_mismatch")
            current_issue = (self.issue_view(self.state["issues"][current_no])
                             if current_no else None)
            raise GazetteError(
                409, "previous_issue_mismatch",
                "draft %r binds predecessor %r but case %r currently has %r; "
                "another draft based on the same predecessor may already have "
                "been included" % (draft_id, expected, case_id, current_no),
                {"draft_id": draft_id, "case_id": case_id,
                 "expected_previous_issue_no": expected,
                 "actual_current_issue_no": current_no,
                 "current_issue": current_issue})

        # -- commit the new issue atomically within the service lock ----------
        seq = self._next_commit_seq()
        case_seq = self.state["case_seq"].get(case_id, 0) + 1
        self.state["case_seq"][case_id] = case_seq
        issue_no = "GZ-%s-%03d" % (case_id, case_seq)
        now_iso = datetime.now().isoformat(timespec="seconds")
        issue = {
            "issue_no": issue_no,
            "case_id": case_id,
            "case_seq": case_seq,
            "commit_seq": seq,
            "draft_id": draft_id,
            "body": body,
            "motion_sources": copy.deepcopy(sources),
            "expected_previous_issue_no": expected,
            "previous_issue_no": current_no,
            "status": "current",
            "included_at": now_iso,
            "op_id": op_id,
        }
        if current_no is not None:
            old = self.state["issues"].get(current_no)
            if old is not None:
                old["status"] = "superseded"
                old["superseded_by"] = issue_no
        self.state["issues"][issue_no] = issue
        self.state["current"][case_id] = issue_no

        if draft is None:
            draft = self._new_draft_record(draft_id, case_id, fp, body, sources, expected)
            drafts[draft_id] = draft
        draft["case_id"] = case_id
        draft["fingerprint"] = fp
        draft["content"] = {
            "body": body, "motion_sources": copy.deepcopy(sources),
            "expected_previous_issue_no": expected}
        draft["outcome"] = {"type": "included", "issue_no": issue_no, "commit_seq": seq}
        self.state["events"].append({
            "commit_seq": seq, "kind": "included", "at": now_iso,
            "draft_id": draft_id, "case_id": case_id, "issue_no": issue_no,
            "previous_issue_no": current_no, "op_id": op_id})
        return 201, {"included": True, "already_included": False,
                     "draft_id": draft_id, "case_id": case_id,
                     "issue_no": issue_no, "issue": self.issue_view(issue)}

    @staticmethod
    def _new_draft_record(draft_id, case_id, fp, body, sources, expected):
        return {"draft_id": draft_id, "case_id": case_id, "fingerprint": fp,
                "content": {"body": body, "motion_sources": copy.deepcopy(sources),
                            "expected_previous_issue_no": expected},
                "outcome": None, "created_commit_seq": None}

    def _record_rejection(self, draft_id, case_id, expected, actual, op_id, reason):
        self.state["rejections"].append({
            "commit_seq": self.state["commit_seq"], "reason": reason,
            "draft_id": draft_id, "case_id": case_id,
            "expected_previous_issue_no": expected,
            "actual_current_issue_no": actual, "op_id": op_id})

    # -- withdrawal (申请撤回) ---------------------------------------------

    def request_withdrawal(self, payload):
        draft_id = _req_id(payload, "draft_id")
        case_id = payload.get("case_id")
        case_id = str(case_id) if case_id is not None and str(case_id).strip() else None
        op_id = payload.get("client_op_id") or payload.get("op_id")
        reason = payload.get("reason")

        draft = self.state["drafts"].get(draft_id)
        if draft is not None and draft.get("outcome") is not None \
                and draft["outcome"]["type"] == "included":
            issue_no = draft["outcome"]["issue_no"]
            issue = self.state["issues"][issue_no]
            # Already included: withdrawal cannot undo a published decision;
            # tell the clerk exactly which formal issue the draft produced.
            raise GazetteError(
                409, "draft_already_included",
                "draft %r was already included as issue %s; a published decision "
                "cannot be withdrawn (use a correction via a new issue)"
                % (draft_id, issue_no),
                {"draft_id": draft_id, "case_id": issue["case_id"],
                 "issue_no": issue_no, "issue": self.issue_view(issue),
                 "withdrawable": False})

        existing = self.state["withdrawals"].get(draft_id)
        if existing is not None:
            return 200, {"withdrawn": True, "already_confirmed": True,
                         "draft_id": draft_id, "withdrawal": copy.deepcopy(existing)}

        seq = self._next_commit_seq()
        rec = {"draft_id": draft_id, "case_id": case_id, "status": "confirmed",
               "commit_seq": seq, "op_id": op_id, "reason": reason,
               "at": datetime.now().isoformat(timespec="seconds")}
        self.state["withdrawals"][draft_id] = rec
        if draft is None:
            draft = {"draft_id": draft_id, "case_id": case_id, "fingerprint": None,
                     "content": None,
                     "outcome": {"type": "withdrawn", "commit_seq": seq},
                     "created_commit_seq": None}
            self.state["drafts"][draft_id] = draft
        else:
            draft["outcome"] = {"type": "withdrawn", "commit_seq": seq}
        self.state["events"].append({"commit_seq": seq, "kind": "withdrawn",
                                    "at": rec["at"], "draft_id": draft_id,
                                    "case_id": case_id, "op_id": op_id})
        return 201, {"withdrawn": True, "already_confirmed": False,
                     "draft_id": draft_id, "withdrawal": copy.deepcopy(rec)}

    # -- queries ------------------------------------------------------------

    def draft_status(self, draft_id):
        draft_id = str(draft_id)
        draft = self.state["drafts"].get(draft_id)
        wd = self.state["withdrawals"].get(draft_id)
        if draft is not None and draft.get("outcome") is not None \
                and draft["outcome"]["type"] == "included":
            issue = self.state["issues"][draft["outcome"]["issue_no"]]
            return 200, {"draft_id": draft_id, "state": "included",
                         "issue_no": issue["issue_no"],
                         "issue": self.issue_view(issue),
                         "outcome": copy.deepcopy(draft["outcome"])}
        if wd is not None or (draft is not None and draft.get("outcome") is not None
                              and draft["outcome"]["type"] == "withdrawn"):
            return 200, {"draft_id": draft_id, "state": "withdrawn",
                         "withdrawal": copy.deepcopy(wd or draft["outcome"])}
        return 200, {"draft_id": draft_id, "state": "unknown"}

    def list_drafts(self):
        items = []
        for did, d in self.state["drafts"].items():
            status = "unknown"
            issue_no = None
            outcome = d.get("outcome")
            if outcome and outcome["type"] == "included":
                status, issue_no = "included", outcome["issue_no"]
            elif outcome and outcome["type"] == "withdrawn":
                status = "withdrawn"
            elif did in self.state["withdrawals"]:
                status = "withdrawn"
            items.append({"draft_id": did, "case_id": d.get("case_id"),
                          "state": status, "issue_no": issue_no})
        items.sort(key=lambda x: x["draft_id"])
        return 200, {"drafts": items}

    def case_overview(self, case_id):
        case_id = str(case_id)
        nos = [no for no, iss in self.state["issues"].items()
               if iss["case_id"] == case_id]
        nos.sort(key=lambda no: (self.state["issues"][no]["case_seq"], no))
        current_no = self.state["current"].get(case_id)
        current = self.state["issues"].get(current_no) if current_no else None
        return 200, {
            "case_id": case_id,
            "current_issue_no": current_no,
            "current": self.issue_view(current) if current else None,
            "issue_count": len(nos),
            "issues": [self._issue_summary(self.state["issues"][no]) for no in nos],
        }

    def list_issues(self, case_id):
        overview = self.case_overview(case_id)[1]
        return 200, {"case_id": str(case_id), "issues": overview["issues"]}

    def issue_detail(self, case_id, issue_no):
        issue = self.state["issues"].get(str(issue_no))
        if issue is None or issue["case_id"] != str(case_id):
            raise GazetteError(404, "no_such_issue",
                               "issue %r does not exist in case %r" % (issue_no, case_id))
        return 200, self.issue_view(issue)

    def issue_global(self, issue_no):
        issue = self.state["issues"].get(str(issue_no))
        if issue is None:
            raise GazetteError(404, "no_such_issue", "issue %r does not exist" % issue_no)
        return 200, self.issue_view(issue)

    @staticmethod
    def _issue_summary(issue):
        return {"issue_no": issue["issue_no"], "case_id": issue["case_id"],
                "case_seq": issue["case_seq"], "draft_id": issue["draft_id"],
                "previous_issue_no": issue["previous_issue_no"],
                "expected_previous_issue_no": issue["expected_previous_issue_no"],
                "status": issue["status"],
                "superseded_by": issue.get("superseded_by"),
                "included_at": issue.get("included_at"),
                "body_excerpt": issue["body"][:80]}

    def admin_state(self):
        return 200, {"commit_seq": self.state["commit_seq"],
                     "case_seq": copy.deepcopy(self.state["case_seq"]),
                     "current": copy.deepcopy(self.state["current"]),
                     "issue_count": len(self.state["issues"]),
                     "draft_count": len(self.state["drafts"]),
                     "withdrawal_count": len(self.state["withdrawals"]),
                     "rejections": copy.deepcopy(self.state["rejections"][-20:]),
                     "events": copy.deepcopy(self.state["events"][-20:])}
