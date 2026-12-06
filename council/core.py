"""Core domain logic for the council notice / collection-window backend.

For each case the office tracks bulletin boards and districts.  Field staff
report *action groups*: a group says that at some integer minute inside a
reported interval, several boards changed together to either show the case
notice or become empty.  Groups touching the same board are ordered by their
serial number and their actual minutes must be strictly increasing along that
order.  A report / correction is only accepted while the whole body of
evidence still admits at least one concrete history.

A district may stop collecting only when *every* history compatible with the
evidence shows the required number of boards up for the required continuous
minutes before the decision minute.  That "for every history" check is the
interesting part; see ``Evidence.min_count_at``.

All state lives in plain JSON-serialisable dicts so it can be persisted and
reloaded after a restart.
"""

from __future__ import annotations

import copy
import json
import os

DISPLAYING = "displaying"
EMPTY = "empty"
STATES = (DISPLAYING, EMPTY)


class DomainError(Exception):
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
# evidence graph helpers
# ---------------------------------------------------------------------------

def _board_chains(groups):
    """board id -> list of group ids touching that board, ordered by serial no."""
    chains = {}
    for gid, g in groups.items():
        for board in g["changes"]:
            chains.setdefault(board, []).append(gid)
    for chain in chains.values():
        chain.sort()
    return chains


def _adjacency(chains):
    """Precedence edges between consecutive groups on each board chain."""
    preds, succs = {}, {}
    for chain in chains.values():
        for u, v in zip(chain, chain[1:]):
            succs.setdefault(u, set()).add(v)
            preds.setdefault(v, set()).add(u)
    return preds, succs


def _earliest(groups, preds):
    est = {}
    for gid in sorted(groups):
        e = groups[gid]["lo"]
        for p in preds.get(gid, ()):
            e = max(e, est[p] + 1)
        est[gid] = e
    return est


def _latest(groups, succs):
    lst = {}
    for gid in sorted(groups, reverse=True):
        l = groups[gid]["hi"]
        for s in succs.get(gid, ()):
            l = min(l, lst[s] - 1)
        lst[gid] = l
    return lst


class _FlowNetwork:
    """Dinic max-flow over integer capacities (the graphs here are tiny)."""

    def __init__(self, n):
        self.adj = [[] for _ in range(n)]

    def add_edge(self, u, v, cap):
        self.adj[u].append([v, cap, len(self.adj[v])])
        self.adj[v].append([u, 0, len(self.adj[u]) - 1])

    def max_flow(self, s, t):
        flow = 0
        while True:
            level = [-1] * len(self.adj)
            level[s] = 0
            queue = [s]
            for u in queue:
                for v, cap, _ in self.adj[u]:
                    if cap and level[v] < 0:
                        level[v] = level[u] + 1
                        queue.append(v)
            if level[t] < 0:
                return flow
            it = [0] * len(self.adj)

            def dfs(u, f):
                if u == t:
                    return f
                while it[u] < len(self.adj[u]):
                    e = self.adj[u][it[u]]
                    v, cap, rev = e
                    if cap and level[v] == level[u] + 1:
                        d = dfs(v, min(f, cap))
                        if d:
                            e[1] -= d
                            self.adj[v][rev][1] += d
                            return d
                    it[u] += 1
                return 0

            while True:
                pushed = dfs(s, 1 << 62)
                if not pushed:
                    break
                flow += pushed

    def reachable_from(self, s):
        seen = [False] * len(self.adj)
        seen[s] = True
        stack = [s]
        while stack:
            u = stack.pop()
            for v, cap, _ in self.adj[u]:
                if cap and not seen[v]:
                    seen[v] = True
                    stack.append(v)
        return seen


