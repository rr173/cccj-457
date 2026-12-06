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
import itertools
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
# hearings, confirmed seats and linked reschedule invitations
# ---------------------------------------------------------------------------
#
# A hearing session has an integer [start_minute, end_minute) interval and a
# seat capacity.  A seat is the confirmed binding of one accepted paper to one
# representative (representative ids are universal across cases) and one
# session.  A reschedule invitation groups several seats and offers one or
# more whole-group *plans*; every plan assigns every listed seat to a target
# session of the same case (a seat may be assigned back to its original
# session).
#
# While an invitation is pending its seats still occupy their original
# sessions, but every one of its outcomes ("keep original" or choosing any
# single plan) is a promise that must be honoured together with all other
# pending invitations.  At issuance the service therefore proves the universal
# guarantee: for *every* independent combination of outcomes of all pending
# invitations, no session is over capacity and no representative has two
# overlapping sessions.  Capacity is a per-session count, so its worst case is
# the sum of the per-invitation maxima; representative time conflicts are
# pairwise interval clashes and are checked by enumerating the (tiny) outcome
# combinations.

REJECT_CHOICE = "reject"
PENDING = "pending"
FULFILLED = "fulfilled"
VOIDED = "voided"


def intervals_overlap(a_start, a_end, b_start, b_end):
    """Half-open minute intervals: touching at an endpoint is back-to-back OK."""
    return a_start < b_end and b_start < a_end


def _session_index(state):
    """(case_id, session_id) -> session record, across every case."""
    idx = {}
    for cid, case in state["cases"].items():
        for sid, sess in case.get("sessions", {}).items():
            idx[(cid, str(sid))] = sess
    return idx


def _seat_index(state, extra_seats=()):
    """(case_id, seat_id) -> seat record, across every case."""
    idx = {}
    for cid, case in state["cases"].items():
        for seat in case.get("seats", {}).values():
            idx[(cid, seat["seat_id"])] = seat
    for seat in extra_seats:
        idx[(seat["case_id"], seat["seat_id"])] = seat
    return idx


def _pending_list(state, extra_invitations=()):
    """All pending invitations as ``(case_id, invitation)`` pairs."""
    out = []
    for cid, case in state["cases"].items():
        for inv in case.get("invitations", {}).values():
            if inv.get("status") == PENDING:
                out.append((cid, inv))
    for inv in extra_invitations:
        if inv.get("status") == PENDING:
            out.append((inv["case_id"], inv))
    return out


def _inv_outcomes(cid, inv, seat_index):
    """Outcomes of one invitation: ``(outcome_id, {(cid, seat_id): sid})``.

    The implicit first outcome is "keep every original seat"; the rest are the
    offered whole-group plans.
    """
    keep = {}
    for seat_id in inv["seat_ids"]:
        seat = seat_index[(cid, seat_id)]
        keep[(cid, seat_id)] = str(seat["session_id"])
    outcomes = [("keep", keep)]
    for plan in inv["plans"]:
        assign = {}
        for seat_id in inv["seat_ids"]:
            assign[(cid, seat_id)] = str(plan["assignments"][seat_id])
        outcomes.append((str(plan["plan_id"]), assign))
    return outcomes


def evaluate_guarantee(state, extra_invitations=(), extra_seats=()):
    """Check the universal capacity / representative-time guarantee.

    Returns ``{"capacity_conflicts": [...], "representative_conflicts": [...],
    "worst_capacity": {(cid, sid): worst_count}}``.  The check is global across
    cases because representative ids are universal.
    """
    sessions = _session_index(state)
    seat_index = _seat_index(state, extra_seats)
    pending = _pending_list(state, extra_invitations)

    invited_seat = {}          # (cid, seat_id) -> (cid, inv)
    for cid, inv in pending:
        for seat_id in inv["seat_ids"]:
            invited_seat[(cid, seat_id)] = (cid, inv)

    # -- capacity: fixed seats + per-invitation worst usage per session ------
    worst = {(cid, sid): 0 for (cid, sid) in sessions}
    for (cid, seat_id), seat in seat_index.items():
        if (cid, seat_id) in invited_seat:
            continue
        key = (cid, str(seat["session_id"]))
        worst[key] = worst.get(key, 0) + 1

    for cid, inv in pending:
        per_session_max = {}
        for _oid, assign in _inv_outcomes(cid, inv, seat_index):
            usage = {}
            for (scid, _seat), sid in assign.items():
                key = (scid, sid)
                usage[key] = usage.get(key, 0) + 1
            for key, n in usage.items():
                if n > per_session_max.get(key, 0):
                    per_session_max[key] = n
        for key, n in per_session_max.items():
            worst[key] = worst.get(key, 0) + n

    capacity_conflicts = []
    for key, n in sorted(worst.items(), key=lambda k: (k[0][0], k[0][1])):
        sess = sessions.get(key)
        cap = sess["capacity"] if sess else None
        if cap is not None and n > cap:
            capacity_conflicts.append({
                "type": "capacity",
                "case_id": key[0],
                "session_id": key[1],
                "capacity": cap,
                "worst_usage": n,
            })

    # -- representative time: no outcome combination may clash ---------------
    # rep -> list of (seat, inv_or_None); seats of a pending invitation share
    # its outcome choice and are therefore coupled.
    rep_variables = {}
    for (cid, seat_id), seat in seat_index.items():
        rep_variables.setdefault(str(seat["representative_id"]), []).append(
            (cid, seat, invited_seat.get((cid, seat_id), (None, None))[1]))

    representative_conflicts = []
    for rep in sorted(rep_variables):
        variables = rep_variables[rep]
        inv_order = []
        inv_seen = set()
        for _cid, _seat, inv in variables:
            if inv is not None and inv["invitation_id"] not in inv_seen:
                inv_seen.add(inv["invitation_id"])
                inv_order.append(inv)
        domains = []
        inv_cid = {}
        for inv in inv_order:
            cid = inv["case_id"]
            inv_cid[inv["invitation_id"]] = cid
            domains.append(_inv_outcomes(cid, inv, seat_index))

        found = None
        for combo in itertools.product(*domains) if domains else [()]:
            chosen = {inv["invitation_id"]: out
                      for inv, out in zip(inv_order, combo)}
            intervals = []
            for cid, seat, inv in variables:
                if inv is None:
                    sid = str(seat["session_id"])
                    outcome_id, inv_id = "confirmed", None
                else:
                    outcome_id, assign = chosen[inv["invitation_id"]]
                    sid = assign[(cid, seat["seat_id"])]
                    inv_id = inv["invitation_id"]
                sess = sessions.get((cid, sid))
                if sess is None:
                    # validation at write time prevents this; keep the engine
                    # total instead of raising inside a query.
                    continue
                intervals.append({
                    "seat_id": seat["seat_id"], "case_id": cid,
                    "representative_id": rep, "session_id": sid,
                    "start_minute": sess["start_minute"],
                    "end_minute": sess["end_minute"],
                    "outcome": outcome_id, "invitation_id": inv_id,
                })
            clash = None
            for i in range(len(intervals)):
                for j in range(i + 1, len(intervals)):
                    a, b = intervals[i], intervals[j]
                    if intervals_overlap(a["start_minute"], a["end_minute"],
                                         b["start_minute"], b["end_minute"]):
                        clash = {"representative_id": rep,
                                 "clashing_seats": [a, b]}
                        break
                if clash:
                    break
            if clash is not None:
                found = clash
                break
        if found is not None:
            representative_conflicts.append(found)

    return {"capacity_conflicts": capacity_conflicts,
            "representative_conflicts": representative_conflicts,
            "worst_capacity": {("%s\x1f%s" % k): n for k, n in worst.items()}}


