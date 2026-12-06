"""可复跑示例：决定刊发与独立公报簿——收录后应答丢失，议事会重启续办查回同一刊号。

本脚本会：

1. 以**独立子进程**启动本地模拟公报簿 ``gazette_server.py``（自带状态文件）；
2. 以**独立子进程**启动既有议事会服务 ``server.py``（携带 ``--gazette-url``）；
3. 经议事会 HTTP API 备齐一案：开案 → 证据/停收 → 场次/席位 → 开设动议 →
   投票通过 → 封票（一份已封票且通过的动议）；
4. 办事员备草稿 ``D-LOST``（首次刊发，预计替换刊号留空）并送刊；
5. 给公报簿装一次性故障「收录提交并落盘后丢弃 HTTP 应答」，于是议事会只看到
   连接中断，草稿进入 **待核实**；而直接查公报簿可见刊号 ``GZ-pub-demo-001``
   已经收录（回执丢失，不是没收录）；
6. **分别重启公报簿进程与议事会进程**（各自状态文件不变，证明可分别重启、
   记录持久）；
7. 重启后的办事员仅凭原草稿号调用续办，查明并查回**同一刊号**；
8. 继续演示：更正以新刊办理、旧刊按原号查阅、同一前刊两个草稿只收录一个、
   撤回确认后迟到送刊被拒、已收录草稿收到撤回申请时告知原刊号。

运行（仅标准库）::

    cd /workspace/council
    python3 demo_publication.py

每次运行使用全新临时目录中的状态文件与端口，可任意重复；结束后子进程全部
清理，状态/日志目录路径会打印出来供手动复查。
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))


class Client:
    def __init__(self, base):
        self.base = base.rstrip("/")

    def call(self, method, path, body=None, timeout=20):
        data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.base + path, data=data, method=method,
            headers={"Content-Type": "application/json; charset=utf-8"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, (json.loads(raw) if raw else {}), dict(resp.headers)
        except urllib.error.HTTPError as e:
            raw = e.read().decode("utf-8", "replace")
            try:
                return e.code, json.loads(raw), dict(e.headers)
            except ValueError:
                return e.code, {"error": "bad_json", "message": raw[:300]}, dict(e.headers)

    def post(self, path, body):
        return self.call("POST", path, body)[:2]

    def get(self, path):
        return self.call("GET", path)[:2]


def wait_health(client, label, tries=80):
    for _ in range(tries):
        try:
            status, out = client.get("/health")
            if status == 200 and out.get("ok"):
                return
        except Exception:
            pass
        time.sleep(0.25)
    raise RuntimeError("%s did not become healthy" % label)


def read_port_file(path, tries=80):
    for _ in range(tries):
        try:
            with open(path, encoding="utf-8") as fh:
                return int(fh.read().strip())
        except (FileNotFoundError, ValueError):
            time.sleep(0.25)
    raise RuntimeError("port file %s never appeared" % path)


def show(title, status, out, keys=None):
    print("\n### %s  (HTTP %s)" % (title, status))
    if keys:
        out = {k: out.get(k) for k in keys if k in out}
    print(json.dumps(out, ensure_ascii=False, indent=1)[:4000])


def line(text):
    print("\n---- %s ----" % text)


def check(cond, message):
    if not cond:
        raise AssertionError("断言失败: " + message)
    print("  ✓ " + message)


def main():
    parser = argparse.ArgumentParser(description="决定刊发 + 公报簿可复跑示例")
    parser.add_argument("--workdir", default=None,
                        help="状态/日志目录（默认新建临时目录）")
    args = parser.parse_args()
    workdir = args.workdir or tempfile.mkdtemp(prefix="council-pub-demo-")
    os.makedirs(workdir, exist_ok=True)
    gz_state = os.path.join(workdir, "gazette_state.json")
    co_state = os.path.join(workdir, "council_state.json")
    gz_port_file = os.path.join(workdir, "gazette.port")
    co_port_file = os.path.join(workdir, "council.port")
    gz_log_path = os.path.join(workdir, "gazette.log")
    co_log_path = os.path.join(workdir, "council.log")
    gz_log = open(gz_log_path, "ab", buffering=0)
    co_log = open(co_log_path, "ab", buffering=0)
    procs = []

    def spawn_gazette(port):
        cmd = [sys.executable, os.path.join(HERE, "gazette_server.py"),
               "--host", "127.0.0.1", "--port", str(port),
               "--state", gz_state, "--port-file", gz_port_file]
        p = subprocess.Popen(cmd, cwd=HERE, stdout=gz_log, stderr=subprocess.STDOUT)
        procs.append(p)
        return p

    def spawn_council(port, gz_url):
        cmd = [sys.executable, os.path.join(HERE, "server.py"),
               "--host", "127.0.0.1", "--port", str(port),
               "--state", co_state, "--gazette-url", gz_url,
               "--port-file", co_port_file]
        p = subprocess.Popen(cmd, cwd=HERE, stdout=co_log, stderr=subprocess.STDOUT)
        procs.append(p)
        return p

    def restart(p, spawn):
        p.terminate()
        try:
            p.wait(timeout=10)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait(timeout=10)
        procs.remove(p)
        return spawn()

    gz_port_arg = 0
    co_port_arg = 0
    try:
        print("决定刊发 / 公报簿示例  工作目录: %s" % workdir)
        gz_proc = spawn_gazette(gz_port_arg)
        gp = read_port_file(gz_port_file)
        G = Client("http://127.0.0.1:%d" % gp)
        wait_health(G, "gazette")
        print("公报簿进程已启动: http://127.0.0.1:%d  state=%s" % (gp, gz_state))

        co_proc = spawn_council(co_port_arg, "http://127.0.0.1:%d" % gp)
        cp = read_port_file(co_port_file)
        C = Client("http://127.0.0.1:%d" % cp)
        wait_health(C, "council")
        print("议事会服务进程已启动: http://127.0.0.1:%d  state=%s" % (cp, co_state))

        cid = "pub-demo"
        # -- 备齐一份已封票且通过的动议（最小世界：1 片区/1 场次/1 席） ------
        line("0. 议事会备齐案件与已封票通过的动议 M-DEC")
        st, out = C.post("/cases", {
            "op_id": "open-pub-demo", "case_id": cid,
            "notice_text": "步行街改造正式决定刊发演示", "start_minute": 0,
            "boards": ["A"],
            "districts": [{"district_id": "D", "boards": ["A"],
                           "min_boards": 1, "required_minutes": 1}]})
        check(st == 201, "开案 HTTP %d" % st)
        C.post("/clock", {"minute": 5})
        st, out = C.post("/cases/%s/reports" % cid, {
            "op_id": "rep-1", "group_id": 1, "lo": 1, "hi": 2,
            "changes": {"A": "displaying"}})
        check(st == 201, "证据登记 HTTP %d" % st)
        st, out = C.post("/cases/%s/stops" % cid,
                         {"op_id": "stop-1", "district_id": "D"})
        check(st == 201, "停收凭据 HTTP %d" % st)
        st, out = C.post("/cases/%s/sessions" % cid, {
            "op_id": "ses-1", "session_id": "H", "start_minute": 20,
            "end_minute": 40, "capacity": 1})
        check(st == 201, "登记场次 HTTP %d" % st)
        st, out = C.post("/cases/%s/papers" % cid, {
            "op_id": "paper-1", "paper_id": "P1", "district_id": "D", "minute": 4})
        check(st in (200, 201), "纸件受理 HTTP %d" % st)
        st, out = C.post("/cases/%s/seats" % cid, {
            "op_id": "seat-1", "seat_id": "S1", "paper_id": "P1",
            "representative_id": "R1", "session_id": "H"})
        check(st == 201, "确认席位 HTTP %d" % st)
        C.post("/clock", {"minute": 20})
        st, out = C.post("/cases/%s/motions" % cid, {
            "op_id": "motion-open", "motion_id": "M-DEC", "session_id": "H",
            "title": "步行街改造方案",
            "text": "是否通过步行街改造及限时通行方案", "quorum": 1})
        check(st == 201, "开设动议 M-DEC HTTP %d" % st)
        st, out = C.post("/cases/%s/motions/M-DEC/votes" % cid, {
            "op_id": "vote-1", "voter_representative_id": "R1",
            "votes": [{"seat_id": "S1", "choice": "赞成"}]})
        check(st == 201 and out["tally"]["passed"], "R1 投赞成，计票通过")
        C.post("/clock", {"minute": 40})
        st, seal = C.post("/cases/%s/motions/M-DEC/seal" % cid,
                          {"op_id": "seal-1"})
        check(st == 200 and seal["result"]["passed"],
              "封票完成且结论 passed=true（保存名册/票/结果）")

        # -- 1. 办事员备草稿 D-LOST：草稿号绑定内容；首次刊发刊号留空 --------
        line("1. 办事员备稿 D-LOST（案件 %s；动议 [M-DEC]；首次刊发，预计替换刊号留空）" % cid)
        st, out = C.post("/cases/%s/publications/drafts" % cid, {
            "op_id": "draft-D-LOST", "draft_id": "D-LOST",
            "motion_ids": ["M-DEC"],
            "body": "街区议事会正式决定：自 2026 年 12 月 10 日起实施步行街"
                    "改造方案，每日 22:00 至次日 06:00 允许应急车辆通行。",
            "expected_previous_issue_no": None})
        show("备稿返回", st, out, keys=("draft",))
        check(st == 201 and out["draft"]["status"] == "prepared", "草稿状态 prepared")

        # -- 2. 装故障：下一次收录提交并落盘后丢弃应答（回执丢失） -----------
        line("2. 给公报簿装一次性故障：inclusion 提交成功后断开连接、不返回 HTTP 应答")
        st, out = G.post("/admin/faults",
                         {"fault": "drop_response", "target": "inclusion", "times": 1})
        check(st == 200 and out["armed"][0]["remaining"] == 1, "故障已武装")

        # -- 3. 送刊：议事会调用公报簿，应答丢失 -> 明确显示待核实 ------------
        line("3. 办事员送刊 D-LOST：公报簿已收录但回执在途中丢失，议事会标记待核实")
        st, sent = C.post("/cases/%s/publications/drafts/D-LOST/send" % cid,
                          {"op_id": "send-D-LOST-1"})
        show("送刊响应（HTTP %s，202=结果未知已落库）" % st, st, sent)
        check(st == 202 and sent["result"] == "pending_verification",
              "送刊返回 202 且草稿状态 pending_verification（待核实）")
        st, detail = C.get("/cases/%s/publications/drafts/D-LOST" % cid)
        check(detail["draft"]["status"] == "pending_verification",
              "草稿详情显示待核实，尝试记录保留传输错误")

        # -- 4. 直接查公报簿：其实已经收录，刊号已分配 -----------------------
        line("4. 绕过议事会直接查公报簿：D-LOST 已收录（回执丢失而非未收录）")
        st, gd = G.get("/gazette/drafts/D-LOST")
        show("公报簿权威草稿记录", st, gd)
        check(st == 200 and gd["state"] == "included", "公报簿侧 D-LOST=included")
        issue_no = gd["issue_no"]
        check(issue_no == "GZ-%s-001" % cid, "首次正式刊号为 %s" % issue_no)
        st, cur = G.get("/gazette/cases/%s/current" % cid)
        check(cur["current_issue_no"] == issue_no, "公报簿现行决定指向 %s" % issue_no)

        # -- 5. 公报簿进程独立重启：同一状态文件，记录仍在 --------------------
        line("5. 独立重启公报簿进程（kill 后用同一 state 文件重新启动）")
        gz_proc = restart(gz_proc, lambda: spawn_gazette(gp))
        G = Client("http://127.0.0.1:%d" % gp)
        wait_health(G, "gazette-restarted")
        st, gd2 = G.get("/gazette/drafts/D-LOST")
        check(st == 200 and gd2["state"] == "included"
              and gd2["issue_no"] == issue_no,
              "公报簿重启后 D-LOST 仍查回同一刊号 %s" % issue_no)

        # -- 6. 议事会服务重启：凭原草稿号续办 --------------------------------
        line("6. 重启议事会服务进程（同一 council_state.json 与同一公报簿地址）")
        co_proc = restart(co_proc, lambda: spawn_council(cp, "http://127.0.0.1:%d" % gp))
        C = Client("http://127.0.0.1:%d" % cp)
        wait_health(C, "council-restarted")
        st, detail = C.get("/cases/%s/publications/drafts/D-LOST" % cid)
        check(detail["draft"]["status"] == "pending_verification",
              "重启后草稿仍为待核实（状态已持久化），草稿号 D-LOST 仍在")

        line("7. 办事员凭原草稿号调用续办：向公报簿查明 -> 确认收录 -> 查回同一刊号")
        st, cont = C.post("/cases/%s/publications/drafts/D-LOST/continue" % cid,
                          {"op_id": "continue-D-LOST-after-restart"})
        show("续办响应", st, cont, keys=("result", "issue_no", "verified", "terminal"))
        check(st == 200 and cont["result"] == "published", "续办确认 published")
        check(cont["issue_no"] == issue_no,
              "查回的正式刊号与回执丢失前公报簿分配的完全一致：%s" % issue_no)
        st, again = C.post("/cases/%s/publications/drafts/D-LOST/continue" % cid,
                           {"op_id": "continue-D-LOST-again"})
        check(again["result"] == "published" and again["issue_no"] == issue_no,
              "再次续办/查询仍是同一刊号；同一草稿最多一个正式刊号")

        st, case_view = C.get("/cases/%s" % cid)
        summ = [d for d in case_view["publication_drafts"] if d["draft_id"] == "D-LOST"][0]
        check(summ["status"] == "published" and summ["issue_no"] == issue_no,
              "案卷查询显示 D-LOST 已收录及刊号")

        # -- 8. 读者在公报簿查现行决定与历史刊号；旧刊按原号可查 -------------
        line("8. 读者视角：公报簿现行决定 / 历史刊号 / 按原刊号查阅")
        st, overview = G.get("/gazette/cases/%s" % cid)
        print("  现行刊号=%s；历史刊号链=%s"
              % (overview["current_issue_no"],
                 [i["issue_no"] for i in overview["issues"]]))
        st, old_issue = G.get("/gazette/cases/%s/issues/%s" % (cid, issue_no))
        check(st == 200 and old_issue["draft_id"] == "D-LOST"
              and old_issue["status"] == "current",
              "按原刊号 %s 可查到 D-LOST 的完整正文与动议来源" % issue_no)
        check(len(old_issue["motion_sources"]) == 1
              and old_issue["motion_sources"][0]["motion_id"] == "M-DEC",
              "刊号记录保存动议来源 M-DEC（含封票通过结果）")

        # -- 9. 更正走新刊：D-FIX 绑定现行 001 -> 收录为 002 ------------------
        line("9. 更正通过新刊办理：草稿 D-FIX 预计替换现行 %s，送刊得 GZ-%s-002"
             % (issue_no, cid))
        st, out = C.post("/cases/%s/publications/drafts" % cid, {
            "op_id": "draft-D-FIX", "draft_id": "D-FIX",
            "motion_ids": ["M-DEC"],
            "body": "更正：步行街夜间限行时段调整为 23:00 至次日 05:00，"
                    "其余内容不变。本更正刊号 %s 替代原刊。" % issue_no,
            "expected_previous_issue_no": issue_no})
        check(st == 201, "更正草稿备稿 HTTP %d" % st)
        st, fix = C.post("/cases/%s/publications/drafts/D-FIX/send" % cid,
                         {"op_id": "send-D-FIX"})
        check(st == 200 and fix["issue_no"] == "GZ-%s-002" % cid,
              "更正收录为 GZ-%s-002" % cid)
        fix_no = fix["issue_no"]
        st, old1 = G.get("/gazette/cases/%s/issues/%s" % (cid, issue_no))
        check(st == 200 and old1["status"] == "superseded"
              and old1["superseded_by"] == fix_no,
              "旧刊 %s 标记被 %s 替代，但仍可按原刊号查阅" % (issue_no, fix_no))
        st, dlost = C.get("/cases/%s/publications/drafts/D-LOST" % cid)
        check(dlost["draft"]["issue_no"] == issue_no,
              "D-LOST 仍只对应其原始刊号 %s（即使该刊已被替代）" % issue_no)

        # -- 10. 两个基于同一前刊 002 的不同草稿至多收录一个 -------------------
        line("10. 竞争：D-R1 与 D-R2 都绑定当时现行 %s，只有先提交者收录" % fix_no)
        for did in ("D-R1", "D-R2"):
            st, out = C.post("/cases/%s/publications/drafts" % cid, {
                "op_id": "draft-" + did, "draft_id": did,
                "motion_ids": ["M-DEC"], "body": "竞争草稿 " + did,
                "expected_previous_issue_no": fix_no})
            check(st == 201, "%s 备稿 HTTP %d" % (did, st))
        st, r1 = C.post("/cases/%s/publications/drafts/D-R1/send" % cid,
                        {"op_id": "send-D-R1"})
        check(st == 200 and r1["issue_no"] == "GZ-%s-003" % cid,
              "D-R1 先收录为 GZ-%s-003" % cid)
        r1_no = r1["issue_no"]
        st, r2 = C.post("/cases/%s/publications/drafts/D-R2/send" % cid,
                        {"op_id": "send-D-R2"})
        show("D-R2 被拒：前刊不符", st, r2)
        check(st == 409 and r2["error"] == "previous_issue_mismatch",
              "D-R2 收到 409 previous_issue_mismatch")
        check(r2["actual_current_issue_no"] == r1_no,
              "拒绝响应告知该案当时现行刊号已是 %s" % r1_no)
        st, dr2 = C.get("/cases/%s/publications/drafts/D-R2" % cid)
        check(dr2["draft"]["status"] == "previous_mismatch",
              "D-R2 最终状态确认为前刊不符（须另按新现行刊号备稿）")

        # -- 11. 撤回一经确认，后来/迟到送刊都办不成 --------------------------
        line("11. 撤回 D-WD（绑定现行 %s）：确认后迟到送刊被拒" % r1_no)
        st, out = C.post("/cases/%s/publications/drafts" % cid, {
            "op_id": "draft-D-WD", "draft_id": "D-WD",
            "motion_ids": ["M-DEC"], "body": "申请撤回的草稿",
            "expected_previous_issue_no": r1_no})
        check(st == 201, "D-WD 备稿 HTTP %d" % st)
        st, wd = C.post("/cases/%s/publications/drafts/D-WD/withdraw" % cid,
                       {"op_id": "withdraw-D-WD", "reason": "草案需重写"})
        check(st == 200 and wd["result"] == "withdrawn"
              and wd["withdrawal_confirmed"] is True, "撤回确认")
        st, late = C.post("/cases/%s/publications/drafts/D-WD/send" % cid,
                          {"op_id": "send-D-WD-late"})
        check(st == 409 and late["error"] == "draft_withdrawn",
              "撤回后的送刊（含迟到重送）被 409 draft_withdrawn 拒绝")
        st, cont_w = C.post("/cases/%s/publications/drafts/D-WD/continue" % cid,
                            {"op_id": "continue-D-WD"})
        check(cont_w["result"] == "withdrawn", "续办查明 D-WD 最终结果为已撤回")

        # -- 12. 已收录草稿收到撤回申请：告知已收录并查回原刊号 ---------------
        line("12. 对已收录的 D-LOST 申请撤回：不办理撤回，明确告知原刊号")
        st, wl = C.post("/cases/%s/publications/drafts/D-LOST/withdraw" % cid,
                        {"op_id": "withdraw-D-LOST"})
        show("撤回已收录草稿的应答", st, wl,
             keys=("result", "withdrawal_confirmed", "withdrawable", "issue_no",
                   "message"))
        check(st == 200 and wl["result"] == "already_published"
              and wl["issue_no"] == issue_no and wl["withdrawable"] is False,
              "撤回申请被告知已收录并查回原刊号 %s" % issue_no)

        # -- 收尾：读者终态核对 ----------------------------------------------
        line("13. 公报簿终态：每案一份现行决定 + 完整历史刊号链")
        st, overview = G.get("/gazette/cases/%s" % cid)
        chain = [i["issue_no"] for i in overview["issues"]]
        print("  历史链（按收录顺序）:", chain)
        print("  现行:", overview["current_issue_no"],
              "| 现行正文:", overview["current"]["body"][:40], "...")
        check(chain == ["GZ-%s-001" % cid, "GZ-%s-002" % cid, "GZ-%s-003" % cid],
              "刊号链为 GZ-...-001→002→003（D-WD 撤回、D-R2 不符均不产生刊号）")
        check(overview["current_issue_no"] == r1_no, "现行决定为 D-R1 的 %s" % r1_no)

        print("\n================================================================")
        print("DEMO_OK draft=D-LOST issue=%s restart=council+gazette continued=same"
              % issue_no)
        print("工作目录（状态与日志，可手动复查）: %s" % workdir)
        print("  公报簿日志: %s" % gz_log_path)
        print("  议事会日志: %s" % co_log_path)
        print("手动复查示例:")
        print("  python3 gazette_server.py --port 8090 --state %s" % gz_state)
        print("  python3 server.py --port 8080 --state %s --gazette-url http://127.0.0.1:8090"
              % co_state)
        print("  curl -s localhost:%d/gazette/cases/%s | python3 -m json.tool"
              % (gp, cid))
        print("  curl -s localhost:%d/cases/%s/publications/drafts/D-LOST | python3 -m json.tool"
              % (cp, cid))
        print("================================================================")
        return 0
    except Exception as exc:
        print("\n演示失败: %r" % exc)
        print("--- 公报簿日志尾部 ---")
        try:
            with open(gz_log_path, "rb") as fh:
                print(fh.read()[-2000:].decode("utf-8", "replace"))
        except OSError:
            pass
        print("--- 议事会日志尾部 ---")
        try:
            with open(co_log_path, "rb") as fh:
                print(fh.read()[-2000:].decode("utf-8", "replace"))
        except OSError:
            pass
        return 1
    finally:
        for p in list(procs):
            p.terminate()
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
        for fh in (gz_log, co_log):
            try:
                fh.close()
            except OSError:
                pass


if __name__ == "__main__":
    sys.exit(main())