class Evidence:
    """The currently committed action groups of one case."""

    def __init__(self, groups):
        self.groups = groups                      # gid -> {"lo","hi","changes","version"}
        self.chains = _board_chains(groups)
        self.preds, self.succs = _adjacency(self.chains)
        self.early = _earliest(groups, self.preds)
        self.late = _latest(groups, self.succs)

    def feasible(self):
        """True when at least one concrete minute assignment satisfies everything."""
        return all(self.early[g] <= self.groups[g]["hi"] for g in self.groups)

    def conflicts(self):
        return [g for g in self.groups if self.early[g] > self.groups[g]["hi"]]

    def _weights(self, boards):
        """Telescoped per-group weights for the given district boards.

        For one board chain with after-states s_1..s_k, the display indicator
        after the happened prefix of length p is sum_{i<=p} (disp(s_i)-disp(s_{i-1}))
        with disp(empty)=0.  Summed over boards, the display count at a minute
        equals the sum of weights of the happened groups.
        """
        w = {gid: 0 for gid in self.groups}
        for b in boards:
            prev = 0
            for gid in self.chains.get(b, ()):
                cur = 1 if self.groups[gid]["changes"][b] == DISPLAYING else 0
                w[gid] += cur - prev
                prev = cur
        return w

    def min_count_at(self, boards, minute):
        """Return ``(count, witness)``.

        ``count`` is the minimum, over every concrete history compatible with
        the evidence, of how many of ``boards`` show the notice at ``minute``.
        ``witness`` is one feasible minute assignment attaining that minimum.

        The happened-by-``minute`` set of any feasible history is a down-set of
        the precedence DAG lying between the forced-in groups (latest <= minute)
        and the forced-out groups (earliest > minute); conversely every such
        down-set is schedulable (assign happened groups their earliest minutes,
        the rest their earliest minute >= minute+1).  Minimising the display
        count is therefore a minimum-weight closure problem.
        """
        weights = self._weights(boards)
        forced_in = {g for g in self.groups if self.late[g] <= minute}
        forced_out = {g for g in self.groups if self.early[g] > minute}
        happened = _min_closure(self.groups, self.preds, weights, forced_in, forced_out)
        count = sum(weights[g] for g in happened)
        return count, self._witness(happened, minute)

    def _witness(self, happened, minute):
        t = {}
        for gid in sorted(self.groups):
            if gid in happened:
                t[gid] = self.early[gid]          # <= minute, respects precedence
            else:
                v = max(self.groups[gid]["lo"], minute + 1)
                for p in self.preds.get(gid, ()):
                    if p not in happened:
                        v = max(v, t[p] + 1)
                t[gid] = v
        return t


def _min_closure(groups, preds, weights, forced_in, forced_out):
    """Minimum-weight down-set of groups, honouring the forced sets (min cut)."""
    gids = sorted(groups)
    if not gids:
        return set()
    index = {g: i for i, g in enumerate(gids)}
    source, sink = len(gids), len(gids) + 1
    inf = sum(abs(w) for w in weights.values()) + 1
    net = _FlowNetwork(len(gids) + 2)
    for g in gids:
        if weights[g] > 0:
            net.add_edge(index[g], sink, weights[g])
        elif weights[g] < 0:
            net.add_edge(source, index[g], -weights[g])
    for g in gids:                                # g in closure => preds in closure
        for p in preds.get(g, ()):
            net.add_edge(index[g], index[p], inf)
    for g in forced_in:
        net.add_edge(source, index[g], inf)
    for g in forced_out:
        net.add_edge(index[g], sink, inf)
    net.max_flow(source, sink)
    reach = net.reachable_from(source)
    return {g for g in gids if reach[index[g]]}


def check_window(evidence, district, wlo, whi):
    """Check the guarantee for every minute of ``[wlo, whi]``.

    Returns ``None`` when the district's threshold is provably met on every
    minute of the window, otherwise a dict with the first failing minute, the
    guaranteed count there and a concrete witness schedule.  The forced sets
    (and hence the minimum count) only change at group earliest/latest times,
    so only those minutes need evaluating.
    """
    k = district["min_boards"]
    if whi < wlo or k <= 0:
        return None
    candidates = {wlo}
    for g in evidence.groups:
        for v in (evidence.early[g], evidence.late[g]):
            if wlo < v <= whi:
                candidates.add(v)
    for m in sorted(candidates):
        count, witness = evidence.min_count_at(district["boards"], m)
        if count < k:
            return {"minute": m, "guaranteed": count, "schedule": witness}
    return None


# ---------------------------------------------------------------------------
# validation helpers
# ---------------------------------------------------------------------------

