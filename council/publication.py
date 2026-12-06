"""Council-side decision publication (决定刊发 / 续办 / 撤回).

The council service owns *drafts* (草稿) bound to one case, one or more sealed
passed motions, the public body and the issue number the draft expects to
replace.  The gazette registry (``gazette_server.py``, a separate process) is
the authority that actually allocates formal issue numbers and arbitrates
inclusion vs withdrawal.

Draft lifecycle (durable in the council state file):

    prepared ──送刊──► pending_verification ──续办/查明──► published
        │                    │  (应答丢失/失联，结果未知)      │
        │                    ├──────────────────────────────► withdrawn
        │                    └──────────────────────────────► previous_mismatch
        ├──申请撤回──► withdrawn (gazette tombstone confirmed)
        └──撤回时已收录──► published (response carries the original issue_no)

``pending_verification`` (待核实) is the only state entered when a cross-service
call fails ambiguously (connection reset / refused / timeout / unparseable
reply): the other end may already have committed.  No terminal outcome is
inferred locally; ``continue_draft`` re-queries the gazette's draft record and
only then confirms published / withdrawn / previous_mismatch (the mismatch is a
definitive 409 from the gazette and is confirmed immediately when received).

The same draft id is idempotent at the gazette, so retries and restarts never
produce a second formal issue for one draft.
"""

from __future__ import annotations

import copy
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

from core import DomainError

# -- draft statuses ---------------------------------------------------------

DRAFT_PREPARED = "prepared"
DRAFT_PENDING = "pending_verification"
DRAFT_PUBLISHED = "published"
DRAFT_WITHDRAWN = "withdrawn"
DRAFT_MISMATCH = "previous_mismatch"

STATUS_ZH = {
    DRAFT_PREPARED: "备稿完成",
    DRAFT_PENDING: "待核实",
    DRAFT_PUBLISHED: "已收录",
    DRAFT_WITHDRAWN: "已撤回",
    DRAFT_MISMATCH: "前刊不符",
}

TERMINAL_STATUSES = {DRAFT_PUBLISHED, DRAFT_WITHDRAWN, DRAFT_MISMATCH}


class GazetteTransportError(Exception):
    """The gazette call failed without a definitive HTTP business response.

    The request may have been committed on the gazette side (e.g. the response
    was dropped after inclusion), so the caller must treat the outcome as
    unknown and verify by draft id.
    """

    def __init__(self, reason, detail=None):
        super().__init__(reason)
        self.reason = reason
        self.detail = detail or {}


class GazetteClient:
    """Small JSON HTTP client for the independent gazette process."""

    def __init__(self, base_url, timeout=8.0):
        self.base = (base_url or "http://127.0.0.1:8090").rstrip("/")
        self.timeout = timeout

    def request(self, method, path, body=None):
        url = self.base + urllib.parse.quote(path, safe="/?&=")
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                if not raw:
                    return resp.status, {}
                try:
                    return resp.status, json.loads(raw)
                except ValueError as exc:
                    raise GazetteTransportError(
                        "bad_response",
                        {"error_type": "invalid_json", "message": str(exc),
                         "body_excerpt": raw[:200]})
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                obj = json.loads(raw) if raw else {}
            except ValueError:
                obj = {"error": "bad_gazette_response", "message": raw[:500]}
            return e.code, obj
        except (urllib.error.URLError, OSError, http.client.HTTPException) as e:
            # RemoteDisconnected is a ConnectionResetError + HTTPException;
            # connection refused / timeout land here too.  All are ambiguous
            # with respect to a committed write.
            reason = getattr(e, "reason", e)
            raise GazetteTransportError(
                "transport_error",
                {"error_type": type(reason).__name__ if reason is not e
                 else type(e).__name__,
                 "message": str(reason)})

    def submit_inclusion(self, payload):
        return self.request("POST", "/gazette/inclusions", payload)

    def request_withdrawal(self, payload):
        return self.request("POST", "/gazette/withdrawals", payload)

    def get_draft(self, draft_id):
        return self.request("GET", "/gazette/drafts/%s" % str(draft_id))


# ---------------------------------------------------------------------------
# draft workflow manager (attached to the council Service)
# ---------------------------------------------------------------------------

