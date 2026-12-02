"""接口级测试：录入、交分、对调（含拒绝）、快照分批查分。"""

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture()
def client(temp_db):
    with TestClient(main.app) as c:
        yield c


def _register(client, page_no, question_no, student_no):
    return client.post(
        "/pages",
        json={"page_no": page_no, "question_no": question_no, "student_no": student_no},
    )


def _score(client, page_no, score):
    return client.post("/scores", json={"page_no": page_no, "score": score})


def _seed_two_students_same_question(client):
    """Q1: 页 p-1 属 S1，页 p-2 属 S2；另各录一题 Q2。"""
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    assert _register(client, "p-2", "Q1", "S2").status_code == 201
    assert _register(client, "p-3", "Q2", "S1").status_code == 201
    assert _register(client, "p-4", "Q2", "S2").status_code == 201


# ---------------------------------------------------------------- 录入约束


def test_register_and_duplicate_page(client):
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    r = _register(client, "p-1", "Q2", "S9")
    assert r.status_code == 409
    assert "已录入" in r.json()["detail"]


def test_same_student_same_question_rejected(client):
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    r = _register(client, "p-9", "Q1", "S1")
    assert r.status_code == 409
    assert "同一考号每题只录一页" in r.json()["detail"]


def test_same_student_different_question_ok(client):
    assert _register(client, "p-1", "Q1", "S1").status_code == 201
    assert _register(client, "p-2", "Q2", "S1").status_code == 201


# ---------------------------------------------------------------- 交分


def test_score_requires_existing_page_and_is_once_only(client):
    r = _score(client, "nope", 10)
    assert r.status_code == 404

    _register(client, "p-1", "Q1", "S1")
    assert _score(client, "p-1", 8.5).status_code == 201
    r = _score(client, "p-1", 9)
    assert r.status_code == 409
    assert "已交过分" in r.json()["detail"]


def test_negative_score_rejected(client):
    _register(client, "p-1", "Q1", "S1")
    r = _score(client, "p-1", -1)
    assert r.status_code == 422


# ---------------------------------------------------------------- 对调


def test_swap_success_moves_ownership_and_pending(client):
    _seed_two_students_same_question(client)
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["question_no"] == "Q1"
    assert body["student_a_after"] == "S2"
    assert body["student_b_after"] == "S1"

    ov = client.get("/overview").json()["pages"]
    owners = {p["page_no"]: p["student_no"] for p in ov}
    assert owners["p-1"] == "S2"
    assert owners["p-2"] == "S1"
    # Q2 的两页不受影响
    assert owners["p-3"] == "S1"
    assert owners["p-4"] == "S2"


def test_swap_wrong_original_student_whole_transaction_rejected(client):
    _seed_two_students_same_question(client)
    # 故意把 student_a 写成错误考号
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S9", "student_b": "S2"},
    )
    assert r.status_code == 422
    assert "整笔拒绝" in r.json()["detail"]

    # 整笔拒绝：归属保持原样
    ov = client.get("/overview").json()["pages"]
    owners = {p["page_no"]: p["student_no"] for p in ov}
    assert owners["p-1"] == "S1"
    assert owners["p-2"] == "S2"


def test_swap_different_questions_rejected(client):
    _register(client, "p-1", "Q1", "S1")
    _register(client, "p-2", "Q2", "S2")
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 422
    assert "不同题" in r.json()["detail"]


def test_swap_missing_page_rejected(client):
    _register(client, "p-1", "Q1", "S1")
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "ghost", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 422
    assert "不存在" in r.json()["detail"]


def test_swap_same_page_rejected_by_schema(client):
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-1", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 422


