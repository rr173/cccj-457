"""可复跑的端到端示例：开案 -> 补报 -> 停收 -> 纸件录入 -> 更正失效 -> 重启续办。

运行:  python3 demo.py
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
        req = urllib.request.Request(self.base + urllib.parse.quote(path),
                                     data=data, method=method,
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode("utf-8"))

    def post(self, path, body):
        return self.call("POST", path, body)

    def get(self, path):
        return self.call("GET", path)


def show(title, status, out):
    print("\n### %s  (HTTP %d)" % (title, status))
    print(json.dumps(out, ensure_ascii=False, indent=1))


def main():
    tmpdir = tempfile.mkdtemp(prefix="council-demo-")
    state = os.path.join(tmpdir, "state.json")
    httpd, _ = make_server("127.0.0.1", 0, state)
    port = httpd.server_address[1]
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    c = Client(port)
    print("演示服务器已启动: %s  (状态文件 %s)" % (c.base, state))

    # 1. 开案：三块栏、两个片区 -------------------------------------------------
    status, out = c.post("/cases", {
        "op_id": "open-1", "case_id": "case-1", "notice_text": "道路拓宽方案公示（全文固定）",
        "start_minute": 0, "boards": ["A", "B", "C"],
        "districts": [
            {"district_id": "北片区", "boards": ["A", "B"], "min_boards": 2,
             "required_minutes": 3},
            {"district_id": "南片区", "boards": ["B", "C"], "min_boards": 1,
             "required_minutes": 2},
        ]})
    show("1. 开案", status, out)

    # 2. 时钟推进到 5，登记两组现场动作 ------------------------------------------
    c.post("/clock", {"minute": 5})
    status, out = c.post("/cases/case-1/reports", {
        "op_id": "rep-1", "group_id": 1, "lo": 2, "hi": 4, "changes": {"A": "displaying"}})
    show("2a. 登记动作组 1（栏 A 在 [2,4] 某分钟挂上）", status, out)
    status, out = c.post("/cases/case-1/reports", {
        "op_id": "rep-2", "group_id": 2, "lo": 3, "hi": 5, "changes": {"B": "displaying"}})
    show("2b. 登记动作组 2（栏 B 在 [3,5] 某分钟挂上）", status, out)

    # 3. 矛盾补报整次拒绝 --------------------------------------------------------
    status, out = c.post("/cases/case-1/reports", {
        "op_id": "rep-bad", "group_id": 3, "lo": 0, "hi": 2, "changes": {"A": "empty"}})
    show("3. 矛盾补报（栏 A 的 3 号必须在 1 号之后，但区间只允许 <=2）", status, out)

    # 4. 过早申请停收被拒，给出可行动作分钟与未达标分钟 ---------------------------
    status, out = c.post("/cases/case-1/stops", {"op_id": "stop-early", "district_id": "北片区"})
    show("4. 第 5 分钟申请北片区停收（窗口 [2,4] 无法保证两栏）", status, out)

    # 5. 补登一组“插在已知动作之前”的回报 ----------------------------------------
    status, out = c.post("/cases/case-1/reports", {
        "op_id": "rep-0", "group_id": 0, "lo": 1, "hi": 2, "changes": {"C": "displaying"}})
    show("5. 补登编号 0（排序在已有动作之前，栏 C 在 [1,2] 挂上）", status, out)

    # 6. 时钟到 10，两片区先后停收 ----------------------------------------------
    c.post("/clock", {"minute": 10})
    status, out = c.post("/cases/case-1/stops", {"op_id": "stop-north", "district_id": "北片区"})
    show("6a. 第 10 分钟北片区停收获批（窗口 [7,9] 各分钟必有两栏）", status, out)
    status, out = c.post("/cases/case-1/stops", {"op_id": "stop-south", "district_id": "南片区"})
    show("6b. 南片区停收获批（窗口 [8,9] 必有一栏）", status, out)
    status, out = c.get("/cases/case-1/districts/北片区/status")
    show("6c. 公开查询：北片区当前收件状态", status, out)

    # 7. 纸件录入 ----------------------------------------------------------------
    status, out = c.post("/cases/case-1/papers", {
        "op_id": "paper-1", "paper_id": "P-1", "district_id": "北片区", "minute": 9})
    show("7a. 纸件 P-1（第 9 分钟收到，早于停收签发）受理", status, out)
    status, out = c.post("/cases/case-1/papers", {
        "op_id": "paper-2", "paper_id": "P-2", "district_id": "北片区", "minute": 10})
    show("7b. 纸件 P-2（第 10 分钟收到，已被停收覆盖）拒收", status, out)

    # 8. 幂等：同号同内容重送返回原结果；同号不同内容拒绝 --------------------------
    status, out = c.post("/cases/case-1/papers", {
        "op_id": "paper-1", "paper_id": "P-1", "district_id": "北片区", "minute": 9})
    show("8a. 重送 paper-1（同号同内容）", status, out)
    status, out = c.post("/cases/case-1/papers", {
        "op_id": "paper-1", "paper_id": "P-1", "district_id": "北片区", "minute": 8})
    show("8b. 同号做另一件事（分钟不同）", status, out)

    # 9. 更正（替换整组记录）使北片区凭据失效 -------------------------------------
    status, out = c.post("/cases/case-1/corrections", {
        "op_id": "fix-1", "group_id": 2, "action": "replace",
        "lo": 8, "hi": 10, "changes": {"B": "displaying"}})
    show("9. 更正：栏 B 实际在 [8,10] 才挂上（窗口 [7,9] 不再保证两栏）", status, out)
    status, out = c.get("/cases/case-1/districts/北片区/status")
    show("9b. 北片区立即恢复收件", status, out)
    status, out = c.get("/cases/case-1/districts/南片区/status")
    show("9c. 南片区仍达标，继续停收", status, out)
    status, out = c.get("/cases/case-1/stops/1")
    show("9d. 失效凭据记录原因", status, out)

    # 10. 原先被拒的纸件现在可以再录 ---------------------------------------------
    status, out = c.post("/cases/case-1/papers", {
        "op_id": "paper-2", "paper_id": "P-2", "district_id": "北片区", "minute": 10})
    show("10. 凭据失效后覆盖作废，P-2 用原 op_id 再录成功", status, out)
    status, out = c.get("/cases/case-1/papers/P-2")
    show("10b. 值班人员查回 P-2 首次成功登记", status, out)

    # 11. 撤销该组更正也不行？——撤销组 2 同样无法证明 [7,9] 达标 ------------------
    status, out = c.post("/cases/case-1/corrections", {"op_id": "fix-2", "group_id": 2,
                                                       "action": "revoke"})
    show("11. 再更正：直接撤销组 2（证据版本继续推进）", status, out)

    # 12. 重启后续办 --------------------------------------------------------------
    httpd.shutdown()
    httpd.server_close()
    httpd2, _ = make_server("127.0.0.1", 0, state)
    port2 = httpd2.server_address[1]
    threading.Thread(target=httpd2.serve_forever, daemon=True).start()
    c2 = Client(port2)
    status, out = c2.get("/cases/case-1/districts/南片区/status")
    show("12a. 重启后南片区仍在停收", status, out)
    status, out = c2.get("/cases/case-1/stops")
    show("12b. 重启后查回过去的停收记录", status, out)
    status, out = c2.post("/cases/case-1/stops", {"op_id": "stop-north", "district_id": "北片区"})
    show("12c. 重启后重送同号停收申请，返回原结果", status, out)
    httpd2.shutdown()
    httpd2.server_close()
    print("\n演示结束。状态文件保留在 %s" % state)


if __name__ == "__main__":
    main()