class PublicationManager:
    def __init__(self, svc, gazette_url=None, timeout=8.0):
        self.svc = svc
        self.client = GazetteClient(gazette_url, timeout=timeout)

    # -- persistence helpers ------------------------------------------------

    def _case(self, cid):
        return self.svc._case(cid)

    @staticmethod
    def _drafts(case):
        return case.setdefault("publication_drafts", {})

    @staticmethod
    def summary(draft):
        content = draft.get("content", {})
        return {
            "draft_id": draft["draft_id"],
            "case_id": draft["case_id"],
            "status": draft["status"],
            "status_zh": STATUS_ZH.get(draft["status"], draft["status"]),
            "issue_no": draft.get("issue_no"),
            "expected_previous_issue_no":
                content.get("expected_previous_issue_no"),
            "motion_ids": list(content.get("motion_ids", [])),
            "body_excerpt": (content.get("body") or "")[:80],
            "pending_operation": draft.get("pending_operation"),
            "withdraw_requested": bool(draft.get("withdraw_requested")),
            "created_at_minute": draft.get("created_at_minute"),
            "updated_at_minute": draft.get("updated_at_minute"),
        }

    def view(self, draft):
        out = copy.deepcopy(draft)
        out["status_zh"] = STATUS_ZH.get(draft["status"], draft["status"])
        out["gazette_base"] = self.client.base
        return out

    def list_drafts(self, cid):
        case = self._case(cid)
        drafts = list(self._drafts(case).values())
        return 200, {"case_id": cid,
                     "drafts": [self.summary(d) for d in drafts]}

    def draft_detail(self, cid, did):
        _case, draft = self._get_draft(cid, did)
        return 200, {"draft": self.view(draft)}

    def _get_draft(self, cid, did):
        case = self._case(cid)
        draft = self._drafts(case).get(str(did))
        if draft is None:
            raise DomainError(404, "no_such_draft",
                              "publication draft %r does not exist in case %r"
                              % (did, cid))
        return case, draft

    # -- input parsing / motion binding ------------------------------------

    @staticmethod
    def _parse_motion_ids(payload):
        raw = payload.get("motion_ids")
        if raw is None:
            raw = payload.get("motions")
        if not isinstance(raw, list) or not raw:
            raise DomainError(400, "bad_motion_ids",
                              "draft must list one or more motion_ids")
        ids = []
        seen = set()
        for item in raw:
            mid = str(item).strip()
            if not mid:
                raise DomainError(400, "bad_motion_ids", "motion ids must be non-empty")
            if mid in seen:
                raise DomainError(400, "duplicate_motion",
                                  "motion %r is listed more than once" % mid)
            seen.add(mid)
            ids.append(mid)
        return ids

    @staticmethod
    def _parse_body(payload):
        body = payload.get("body")
        if body is None:
            body = payload.get("public_body", payload.get("public_text",
                                                          payload.get("text")))
        if not isinstance(body, str) or not body.strip():
            raise DomainError(400, "bad_public_body",
                              "draft 'body' (公开正文) must be a non-empty string")
        return body

    @staticmethod
    def _parse_expected(payload):
        value = payload.get("expected_previous_issue_no")
        if value is None:
            value = payload.get("expected_issue_no",
                               payload.get("previous_issue_no",
                                           payload.get("replace_issue_no")))
        if value is None:
            return None
        text = str(value).strip()
        return text or None

    def _build_motion_sources(self, case, motion_ids):
        """Freeze the sealed-passed source records bound to this draft."""
        motions = case.get("motions", {})
        sources = []
        not_sealed, not_passed, missing = [], [], []
        for mid in motion_ids:
            motion = motions.get(mid)
            if motion is None:
                missing.append(mid)
                continue
            if motion.get("status") != "sealed" or motion.get("seal") is None:
                not_sealed.append({"motion_id": mid, "status": motion.get("status")})
                continue
            result = motion["seal"].get("result") or {}
            if not result.get("passed"):
                not_passed.append({
                    "motion_id": mid,
                    "participating": result.get("participating"),
                    "yes": result.get("yes"), "no": result.get("no"),
                    "quorum": result.get("quorum"),
                    "passed": result.get("passed")})
                continue
            sources.append({
                "motion_id": mid,
                "title": motion.get("title"),
                "text": motion.get("text"),
                "quorum": motion.get("quorum"),
                "roster_size": motion.get("roster_size"),
                "opened_at_minute": motion.get("opened_at_minute"),
                "sealed_at_minute": motion.get("sealed_at_minute"),
                "seal_id": motion["seal"].get("seal_id"),
                "result": {k: result.get(k) for k in (
                    "roster_size", "quorum", "participating", "yes", "no",
                    "abstain", "quorum_reached", "yes_greater_than_no",
                    "passed")},
            })
        if missing:
            raise DomainError(404, "no_such_motion",
                              "draft references motion(s) %s that do not exist in "
                              "case %r" % (missing, case["case_id"]),
                              {"missing_motion_ids": missing})
        if not_sealed:
            raise DomainError(409, "motion_not_sealed",
                              "every referenced motion must be sealed (封票); "
                              "not sealed: %s" % not_sealed,
                              {"not_sealed": not_sealed})
        if not_passed:
            raise DomainError(409, "motion_not_passed",
                              "every referenced sealed motion must have passed "
                              "(通过); not passed: %s" % not_passed,
                              {"not_passed": not_passed})
        return sources

    # -- state transition helpers -------------------------------------------

    def _now(self):
        return self.svc.state["now"]

    def _event(self, draft, kind, op_id=None, **detail):
        draft["events"].append({"at_minute": self._now(), "kind": kind,
                                "op_id": op_id, "detail": detail})
        draft["updated_at_minute"] = self._now()

    def _attempt(self, draft, action, outcome, op_id=None, http_status=None,
                 error=None, **detail):
        draft.setdefault("attempts", []).append({
            "seq": len(draft.get("attempts", [])) + 1,
            "at_minute": self._now(), "action": action, "outcome": outcome,
            "op_id": op_id, "http_status": http_status, "error": error,
            "detail": detail})

    def _mark_pending(self, draft, operation, action, op_id, transport=None,
                       http_status=None, error=None):
        draft["status"] = DRAFT_PENDING
        draft["status_zh"] = STATUS_ZH[DRAFT_PENDING]
        draft["pending_operation"] = operation
        self._attempt(draft, action, "outcome_unknown", op_id=op_id,
                      http_status=http_status, error=error,
                      transport=(transport.detail if transport is not None else None))
        self._event(draft, "pending_verification", op_id,
                    pending_operation=operation,
                    reason=(transport.reason if transport is not None else error))

    def _confirm_published(self, draft, issue, via, op_id):
        draft["status"] = DRAFT_PUBLISHED
        draft["status_zh"] = STATUS_ZH[DRAFT_PUBLISHED]
        draft["issue_no"] = issue["issue_no"]
        draft["issue"] = copy.deepcopy(issue)
        draft["confirmed"] = {"via": via, "at_minute": self._now(), "op_id": op_id}
        draft["pending_operation"] = None
        draft["updated_at_minute"] = self._now()
        self._event(draft, "confirmed_published", op_id, issue_no=issue["issue_no"],
                    via=via)

    def _confirm_withdrawn(self, draft, via, op_id, withdrawal=None):
        draft["status"] = DRAFT_WITHDRAWN
        draft["status_zh"] = STATUS_ZH[DRAFT_WITHDRAWN]
        draft["pending_operation"] = None
        draft["confirmed"] = {"via": via, "at_minute": self._now(), "op_id": op_id}
        if withdrawal is not None:
            draft["withdrawal"] = copy.deepcopy(withdrawal)
        draft["updated_at_minute"] = self._now()
        self._event(draft, "confirmed_withdrawn", op_id, via=via)

    def _confirm_mismatch(self, draft, obj, op_id):
        draft["status"] = DRAFT_MISMATCH
        draft["status_zh"] = STATUS_ZH[DRAFT_MISMATCH]
        draft["pending_operation"] = None
        mismatch = {
            "expected_previous_issue_no": obj.get("expected_previous_issue_no"),
            "actual_current_issue_no": obj.get("actual_current_issue_no"),
            "current_issue_no": (obj.get("current_issue") or {}).get("issue_no"),
            "at_minute": self._now(), "op_id": op_id}
        draft["mismatch"] = mismatch
        draft["updated_at_minute"] = self._now()
        self._event(draft, "confirmed_previous_mismatch", op_id,
                    expected_previous_issue_no=mismatch["expected_previous_issue_no"],
                    actual_current_issue_no=mismatch["actual_current_issue_no"],
                    current_issue_no=mismatch["current_issue_no"])

    # -- 1) prepare a draft (备稿) ------------------------------------------

    def prepare_draft(self, cid, payload, op_id):
        case = self._case(cid)
        drafts = self._drafts(case)
        raw_id = payload.get("draft_id")
        generated = raw_id is None or str(raw_id).strip() == ""
        if generated:
            seq = case.get("publication_seq", 0)
            did = "DRAFT-%d" % (seq + 1)
            while did in drafts:
                seq += 1
                did = "DRAFT-%d" % (seq + 1)
            case["publication_seq"] = seq + 1
        else:
            did = str(raw_id).strip()

        motion_ids = self._parse_motion_ids(payload)
        body = self._parse_body(payload)
        expected = self._parse_expected(payload)
        sources = self._build_motion_sources(case, motion_ids)
        content = {"motion_ids": motion_ids, "body": body,
                   "expected_previous_issue_no": expected}
        fingerprint = self._fingerprint(content)

        existing = drafts.get(did)
        if existing is not None:
            if existing.get("content_fingerprint") != fingerprint:
                raise DomainError(
                    409, "draft_id_conflict",
                    "draft %r is already bound to different content (draft number "
                    "binds one content)" % did,
                    {"draft_id": did,
                     "existing": self.summary(existing)})
            return 200, {"draft": self.view(existing), "duplicate": True,
                         "generated_draft_id": False}

        now = self._now()
        draft = {
            "draft_id": did,
            "case_id": cid,
            "content": content,
            "content_fingerprint": fingerprint,
            "motion_sources": sources,
            "status": DRAFT_PREPARED,
            "status_zh": STATUS_ZH[DRAFT_PREPARED],
            "issue_no": None,
            "issue": None,
            "confirmed": None,
            "mismatch": None,
            "withdrawal": None,
            "pending_operation": None,
            "withdraw_requested": False,
            "withdraw_requested_at_minute": None,
            "attempts": [],
            "events": [{"at_minute": now, "kind": "prepared", "op_id": op_id,
                        "detail": {"motion_ids": motion_ids,
                                   "expected_previous_issue_no": expected}}],
            "created_at_minute": now,
            "created_op_id": op_id,
            "updated_at_minute": now,
        }
        drafts[did] = draft
        return 201, {"draft": self.view(draft), "duplicate": False,
                     "generated_draft_id": generated}

    @staticmethod
    def _fingerprint(content):
        import hashlib
        canonical = json.dumps(content, sort_keys=True, ensure_ascii=False,
                              separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    # -- 2) send for publication (送刊) --------------------------------------

    def send_draft(self, cid, did, op_id):
        _case, draft = self._get_draft(cid, did)
        if draft["status"] == DRAFT_PUBLISHED:
            return 200, {"draft": self.view(draft), "result": DRAFT_PUBLISHED,
                         "already_confirmed": True, "issue_no": draft["issue_no"]}
        if draft["status"] == DRAFT_WITHDRAWN:
            raise DomainError(409, "draft_withdrawn",
                              "draft %r is withdrawn; late or repeated submissions "
                              "cannot be published" % did,
                              {"draft": self.summary(draft)})
        if draft["status"] == DRAFT_MISMATCH:
            m = draft.get("mismatch") or {}
            raise DomainError(
                409, "previous_issue_mismatch",
                "draft %r was confirmed as previous-issue mismatch (bound %s, "
                "current %s); prepare a new draft against the current issue"
                % (did, m.get("expected_previous_issue_no"),
                   m.get("actual_current_issue_no")),
                {"draft": self.summary(draft), "mismatch": m})
        return self._attempt_inclusion(draft, op_id, action="send")

    def _inclusion_payload(self, draft, op_id):
        return {
            "draft_id": draft["draft_id"],
            "case_id": draft["case_id"],
            "body": draft["content"]["body"],
            "motion_sources": draft["motion_sources"],
            "expected_previous_issue_no":
                draft["content"]["expected_previous_issue_no"],
            "content_fingerprint": draft["content_fingerprint"],
            "client_op_id": op_id,
        }

    def _attempt_inclusion(self, draft, op_id, action):
        try:
            status, obj = self.client.submit_inclusion(
                self._inclusion_payload(draft, op_id))
        except GazetteTransportError as exc:
            self._mark_pending(draft, "send", action, op_id, transport=exc)
            return 202, {"draft": self.view(draft), "result": DRAFT_PENDING,
                          "message": "公报簿应答丢失或不可达，收录结果未知，已标记"
                                     "“待核实”；通信恢复后请用续办（凭草稿号）查明最终结果",
                          "transport": exc.detail}

        if status < 300 and obj.get("included"):
            issue = obj["issue"]
            via = "inclusion_replay" if obj.get("already_included") \
                else "inclusion_response"
            self._attempt(draft, action, "included", op_id=op_id,
                          http_status=status, issue_no=issue["issue_no"],
                          already_included=bool(obj.get("already_included")))
            self._confirm_published(draft, issue, via, op_id)
            return 200, {"draft": self.view(draft), "result": DRAFT_PUBLISHED,
                         "issue_no": issue["issue_no"], "issue": issue,
                         "already_included": bool(obj.get("already_included"))}

        code = obj.get("error")
        if code == "draft_withdrawn":
            self._attempt(draft, action, "withdrawn_rejected", op_id=op_id,
                          http_status=status, error=code)
            self._confirm_withdrawn(draft, "gazette_rejection", op_id,
                                    withdrawal=obj.get("withdrawal"))
            raise DomainError(409, "draft_withdrawn",
                              "the gazette confirms draft %r was withdrawn before "
                              "inclusion; the send cannot succeed" % draft["draft_id"],
                              {"draft": self.summary(draft), "gazette": obj})
        if code == "previous_issue_mismatch":
            self._attempt(draft, action, "previous_mismatch", op_id=op_id,
                          http_status=status, error=code,
                          actual_current=obj.get("actual_current_issue_no"))
            self._confirm_mismatch(draft, obj, op_id)
            raise DomainError(409, "previous_issue_mismatch",
                              obj.get("message", "bound predecessor does not match "
                                                 "the gazette current issue"),
                              {"draft": self.summary(draft),
                               "expected_previous_issue_no":
                                   obj.get("expected_previous_issue_no"),
                               "actual_current_issue_no":
                                   obj.get("actual_current_issue_no"),
                               "current_issue": obj.get("current_issue")})
        if code == "draft_content_conflict":
            self._attempt(draft, action, "content_conflict", op_id=op_id,
                          http_status=status, error=code)
            raise DomainError(409, "draft_content_conflict",
                              "gazette rejected the draft content binding: %s"
                              % obj.get("message"), {"gazette": obj})

        # Unexpected definitive-looking failure (5xx / malformed business body):
        # do not guess; keep/enter 待核实 and let 续办 reconcile.
        self._mark_pending(draft, "send", action, op_id,
                           http_status=status, error=code or "unexpected_response")
        return 202, {"draft": self.view(draft), "result": DRAFT_PENDING,
                     "message": "公报簿返回异常（HTTP %s），结果待核实" % status,
                     "gazette_response": obj}

    # -- 3) continue / verify (续办) ----------------------------------------

    def continue_draft(self, cid, did, op_id):
        _case, draft = self._get_draft(cid, did)
        if draft["status"] in TERMINAL_STATUSES:
            return 200, {"draft": self.view(draft), "result": draft["status"],
                         "terminal": True, "issue_no": draft.get("issue_no")}

        try:
            status, obj = self.client.get_draft(draft["draft_id"])
        except GazetteTransportError as exc:
            self._mark_pending(draft, draft.get("pending_operation") or "send",
                              "continue", op_id, transport=exc)
            return 202, {"draft": self.view(draft), "result": DRAFT_PENDING,
                          "message": "仍无法连通公报簿，继续保持待核实；稍后再次续办",
                          "transport": exc.detail}

        state = obj.get("state")
        if state == "included":
            issue = obj["issue"]
            self._attempt(draft, "continue", "verified_included", op_id=op_id,
                           http_status=status, issue_no=issue["issue_no"])
            self._confirm_published(draft, issue, "verification", op_id)
            return 200, {"draft": self.view(draft), "result": DRAFT_PUBLISHED,
                         "terminal": True, "issue_no": issue["issue_no"],
                         "issue": issue, "verified": True}
        if state == "withdrawn":
            self._attempt(draft, "continue", "verified_withdrawn", op_id=op_id,
                           http_status=status)
            self._confirm_withdrawn(draft, "verification", op_id,
                                    withdrawal=obj.get("withdrawal"))
            return 200, {"draft": self.view(draft), "result": DRAFT_WITHDRAWN,
                         "terminal": True, "verified": True}

        # The gazette has no record of the draft: the earlier write most likely
        # never landed (or only the request was lost).  Replay the operation
        # whose outcome is still pending -- withdrawal if the clerk asked to
        # withdraw, otherwise inclusion (idempotent by draft id).
        self._attempt(draft, "continue", "gazette_unknown_replay", op_id=op_id,
                       http_status=status)
        if draft.get("withdraw_requested") or \
                draft.get("pending_operation") == "withdraw":
            return self._attempt_withdrawal(draft, op_id, action="continue_retry")
        return self._attempt_inclusion(draft, op_id, action="continue_retry")

    # -- 4) withdraw a draft (申请撤回) --------------------------------------

    def withdraw_draft(self, cid, did, op_id, payload=None):
        _case, draft = self._get_draft(cid, did)
        if draft["status"] == DRAFT_PUBLISHED:
            # Locally confirmed inclusion: the original issue number is already
            # durably known; the withdrawal request is answered with it.
            return 200, {"draft": self.view(draft), "result": "already_published",
                         "withdrawal_confirmed": False, "withdrawable": False,
                         "issue_no": draft["issue_no"], "issue": draft.get("issue"),
                         "message": "草稿 %s 已收录为正式刊号 %s，撤回不能办理；"
                                    "如需更正请以新刊办理，旧刊仍按原刊号查阅"
                                    % (did, draft["issue_no"])}
        if draft["status"] == DRAFT_WITHDRAWN:
            return 200, {"draft": self.view(draft), "result": DRAFT_WITHDRAWN,
                         "withdrawal_confirmed": True, "already_confirmed": True,
                         "withdrawal": draft.get("withdrawal")}
        if draft["status"] == DRAFT_MISMATCH:
            return 200, {"draft": self.view(draft), "result": DRAFT_MISMATCH,
                         "withdrawal_confirmed": False, "withdrawable": False,
                         "message": "草稿已因前刊不符终结，无需撤回；请按现行刊号"
                                    "另备更正草稿"}

        draft["withdraw_requested"] = True
        draft["withdraw_requested_at_minute"] = self._now()
        reason = (payload or {}).get("reason")
        return self._attempt_withdrawal(draft, op_id, action="withdraw", reason=reason)

    def _attempt_withdrawal(self, draft, op_id, action, reason=None):
        payload = {"draft_id": draft["draft_id"], "case_id": draft["case_id"],
                   "client_op_id": op_id}
        if reason:
            payload["reason"] = reason
        try:
            status, obj = self.client.request_withdrawal(payload)
        except GazetteTransportError as exc:
            self._mark_pending(draft, "withdraw", action, op_id, transport=exc)
            return 202, {"draft": self.view(draft), "result": DRAFT_PENDING,
                          "message": "撤回请求的应答丢失或公报簿不可达，撤回结果未知，"
                                     "已标记“待核实”；续办将查明撤回或收录的最终结果",
                          "transport": exc.detail}

        if status < 300 and obj.get("withdrawn"):
            self._attempt(draft, action, "withdrawn", op_id=op_id,
                          http_status=status,
                          already_confirmed=bool(obj.get("already_confirmed")))
            self._confirm_withdrawn(draft, "withdrawal_response", op_id,
                                    withdrawal=obj.get("withdrawal"))
            return 200, {"draft": self.view(draft), "result": DRAFT_WITHDRAWN,
                         "withdrawal_confirmed": True,
                         "already_confirmed": bool(obj.get("already_confirmed")),
                         "withdrawal": obj.get("withdrawal")}

        code = obj.get("error")
        if code == "draft_already_included":
            issue = obj.get("issue")
            issue_no = obj.get("issue_no") or (issue or {}).get("issue_no")
            if issue is not None:
                self._attempt(draft, action, "already_included", op_id=op_id,
                              http_status=status, issue_no=issue_no)
                self._confirm_published(draft, issue,
                                        "withdrawal_response_indicates_included", op_id)
            else:
                draft["status"] = DRAFT_PUBLISHED
                draft["status_zh"] = STATUS_ZH[DRAFT_PUBLISHED]
                draft["issue_no"] = issue_no
            return 200, {"draft": self.view(draft), "result": "already_published",
                         "withdrawal_confirmed": False, "withdrawable": False,
                         "issue_no": issue_no, "issue": issue,
                         "message": obj.get("message",
                                            "draft was already included")}
        if code == "draft_withdrawn":
            self._confirm_withdrawn(draft, "withdrawal_response", op_id,
                                    withdrawal=obj.get("withdrawal"))
            return 200, {"draft": self.view(draft), "result": DRAFT_WITHDRAWN,
                         "withdrawal_confirmed": True}

        self._mark_pending(draft, "withdraw", action, op_id,
                           http_status=status, error=code or "unexpected_response")
        return 202, {"draft": self.view(draft), "result": DRAFT_PENDING,
                     "message": "公报簿撤回接口返回异常（HTTP %s），结果待核实" % status,
                     "gazette_response": obj}