def test_score_follows_page_after_swap_late_submission(client):
    """已交的分随页走；对调后晚交的分也记给当前所属考生。"""
    _seed_two_students_same_question(client)
    # 对调前先给 p-1（原属 S1）交 10 分
    assert _score(client, "p-1", 10).status_code == 201

    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 200
    # 对调后 p-1 属 S2，再晚交 p-2（现属 S1）7 分
    assert _score(client, "p-2", 7).status_code == 201

    sess = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_student = {r["student_no"]: r for r in sess["results"]}
    # S1：p-1 的 10 分已随页走，只剩 p-2 晚交的 7 分
    assert by_student["S1"]["total_score"] == 7
    assert by_student["S2"]["total_score"] == 10
    # Q2 两页均未交分 => 待阅含 Q2
    assert by_student["S1"]["pending_questions"] == ["Q2"]
    assert by_student["S2"]["pending_questions"] == ["Q2"]


# ---------------------------------------------------------------- 快照分批查分


def test_query_session_snapshot_is_fixed_across_batches(client):
    _seed_two_students_same_question(client)
    # 首批取数，固定快照
    created = client.post(
        "/query-sessions", json={"student_nos": ["S1", "S2", "S3"]}
    ).json()
    assert created["snapshot_at"]
    sid = created["session_id"]
    assert [r["student_no"] for r in created["results"]] == ["S1", "S2", "S3"]
    s3 = next(r for r in created["results"] if r["student_no"] == "S3")
    assert s3["registered"] is False

    # 翻页期间继续交分、对调
    assert _score(client, "p-1", 10).status_code == 201
    client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )

    # 后续批次仍读旧快照：看不到新交的分与对调
    batch = client.get(f"/query-sessions/{sid}", params={"offset": 0, "limit": 1}).json()
    assert batch["snapshot_at"] == created["snapshot_at"]
    s1_old = batch["results"][0]
    assert s1_old["student_no"] == "S1"
    assert s1_old["total_score"] == 0  # 快照固定在交分之前
    assert s1_old["pending_questions"] == ["Q1", "Q2"]

    batch2 = client.get(f"/query-sessions/{sid}", params={"offset": 1, "limit": 1}).json()
    assert [r["student_no"] for r in batch2["results"]] == ["S2"]

    # 另开会话取当前结果：能看到 10 分已随 p-1 归 S2
    fresh = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_student = {r["student_no"]: r for r in fresh["results"]}
    assert by_student["S2"]["total_score"] == 10
    assert by_student["S1"]["total_score"] == 0


def test_batch_pagination_beyond_range(client):
    _seed_two_students_same_question(client)
    sid = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()["session_id"]
    r = client.get(f"/query-sessions/{sid}", params={"offset": 99, "limit": 10})
    assert r.status_code == 200
    assert r.json()["results"] == []


def test_close_session_then_get_404(client):
    _seed_two_students_same_question(client)
    sid = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["session_id"]
    assert client.delete(f"/query-sessions/{sid}").status_code == 200
    assert client.get(f"/query-sessions/{sid}").status_code == 404


def test_unknown_session_404(client):
    assert client.get("/query-sessions/deadbeef").status_code == 404


def test_total_and_pending_lifecycle(client):
    _register(client, "p-1", "Q1", "S1")
    _register(client, "p-2", "Q2", "S1")
    _score(client, "p-1", 5)
    sess = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()
    r = sess["results"][0]
    assert r["total_score"] == 5
    assert r["pending_questions"] == ["Q2"]
    _score(client, "p-2", 3)
    fresh = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["results"][0]
    assert fresh["total_score"] == 8
    assert fresh["pending_questions"] == []


def test_writes_during_open_snapshot_do_not_block(client):
    """快照会话打开期间，交分/对调可正常进行且不影响旧会话的读取。"""
    _seed_two_students_same_question(client)
    sid = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()["session_id"]

    # 会话保持打开的同时继续写入
    assert _score(client, "p-3", 4).status_code == 201
    r = client.post(
        "/swaps",
        json={"page_a": "p-1", "page_b": "p-2", "student_a": "S1", "student_b": "S2"},
    )
    assert r.status_code == 200

    old = client.get(f"/query-sessions/{sid}", params={"offset": 0, "limit": 10}).json()
    assert old["results"][0]["total_score"] == 0  # 旧快照不变

    fresh = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()
    by_student = {x["student_no"]: x for x in fresh["results"]}
    assert by_student["S1"]["total_score"] == 4  # p-3 的分仍在 S1 名下


