"""可复跑的动议表决 + 委托链演示：

开案 -> 停收 -> 登记听证场次与六席 -> 在场次进行中开设动议（冻结名册/法定
参投席数）-> 建立多级委托链 -> 链尾代投多席 -> 形成环的变更整次拒绝 ->
撤回一条旧委托使经过它的票立即失效（其余有效票保留、当场看出还差几席）->
重启后续办与幂等重放 -> 只改其中一席 -> 第二个动议各自独立的名册/委托/票
-> 场次结束后停受理但仍可封票 -> 封票保存名册/计入与排除记录/结果 ->
重启后取回同一结论与依据。

运行:  python3 demo_motions.py
（仅用标准库；每次运行使用全新临时状态文件，可任意重复。）
"""

import json
import os
import tempfile
import threading
import urllib.error
import urllib.parse
import urllib.request

from server import make_server


class Client:
    def __init__(self, port):
        self.base = "http://127.0.0.1:%d" % port

    def call(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(
            self.base + urllib.parse.quote(path, safe="/"),
            data=data, method=method,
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


def show(title, status, out):
    print("\n### %s  (HTTP %d)" % (title, status))
    print(json.dumps(out, ensure_ascii=False, indent=1))


def line(text):
    print("\n---- %s ----" % text)


def tally_line(t):
    return ("参投 %(participating)d/%(roster_size)d（法定 %(quorum)d，还差 "
            "%(quorum_gap)d 席）｜赞成 %(yes)d 反对 %(no)d 弃权 %(abstain)d｜"
            "法定人数=%(quorum_reached)s 赞成>反对=%(yes_greater_than_no)s "
            "通过=%(passed)s" % t)


def main():
    tmpdir = tempfile.mkdtemp(prefix="council-motion-demo-")
    state = os.path.join(tmpdir, "motion_state.json")
    httpd, _ = make_server("127.0.0.1", 0, state)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    c = Client(port)
    print("动议表决演示: %s  状态文件 %s" % (c.base, state))

    # 0. 沿用既有听证服务的前置：开案、证据、停收、场次、六张纸件与六个确认席位
    #    （代表编号跨案通用；同一场次内代表与席位一一对应） --------------------
    status, out, _ = c.post("/cases", {
        "op_id": "open-motion-case", "case_id": "motion-case",
        "notice_text": "中山路拓宽工程动议听证", "start_minute": 0,
        "boards": ["A", "B"],
        "districts": [{"district_id": "北片区", "boards": ["A", "B"],
                       "min_boards": 2, "required_minutes": 2}]})
    assert status == 201, out
    c.post("/clock", {"minute": 5})
    c.post("/cases/motion-case/reports", {
        "op_id": "rep-a", "group_id": 1, "lo": 1, "hi": 2,
        "changes": {"A": "displaying"}})
    c.post("/cases/motion-case/reports", {
        "op_id": "rep-b", "group_id": 2, "lo": 1, "hi": 2,
        "changes": {"B": "displaying"}})
    status, out, _ = c.post("/cases/motion-case/stops",
                            {"op_id": "stop-north", "district_id": "北片区"})
    assert status == 201, out
    status, out, _ = c.post("/cases/motion-case/sessions", {
        "op_id": "ses-hearing", "session_id": "H-表决场",
        "start_minute": 20, "end_minute": 45, "capacity": 10})
    assert status == 201, out
    for i in range(1, 7):
        pid, seat, rep = "P%d" % i, "S%d" % i, "R%d" % i
        status, out, _ = c.post("/cases/motion-case/papers", {
            "op_id": "paper-" + pid, "paper_id": pid,
            "district_id": "北片区", "minute": 4})
        assert status in (200, 201), out
        status, out, _ = c.post("/cases/motion-case/seats", {
            "op_id": "seat-" + seat, "seat_id": seat, "paper_id": pid,
            "representative_id": rep, "session_id": "H-表决场"})
        assert status == 201, out
    c.post("/clock", {"minute": 20})       # 进入场次 [20,45)

    # 1. 主持人开设动议 M1：编号、正文、法定参投席数=5；开启瞬间冻结六席名册 ----
    line("1. 第 20 分钟主持人开设动议 M-2026-01（法定参投席数 5），冻结名册 6 席")
    status, out, _ = c.post("/cases/motion-case/motions", {
        "op_id": "open-M1", "motion_id": "M-2026-01",
        "session_id": "H-表决场",
        "title": "中山路拓宽工程",
        "text": "是否同意按公示方案实施中山路拓宽工程（含两侧慢行系统）。",
        "quorum": 5})
    show("开设动议（返回冻结名册与初始计票）", status,
         {"motion_id": out["motion"]["motion_id"], "status": out["motion"]["status"],
          "roster": out["motion"]["roster"], "quorum": out["motion"]["quorum"],
          "tally": out["motion"]["tally"]})

    # 2. 设立委托链：R1->R2->R3（链尾 R3），R4->R5（链尾 R5），R6 自持 --------
    line("2. 本席代表设立委托：R1→R2→R3；R4→R5；R6 不委托")
    for rep, target, op in [("R1", "R2", "del-M1-R1"), ("R2", "R3", "del-M1-R2"),
                             ("R4", "R5", "del-M1-R4")]:
        status, out, _ = c.post(
            "/cases/motion-case/motions/M-2026-01/delegations",
            {"op_id": op, "representative_id": rep,
             "to_representative_id": target})
        print("  %s -> %s : HTTP %d action=%s edge=%s"
              % (rep, target, status, out.get("action"),
                 out.get("delegation", {}).get("edge_id")))

    status, m1 = c.get("/cases/motion-case/motions/M-2026-01")
    print("  各原席当前链尾：")
    for a in m1["seat_authority"]:
        print("    %s（本人 %s）路线 %s -> 实际投票人 %s"
              % (a["seat_id"], a["principal_representative_id"],
                 "→".join(a["delegation_route"]), a["current_tail_representative_id"]))

    # 3. 链尾代投多席：R3 一次投 S1/S2/S3；R5 投 S4/S5；R6 投 S6 --------------
    line("3. 投票：R3 代投 S1 赞成、S2 反对、S3 赞成；R5 投 S4 赞成/S5 弃权；R6 投 S6 赞成")
    status, out, _ = c.post("/cases/motion-case/motions/M-2026-01/votes", {
        "op_id": "vote-M1-R3", "voter_representative_id": "R3",
        "votes": [{"seat_id": "S1", "choice": "赞成"},
                  {"seat_id": "S2", "choice": "反对"},
                  {"seat_id": "S3", "choice": "yes"}]})
    print("  R3 批次 HTTP %d：%s" % (status, tally_line(out["tally"])))
    status, out, _ = c.post("/cases/motion-case/motions/M-2026-01/votes", {
        "op_id": "vote-M1-R5", "voter_representative_id": "R5",
        "votes": [{"seat_id": "S4", "choice": "yes"},
                  {"seat_id": "S5", "choice": "abstain"}]})
    print("  R5 批次 HTTP %d：%s" % (status, tally_line(out["tally"])))
    status, out, _ = c.post("/cases/motion-case/motions/M-2026-01/votes", {
        "op_id": "vote-M1-R6", "voter_representative_id": "R6",
        "votes": [{"seat_id": "S6", "choice": "赞成"}]})
    print("  R6 批次 HTTP %d：%s" % (status, tally_line(out["tally"])))
    print("  此时六席全部有效计票，法定 5 席满足且赞成 4 > 反对 1 -> 动议通过。")

    # 4. 会形成环的变更整次拒绝（状态不变） ------------------------------------
    line("4. 环形变更整次拒绝：R2 想改托给 R1（现有 R1→R2，成环 R1→R2→R1）")
    status, out, _ = c.post(
        "/cases/motion-case/motions/M-2026-01/delegations",
        {"op_id": "del-M1-cycle", "representative_id": "R2",
         "to_representative_id": "R1"})
    show("R2→R1 被拒（409 delegation_cycle，含环路径，不写任何状态）", status, out)
    status, out, _ = c.post(
        "/cases/motion-case/motions/M-2026-01/delegations",
        {"op_id": "del-M1-self", "representative_id": "R6",
         "to_representative_id": "R6"})
    show("R6→R6 自我委托被拒（400 self_delegation）", status, out)

    # 5. 撤回一条旧委托 R2→R3：经过该旧边的 S1/S2 票立即失效，S3 等保留 --------
    line("5. 撤回委托 R2→R3：R3 此前代投的 S1/S2 票经过旧委托，立即失效；S3 本人票保留")
    status, out, _ = c.post(
        "/cases/motion-case/motions/M-2026-01/delegations/withdraw",
        {"op_id": "wd-M1-R2", "representative_id": "R2"})
    show("撤回结果：失效票与当场计票（还差 1 席达到法定人数）", status,
         {"action": out["action"], "invalidated_ballot_ids": out["invalidated_ballot_ids"],
          "tally": out["tally"]})

    # 6. 重启服务：状态文件落盘，重启后名册/委托/票/计票完整续办 ----------------
    line("6. 重启服务（同一状态文件），验证持久化与成功请求重送约定")
    state_before = state
    httpd.shutdown()
    httpd.server_close()
    httpd2, _ = make_server("127.0.0.1", 0, state_before)
    port2 = httpd2.server_address[1]
    threading.Thread(target=httpd2.serve_forever, daemon=True).start()
    c = Client(port2)
    status, m1 = c.get("/cases/motion-case/motions/M-2026-01")
    print("  重启后查 M1：status=%s；票记录 %d 条；当前计票：%s"
          % (m1["status"], len(m1["ballots"]), tally_line(m1["tally"])))
    status, replay, headers = c.post(
        "/cases/motion-case/motions/M-2026-01/delegations/withdraw",
        {"op_id": "wd-M1-R2", "representative_id": "R2"})
    print("  重送撤回请求 wd-M1-R2 -> HTTP %d  X-Idempotent-Replay=%s"
          "（原失效清单 %s）"
          % (status, headers.get("X-Idempotent-Replay"),
             replay.get("invalidated_ballot_ids")))

    # 7. 改票可以只改其中一席：新链尾 R2 只重投 S1 -----------------------------
    line("7. R2 成为 S1/S2 的新链尾；仅对 S1 重新投票（S2 维持失效待投）")
    status, out, _ = c.post("/cases/motion-case/motions/M-2026-01/votes", {
        "op_id": "vote-M1-S1-redo", "voter_representative_id": "R2",
        "votes": [{"seat_id": "S1", "choice": "yes"}]})
    print("  S1 重投 HTTP %d：%s" % (status, tally_line(out["tally"])))
    status, m1 = c.get("/cases/motion-case/motions/M-2026-01")
    print("  票证生命周期：")
    for b in m1["ballots"]:
        print("    %s 原席 %s 选择 %s 投票人 %s -> %s%s"
              % (b["ballot_id"], b["seat_id"], b["choice_zh"],
                 b["voter_representative_id"], b["state"],
                 ("（" + b["invalid_reason"] + "）") if b["state"] == "invalid"
                 else ("（被 %s 替换）" % b["replaced_by_ballot_id"])
                 if b["state"] == "replaced" else ""))

    # 8. 第二个动议 M2：各自冻结同一批席位，但委托、票完全独立 ------------------
    line("8. 主持人开设第二动议 M-2026-02（法定 3 席），独立委托与投票，随后即封票")
    status, out, _ = c.post("/cases/motion-case/motions", {
        "op_id": "open-M2", "motion_id": "M-2026-02",
        "session_id": "H-表决场", "text": "是否同意增设无障碍坡道与听证旁听席位。",
        "quorum": 3})
    assert status == 201, out
    c.post("/cases/motion-case/motions/M-2026-02/delegations",
           {"op_id": "del-M2-R1", "representative_id": "R1",
            "to_representative_id": "R2"})
    c.post("/cases/motion-case/motions/M-2026-02/delegations",
           {"op_id": "del-M2-R6", "representative_id": "R6",
            "to_representative_id": "R5"})
    c.post("/cases/motion-case/motions/M-2026-02/votes", {
        "op_id": "vote-M2-R2", "voter_representative_id": "R2",
        "votes": [{"seat_id": "S1", "choice": "yes"},
                  {"seat_id": "S2", "choice": "no"}]})
    c.post("/cases/motion-case/motions/M-2026-02/votes", {
        "op_id": "vote-M2-R5", "voter_representative_id": "R5",
        "votes": [{"seat_id": "S5", "choice": "yes"},
                  {"seat_id": "S6", "choice": "abstain"}]})
    c.post("/cases/motion-case/motions/M-2026-02/votes", {
        "op_id": "vote-M2-R4", "voter_representative_id": "R4",
        "votes": [{"seat_id": "S4", "choice": "yes"}]})
    status, out, _ = c.post("/cases/motion-case/motions/M-2026-02/votes", {
        "op_id": "vote-M2-R3", "voter_representative_id": "R3",
        "votes": [{"seat_id": "S3", "choice": "yes"}]})
    print("  M2 计票：%s" % tally_line(out["tally"]))
    status, seal2, _ = c.post("/cases/motion-case/motions/M-2026-02/seal",
                              {"op_id": "seal-M2"})
    show("M2 提前封票，保存结果与依据", status,
         {"already_sealed": seal2["already_sealed"], "result": seal2["result"]})

    # 9. 场次结束分钟到达（时钟 -> 45 == end）：委托/投票停受理，封票仍可办 ------
    line("9. 时钟推进到第 45 分钟（场次结束）：委托与投票被拒，M1 仍可封票")
    status, out, _ = c.post("/clock", {"minute": 45, "op_id": "clock-end"})
    print("  时钟推进：now=%s" % out.get("now"))
    status, out, _ = c.post("/cases/motion-case/motions/M-2026-01/votes", {
        "op_id": "vote-M1-late", "voter_representative_id": "R6",
        "votes": [{"seat_id": "S6", "choice": "no"}]})
    show("结束后投票被拒（409 session_ended）", status, out)
    status, out, _ = c.post(
        "/cases/motion-case/motions/M-2026-01/delegations",
        {"op_id": "del-M1-late", "representative_id": "R3",
         "to_representative_id": "R4"})
    print("  结束后委托变更 -> HTTP %d %s" % (status, out.get("error")))

    status, seal1, headers = c.post("/cases/motion-case/motions/M-2026-01/seal",
                                    {"op_id": "seal-M1"})
    show("M1 封票：保存名册、计入/排除记录与最终结果", status, {
        "motion_id": seal1["motion_id"], "already_sealed": seal1["already_sealed"],
        "sealed_at_minute": seal1["seal"]["sealed_at_minute"],
        "result": seal1["result"],
        "counted_ballot_ids": [s["ballot_id"] for s in seal1["result"]["seats"]
                               if s["counted"]],
        "excluded_seats": [{"seat_id": s["seat_id"], "reason": s["excluded_reason"],
                            "ballot_id": s["ballot_id"]}
                           for s in seal1["result"]["seats"] if not s["counted"]]})

    # 10. 封票后复核：同一结论与依据可随时取回；封票后写操作一律拒绝 ------------
    line("10. 封票后复核与幂等重放")
    status, result = c.get("/cases/motion-case/motions/M-2026-01/result")
    print("  GET .../result：status=%s passed=%s 计票 %s"
          % (result["status"], result["result"]["passed"],
             tally_line(result["result"])))
    status, seal_get = c.get("/cases/motion-case/motions/M-2026-01/seal")
    print("  GET .../seal：名册 %d 席、委托日志 %d 条、票记录 %d 条；"
          "与封票响应结果一致=%s"
          % (len(seal_get["roster"]), len(seal_get["delegation_log"]),
             len(seal_get["ballots"]), seal_get["result"] == seal1["result"]))
    status, replay_seal, headers = c.post(
        "/cases/motion-case/motions/M-2026-01/seal", {"op_id": "seal-M1"})
    print("  重送封票 op seal-M1 -> HTTP %d  X-Idempotent-Replay=%s"
          % (status, headers.get("X-Idempotent-Replay")))
    status, out, _ = c.post("/cases/motion-case/motions/M-2026-01/votes", {
        "op_id": "vote-M1-after-seal", "voter_representative_id": "R6",
        "votes": [{"seat_id": "S6", "choice": "no"}]})
    print("  封票后投票 -> HTTP %d %s" % (status, out.get("error")))

    httpd2.shutdown()
    httpd2.server_close()
    print("\n演示结束。状态文件保留在 %s" % state)
    print("可用如下命令续办/复查：")
    print("  python3 server.py --host 127.0.0.1 --port 8080 --state %s" % state)
    print("  curl -s localhost:8080/cases/motion-case/motions/M-2026-01")
    print("  curl -s localhost:8080/cases/motion-case/motions/M-2026-01/seal")


if __name__ == "__main__":
    main()
