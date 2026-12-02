#!/usr/bin/env python3
"""端到端冒烟脚本：对真实运行的服务（uvicorn / 容器均可）走一遍业务流程。

用法：
    python scripts/smoke_test.py [BASE_URL]        # 全流程，末尾落盘补录回执
    python scripts/smoke_test.py --replay [BASE_URL]  # 重启后用回执验证原请求重发
默认 BASE_URL=http://127.0.0.1:8000

重点实测：
1. 对调时原考号核对失败 -> 整笔拒绝，归属不变；
2. 查分途中（会话快照固定后）继续交分 -> 旧会话结果不变，新会话取当前结果；
3. 补录冲突（伪造确认号/身份对不上）-> 拒绝且原缺答与已录页不变；
4. 补录页交分并与其他页对调后重发原请求 -> 仍返回首次回执；
   服务重启后再次重发，回执依旧（--replay）。
"""

from __future__ import annotations

import os
import sys
import threading
import time

import httpx

_args = [a for a in sys.argv[1:] if not a.startswith("--")]
BASE = _args[0] if _args else "http://127.0.0.1:8000"
REPLAY_FILE = os.environ.get("SMOKE_REPLAY_FILE", "/tmp/exam_supplement_receipt.txt")
PASS, FAIL = 0, 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  [PASS] {name}")
    else:
        FAIL += 1
        print(f"  [FAIL] {name} {detail}")


def replay_check() -> int:
    """重启后验证：用落盘的确认号重发原补录请求，应返回原回执。"""
    api = httpx.Client(base_url=BASE, timeout=10)
    with open(REPLAY_FILE, encoding="utf-8") as fh:
        confirmation_no, registered_at = fh.read().splitlines()[:2]
    r = api.post("/pages", json={
        "page_no": "p-31", "question_no": "Q1", "student_no": "S3",
        "confirmation_no": confirmation_no,
    })
    check("重启后重发补录请求 -> 200", r.status_code == 200, r.text)
    check("重启后返回原确认号", r.json().get("confirmation_no") == confirmation_no, r.text)
    check("重启后回执时间不变", r.json().get("registered_at") == registered_at, r.text)
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