# ---------------------------------------------------------------- 缺答确认 / 补录


def _confirm(client, student_no, question_no):
    return client.post(
        "/missing-answers", json={"student_no": student_no, "question_no": question_no}
    )


def _supplement(client, page_no, question_no, student_no, confirmation_no):
    return client.post(
        "/pages",
        json={
            "page_no": page_no,
            "question_no": question_no,
            "student_no": student_no,
            "confirmation_no": confirmation_no,
        },
    )


def test_confirm_missing_then_query_lists_it_with_zero(client):
    r = _confirm(client, "S1", "Q1")
    assert r.status_code == 201, r.text
    no = r.json()["confirmation_no"]
    assert r.json()["status"] == "missing"
    # 另一题有页未交分，仍待阅；缺答题单列
    _register(client, "p-2", "Q2", "S1")
    res = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["results"][0]
    assert res["registered"] is True
    assert res["total_score"] == 0
    assert res["pending_questions"] == ["Q2"]
    assert [m["question_no"] for m in res["missing_answers"]] == ["Q1"]
    assert res["missing_answers"][0]["confirmation_no"] == no


def test_confirm_missing_rejected_when_page_exists(client):
    _register(client, "p-1", "Q1", "S1")
    r = _confirm(client, "S1", "Q1")
    assert r.status_code == 409
    assert "已有扫描页" in r.json()["detail"]


def test_repeat_confirmation_returns_same_number(client):
    first = _confirm(client, "S1", "Q1")
    second = _confirm(client, "S1", "Q1")
    assert first.status_code == 201
    assert second.status_code == 200
    assert second.json()["confirmation_no"] == first.json()["confirmation_no"]
    # 只留一条确认
    res = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["results"][0]
    assert len(res["missing_answers"]) == 1


def test_supplement_turns_question_into_pending(client):
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    r = _supplement(client, "p-9", "Q1", "S1", no)
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["confirmation_no"] == no
    assert body["page_no"] == "p-9"

    res = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["results"][0]
    assert res["missing_answers"] == []
    assert res["pending_questions"] == ["Q1"]
    ov = {p["page_no"]: p for p in client.get("/overview").json()["pages"]}
    assert ov["p-9"]["supplement_of"] == no
    assert ov["p-9"]["student_no"] == "S1"


def test_supplement_mismatched_student_or_question_rejected(client):
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    assert _supplement(client, "p-9", "Q1", "S2", no).status_code == 422
    assert _supplement(client, "p-9", "Q2", "S1", no).status_code == 422
    # 失败后缺答仍在，且未产生页面
    res = client.post("/query-sessions", json={"student_nos": ["S1", "S2"]}).json()["results"]
    by_s = {x["student_no"]: x for x in res}
    assert [m["question_no"] for m in by_s["S1"]["missing_answers"]] == ["Q1"]
    assert client.get("/overview").json()["page_count"] == 0


def test_supplement_failure_keeps_missing_and_existing_pages(client):
    _register(client, "p-1", "Q2", "S1")
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    # 页号冲突 -> 拒绝
    r = _supplement(client, "p-1", "Q1", "S1", no)
    assert r.status_code == 409
    # 确认号失效/伪造 -> 拒绝
    assert _supplement(client, "p-8", "Q1", "S1", "bogus").status_code == 422

    ov = client.get("/overview").json()
    assert ov["page_count"] == 1  # 原页照旧，未多出补录页
    assert ov["pages"][0]["page_no"] == "p-1"
    res = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["results"][0]
    assert [m["question_no"] for m in res["missing_answers"]] == ["Q1"]
    # 确认号仍可用，换个页号即可补录
    assert _supplement(client, "p-8", "Q1", "S1", no).status_code == 201