def _req(payload, key):
    if key not in payload:
        raise DomainError(400, "missing_field", "missing field %r" % key)
    return payload[key]


def _req_int(payload, key):
    v = _req(payload, key)
    if isinstance(v, bool) or not isinstance(v, int):
        raise DomainError(400, "bad_field", "field %r must be an integer" % key)
    return v


def _req_id(payload, key):
    return str(_req(payload, key))


# ---------------------------------------------------------------------------
# persistence (en)coding
# ---------------------------------------------------------------------------

def _encode_state(state):
    out = {"now": state["now"], "ops": state["ops"], "cases": {}}
    for cid, c in state["cases"].items():
        cc = dict(c)
        cc["groups"] = [dict(g, group_id=gid) for gid, g in sorted(c["groups"].items())]
        cc["credentials"] = [c["credentials"][k] for k in sorted(c["credentials"])]
        out["cases"][cid] = cc
    return out


def _decode_state(raw):
    state = {"now": raw["now"], "ops": raw.get("ops", {}), "cases": {}}
    for cid, c in raw.get("cases", {}).items():
        cc = dict(c)
        cc["groups"] = {g["group_id"]: {k: v for k, v in g.items() if k != "group_id"}
                        for g in c.get("groups", [])}
        cc["credentials"] = {cr["cred_id"]: cr for cr in c.get("credentials", [])}
        state["cases"][cid] = cc
    return state


# ---------------------------------------------------------------------------
# the service
# ---------------------------------------------------------------------------