def main() -> int:
    if "--replay" in sys.argv:
        return replay_check()

    api = httpx.Client(base_url=BASE, timeout=10)

    print("== 0. 健康检查 ==")
    r = api.get("/health")
    check("GET /health -> 200", r.status_code == 200, r.text)

    print("== 1. 录入扫描页 ==")
    # 题 Q1：p-1 属 S1，p-2 属 S2；题 Q2：p-3 属 S1，p-4 属 S2
    for page, q, s in [("p-1", "Q1", "S1"), ("p-2", "Q1", "S2"),
                       ("p-3", "Q2", "S1"), ("p-4", "Q2", "S2")]:
        r = api.post("/pages", json={"page_no": page, "question_no": q, "student_no": s})
        check(f"录入 {page}", r.status_code == 201, r.text)

    r = api.post("/pages", json={"page_no": "p-9", "question_no": "Q1", "student_no": "S1"})
    check("同考号同题再录一页 -> 409", r.status_code == 409, r.text)

    r = api.post("/pages", json={"page_no": "p-1", "question_no": "Q9", "student_no": "S9"})
    check("重复页号 -> 409", r.status_code == 409, r.text)

    print("== 2. 凭页号交分 ==")
    r = api.post("/scores", json={"page_no": "p-1", "score": 10})
    check("p-1 交 10 分 -> 201", r.status_code == 201, r.text)
    r = api.post("/scores", json={"page_no": "p-1", "score": 11})
    check("同页重复交分 -> 409", r.status_code == 409, r.text)
    r = api.post("/scores", json={"page_no": "ghost", "score": 1})
    check("不存在的页交分 -> 404", r.status_code == 404, r.text)

    print("== 3. 对调被拒（原考号核对失败，整笔拒绝）==")
    r = api.post("/swaps", json={
        "page_a": "p-1", "page_b": "p-2",
        "student_a": "S9", "student_b": "S2",  # S9 是错的
    })
    check("错误原考号 -> 422", r.status_code == 422, r.text)
    check("返回信息含整笔拒绝", "整笔拒绝" in r.json().get("detail", ""), r.text)

    owners = {p["page_no"]: p["student_no"] for p in api.get("/overview").json()["pages"]}
    check("拒绝后 p-1 仍属 S1", owners["p-1"] == "S1", str(owners))
    check("拒绝后 p-2 仍属 S2", owners["p-2"] == "S2", str(owners))

    r = api.post("/swaps", json={
        "page_a": "p-1", "page_b": "p-3",
        "student_a": "S1", "student_b": "S1",
    })
    check("不同题对调 -> 422", r.status_code == 422, r.text)

    print("== 4. 正确对调，分数随页走 ==")
    r = api.post("/swaps", json={
        "page_a": "p-1", "page_b": "p-2",
        "student_a": "S1", "student_b": "S2",
    })
    check("正确对调 -> 200", r.status_code == 200, r.text)
    body = r.json()
    check("对调后 p-1 归 S2", body["student_a_after"] == "S2", str(body))
    check("对调后 p-2 归 S1", body["student_b_after"] == "S1", str(body))

    # 对调后晚交分：p-2 现属 S1，交 7 分应记给 S1
    r = api.post("/scores", json={"page_no": "p-2", "score": 7})
    check("晚交 p-2 的 7 分 -> 201", r.status_code == 201, r.text)

    fresh = api.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_s = {x["student_no"]: x for x in fresh["results"]}
    check("S1 总分=7（晚交分归当前所属）", by_s["S1"]["total_score"] == 7, str(by_s["S1"]))
    check("S2 总分=10（已交分随页走）", by_s["S2"]["total_score"] == 10, str(by_s["S2"]))
    check("S1 待阅=[Q2]", by_s["S1"]["pending_questions"] == ["Q2"], str(by_s["S1"]))

    print("== 5. 查分途中交分：旧快照不变，新会话取当前 ==")
    # 先开一个查分会话，固定当前快照（S1=7, S2=10）
    sess = api.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    sid = sess["session_id"]
    check("会话创建成功", bool(sid), str(sess))

    errors: list[str] = []

    def writer():
        try:
            # 翻页期间继续交分：p-3 属 S1，交 5 分
            rr = api.post("/scores", json={"page_no": "p-3", "score": 5})
            if rr.status_code != 201:
                errors.append(f"p-3 交分失败: {rr.text}")
            # 再来一次对调（把 p-1/p-2 换回去）
            rr = api.post("/swaps", json={
                "page_a": "p-1", "page_b": "p-2",
                "student_a": "S2", "student_b": "S1",
            })
            if rr.status_code != 200:
                errors.append(f"二次对调失败: {rr.text}")
        except Exception as exc:  # pragma: no cover
            errors.append(repr(exc))

    t = threading.Thread(target=writer)
    t.start()
    time.sleep(0.2)
    # 主线程同时翻旧会话的页
    old_batch = api.get(f"/query-sessions/{sid}", params={"offset": 0, "limit": 1}).json()
    t.join()
    check("翻页期间写入无报错", not errors, str(errors))
    s1_old = old_batch["results"][0]
    check("旧快照 S1 仍为 7（不受途中交分影响）", s1_old["total_score"] == 7, str(s1_old))
    check("旧快照时间戳不变", old_batch["snapshot_at"] == sess["snapshot_at"], str(old_batch))

    new_sess = api.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_s2 = {x["student_no"]: x for x in new_sess["results"]}
    # 对调换回后：p-1(10分) 回 S1；p-2(7分) 回 S2；p-3(5分) 属 S1
    check("新会话 S1 总分=15（10+5，取当前结果）", by_s2["S1"]["total_score"] == 15, str(by_s2["S1"]))
    check("新会话 S2 总分=7", by_s2["S2"]["total_score"] == 7, str(by_s2["S2"]))
    check("新会话 S1 待阅为空", by_s2["S1"]["pending_questions"] == [], str(by_s2["S1"]))

    print("== 6. 分批与关闭会话 ==")
    b = api.get(f"/query-sessions/{sid}", params={"offset": 1, "limit": 1}).json()
    check("第二批返回 S2", [x["student_no"] for x in b["results"]] == ["S2"], str(b))
    r = api.delete(f"/query-sessions/{sid}")
    check("关闭会话 -> 200", r.status_code == 200, r.text)
    r = api.get(f"/query-sessions/{sid}")
    check("关闭后再查 -> 404", r.status_code == 404, r.text)

    print("== 7. 缺答确认 ==")
    r = api.post("/missing-answers", json={"student_no": "S3", "question_no": "Q1"})
    check("确认 S3/Q1 缺答 -> 201", r.status_code == 201, r.text)
    no3 = r.json().get("confirmation_no", "")
    check("返回确认号", bool(no3), r.text)

    r = api.post("/missing-answers", json={"student_no": "S3", "question_no": "Q1"})
    check("重复确认 -> 200", r.status_code == 200, r.text)
    check("重复确认返回原确认号", r.json().get("confirmation_no") == no3, r.text)

    r = api.post("/missing-answers", json={"student_no": "S1", "question_no": "Q1"})
    check("已有扫描页再确认缺答 -> 409", r.status_code == 409, r.text)

    r = api.post("/pages", json={"page_no": "p-31", "question_no": "Q1", "student_no": "S3"})
    check("已确认缺答时普通录页 -> 409", r.status_code == 409, r.text)

    res = api.post("/query-sessions", json={"student_nos": ["S3"]}).json()["results"][0]
    check("查分单列缺答 Q1", [m["question_no"] for m in res["missing_answers"]] == ["Q1"], str(res))
    check("缺答计零分（总分 0）", res["total_score"] == 0, str(res))
    check("缺答不混入待阅", res["pending_questions"] == [], str(res))

    print("== 8. 补录冲突：原缺答与已录页照旧 ==")
    r = api.post("/pages", json={
        "page_no": "p-31", "question_no": "Q1", "student_no": "S3",
        "confirmation_no": "not-a-real-no",
    })
    check("伪造确认号补录 -> 422", r.status_code == 422, r.text)
    r = api.post("/pages", json={
        "page_no": "p-31", "question_no": "Q1", "student_no": "S4",
        "confirmation_no": no3,
    })
    check("确认号与考号/题号对不上 -> 422", r.status_code == 422, r.text)

    owners = {p["page_no"]: p["student_no"] for p in api.get("/overview").json()["pages"]}
    check("冲突后未生成补录页 p-31", "p-31" not in owners, str(owners))
    res = api.post("/query-sessions", json={"student_nos": ["S3"]}).json()["results"][0]
    check("冲突后缺答仍在", [m["question_no"] for m in res["missing_answers"]] == ["Q1"], str(res))

    print("== 9. 成功补录并转为待阅 ==")
    r = api.post("/pages", json={
        "page_no": "p-31", "question_no": "Q1", "student_no": "S3",
        "confirmation_no": no3,
    })
    check("凭确认号补录 -> 201", r.status_code == 201, r.text)
    receipt = r.json()
    res = api.post("/query-sessions", json={"student_nos": ["S3"]}).json()["results"][0]
    check("补录后缺答清空", res["missing_answers"] == [], str(res))
    check("补录后该题转为待阅", res["pending_questions"] == ["Q1"], str(res))
    r = api.post("/scores", json={"page_no": "p-31", "score": 8})
    check("补录页交 8 分 -> 201", r.status_code == 201, r.text)

    print("== 10. 对调后重发原补录请求：返回原回执 ==")
    # 造同题另一页，与补录页对调
    r = api.post("/pages", json={"page_no": "p-41", "question_no": "Q1", "student_no": "S4"})
    check("录入 S4/Q1 页 p-41 -> 201", r.status_code == 201, r.text)
    r = api.post("/swaps", json={
        "page_a": "p-31", "page_b": "p-41", "student_a": "S3", "student_b": "S4",
    })
    check("补录页对调 -> 200", r.status_code == 200, r.text)

    r = api.post("/pages", json={
        "page_no": "p-31", "question_no": "Q1", "student_no": "S3",
        "confirmation_no": no3,
    })
    check("对调后原请求重发 -> 200", r.status_code == 200, r.text)
    check("重发返回原确认号", r.json().get("confirmation_no") == no3, r.text)
    check("重发返回原回执时间", r.json().get("registered_at") == receipt.get("registered_at"), r.text)
    owners = {p["page_no"]: p["student_no"] for p in api.get("/overview").json()["pages"]}
    check("重发未改变对调结果（p-31 仍属 S4）", owners["p-31"] == "S4", str(owners))

    r = api.post("/pages", json={
        "page_no": "p-32", "question_no": "Q1", "student_no": "S3",
        "confirmation_no": no3,
    })
    check("换页号重发同一确认号 -> 409", r.status_code == 409, r.text)

    # 把回执落盘，供重启后验证
    with open(REPLAY_FILE, "w", encoding="utf-8") as fh:
        fh.write(f"{no3}\n{receipt.get('registered_at', '')}\n")

    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