def test_ordinary_page_rejected_for_confirmed_missing(client):
    _confirm(client, "S1", "Q1")
    r = _register(client, "p-9", "Q1", "S1")
    assert r.status_code == 409
    assert "已确认为缺答" in r.json()["detail"]
    # 其他考号/其他题不受影响
    assert _register(client, "p-9", "Q1", "S2").status_code == 201
    assert _register(client, "p-10", "Q2", "S1").status_code == 201


def test_resend_after_score_and_swap_returns_original_receipt(client):
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    _register(client, "p-1", "Q1", "S2")
    first = _supplement(client, "p-9", "Q1", "S1", no)
    assert first.status_code == 201
    receipt = first.json()

    # 补录页交分、再与 S2 的同题页对调
    assert _score(client, "p-9", 6).status_code == 201
    sw = client.post(
        "/swaps",
        json={"page_a": "p-9", "page_b": "p-1", "student_a": "S1", "student_b": "S2"},
    )
    assert sw.status_code == 200, sw.text

    # 原请求重发：仍返回首次回执，且不改动现状
    again = _supplement(client, "p-9", "Q1", "S1", no)
    assert again.status_code == 200
    assert again.json()["confirmation_no"] == no
    assert again.json()["page_no"] == "p-9"
    assert again.json()["registered_at"] == receipt["registered_at"]
    owners = {p["page_no"]: p["student_no"] for p in client.get("/overview").json()["pages"]}
    assert owners["p-9"] == "S2"  # 对调结果未被重发覆盖


def test_resend_with_different_identity_rejected(client):
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    assert _supplement(client, "p-9", "Q1", "S1", no).status_code == 201
    # 换页号 / 换考号 / 换题号均拒绝
    assert _supplement(client, "p-10", "Q1", "S1", no).status_code == 409
    assert _supplement(client, "p-9", "Q1", "S2", no).status_code == 409
    assert _supplement(client, "p-9", "Q2", "S1", no).status_code == 409
    # 不同确认号重补同一缺答也必须拒绝（已被补录）
    no2 = "bogus"
    assert _supplement(client, "p-11", "Q1", "S1", no2).status_code == 422


def test_receipt_persists_across_restart(client, temp_db):
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    first = _supplement(client, "p-9", "Q1", "S1", no)
    assert first.status_code == 201

    # 模拟重启：重新打开应用生命周期（重新 init_db 同一文件），新会话表
    from app import services

    services.registry = services.SessionRegistry()
    with TestClient(main.app) as restarted:
        again = _supplement(restarted, "p-9", "Q1", "S1", no)
        assert again.status_code == 200
        assert again.json()["registered_at"] == first.json()["registered_at"]


def test_snapshot_session_keeps_missing_until_supplemented_later(client):
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    old = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()
    sid = old["session_id"]
    assert [m["question_no"] for m in old["results"][0]["missing_answers"]] == ["Q1"]

    # 取数后补录：旧会话仍显示缺答，新会话变为待阅
    assert _supplement(client, "p-9", "Q1", "S1", no).status_code == 201
    old_again = client.get(f"/query-sessions/{sid}").json()
    assert [m["question_no"] for m in old_again["results"][0]["missing_answers"]] == ["Q1"]
    assert old_again["results"][0]["pending_questions"] == []
    fresh = client.post("/query-sessions", json={"student_nos": ["S1"]}).json()["results"][0]
    assert fresh["missing_answers"] == []
    assert fresh["pending_questions"] == ["Q1"]


def test_confirm_missing_after_ordinary_registration_still_rejected(client):
    """补录后该题已有页，再确认缺答仍应拒绝，而非返回旧确认号。"""
    no = _confirm(client, "S1", "Q1").json()["confirmation_no"]
    assert _supplement(client, "p-9", "Q1", "S1", no).status_code == 201
    r = _confirm(client, "S1", "Q1")
    assert r.status_code == 409
    assert "已有扫描页" in r.json()["detail"]