class Service:
    def __init__(self, path=None):
        self.path = path
        self.state = {"now": 0, "cases": {}, "ops": {}}
        if path:
            self._load()

    # -- persistence ------------------------------------------------------

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as fh:
                raw = json.load(fh)
        except FileNotFoundError:
            return
        self.state = _decode_state(raw)

    def save(self):
        if not self.path:
            return
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(_encode_state(self.state), fh, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)

    # -- idempotency ------------------------------------------------------

    def run_idempotent(self, op_id, fingerprint, fn):
        """Run ``fn`` once per (op_id, fingerprint); replay stored successes."""
        rec = self.state["ops"].get(op_id)
        if rec is not None:
            if rec["fingerprint"] != fingerprint:
                raise DomainError(409, "op_id_conflict",
                                  "op_id %r was already used for a different request" % op_id)
            return rec["status"], copy.deepcopy(rec["body"]), True
        status, body = fn()
        if status < 300:                       # only successful ops consume their id
            self.state["ops"][op_id] = {
                "fingerprint": fingerprint, "status": status, "body": copy.deepcopy(body)}
        return status, body, False

    # -- helpers ----------------------------------------------------------

    def _case(self, cid):
        case = self.state["cases"].get(str(cid))
        if case is None:
            raise DomainError(404, "no_such_case", "case %r does not exist" % cid)
        return case

    def _valid_action(self, case, payload):
        lo = _req_int(payload, "lo")
        hi = _req_int(payload, "hi")
        if lo > hi:
            raise DomainError(400, "bad_interval", "lo must not exceed hi")
        if lo < case["start_minute"] or hi > self.state["now"]:
            raise DomainError(400, "interval_out_of_range",
                              "possible minutes must lie in [%d, %d]"
                              % (case["start_minute"], self.state["now"]))
        changes = _req(payload, "changes")
        if not isinstance(changes, dict) or not changes:
            raise DomainError(400, "bad_changes", "changes must be a non-empty object")
        norm = {}
        for b, s in changes.items():
            b = str(b)
            if b not in case["boards"]:
                raise DomainError(400, "unknown_board", "board %r is not part of the case" % b)
            if s not in STATES:
                raise DomainError(400, "unknown_state", "state must be one of %s" % (STATES,))
            norm[b] = s
        return lo, hi, norm

    # -- clock ------------------------------------------------------------

    def clock(self):
        return 200, {"now": self.state["now"]}

    def advance_clock(self, payload):
        minute = _req_int(payload, "minute")
        if minute < self.state["now"]:
            raise DomainError(409, "clock_backward",
                              "current minute is %d, cannot move to %d"
                              % (self.state["now"], minute))
        self.state["now"] = minute
        return 200, {"now": minute}

    # -- cases ------------------------------------------------------------

    def list_cases(self):
        return 200, {"cases": [self._case_summary(c) for c in self.state["cases"].values()]}

    def _case_summary(self, c):
        return {"case_id": c["case_id"], "start_minute": c["start_minute"],
                "boards": c["boards"], "districts": sorted(c["districts"]),
                "evidence_version": c["evidence_version"]}

    def case_detail(self, cid):
        c = self._case(cid)
        out = self._case_summary(c)
        out["notice_text"] = c["notice_text"]
        out["districts"] = {did: dict(d) for did, d in c["districts"].items()}
        return 200, out

    def open_case(self, payload):
        cid = _req_id(payload, "case_id")
        if cid in self.state["cases"]:
            raise DomainError(409, "case_exists", "case %r already exists" % cid)
        start = _req_int(payload, "start_minute")
        if start > self.state["now"]:
            raise DomainError(400, "start_in_future",
                              "start_minute %d is after current minute %d"
                              % (start, self.state["now"]))
        boards = [str(b) for b in _req(payload, "boards")]
        if not boards or len(set(boards)) != len(boards):
            raise DomainError(400, "bad_boards", "boards must be a non-empty list of unique ids")
        districts = {}
        for d in _req(payload, "districts"):
            did = str(_req(d, "district_id"))
            if did in districts:
                raise DomainError(400, "duplicate_district", "district %r listed twice" % did)
            dboards = [str(b) for b in _req(d, "boards")]
            if not dboards or len(set(dboards)) != len(dboards):
                raise DomainError(400, "bad_district_boards",
                                  "district %r boards must be non-empty and unique" % did)
            unknown = [b for b in dboards if b not in boards]
            if unknown:
                raise DomainError(400, "unknown_board",
                                  "district %r references unknown boards %s" % (did, unknown))
            k = _req_int(d, "min_boards")
            span = _req_int(d, "required_minutes")
            if k < 0 or k > len(dboards):
                raise DomainError(400, "bad_min_boards",
                                  "min_boards must be between 0 and %d" % len(dboards))
            if span < 1:
                raise DomainError(400, "bad_required_minutes", "required_minutes must be >= 1")
            districts[did] = {"boards": dboards, "min_boards": k, "required_minutes": span}
        if not districts:
            raise DomainError(400, "no_districts", "at least one district is required")
        case = {
            "case_id": cid,
            "notice_text": str(payload.get("notice_text", "")),
            "start_minute": start,
            "boards": boards,
            "districts": districts,
            "groups": {},
            "group_history": [],
            "evidence_version": 0,
            "credentials": {},
            "cred_seq": 0,
            "papers": {},
        }
        self.state["cases"][cid] = case
        return 201, {"case_id": cid, "start_minute": start, "boards": boards,
                     "districts": sorted(districts), "opened_at": self.state["now"]}

    # -- evidence: reports and corrections ---------------------------------

    def evidence(self, cid):
        c = self._case(cid)
        groups = [dict(g, group_id=gid) for gid, g in sorted(c["groups"].items())]
        return 200, {"case_id": cid, "evidence_version": c["evidence_version"],
                     "groups": groups, "history": c["group_history"]}

    def report(self, cid, payload):
        case = self._case(cid)
        gid = _req_int(payload, "group_id")
        if gid in case["groups"] or any(h["group_id"] == gid for h in case["group_history"]):
            raise DomainError(409, "group_exists",
                              "group number %d was already used; use corrections to amend it" % gid)
        lo, hi, changes = self._valid_action(case, payload)
        groups = dict(case["groups"])
        groups[gid] = {"lo": lo, "hi": hi, "changes": changes, "version": 1}
        ev = Evidence(groups)
        if not ev.feasible():
            raise DomainError(409, "evidence_contradiction",
                              "report contradicts the existing evidence",
                              {"conflicting_groups": ev.conflicts()})
        case["groups"] = groups
        case["evidence_version"] += 1
        case["group_history"].append({
            "op": "report", "group_id": gid, "version": 1,
            "content": {"lo": lo, "hi": hi, "changes": changes},
            "at_minute": self.state["now"]})
        invalidated = self._recheck_credentials(case)
        return 201, {"case_id": cid, "group_id": gid,
                     "evidence_version": case["evidence_version"],
                     "invalidated_credentials": invalidated}

    def correct(self, cid, payload):
        case = self._case(cid)
        gid = _req_int(payload, "group_id")
        cur = case["groups"].get(gid)
        if cur is None:
            raise DomainError(404, "no_such_group",
                              "group %d is not part of the current evidence" % gid)
        action = _req_id(payload, "action")
        groups = dict(case["groups"])
        if action == "revoke":
            del groups[gid]
            new_content, new_version = None, None
        elif action == "replace":
            lo, hi, changes = self._valid_action(case, payload)
            new_version = cur["version"] + 1
            groups[gid] = {"lo": lo, "hi": hi, "changes": changes, "version": new_version}
            new_content = {"lo": lo, "hi": hi, "changes": changes}
        else:
            raise DomainError(400, "bad_action", "action must be 'replace' or 'revoke'")
        ev = Evidence(groups)
        if not ev.feasible():
            raise DomainError(409, "evidence_contradiction",
                              "correction contradicts the remaining evidence",
                              {"conflicting_groups": ev.conflicts()})
        case["groups"] = groups
        case["evidence_version"] += 1
        case["group_history"].append({
            "op": "correct", "action": action, "group_id": gid, "version": new_version,
            "previous": {"lo": cur["lo"], "hi": cur["hi"], "changes": cur["changes"]},
            "content": new_content, "at_minute": self.state["now"]})
        invalidated = self._recheck_credentials(case)
        return 200, {"case_id": cid, "group_id": gid, "action": action,
                     "evidence_version": case["evidence_version"],
                     "invalidated_credentials": invalidated}

    def _recheck_credentials(self, case):
        """Re-prove every active credential against the new evidence."""
        ev = Evidence(case["groups"])
        invalidated = []
        for cred in case["credentials"].values():
            if cred["status"] != "active":
                continue
            d = case["districts"][cred["district_id"]]
            failure = check_window(ev, d, cred["window"][0], cred["window"][1])
            if failure is not None:
                cred["status"] = "invalidated"
                cred["invalidation"] = {
                    "reason": "evidence_changed",
                    "failing_minute": failure["minute"],
                    "guaranteed_boards": failure["guaranteed"],
                    "required_boards": d["min_boards"],
                    "evidence_version": case["evidence_version"],
                    "at_minute": self.state["now"],
                }
                invalidated.append(cred["cred_id"])
        return invalidated

    # -- stop credentials ---------------------------------------------------

    def apply_stop(self, cid, payload):
        case = self._case(cid)
        did = _req_id(payload, "district_id")
        d = case["districts"].get(did)
        if d is None:
            raise DomainError(404, "no_such_district", "district %r is not part of the case" % did)
        for cred in case["credentials"].values():
            if cred["district_id"] == did and cred["status"] == "active":
                return 200, {"district_id": did, "already_stopped": True, "credential": cred}
        now = self.state["now"]
        span, k = d["required_minutes"], d["min_boards"]
        wlo, whi = now - span, now - 1
        ev = Evidence(case["groups"])
        failure = check_window(ev, d, wlo, whi)
        if failure is not None:
            raise DomainError(409, "display_not_guaranteed",
                              "cannot prove %d board(s) up for the %d minute(s) before %d"
                              % (k, span, now),
                              {"district_id": did, "window": [wlo, whi],
                               "required_boards": k,
                               "failing_minute": failure["minute"],
                               "guaranteed_boards": failure["guaranteed"],
                               "witness_schedule": {str(g): t for g, t in
                                                    sorted(failure["schedule"].items())}})
        case["cred_seq"] += 1
        cred = {"cred_id": case["cred_seq"], "district_id": did, "issue_minute": now,
                "window": [wlo, whi], "required_boards": k, "required_minutes": span,
                "evidence_version": case["evidence_version"],
                "evidence_snapshot": {str(g): gr["version"] for g, gr in
                                      sorted(case["groups"].items())},
                "status": "active", "invalidation": None}
        case["credentials"][cred["cred_id"]] = cred
        return 201, {"district_id": did, "already_stopped": False, "credential": cred}

    def list_stops(self, cid):
        case = self._case(cid)
        stops = [case["credentials"][k] for k in sorted(case["credentials"])]
        return 200, {"case_id": cid, "stops": stops}

    def stop_detail(self, cid, cred_id):
        case = self._case(cid)
        cred = case["credentials"].get(cred_id)
        if cred is None:
            raise DomainError(404, "no_such_credential", "credential %r does not exist" % cred_id)
        return 200, cred

    # -- districts ----------------------------------------------------------

    def list_districts(self, cid):
        case = self._case(cid)
        return 200, {"case_id": cid,
                     "districts": [self._district_view(case, did)
                                   for did in sorted(case["districts"])]}

    def district_status(self, cid, did):
        case = self._case(cid)
        if did not in case["districts"]:
            raise DomainError(404, "no_such_district", "district %r is not part of the case" % did)
        return 200, self._district_view(case, did)

    def _district_view(self, case, did):
        active = [c for c in case["credentials"].values()
                  if c["district_id"] == did and c["status"] == "active"]
        active.sort(key=lambda c: c["cred_id"])
        cred = active[-1] if active else None
        d = case["districts"][did]
        return {"case_id": case["case_id"], "district_id": did,
                "state": "stopped" if cred else "collecting",
                "collecting": cred is None,
                "boards": d["boards"], "min_boards": d["min_boards"],
                "required_minutes": d["required_minutes"],
                "active_credential": cred, "at_minute": self.state["now"]}

    # -- papers ---------------------------------------------------------------

    def enter_paper(self, cid, payload, op_id):
        case = self._case(cid)
        pid = _req_id(payload, "paper_id")
        did = _req_id(payload, "district_id")
        minute = _req_int(payload, "minute")
        if did not in case["districts"]:
            raise DomainError(404, "no_such_district", "district %r is not part of the case" % did)
        if not (case["start_minute"] <= minute <= self.state["now"]):
            raise DomainError(400, "minute_out_of_range",
                              "receipt minute must lie in [%d, %d]"
                              % (case["start_minute"], self.state["now"]))
        paper = case["papers"].get(pid)
        if paper is not None:
            if paper["district_id"] != did or paper["receipt_minute"] != minute:
                raise DomainError(409, "paper_id_conflict",
                                  "paper %r was already registered with different content" % pid)
            if paper["status"] == "accepted":
                return 200, {"paper": paper, "duplicate": True}
            # previously rejected: fall through and evaluate under current credentials
        covering = [c for c in case["credentials"].values()
                    if c["district_id"] == did and c["status"] == "active"
                    and c["issue_minute"] <= minute]
        covering.sort(key=lambda c: c["cred_id"])
        if paper is None:
            paper = {"paper_id": _req(payload, "paper_id"), "district_id": did,
                     "receipt_minute": minute, "status": "rejected",
                     "first_accepted": None, "attempts": []}
            case["papers"][pid] = paper
        if covering:
            paper["status"] = "rejected"
            paper["attempts"].append({"at_minute": self.state["now"], "result": "rejected",
                                      "reason": "covered_by_stop",
                                      "credential_id": covering[0]["cred_id"]})
            return 409, {"error": "collection_stopped",
                         "message": "district %s was not collecting at minute %d" % (did, minute),
                         "district_id": did, "minute": minute,
                         "credential_id": covering[0]["cred_id"]}
        paper["status"] = "accepted"
        if paper["first_accepted"] is None:
            paper["first_accepted"] = {"at_minute": self.state["now"], "op_id": op_id}
        paper["attempts"].append({"at_minute": self.state["now"], "result": "accepted"})
        return 201, {"paper": paper, "duplicate": False}

    def paper_detail(self, cid, pid):
        case = self._case(cid)
        paper = case["papers"].get(str(pid))
        if paper is None:
            raise DomainError(404, "no_such_paper", "paper %r was never registered" % pid)
        return 200, paper

    def list_papers(self, cid):
        case = self._case(cid)
        return 200, {"case_id": cid,
                     "papers": [case["papers"][k] for k in sorted(case["papers"])]}
