"""可复跑的联动改签示例：停收 -> 登记听证场次/初始席位 -> 整组互换邀请 ->
代表分头答复、改选、全体一致后立即换发 -> 拒绝作废 -> 重启后续办待定邀请。

运行:  python3 demo_hearings.py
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
        status, out, _headers = self.call("GET", path)
        return status, out


def show(title, status, out):
    print("\n### %s  (HTTP %d)" % (title, status))
    print(json.dumps(out, ensure_ascii=False, indent=1))


def line(text):
    print("\n---- %s ----" % text)


def main():
    tmpdir = tempfile.mkdtemp(prefix="council-hearing-demo-")
    state = os.path.join(tmpdir, "state.json")
    httpd, _ = make_server("127.0.0.1", 0, state)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    c = Client(port)
    print("听证联动改签演示: %s  状态文件 %s" % (c.base, state))

    # 1. 开案并完成北片区停收（证据算法沿用既有后端） -----------------------
    status, out, _ = c.post("/cases", {
        "op_id": "open-1", "case_id": "hearing-case",
        "notice_text": "道路拓宽听证安排公示", "start_minute": 0,
        "boards": ["A", "B"],
        "districts": [{"district_id": "北片区", "boards": ["A", "B"],
                       "min_boards": 2, "required_minutes": 2}]})
    show("1. 开案（北片区，两栏须同时达标 2 分钟）", status, out)

    c.post("/clock", {"minute": 5})
    c.post("/cases/hearing-case/reports", {
        "op_id": "rep-1", "group_id": 1, "lo": 1, "hi": 2,
        "changes": {"A": "displaying"}})
    c.post("/cases/hearing-case/reports", {
        "op_id": "rep-2", "group_id": 2, "lo": 1, "hi": 2,
        "changes": {"B": "displaying"}})
    status, out, _ = c.post("/cases/hearing-case/stops",
                            {"op_id": "stop-north", "district_id": "北片区"})
    show("2. 第 5 分钟北片区停收获批（窗口 [3,4] 必有两栏）", status, out)

    # 2. 办事员登记四场听证（编号/起止分钟/席位上限） ----------------------
    sessions = [
        ("H1-上午场", 20, 30, 2),
        ("H2-下午场", 40, 50, 2),
        ("H3-备用场", 60, 70, 4),
        ("H4-衔接场", 30, 40, 2),
    ]
    for sid, lo, hi, cap in sessions:
        status, out, _ = c.post("/cases/hearing-case/sessions", {
            "op_id": "ses-" + sid, "session_id": sid,
            "start_minute": lo, "end_minute": hi, "capacity": cap})
        print("登记场次 %s [%d,%d) 席位上限 %d -> HTTP %d"
              % (sid, lo, hi, cap, status))

    # 3. 已受理纸件 + 代表 + 初始席位 ---------------------------------------
    papers = [("P-1", "R-甲"), ("P-2", "R-乙"), ("P-3", "R-丙"), ("P-4", "R-丁"),
              ("P-5", "R-戊"), ("P-6", "R-甲")]
    for pid, rep in papers:
        status, out, _ = c.post("/cases/hearing-case/papers", {
            "op_id": "paper-" + pid, "paper_id": pid,
            "district_id": "北片区", "minute": 4})
        assert status in (200, 201), out
    seats = [
        ("S1", "P-1", "R-甲", "H1-上午场"),
        ("S2", "P-2", "R-乙", "H1-上午场"),   # H1 坐满
        ("S3", "P-3", "R-丙", "H2-下午场"),
        ("S4", "P-4", "R-丁", "H2-下午场"),   # H2 坐满
        ("S5", "P-5", "R-戊", "H4-衔接场"),
        ("S6", "P-6", "R-甲", "H4-衔接场"),   # R-甲 与 S1 首尾相接(H1 结束=30=H4 开始)
    ]
    for seat, pid, rep, sess in seats:
        status, out, _ = c.post("/cases/hearing-case/seats", {
            "op_id": "seat-" + seat, "seat_id": seat, "paper_id": pid,
            "representative_id": rep, "session_id": sess})
        print("初始席位 %s: 纸件 %s / 代表 %s -> %s : HTTP %d"
              % (seat, pid, rep, sess, status))

    line("3a. 冲突的初始席位整次拒绝：H1 已坐满（容量冲突，点名场次）")
    status, out, _ = c.post("/cases/hearing-case/papers", {
        "op_id": "paper-P7", "paper_id": "P-7", "district_id": "北片区", "minute": 4})
    status, out, _ = c.post("/cases/hearing-case/seats", {
        "op_id": "seat-S7-bad", "seat_id": "S7", "paper_id": "P-7",
        "representative_id": "R-庚", "session_id": "H1-上午场"})
    show("H1 容量 2 且 S1/S2 在席，新发 S7 被拒", status, out)

    line("3b. 代表撞期拒绝、首尾相接放行（R-甲 已在 H1 [20,30) 与 H4 [30,40)）")
    c.post("/cases/hearing-case/sessions", {
        "op_id": "ses-HX", "session_id": "HX-重叠场",
        "start_minute": 25, "end_minute": 35, "capacity": 5})
    c.post("/cases/hearing-case/papers", {
        "op_id": "paper-P8", "paper_id": "P-8", "district_id": "北片区", "minute": 4})
    status, out, _ = c.post("/cases/hearing-case/seats", {
        "op_id": "seat-S6C-clash", "seat_id": "S6C", "paper_id": "P-8",
        "representative_id": "R-甲", "session_id": "HX-重叠场"})
    show("R-甲 在 H1 [20,30) 已有席位，HX [25,35) 撞期 -> 拒绝并点名代表",
         status, out)
    status, occ = c.get("/representatives/R-甲/occupancy")
    show("跨案通用代表 R-甲 的当前席位（H1 与 H4 首尾相接，合法）", status, occ)

    # 4. 发出联动改签邀请：两场坐满，两套可兑现去向 --------------------------
    line("4. 改签邀请 I-1：S1~S4 整组，截止 15，两套去向")
    plan_swap = {"plan_id": "整组互换",
                 "assignments": {"S1": "H2-下午场", "S2": "H2-下午场",
                                 "S3": "H1-上午场", "S4": "H1-上午场"}}
    plan_relocate = {"plan_id": "整体分流备用场",
                     "assignments": {"S1": "H3-备用场", "S2": "H3-备用场",
                                     "S3": "H3-备用场", "S4": "H3-备用场"}}
    status, out, _ = c.post("/cases/hearing-case/invitations", {
        "op_id": "inv-I1", "invitation_id": "I-1",
        "seat_ids": ["S1", "S2", "S3", "S4"], "deadline": 15,
        "plans": [plan_swap, plan_relocate]})
    show("发出 I-1（服务端已验证：任意待定结局组合都不超容量、不撞期）", status, out)

    # 5. 按代表登记答复；有人改选；全体一致才换发 ----------------------------
    line("5. 答复过程：R-甲/乙/丙 选互换；R-丁 先选分流，随后截止前改选互换")
    for rep, choice, op in [
            ("R-甲", "整组互换", "ans-I1-甲-1"),
            ("R-乙", "整组互换", "ans-I1-乙-1"),
            ("R-丙", "整组互换", "ans-I1-丙-1"),
            ("R-丁", "整体分流备用场", "ans-I1-丁-1")]:
        status, out, _ = c.post(
            "/cases/hearing-case/invitations/I-1/answers",
            {"op_id": op, "representative_id": rep, "choice": choice})
        print("  %s 答复 %s -> HTTP %d, fulfilled=%s"
              % (rep, choice, status, out.get("fulfilled")))

    status, inv = c.get("/cases/hearing-case/invitations/I-1")
    print("  当前答复：", json.dumps(inv["answers"], ensure_ascii=False))

    status, out, headers = c.post(
        "/cases/hearing-case/invitations/I-1/answers",
        {"op_id": "ans-I1-丁-2", "representative_id": "R-丁",
         "choice": "整组互换"})
    show("R-丁 截止前改选「整组互换」-> 全体同一套，立即一起换发", status, out)
    print("  重送旧答复 op ans-I1-丁-1 验证成功操作重放：")
    status, replay, headers = c.post(
        "/cases/hearing-case/invitations/I-1/answers",
        {"op_id": "ans-I1-丁-1", "representative_id": "R-丁",
         "choice": "整体分流备用场"})
    print("  HTTP %d  X-Idempotent-Replay=%s  原响应 fulfilled=%s"
          % (status, headers.get("X-Idempotent-Replay"), replay.get("fulfilled")))

    line("6. 查询原席与实际换发结果")
    status, s1 = c.get("/cases/hearing-case/seats/S1")
    show("席位 S1：原席 H1-上午场 -> 现席 H2-下午场（含换发历史）", status, s1)
    for sid in ("H1-上午场", "H2-下午场", "H3-备用场"):
        status, sess = c.get("/cases/hearing-case/sessions/" + sid)
        print("  场次 %s：当前在席 %d/%d（最坏承诺占用 %d），席位 %s"
              % (sid, sess["confirmed_count"], sess["capacity"],
                 sess["worst_case_count"],
                 [s["seat_id"] + ":" + s["representative_id"] for s in sess.get("seats", [])]))
    status, inv = c.get("/cases/hearing-case/invitations/I-1")
    print("  I-1 结局：status=%s chosen=%s settlement=%d 条"
          % (inv["status"], inv["chosen_plan_id"], len(inv["settlement"] or [])))

    # 7. 拒绝即整份作废、保留原席、释放预留 ----------------------------------
    line("7. 第二组 I-2：R-丙 拒绝 -> 整份作废，S3/S4 保留在 H1")
    status, out, _ = c.post("/cases/hearing-case/invitations", {
        "op_id": "inv-I2", "invitation_id": "I-2",
        "seat_ids": ["S3", "S4"], "deadline": 18,
        "plans": [{"plan_id": "去备用场",
                   "assignments": {"S3": "H3-备用场", "S4": "H3-备用场"}}]})
    print("  发出 I-2 -> HTTP %d" % status)
    status, out, _ = c.post("/cases/hearing-case/invitations/I-2/answers", {
        "op_id": "ans-I2-丙-reject", "representative_id": "R-丙",
        "choice": "reject"})
    show("R-丙 拒绝 I-2", status, out)
    status, s3 = c.get("/cases/hearing-case/seats/S3")
    print("  S3 仍在 %s（原席 %s），pending_invitation=%s"
          % (s3["session_id"], s3["original_session_id"], s3["pending_invitation_id"]))

    # 8. 重启：待定邀请仍在，重启后继续答复并兑现 -----------------------------
    line("8. 发出 I-3（S6/R-甲 从 H4 衔接场改到 H3），随后重启服务")
    status, out, _ = c.post("/cases/hearing-case/invitations", {
        "op_id": "inv-I3", "invitation_id": "I-3",
        "seat_ids": ["S6"], "deadline": 15,
        "plans": [{"plan_id": "去备用场", "assignments": {"S6": "H3-备用场"}}]})
    assert status == 201, out
    httpd.shutdown()
    httpd.server_close()
    httpd2, _ = make_server("127.0.0.1", 0, state)
    port2 = httpd2.server_address[1]
    threading.Thread(target=httpd2.serve_forever, daemon=True).start()
    c2 = Client(port2)
    status, inv = c2.get("/cases/hearing-case/invitations/I-3")
    print("  重启后查 I-3：status=%s deadline=%s answers=%s"
          % (inv["status"], inv["deadline"], inv["answers"]))
    status, out, _ = c2.post("/cases/hearing-case/invitations/I-3/answers", {
        "op_id": "ans-I3-甲-after-restart", "representative_id": "R-甲",
        "choice": "去备用场"})
    show("重启后 R-甲 答复 I-3 并立即换发 S6", status, out)
    status, s6 = c2.get("/cases/hearing-case/seats/S6")
    print("  S6 现席 %s（原席 %s）；R-甲 名下席位："
          % (s6["session_id"], s6["original_session_id"]))
    status, occ = c2.get("/representatives/R-甲/occupancy")
    for s in occ["seats"]:
        print("    - 案件 %s 席位 %s -> 场次 %s [%d,%d)"
              % (s["case_id"], s["seat_id"], s["session_id"],
                 s["session_start_minute"], s["session_end_minute"]))
    httpd2.shutdown()
    httpd2.server_close()
    print("\n演示结束。状态文件保留在 %s（可用 server.py --state 续办）" % state)


if __name__ == "__main__":
    main()