def concrete_swap_conflicts(state, case_id, invitation, plan):
    """Check the concrete state after applying one consensus plan.

    Every other pending invitation stays at its current (keep-original)
    assignment.  Returns ``(capacity_conflicts, representative_conflicts)``.
    """
    overrides = {}
    for seat_id in invitation["seat_ids"]:
        overrides[(case_id, seat_id)] = str(plan["assignments"][seat_id])
    sessions = _session_index(state)
    seat_index = _seat_index(state)
    capacity_usage = {}
    rep_intervals = {}
    for (cid, seat_id), seat in seat_index.items():
        sid = overrides.get((cid, seat_id), str(seat["session_id"]))
        if cid == case_id:
            capacity_usage[(cid, sid)] = capacity_usage.get((cid, sid), 0) + 1
        sess = sessions.get((cid, sid))
        if sess is not None:
            rep_intervals.setdefault(str(seat["representative_id"]), []).append(
                {"seat_id": seat_id, "case_id": cid, "session_id": sid,
                 "start_minute": sess["start_minute"], "end_minute": sess["end_minute"]})
    cap_conflicts = []
    for key, n in sorted(capacity_usage.items()):
        sess = sessions.get(key)
        if sess is not None and n > sess["capacity"]:
            cap_conflicts.append({"type": "capacity", "case_id": key[0],
                                 "session_id": key[1], "capacity": sess["capacity"],
                                 "worst_usage": n})
    rep_conflicts = []
    for rep in sorted(rep_intervals):
        ivs = rep_intervals[rep]
        for i in range(len(ivs)):
            for j in range(i + 1, len(ivs)):
                a, b = ivs[i], ivs[j]
                if intervals_overlap(a["start_minute"], a["end_minute"],
                                     b["start_minute"], b["end_minute"]):
                    rep_conflicts.append({"type": "representative_time",
                                          "representative_id": rep,
                                          "clashing_seats": [a, b]})
                    break
            if rep_conflicts and rep_conflicts[-1]["representative_id"] == rep:
                break
    return cap_conflicts, rep_conflicts


# ---------------------------------------------------------------------------
# motion votes with per-motion delegation chains
# ---------------------------------------------------------------------------
#
# A motion is opened against one hearing session and freezes that session's
# confirmed seats as its roster.  Every roster seat holds exactly one voting
# right, whose principal is the representative registered on the seat at
# opening.  For one motion each representative may designate at most one other
# representative *in the same frozen roster* as their successor ("后手"); the
# right of a seat (including rights delegated to its principal) flows along
# the chain and the chain tail is the representative who actually casts the
# ballots for the seat.  A delegation edge is an incarnation identified by a
# unique edge id: when the edge is changed or withdrawn, every still-valid
# ballot whose recorded authorisation route used that incarnation is killed
# immediately -- even if the same person remains the tail under the new
# route.  When a former tail forwards the rights it held by adding its own
# outgoing edge, the ballots it cast are killed too.  Invalidated and
# replaced ballots are kept for audit; a restored route never revives an old
# ballot, a fresh submission is required.

MOTION_OPEN = "open"
MOTION_SEALED = "sealed"

VOTE_YES = "yes"
VOTE_NO = "no"
VOTE_ABSTAIN = "abstain"
VOTE_CHOICES = (VOTE_YES, VOTE_NO, VOTE_ABSTAIN)
VOTE_CHOICE_ZH = {VOTE_YES: "赞成", VOTE_NO: "反对", VOTE_ABSTAIN: "弃权"}

_VOTE_ALIASES = {
    "yes": VOTE_YES, "y": VOTE_YES, "true": VOTE_YES, "1": VOTE_YES,
    "approve": VOTE_YES, "approved": VOTE_YES, "approval": VOTE_YES,
    "for": VOTE_YES, "in_favor": VOTE_YES, "favour": VOTE_YES, "favor": VOTE_YES,
    "赞成": VOTE_YES, "赞同": VOTE_YES, "同意": VOTE_YES, "支持": VOTE_YES, "赞": VOTE_YES,
    "no": VOTE_NO, "n": VOTE_NO, "false": VOTE_NO, "0": VOTE_NO,
    "against": VOTE_NO, "oppose": VOTE_NO, "opposed": VOTE_NO, "opposition": VOTE_NO,
    "反对": VOTE_NO, "不同意": VOTE_NO, "不赞成": VOTE_NO, "否": VOTE_NO,
    "abstain": VOTE_ABSTAIN, "abstained": VOTE_ABSTAIN, "abstention": VOTE_ABSTAIN,
    "skip": VOTE_ABSTAIN, "skipped": VOTE_ABSTAIN,
    "弃权": VOTE_ABSTAIN, "弃": VOTE_ABSTAIN,
}

BALLOT_VALID = "valid"
BALLOT_INVALID = "invalid"
BALLOT_REPLACED = "replaced"


def normalize_vote_choice(value):
    """Accept canonical codes and common Chinese/English labels."""
    if not isinstance(value, str):
        raise DomainError(400, "bad_vote_choice",
                          "vote choice must be one of %s" % (VOTE_CHOICES,),
                          {"valid_choices": list(VOTE_CHOICES)})
    key = value.strip().lower()
    choice = _VOTE_ALIASES.get(key) or _VOTE_ALIASES.get(value.strip())
    if choice is None:
        raise DomainError(400, "bad_vote_choice",
                          "vote choice %r must be yes/no/abstain (赞成/反对/弃权)" % value,
                          {"valid_choices": list(VOTE_CHOICES)})
    return choice


def motion_chain(motion, rep):
    """Current delegation chain starting at ``rep``.

    Returns ``(route, edge_ids, tail)``: ``route[i]`` is the source of the
    edge whose incarnation id is ``edge_ids[i]`` (``route[i] -> route[i+1]``),
    and ``tail`` is the terminal representative who holds the right now.
    Cycle-forming writes are rejected, so the walk terminates; the seen-set
    keeps this helper total even against unexpected persisted state.
    """
    route = [str(rep)]
    edge_ids = []
    seen = {str(rep)}
    cur = str(rep)
    while True:
        edge = motion.get("delegations", {}).get(cur)
        if edge is None:
            return route, edge_ids, cur
        nxt = str(edge["to_representative_id"])
        edge_ids.append(str(edge["edge_id"]))
        route.append(nxt)
        if nxt in seen:
            return route, edge_ids, nxt
        seen.add(nxt)
        cur = nxt


def delegation_cycle_path(motion, from_rep, to_rep):
    """Cycle path if committing ``from_rep -> to_rep`` would create one.

    The check is evaluated on the *tentative* graph: the old outgoing edge of
    ``from_rep`` is replaced by the new one, so a cycle exists exactly when
    the forward chain starting at ``to_rep`` reaches ``from_rep`` (a
    self-delegation is the length-one case).  Returns the path as a list of
    representative ids (starting and ending with ``from_rep``) or ``None``.
    """
    fr, tr = str(from_rep), str(to_rep)
    path = [fr, tr]
    if fr == tr:
        return path
    cur = tr
    seen = {fr, tr}
    while True:
        edge = motion.get("delegations", {}).get(cur)
        if edge is None:
            return None
        nxt = str(edge["to_representative_id"])
        path.append(nxt)
        if nxt == fr:
            return path
        if nxt in seen:                      # pre-existing loop guard (invariant)
            return path
        seen.add(nxt)
        cur = nxt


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
    def __init__(self, path=None, gazette_url=None):
        self.path = path
        self.gazette_url = gazette_url
        self.state = {"now": 0, "cases": {}, "ops": {}}
        if path:
            self._load()
        # Decision publication workflow against the independent gazette
        # process.  Imported lazily so the publication module's dependency on
        # this module's DomainError never creates an import cycle.
        from publication import PublicationManager
        self.pub = PublicationManager(self, gazette_url=gazette_url)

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
        voided = self._settle_due_invitations()
        return 200, {"now": minute, "voided_invitations": voided}

    # -- reschedule settlement ---------------------------------------------

    def _settle_due_invitations(self):
        """Void every pending invitation whose reply deadline has arrived."""
        now = self.state["now"]
        voided = []
        for case in self.state["cases"].values():
            for inv in case.get("invitations", {}).values():
                if inv.get("status") == PENDING and inv["deadline"] <= now:
                    self._void_invitation(
                        inv, "deadline_reached",
                        {"deadline": inv["deadline"], "at_minute": now})
                    voided.append({"case_id": case["case_id"],
                                   "invitation_id": inv["invitation_id"],
                                   "void_reason": "deadline_reached"})
        return voided

    def _void_invitation(self, inv, reason, detail):
        inv["status"] = VOIDED
        inv["void_reason"] = reason
        inv["voided_at_minute"] = self.state["now"]
        inv["void_detail"] = detail
        return inv

    def _void_invitations_for_district(self, case, did, detail):
        """Void all pending invitations containing a seat of ``did``."""
        voided = []
        for inv in case.get("invitations", {}).values():
            if inv.get("status") != PENDING:
                continue
            if any(snap["district_id"] == did for snap in inv["seats"].values()):
                self._void_invitation(inv, "district_reopened",
                                      dict(detail, district_id=did))
                voided.append(inv["invitation_id"])
        return voided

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
        # 案卷查询同时显示每份刊发草稿的办理状态（备稿/待核实/已收录/已撤回/前刊不符）。
        from publication import PublicationManager
        out["publication_drafts"] = [
            PublicationManager.summary(d)
            for d in c.get("publication_drafts", {}).values()]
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
            "sessions": {},
            "session_seq": 0,
            "seats": {},
            "seat_seq": 0,
            "invitations": {},
            "inv_seq": 0,
            "motions": {},
            "motion_seq": 0,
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
        voided_invitations = self._void_for_invalidated_credentials(case, invalidated)
        return 201, {"case_id": cid, "group_id": gid,
                     "evidence_version": case["evidence_version"],
                     "invalidated_credentials": invalidated,
                     "voided_invitations": voided_invitations}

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
        voided_invitations = self._void_for_invalidated_credentials(case, invalidated)
        return 200, {"case_id": cid, "group_id": gid, "action": action,
                     "evidence_version": case["evidence_version"],
                     "invalidated_credentials": invalidated,
                     "voided_invitations": voided_invitations}

    def _void_for_invalidated_credentials(self, case, invalidated_cred_ids):
        """Evidence change reopening a district kills its pending invitations."""
        voided = []
        for cred_id in invalidated_cred_ids:
            cred = case["credentials"].get(cred_id)
            if cred is None:
                continue
            voided.extend(self._void_invitations_for_district(
                case, cred["district_id"],
                {"reason": "evidence_changed", "credential_id": cred_id,
                 "evidence_version": case["evidence_version"]}))
        return sorted(set(voided))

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

    # -- hearing sessions --------------------------------------------------

    def register_session(self, cid, payload):
        case = self._case(cid)
        sid = _req_id(payload, "session_id")
        if sid in case["sessions"]:
            raise DomainError(409, "session_exists",
                              "hearing session %r already exists" % sid)
        start = _req_int(payload, "start_minute")
        end = _req_int(payload, "end_minute")
        capacity = _req_int(payload, "capacity")
        if start >= end:
            raise DomainError(400, "bad_session_interval",
                              "session %r needs start_minute < end_minute "
                              "(got %d..%d)" % (sid, start, end))
        if capacity < 1:
            raise DomainError(400, "bad_capacity",
                              "session %r capacity must be a positive integer" % sid)
        sess = {"session_id": sid, "start_minute": start, "end_minute": end,
                "capacity": capacity, "created_at_minute": self.state["now"]}
        case["sessions"][sid] = sess
        return 201, {"session": self._session_view(case, sid)}

    def list_sessions(self, cid):
        case = self._case(cid)
        self._settle_due_invitations()
        sids = sorted(case["sessions"], key=lambda s: (
            case["sessions"][s]["start_minute"], s))
        return 200, {"case_id": cid,
                     "sessions": [self._session_view(case, sid) for sid in sids]}

    def session_detail(self, cid, sid):
        case = self._case(cid)
        self._settle_due_invitations()
        if sid not in case["sessions"]:
            raise DomainError(404, "no_such_session",
                              "hearing session %r does not exist" % sid)
        return 200, self._session_view(case, sid, with_seats=True)

    def _session_view(self, case, sid, with_seats=False):
        sess = dict(case["sessions"][sid])
        seats_here = [dict(seat) for seat in case["seats"].values()
                      if seat["session_id"] == sid]
        seats_here.sort(key=lambda s: s["seat_id"])
        sess["confirmed_count"] = len(seats_here)
        sess["available_confirmed"] = sess["capacity"] - len(seats_here)
        guarantee = evaluate_guarantee(self.state)
        worst = guarantee["worst_capacity"].get("%s\x1f%s" % (case["case_id"], sid),
                                               len(seats_here))
        sess["worst_case_count"] = worst
        sess["available_under_promises"] = sess["capacity"] - worst
        pending_here = []
        for inv in case["invitations"].values():
            if inv["status"] != PENDING:
                continue
            max_use = 0
            for oid, assign in _inv_outcomes(case["case_id"], inv,
                                             _seat_index(self.state)):
                use = sum(1 for (_c, _s), target in assign.items()
                          if _c == case["case_id"] and target == sid)
                max_use = max(max_use, use)
            if max_use:
                pending_here.append({"invitation_id": inv["invitation_id"],
                                     "deadline": inv["deadline"],
                                     "worst_usage": max_use})
        sess["pending_promises"] = sorted(pending_here,
                                          key=lambda p: p["invitation_id"])
        if with_seats:
            sess["seats"] = [self._seat_view(case, s) for s in seats_here]
        return sess

    # -- confirmed seats (representative + paper binding) -------------------

    def register_seat(self, cid, payload):
        self._settle_due_invitations()
        case = self._case(cid)
        sid = _req_id(payload, "session_id")
        sess = case["sessions"].get(sid)
        if sess is None:
            raise DomainError(404, "no_such_session",
                              "hearing session %r does not exist" % sid)
        pid = _req_id(payload, "paper_id")
        paper = case["papers"].get(pid)
        if paper is None:
            raise DomainError(404, "no_such_paper",
                              "paper %r was never registered" % pid)
        if paper["status"] != "accepted":
            raise DomainError(409, "paper_not_accepted",
                              "paper %r is %s; only accepted papers can hold a seat"
                              % (pid, paper["status"]))
        rep = _req_id(payload, "representative_id")
        if not rep:
            raise DomainError(400, "bad_representative",
                              "representative_id must be a non-empty string")
        raw_seat_id = payload.get("seat_id")
        if raw_seat_id is None or str(raw_seat_id) == "":
            # Tentative next id; the sequence counter advances only on commit.
            seat_id = "SEAT-%d" % (case["seat_seq"] + 1)
            generated = True
        else:
            seat_id = str(raw_seat_id)
            generated = False

        existing = case["seats"].get(seat_id)
        content = {"paper_id": pid, "representative_id": rep, "session_id": sid}
        if existing is not None:
            if (existing["paper_id"], existing["representative_id"],
                    existing["session_id"]) == (pid, rep, sid):
                return 200, {"seat": self._seat_view(case, existing),
                             "duplicate": True}
            raise DomainError(409, "seat_id_conflict",
                              "seat %r was already registered with different content"
                              % seat_id)
        for other in case["seats"].values():
            if other["paper_id"] == pid:
                raise DomainError(409, "paper_already_seated",
                                  "paper %r is already bound to seat %r"
                                  % (pid, other["seat_id"]),
                                  {"paper_id": pid,
                                   "existing_seat_id": other["seat_id"]})

        # Precondition 1: the paper's district is currently stopped.
        did = paper["district_id"]
        active = [c for c in case["credentials"].values()
                  if c["district_id"] == did and c["status"] == "active"]
        if not active:
            raise DomainError(409, "district_not_stopped",
                              "paper %r belongs to district %r, which is "
                              "collecting now; initial seats require an active "
                              "stop" % (pid, did),
                              {"paper_id": pid, "district_id": did})

        # Precondition 2: the session has not started yet.
        now = self.state["now"]
        if now >= sess["start_minute"]:
            raise DomainError(409, "session_started",
                              "session %r started at minute %d; current minute "
                              "is %d" % (sid, sess["start_minute"], now),
                              {"session_id": sid,
                               "start_minute": sess["start_minute"],
                               "current_minute": now})

        seat = {
            "seat_id": seat_id, "case_id": cid, "paper_id": pid,
            "district_id": did, "representative_id": rep,
            "session_id": sid, "original_session_id": sid,
            "created_at_minute": now,
            "history": [{"at_minute": now, "kind": "issued",
                         "from_session_id": None, "to_session_id": sid,
                         "invitation_id": None, "plan_id": None}],
        }
        guarantee = evaluate_guarantee(self.state, extra_seats=[seat])
        if guarantee["capacity_conflicts"] or guarantee["representative_conflicts"]:
            raise DomainError(409, "seat_commit_conflict",
                              "new seat %s cannot be honoured together with the "
                              "confirmed seats and pending reschedule promises"
                              % seat_id,
                              self._conflict_details(guarantee))
        if generated:
            case["seat_seq"] += 1
        case["seats"][seat_id] = seat
        return 201, {"seat": self._seat_view(case, seat),
                     "duplicate": False, "generated_seat_id": generated}

    def list_seats(self, cid):
        case = self._case(cid)
        self._settle_due_invitations()
        return 200, {"case_id": cid,
                     "seats": [self._seat_view(case, seat)
                               for seat in sorted(case["seats"].values(),
                                                  key=lambda s: s["seat_id"])]}

    def seat_detail(self, cid, seat_id):
        case = self._case(cid)
        self._settle_due_invitations()
        seat = case["seats"].get(str(seat_id))
        if seat is None:
            raise DomainError(404, "no_such_seat",
                              "seat %r does not exist" % seat_id)
        return 200, self._seat_view(case, seat)

    def _seat_view(self, case, seat):
        view = dict(seat)
        pending = next((inv["invitation_id"] for inv in case["invitations"].values()
                        if inv["status"] == PENDING
                        and seat["seat_id"] in inv["seat_ids"]), None)
        view["pending_invitation_id"] = pending
        sess = case["sessions"].get(seat["session_id"])
        if sess is not None:
            view["session_start_minute"] = sess["start_minute"]
            view["session_end_minute"] = sess["end_minute"]
            view["session_capacity"] = sess["capacity"]
        return view

    def representative_occupancy(self, rep_id):
        """Cross-case view of one universal representative's seats/promises."""
        rep_id = str(rep_id)
        seats = []
        for cid, case in self.state["cases"].items():
            for seat in case["seats"].values():
                if str(seat["representative_id"]) != rep_id:
                    continue
                view = self._seat_view(case, seat)
                seats.append(view)
        promises = []
        for cid, case in self.state["cases"].items():
            for inv in case["invitations"].values():
                if inv["status"] != PENDING:
                    continue
                if any(snap["representative_id"] == rep_id
                       for snap in inv["seats"].values()):
                    promises.append({"case_id": cid,
                                     "invitation_id": inv["invitation_id"],
                                     "deadline": inv["deadline"],
                                     "plans": inv["plans"]})
        return 200, {"representative_id": rep_id, "seats": seats,
                     "pending_promises": promises}

    # -- reschedule invitations --------------------------------------------

    def create_invitation(self, cid, payload):
        self._settle_due_invitations()
        case = self._case(cid)
        now = self.state["now"]

        iid_raw = payload.get("invitation_id")
        iid_generated = iid_raw is None or str(iid_raw) == ""
        if iid_generated:
            # Tentative next id; the sequence counter advances only on commit.
            iid = "INV-%d" % (case["inv_seq"] + 1)
        else:
            iid = str(iid_raw)
        if iid in case["invitations"]:
            raise DomainError(409, "invitation_exists",
                              "reschedule invitation %r already exists" % iid)

        raw_seats = _req(payload, "seat_ids")
        if not isinstance(raw_seats, list) or not raw_seats:
            raise DomainError(400, "bad_seat_ids",
                              "seat_ids must be a non-empty list")
        seat_ids = []
        for s in raw_seats:
            sid = str(s)
            if sid in seat_ids:
                raise DomainError(400, "duplicate_seat",
                                  "seat %r listed more than once" % sid)
            if sid not in case["seats"]:
                raise DomainError(404, "no_such_seat",
                                  "seat %r does not exist in case %r" % (sid, cid))
            seat_ids.append(sid)

        # A seat can belong to at most one pending invitation.
        for inv in case["invitations"].values():
            if inv["status"] != PENDING:
                continue
            overlap = [s for s in seat_ids if s in inv["seat_ids"]]
            if overlap:
                raise DomainError(409, "seat_already_invited",
                                  "seat(s) %s already belong to pending "
                                  "invitation %r" % (overlap, inv["invitation_id"]),
                                  {"invitation_id": inv["invitation_id"],
                                   "seat_ids": overlap})

        deadline = _req_int(payload, "deadline")
        if deadline <= now:
            raise DomainError(400, "bad_deadline",
                              "reply deadline %d must be after current minute %d"
                              % (deadline, now),
                              {"deadline": deadline, "current_minute": now})

        raw_plans = _req(payload, "plans")
        if not isinstance(raw_plans, list) or not raw_plans:
            raise DomainError(400, "bad_plans",
                              "plans must be a non-empty list of destination sets")
        plans = []
        plan_ids = set()
        involved_sessions = set()
        involved_districts = set()
        for pi, raw_plan in enumerate(raw_plans):
            if not isinstance(raw_plan, dict):
                raise DomainError(400, "bad_plan", "plan #%d must be an object" % pi)
            pid = _req_id(raw_plan, "plan_id")
            if pid == REJECT_CHOICE:
                raise DomainError(400, "bad_plan_id",
                                  "plan id %r is reserved" % REJECT_CHOICE)
            if pid in plan_ids:
                raise DomainError(400, "duplicate_plan",
                                  "plan_id %r appears twice" % pid)
            plan_ids.add(pid)
            assignments = _req(raw_plan, "assignments")
            if not isinstance(assignments, dict):
                raise DomainError(400, "bad_assignments",
                                  "plan %r assignments must be an object" % pid)
            norm = {}
            for seat_id in seat_ids:
                if seat_id not in assignments:
                    raise DomainError(400, "missing_assignment",
                                      "plan %r does not assign seat %r"
                                      % (pid, seat_id))
                target = str(assignments[seat_id])
                if target not in case["sessions"]:
                    raise DomainError(404, "no_such_session",
                                      "plan %r targets unknown session %r"
                                      % (pid, target))
                norm[seat_id] = target
                involved_sessions.add(target)
            extra = [s for s in assignments if str(s) not in seat_ids]
            if extra:
                raise DomainError(400, "extra_assignment",
                                  "plan %r assigns seats not in the invitation: %s"
                                  % (pid, extra))
            plans.append({"plan_id": pid, "assignments": norm})

        # Original sessions and the districts of every listed seat.
        seat_snapshots = {}
        for seat_id in seat_ids:
            seat = case["seats"][seat_id]
            involved_sessions.add(seat["session_id"])
            involved_districts.add(seat["district_id"])
            seat_snapshots[seat_id] = {
                "seat_id": seat_id,
                "representative_id": seat["representative_id"],
                "paper_id": seat["paper_id"],
                "district_id": seat["district_id"],
                "original_session_id": seat["session_id"],
            }

        # Deadline must strictly precede every involved session start.
        for sid in sorted(involved_sessions):
            start = case["sessions"][sid]["start_minute"]
            if deadline >= start:
                raise DomainError(400, "bad_deadline",
                                  "deadline %d must be earlier than session %r "
                                  "start %d" % (deadline, sid, start),
                                  {"deadline": deadline, "session_id": sid,
                                   "session_start_minute": start})

        # Every involved district must currently be stopped.
        not_stopped = []
        for did in sorted(involved_districts):
            active = [c for c in case["credentials"].values()
                      if c["district_id"] == did and c["status"] == "active"]
            if not active:
                not_stopped.append(did)
        if not_stopped:
            raise DomainError(409, "district_not_stopped",
                              "all involved districts must be stopped when the "
                              "invitation is issued; collecting: %s" % not_stopped,
                              {"districts": sorted(involved_districts),
                               "not_stopped_districts": not_stopped})

        inv = {
            "invitation_id": iid, "case_id": cid,
            "created_at_minute": now, "deadline": deadline,
            "seat_ids": seat_ids, "seats": seat_snapshots,
            "plans": plans,
            "answers": {}, "answer_log": [],
            "status": PENDING, "chosen_plan_id": None,
            "fulfilled_at_minute": None, "settlement": None,
            "void_reason": None, "voided_at_minute": None, "void_detail": None,
        }

        guarantee = evaluate_guarantee(self.state, extra_invitations=[inv])
        if guarantee["capacity_conflicts"] or guarantee["representative_conflicts"]:
            raise DomainError(409, "reschedule_conflict",
                              "invitation %r is not redeemable under every "
                              "combination of pending outcomes" % iid,
                              self._conflict_details(guarantee))
        if iid_generated:
            case["inv_seq"] += 1
        case["invitations"][iid] = inv
        return 201, {"invitation": inv}

    def answer_invitation(self, cid, iid, payload, op_id):
        self._settle_due_invitations()
        case = self._case(cid)
        inv = case["invitations"].get(str(iid))
        if inv is None:
            raise DomainError(404, "no_such_invitation",
                              "reschedule invitation %r does not exist" % iid)
        if inv["status"] != PENDING:
            raise DomainError(409, "invitation_closed",
                              "invitation %r is already %s"
                              % (iid, inv["status"]),
                              {"invitation": inv, "status": inv["status"]})
        rep = _req_id(payload, "representative_id")
        participants = {snap["representative_id"] for snap in inv["seats"].values()}
        if rep not in participants:
            raise DomainError(400, "representative_not_participant",
                              "representative %r has no seat in invitation %r"
                              % (rep, iid),
                              {"representative_id": rep,
                               "participants": sorted(participants)})
        choice = payload.get("choice", payload.get("plan_id"))
        if choice is None:
            raise DomainError(400, "missing_choice",
                              "answer must carry 'choice' (a plan_id or %r)"
                              % REJECT_CHOICE)
        choice = str(choice)
        now = self.state["now"]

        if choice == REJECT_CHOICE:
            self._record_answer(inv, rep, REJECT_CHOICE, now, op_id)
            self._void_invitation(inv, "representative_rejected",
                                  {"representative_id": rep, "at_minute": now})
            return 200, {"invitation": inv, "fulfilled": False, "voided": True,
                         "void_reason": "representative_rejected",
                         "rejecting_representative": rep}

        plan = next((p for p in inv["plans"] if p["plan_id"] == choice), None)
        if plan is None:
            raise DomainError(400, "bad_choice",
                              "choice %r is not one of the offered plans" % choice,
                              {"valid_choices": [p["plan_id"] for p in inv["plans"]]
                                                + [REJECT_CHOICE]})

        # Work out the answer map *after* this reply (a reply may be a change)
        # and detect unanimity before mutating anything.
        next_answers = dict(inv["answers"])
        next_answers[rep] = {"choice": choice, "at_minute": now, "op_id": op_id}
        answered = set(next_answers)
        choices = {a["choice"] for a in next_answers.values()}
        consensus_plan = None
        if answered == participants and len(choices) == 1:
            consensus_plan = next((p for p in inv["plans"]
                                   if p["plan_id"] == next(iter(choices))), None)
            if consensus_plan is None:
                # Only possible if a stored answer names a since-removed plan,
                # which the immutable invitation shape forbids.
                raise DomainError(409, "consensus_plan_missing",
                                  "unanimous choice no longer matches a plan")
            cap_conf, rep_conf = concrete_swap_conflicts(
                self.state, cid, inv, consensus_plan)
            if cap_conf or rep_conf:
                raise DomainError(409, "swap_conflict",
                                  "consensus plan %r cannot be committed"
                                  % consensus_plan["plan_id"],
                                  {"capacity_conflicts": cap_conf,
                                   "representative_conflicts": rep_conf})

        # Commit the reply (overwriting the representative's previous choice
        # and appending to the audit log), then settle the group if unanimous.
        self._record_answer(inv, rep, choice, now, op_id)

        if consensus_plan is not None:
            choice = consensus_plan["plan_id"]
            settlement = []
            for seat_id in inv["seat_ids"]:
                seat = case["seats"][seat_id]
                from_sid = seat["session_id"]
                to_sid = consensus_plan["assignments"][seat_id]
                seat["session_id"] = to_sid
                seat["history"].append({
                    "at_minute": now, "kind": "reschedule",
                    "from_session_id": from_sid, "to_session_id": to_sid,
                    "invitation_id": iid, "plan_id": choice})
                settlement.append({"seat_id": seat_id,
                                    "representative_id": seat["representative_id"],
                                    "paper_id": seat["paper_id"],
                                    "from_session_id": from_sid,
                                    "to_session_id": to_sid})
            inv["status"] = FULFILLED
            inv["chosen_plan_id"] = choice
            inv["fulfilled_at_minute"] = now
            inv["settlement"] = settlement
            return 200, {"invitation": inv, "fulfilled": True,
                         "voided": False, "plan_id": choice,
                         "settlement": settlement}

        missing = sorted(participants - answered)
        return 200, {"invitation": inv, "fulfilled": False, "voided": False,
                     "consensus": False, "answered_representatives": sorted(answered),
                     "missing_representatives": missing}

    @staticmethod
    def _record_answer(inv, rep, choice, now, op_id):
        inv["answers"][rep] = {"choice": choice, "at_minute": now, "op_id": op_id}
        inv["answer_log"].append({"representative_id": rep, "choice": choice,
                                  "at_minute": now, "op_id": op_id})

    def list_invitations(self, cid):
        case = self._case(cid)
        self._settle_due_invitations()
        return 200, {"case_id": cid,
                     "invitations": [case["invitations"][k]
                                     for k in sorted(case["invitations"])]}

    def invitation_detail(self, cid, iid):
        case = self._case(cid)
        self._settle_due_invitations()
        inv = case["invitations"].get(str(iid))
        if inv is None:
            raise DomainError(404, "no_such_invitation",
                              "reschedule invitation %r does not exist" % iid)
        return 200, inv

    @staticmethod
    def _conflict_details(guarantee):
        return {
            "capacity_conflicts": guarantee["capacity_conflicts"],
            "representative_conflicts": guarantee["representative_conflicts"],
            "conflicting_sessions": sorted({c["session_id"]
                                            for c in guarantee["capacity_conflicts"]}),
            "conflicting_representatives": sorted(
                {c["representative_id"]
                 for c in guarantee["representative_conflicts"]}),
        }

    # -- motion votes and delegation chains --------------------------------

    def _motion(self, cid, mid):
        case = self._case(cid)
        motion = case.get("motions", {}).get(str(mid))
        if motion is None:
            raise DomainError(404, "no_such_motion",
                              "motion %r does not exist in case %r" % (mid, cid))
        return case, motion

    def _motion_session(self, case, motion):
        sess = case.get("sessions", {}).get(motion["session_id"])
        if sess is None:
            raise DomainError(404, "no_such_session",
                              "hearing session %r does not exist" % motion["session_id"])
        return sess

    def _require_motion_writable(self, case, motion):
        """Gate delegation changes and votes: sealed or session ended."""
        if motion["status"] == MOTION_SEALED:
            raise DomainError(409, "motion_sealed",
                              "motion %r is sealed; its roster, ballots and result "
                              "are frozen" % motion["motion_id"],
                              {"motion_id": motion["motion_id"],
                               "sealed_at_minute": motion.get("sealed_at_minute")})
        sess = self._motion_session(case, motion)
        now = self.state["now"]
        if now >= sess["end_minute"]:
            raise DomainError(409, "session_ended",
                              "session %r ended at minute %d (current %d): delegation "
                              "changes and votes are no longer accepted; sealing is "
                              "still available"
                              % (sess["session_id"], sess["end_minute"], now),
                              {"session_id": sess["session_id"],
                               "end_minute": sess["end_minute"],
                               "current_minute": now})
        return sess

    # -- opening -----------------------------------------------------------

    def open_motion(self, cid, payload):
        self._settle_due_invitations()
        case = self._case(cid)
        now = self.state["now"]
        sid = _req_id(payload, "session_id")
        sess = case["sessions"].get(sid)
        if sess is None:
            raise DomainError(404, "no_such_session",
                              "hearing session %r does not exist" % sid)
        if now < sess["start_minute"]:
            raise DomainError(409, "session_not_started",
                              "session %r runs [%d, %d); the motion can only be opened "
                              "while the session is in progress (current minute %d)"
                              % (sid, sess["start_minute"], sess["end_minute"], now),
                              {"session_id": sid,
                               "start_minute": sess["start_minute"],
                               "end_minute": sess["end_minute"],
                               "current_minute": now})
        if now >= sess["end_minute"]:
            raise DomainError(409, "session_ended",
                              "session %r ended at minute %d; a new motion cannot be "
                              "opened (current minute %d)"
                              % (sid, sess["end_minute"], now),
                              {"session_id": sid,
                               "end_minute": sess["end_minute"],
                               "current_minute": now})

        mid_raw = payload.get("motion_id")
        generated = mid_raw is None or str(mid_raw) == ""
        if generated:
            mid = "MOTION-%d" % (case.get("motion_seq", 0) + 1)
        else:
            mid = str(mid_raw)
        motions = case.setdefault("motions", {})
        if mid in motions:
            raise DomainError(409, "motion_exists",
                              "motion %r already exists in case %r" % (mid, cid))

        text = payload.get("text", payload.get("body", payload.get("motion_text")))
        if not isinstance(text, str) or not text.strip():
            raise DomainError(400, "bad_motion_text",
                              "motion 'text' (正文) must be a non-empty string")
        quorum = _req_int(payload, "quorum")

        # Freeze the confirmed seats of this session exactly at opening.
        roster = [{"seat_id": str(seat["seat_id"]),
                   "representative_id": str(seat["representative_id"])}
                  for seat in case["seats"].values()
                  if str(seat["session_id"]) == sid]
        roster.sort(key=lambda r: r["seat_id"])
        if not roster:
            raise DomainError(409, "empty_roster",
                              "session %r has no confirmed seats; the motion roster "
                              "cannot be frozen" % sid,
                              {"session_id": sid})
        if quorum < 1 or quorum > len(roster):
            raise DomainError(400, "bad_quorum",
                              "quorum (法定参投席数) must be an integer in [1, %d]"
                              % len(roster),
                              {"quorum": quorum, "roster_size": len(roster)})

        title = payload.get("title")
        motion = {
            "motion_id": mid,
            "case_id": cid,
            "session_id": sid,
            "title": str(title) if title is not None else None,
            "text": text,
            "quorum": quorum,
            "opened_at_minute": now,
            "opened_seq": 1,
            "seq": 1,                                  # total in-motion event order
            "roster": roster,
            "roster_size": len(roster),
            "delegations": {},                         # rep -> current edge record
            "delegation_log": [],                      # every establish/change/withdraw
            "ballots": {},                             # ballot_id -> record (all states)
            "ballot_seq": 0,
            "batches": [],                             # submitted vote batches
            "seat_latest": {},                         # seat_id -> newest ballot_id
            "status": MOTION_OPEN,
            "sealed_at_minute": None,
            "sealed_seq": None,
            "seal_op_id": None,
            "seal": None,
        }
        motions[mid] = motion
        if generated:
            case["motion_seq"] = case.get("motion_seq", 0) + 1
        return 201, {"motion": self._motion_view(motion),
                     "generated_motion_id": generated}

    # -- queries -----------------------------------------------------------

    def list_motions(self, cid, session_id=None):
        case = self._case(cid)
        motions = list(case.get("motions", {}).values())
        if session_id is not None:
            motions = [m for m in motions if m["session_id"] == str(session_id)]
        motions.sort(key=lambda m: (m["opened_seq"], m["motion_id"]))
        return 200, {"case_id": cid,
                     "motions": [self._motion_summary(m) for m in motions]}

    def motion_detail(self, cid, mid):
        _case, motion = self._motion(cid, mid)
        return 200, self._motion_view(motion)

    def motion_seal_detail(self, cid, mid):
        _case, motion = self._motion(cid, mid)
        if motion["seal"] is None:
            raise DomainError(404, "seal_not_found",
                              "motion %r has not been sealed yet" % mid)
        return 200, motion["seal"]

    def motion_result(self, cid, mid):
        _case, motion = self._motion(cid, mid)
        result = motion["seal"]["result"] if motion["seal"] is not None \
            else self._motion_tally(motion)
        return 200, {"motion_id": mid,
                     "status": motion["status"],
                     "sealed": motion["status"] == MOTION_SEALED,
                     "sealed_at_minute": motion.get("sealed_at_minute"),
                     "result": result}

    @staticmethod
    def _motion_tally(motion):
        """Count at most one effective ballot per roster seat."""
        counts = {VOTE_YES: 0, VOTE_NO: 0, VOTE_ABSTAIN: 0}
        seats = []
        participating = 0
        for rs in motion["roster"]:
            seat_id = rs["seat_id"]
            rep = rs["representative_id"]
            bid = motion["seat_latest"].get(seat_id)
            ballot = motion["ballots"].get(bid) if bid is not None else None
            if ballot is not None and ballot.get("state") == BALLOT_VALID:
                choice = ballot["choice"]
                counts[choice] += 1
                participating += 1
                seats.append({
                    "seat_id": seat_id,
                    "representative_id": rep,
                    "counted": True,
                    "choice": choice,
                    "choice_zh": VOTE_CHOICE_ZH[choice],
                    "ballot_id": ballot["ballot_id"],
                    "voter_representative_id": ballot["voter_representative_id"],
                })
            else:
                reason = "no_ballot" if ballot is None else ballot.get("state")
                seats.append({
                    "seat_id": seat_id,
                    "representative_id": rep,
                    "counted": False,
                    "choice": None,
                    "choice_zh": None,
                    "ballot_id": bid,
                    "voter_representative_id":
                        (ballot or {}).get("voter_representative_id"),
                    "excluded_reason": reason,
                    "invalid_reason": (ballot or {}).get("invalid_reason"),
                })
        quorum = motion["quorum"]
        roster_size = motion["roster_size"]
        quorum_reached = participating >= quorum
        passed = quorum_reached and counts[VOTE_YES] > counts[VOTE_NO]
        return {
            "roster_size": roster_size,
            "quorum": quorum,
            "participating": participating,
            "yes": counts[VOTE_YES],
            "no": counts[VOTE_NO],
            "abstain": counts[VOTE_ABSTAIN],
            "not_participating": roster_size - participating,
            "quorum_gap": max(0, quorum - participating),
            "quorum_reached": quorum_reached,
            "yes_greater_than_no": counts[VOTE_YES] > counts[VOTE_NO],
            "passed": passed,
            "rule": "每席至多计一票；弃权计入参投；参投席数达到法定参投席数且赞成多于反对时通过",
            "seats": seats,
        }

    @staticmethod
    def _ballot_view(ballot):
        view = dict(ballot)
        view["choice_zh"] = VOTE_CHOICE_ZH.get(ballot.get("choice"))
        return view

    def _motion_view(self, motion):
        case = self.state["cases"].get(motion["case_id"], {})
        sess = case.get("sessions", {}).get(motion["session_id"])
        now = self.state["now"]
        delegations = [dict(edge) for edge in
                       sorted(motion["delegations"].values(),
                              key=lambda e: e["from_representative_id"])]
        seat_authority = []
        for rs in motion["roster"]:
            route, edge_ids, tail = motion_chain(motion, rs["representative_id"])
            bid = motion["seat_latest"].get(rs["seat_id"])
            ballot = motion["ballots"].get(bid) if bid is not None else None
            seat_authority.append({
                "seat_id": rs["seat_id"],
                "principal_representative_id": rs["representative_id"],
                "delegation_route": route,
                "authorization_edges": edge_ids,
                "current_tail_representative_id": tail,
                "latest_ballot_id": bid,
                "latest_ballot": self._ballot_view(ballot) if ballot else None,
            })
        ballots = [self._ballot_view(motion["ballots"][bid])
                   for bid in sorted(motion["ballots"],
                                     key=lambda b: (motion["ballots"][b]["cast_seq"], b))]
        tally = self._motion_tally(motion)
        return {
            "motion_id": motion["motion_id"],
            "case_id": motion["case_id"],
            "session_id": motion["session_id"],
            "title": motion.get("title"),
            "text": motion["text"],
            "quorum": motion["quorum"],
            "roster_size": motion["roster_size"],
            "status": motion["status"],
            "opened_at_minute": motion["opened_at_minute"],
            "opened_seq": motion["opened_seq"],
            "sealed_at_minute": motion.get("sealed_at_minute"),
            "sealed_seq": motion.get("sealed_seq"),
            "current_minute": now,
            "session_start_minute": sess["start_minute"] if sess else None,
            "session_end_minute": sess["end_minute"] if sess else None,
            "voting_open": (motion["status"] == MOTION_OPEN and sess is not None
                            and now < sess["end_minute"]),
            "roster": [dict(r) for r in motion["roster"]],
            "seat_latest": dict(motion["seat_latest"]),
            "delegations": delegations,
            "delegation_log": [dict(e) for e in motion["delegation_log"]],
            "seat_authority": seat_authority,
            "ballots": ballots,
            "batches": [dict(b) for b in motion["batches"]],
            "tally": tally,
            "seal": motion["seal"],
        }

    @staticmethod
    def _motion_summary(motion):
        t = Service._motion_tally(motion)
        return {
            "motion_id": motion["motion_id"],
            "case_id": motion["case_id"],
            "session_id": motion["session_id"],
            "title": motion.get("title"),
            "text": motion["text"],
            "quorum": motion["quorum"],
            "roster_size": motion["roster_size"],
            "status": motion["status"],
            "opened_at_minute": motion["opened_at_minute"],
            "sealed_at_minute": motion.get("sealed_at_minute"),
            "tally": {k: t[k] for k in ("participating", "yes", "no", "abstain",
                                       "not_participating", "quorum_gap",
                                       "quorum_reached", "yes_greater_than_no",
                                       "passed")},
        }

    # -- delegations --------------------------------------------------------

    def _roster_reps(self, motion):
        return {r["representative_id"] for r in motion["roster"]}

    def update_delegation(self, cid, mid, payload, op_id):
        """Establish or change one representative's successor (upsert).

        A null/empty ``to_representative_id`` or ``action:"withdraw"`` performs
        a withdrawal instead.
        """
        case, motion = self._motion(cid, mid)
        self._require_motion_writable(case, motion)
        rep = _req_id(payload, "representative_id")
        roster_reps = self._roster_reps(motion)
        if rep not in roster_reps:
            raise DomainError(400, "representative_not_in_roster",
                              "representative %r is not a principal on the frozen "
                              "roster of motion %r" % (rep, mid),
                              {"representative_id": rep,
                               "roster_representatives": sorted(roster_reps)})
        action = str(payload.get("action", "set")).strip().lower()
        target_raw = payload.get("to_representative_id")
        if action == "withdraw" or target_raw is None or \
                (isinstance(target_raw, str) and target_raw.strip() == ""):
            return self._commit_withdraw(motion, rep, self.state["now"], op_id)

        target = str(target_raw)
        if target not in roster_reps:
            raise DomainError(400, "delegate_not_in_roster",
                              "successor %r must be another representative in the "
                              "same frozen roster" % target,
                              {"to_representative_id": target,
                               "roster_representatives": sorted(roster_reps)})
        if target == rep:
            raise DomainError(400, "self_delegation",
                              "a representative must designate a *different* roster "
                              "representative; %r cannot be their own successor" % rep)
        cycle = delegation_cycle_path(motion, rep, target)
        if cycle is not None:
            raise DomainError(409, "delegation_cycle",
                              "the delegation change would form a cycle (%s); the "
                              "whole request is rejected and nothing is written"
                              % " -> ".join(cycle),
                              {"from_representative_id": rep,
                               "to_representative_id": target,
                               "cycle_path": cycle})

        old = motion["delegations"].get(rep)
        if old is not None and old["to_representative_id"] == target:
            return 200, {"motion_id": mid, "action": "unchanged", "changed": False,
                         "delegation": dict(old),
                         "invalidated_ballot_ids": [],
                         "tally": self._motion_tally(motion)}

        now = self.state["now"]
        motion["seq"] += 1
        seq = motion["seq"]
        edge_id = "E-%d" % seq
        entry = {
            "seq": seq, "at_minute": now, "op_id": op_id,
            "action": "establish" if old is None else "change",
            "from_representative_id": rep,
            "old_to_representative_id":
                old["to_representative_id"] if old is not None else None,
            "old_edge_id": old["edge_id"] if old is not None else None,
            "to_representative_id": target,
            "edge_id": edge_id,
        }
        edge = {"from_representative_id": rep, "to_representative_id": target,
                "edge_id": edge_id, "set_seq": seq, "at_minute": now, "op_id": op_id}
        motion["delegations"][rep] = edge
        motion["delegation_log"].append(entry)
        invalidated = self._invalidate_ballots(motion, entry)
        return 200, {"motion_id": mid, "action": entry["action"], "changed": True,
                     "delegation": dict(edge), "change": entry,
                     "invalidated_ballot_ids": invalidated,
                     "tally": self._motion_tally(motion)}

    def withdraw_delegation(self, cid, mid, payload, op_id):
        case, motion = self._motion(cid, mid)
        self._require_motion_writable(case, motion)
        rep = _req_id(payload, "representative_id")
        roster_reps = self._roster_reps(motion)
        if rep not in roster_reps:
            raise DomainError(400, "representative_not_in_roster",
                              "representative %r is not a principal on the frozen "
                              "roster of motion %r" % (rep, mid),
                              {"representative_id": rep,
                               "roster_representatives": sorted(roster_reps)})
        return self._commit_withdraw(motion, rep, self.state["now"], op_id)

    def _commit_withdraw(self, motion, rep, now, op_id):
        mid = motion["motion_id"]
        old = motion["delegations"].get(rep)
        if old is None:
            raise DomainError(409, "delegation_not_found",
                              "representative %r has no active delegation for "
                              "motion %r" % (rep, mid),
                              {"motion_id": mid, "representative_id": rep})
        motion["seq"] += 1
        seq = motion["seq"]
        entry = {
            "seq": seq, "at_minute": now, "op_id": op_id, "action": "withdraw",
            "from_representative_id": rep,
            "old_to_representative_id": old["to_representative_id"],
            "old_edge_id": old["edge_id"],
            "to_representative_id": None, "edge_id": None,
        }
        del motion["delegations"][rep]
        motion["delegation_log"].append(entry)
        invalidated = self._invalidate_ballots(motion, entry)
        return 200, {"motion_id": mid, "action": "withdraw", "changed": True,
                     "withdrawn_delegation": dict(old), "change": entry,
                     "invalidated_ballot_ids": invalidated,
                     "tally": self._motion_tally(motion)}

    def _invalidate_ballots(self, motion, change):
        """Kill valid ballots whose cast authorisation no longer holds.

        The exact recorded route/edge-incarnation sequence is compared with the
        chain graph *after* the delegation write.  Ballots already
        ``invalid``/``replaced`` are never resurrected; the lifecycle is
        monotonic and every transition is kept for audit.
        """
        broken = []
        for bid, ballot in motion["ballots"].items():
            if ballot.get("state") != BALLOT_VALID:
                continue
            _route, edges_now, tail_now = motion_chain(
                motion, ballot["principal_representative_id"])
            if edges_now == ballot["auth_edges"] \
                    and tail_now == ballot["voter_representative_id"]:
                continue
            code, text = self._broken_reason(ballot, change)
            ballot["state"] = BALLOT_INVALID
            ballot["invalid_reason"] = code
            ballot["invalid_reason_text"] = text
            ballot["invalidated_by"] = {
                "seq": change["seq"], "action": change["action"],
                "from_representative_id": change["from_representative_id"],
                "edge_id": change.get("old_edge_id") or change.get("edge_id"),
                "at_minute": change["at_minute"], "op_id": change["op_id"],
            }
            broken.append(bid)
        if broken:
            change["invalidated_ballot_ids"] = broken
        return broken

    @staticmethod
    def _broken_reason(ballot, change):
        old_edge = change.get("old_edge_id")
        if old_edge and old_edge in ballot.get("auth_edges", []):
            if change["action"] == "withdraw":
                return ("delegation_withdrawn",
                        "ballot relied on delegation edge %s, which was withdrawn"
                        % old_edge)
            return ("delegation_changed",
                    "ballot relied on the old delegation edge %s, which was replaced"
                    % old_edge)
        if ballot.get("voter_representative_id") == change["from_representative_id"]:
            return ("tail_forwarded",
                    "chain tail %s forwarded the voting rights it held to another "
                    "representative" % change["from_representative_id"])
        return ("authorization_route_changed",
                "the delegation route this ballot relied on no longer holds")

    # -- voting -------------------------------------------------------------

    def cast_votes(self, cid, mid, payload, op_id):
        case, motion = self._motion(cid, mid)
        self._require_motion_writable(case, motion)
        now = self.state["now"]
        voter = _req_id(payload, "voter_representative_id")
        raw_entries = _req(payload, "votes")
        if not isinstance(raw_entries, list) or not raw_entries:
            raise DomainError(400, "bad_votes",
                              "votes must be a non-empty list of "
                              "{seat_id, choice} entries")

        roster_by_seat = {r["seat_id"]: r for r in motion["roster"]}
        parsed = []
        seen_seats = set()
        for i, entry in enumerate(raw_entries):
            if not isinstance(entry, dict):
                raise DomainError(400, "bad_vote_entry",
                                  "votes[%d] must be an object" % i)
            seat_id = str(_req(entry, "seat_id"))
            if seat_id in seen_seats:
                raise DomainError(400, "duplicate_vote_seat",
                                  "seat %r is listed more than once in one batch" % seat_id)
            seen_seats.add(seat_id)
            if seat_id not in roster_by_seat:
                raise DomainError(404, "no_such_motion_seat",
                                  "seat %r is not in the frozen roster of motion %r"
                                  % (seat_id, mid),
                                  {"seat_id": seat_id,
                                   "roster_seat_ids": sorted(roster_by_seat)})
            choice = normalize_vote_choice(entry.get("choice"))
            parsed.append((seat_id, choice))

        # Whole-batch authorisation against the committed graph at this exact
        # submission order (the global lock serialises submissions).
        planned = []
        unauthorized = []
        for seat_id, choice in parsed:
            owner = roster_by_seat[seat_id]["representative_id"]
            route, edges, tail = motion_chain(motion, owner)
            if tail != voter:
                unauthorized.append({
                    "seat_id": seat_id,
                    "principal_representative_id": owner,
                    "current_tail_representative_id": tail,
                    "delegation_route": route,
                })
            planned.append({"seat_id": seat_id, "choice": choice, "owner": owner,
                            "route": route, "edges": edges, "tail": tail})
        if unauthorized:
            raise DomainError(409, "vote_not_authorized",
                              "voter %r is not the current chain tail for every "
                              "listed original seat; the whole batch was rejected "
                              "and no vote was written" % voter,
                              {"voter_representative_id": voter,
                               "unauthorized": unauthorized})

        # Commit: one event sequence number for the batch, one ballot per seat.
        motion["seq"] += 1
        seq = motion["seq"]
        batch_id = "VB-%d" % seq
        created = []
        replaced_ids = []
        batch_entries = []
        for item in planned:
            seat_id = item["seat_id"]
            old_bid = motion["seat_latest"].get(seat_id)
            motion["ballot_seq"] += 1
            new_bid = "VOT-%04d" % motion["ballot_seq"]
            if old_bid is not None:
                old = motion["ballots"].get(old_bid)
                if old is not None and old.get("state") == BALLOT_VALID:
                    old["state"] = BALLOT_REPLACED
                    old["replaced_by_ballot_id"] = new_bid
                    old["replaced_at_seq"] = seq
                    replaced_ids.append(old_bid)
            ballot = {
                "ballot_id": new_bid,
                "motion_id": mid,
                "batch_id": batch_id,
                "seat_id": seat_id,
                "principal_representative_id": item["owner"],
                "choice": item["choice"],
                "voter_representative_id": voter,
                "auth_route": item["route"],
                "auth_edges": item["edges"],
                "cast_at_minute": now,
                "cast_seq": seq,
                "op_id": op_id,
                "state": BALLOT_VALID,
                "invalid_reason": None,
                "invalid_reason_text": None,
                "invalidated_by": None,
                "replaced_by_ballot_id": None,
                "replaced_at_seq": None,
            }
            motion["ballots"][new_bid] = ballot
            motion["seat_latest"][seat_id] = new_bid
            created.append(self._ballot_view(ballot))
            batch_entries.append({"seat_id": seat_id,
                                  "choice": item["choice"],
                                  "choice_zh": VOTE_CHOICE_ZH[item["choice"]],
                                  "ballot_id": new_bid})
        batch = {"batch_id": batch_id, "seq": seq, "at_minute": now, "op_id": op_id,
                 "voter_representative_id": voter, "entries": batch_entries}
        motion["batches"].append(batch)
        return 201, {"motion_id": mid, "batch_id": batch_id, "seq": seq,
                     "voter_representative_id": voter,
                     "ballots": created,
                     "replaced_ballot_ids": replaced_ids,
                     "batch": batch,
                     "tally": self._motion_tally(motion)}

    # -- sealing ------------------------------------------------------------

    def seal_motion(self, cid, mid, payload, op_id):
        case, motion = self._motion(cid, mid)
        now = self.state["now"]
        if motion["status"] == MOTION_SEALED:
            return 200, {"motion_id": mid, "already_sealed": True,
                         "sealed_at_minute": motion.get("sealed_at_minute"),
                         "seal": motion["seal"],
                         "result": motion["seal"]["result"]}
        sess = self._motion_session(case, motion)
        tally = self._motion_tally(motion)
        motion["seq"] += 1
        seq = motion["seq"]
        seal = {
            "seal_id": "SEAL-%s" % mid,
            "motion_id": mid,
            "case_id": cid,
            "session_id": motion["session_id"],
            "session_start_minute": sess["start_minute"],
            "session_end_minute": sess["end_minute"],
            "title": motion.get("title"),
            "text": motion["text"],
            "quorum": motion["quorum"],
            "opened_at_minute": motion["opened_at_minute"],
            "sealed_at_minute": now,
            "sealed_seq": seq,
            "seal_op_id": op_id,
            "roster": copy.deepcopy(motion["roster"]),
            "delegations": copy.deepcopy(list(motion["delegations"].values())),
            "delegation_log": copy.deepcopy(motion["delegation_log"]),
            "batches": copy.deepcopy(motion["batches"]),
            "ballots": copy.deepcopy(list(motion["ballots"].values())),
            "seat_latest": dict(motion["seat_latest"]),
            "result": copy.deepcopy(tally),
        }
        motion["status"] = MOTION_SEALED
        motion["sealed_at_minute"] = now
        motion["sealed_seq"] = seq
        motion["seal_op_id"] = op_id
        motion["seal"] = seal
        return 200, {"motion_id": mid, "already_sealed": False,
                     "seal": seal, "result": tally}
