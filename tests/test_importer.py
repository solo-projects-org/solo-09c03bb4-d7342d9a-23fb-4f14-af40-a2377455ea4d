"""导入修订号规则、整份退回、确认失效与 API 全流程测试。"""


def _upload(client, content: str, filename: str = "r.csv"):
    return client.post(
        "/upload",
        files={"file": (filename, content.encode("utf-8"), "text/csv")},
        follow_redirects=False,
    )


HEADER = "地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"


def test_happy_import_and_dashboard(client):
    r = _upload(client, HEADER + "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    assert r.status_code == 303
    plots = client.get("/api/plots").json()
    assert len(plots) == 1 and plots[0]["plot_id"] == "X"
    assert client.get("/").status_code == 200


def test_identical_reupload_replays_without_new_version(client):
    _upload(client, HEADER + "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    v1 = client.get("/api/plots/X").json()["version"]
    r = _upload(client, HEADER + "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    assert r.status_code == 303
    v2 = client.get("/api/plots/X").json()["version"]
    assert v1 == v2  # 原样重传沿用原结果


def test_old_revision_rejects_whole_file(client):
    _upload(client, HEADER +
            "X,1,2024-03-01,2024-06-01,禾本科,1\n"
            "X,2,2024-07-01,2024-09-01,豆科,1\n")
    # 含一条合法更正 + 一条旧版 => 整份退回，合法更正也不得落库
    r = _upload(client, HEADER +
                "X,2,2024-07-02,2024-09-02,豆科,2\n"
                "X,1,2024-03-01,2024-06-01,禾本科,0\n")
    assert r.status_code == 303
    page = client.get("/upload").text
    assert "整份退回" in page
    # 仍为初版，且 s2 没有 r2
    from app.db import get_connection
    conn = get_connection()
    revs = [row["revision"] for row in conn.execute(
        "SELECT revision FROM records WHERE plot_id='X' AND season=2")]
    conn.close()
    assert revs == [1]
    # 退回批次留痕
    assert client.get("/history").text.count("退回") >= 1


def test_same_revision_different_content_rejected(client):
    _upload(client, HEADER + "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    _upload(client, HEADER + "X,1,2024-03-02,2024-06-02,禾本科,1\n")
    from app.db import get_connection
    conn = get_connection()
    row = conn.execute(
        "SELECT start_date FROM records WHERE plot_id='X' AND season=1 AND revision=1"
    ).fetchone()
    conn.close()
    assert row["start_date"] == "2024-03-01"  # 异文未覆盖原记录


def test_higher_revision_creates_new_version_pending_review(client):
    _upload(client, HEADER + "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    r = client.post("/plots/X/confirm", follow_redirects=False)
    assert r.status_code == 303
    assert client.get("/api/plots/X").json()["confirmed"] is True

    _upload(client, HEADER + "X,1,2024-03-05,2024-06-05,禾本科,2\n")
    c = client.get("/api/plots/X").json()
    assert c["version"] == 2 and c["confirmed"] is False  # 新结论待复核


def test_rule_change_creates_pending_review_version(client):
    from app.rules_service import update_rule
    update_rule("禾本科", 5, 5)
    _upload(client, HEADER +
            "X,1,2024-03-01,2024-06-01,禾本科,1\n"
            "X,2,2024-07-01,2024-09-01,禾本科,1\n"
            "X,3,2024-10-01,2024-12-01,禾本科,1\n")
    client.post("/plots/X/confirm", follow_redirects=False)
    assert client.get("/api/plots/X").json()["confirmed"] is True

    # 规则变更自动生成新版结论，当前结果转为待复核
    update_rule("禾本科", 1, 1)
    c = client.get("/api/plots/X").json()
    assert c["version"] == 2 and c["confirmed"] is False
    assert c["status"] == "has_issues"


def test_confirmation_rejected_when_rule_hash_stale(client):
    from app.rules_service import update_rule
    update_rule("禾本科", 5, 5)
    _upload(client, HEADER + "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    client.post("/plots/X/confirm", follow_redirects=False)

    # 模拟已确认版本所依据的规则事后被替换（指纹不再匹配）
    from app.db import get_connection
    conn = get_connection()
    conn.execute("UPDATE conclusions SET rule_hash = 'stale-hash' "
                 "WHERE plot_id='X' AND is_current=1")
    conn.commit()
    conn.close()

    resp = client.post("/plots/X/confirm", follow_redirects=False)
    assert resp.status_code == 303
    # 退回分支不更新确认时间，只增加尝试次数并给出提示
    follow = client.get("/plots/X")
    assert "确认被退回" in follow.text
    c = client.get("/api/plots/X").json()
    assert c["confirm_attempts"] == 2  # 首次确认 1 次 + 被退回尝试 1 次
    from app.db import get_connection as _g
    conn = _g()
    row = conn.execute(
        "SELECT confirmed_at FROM conclusions WHERE plot_id='X' AND is_current=1"
    ).fetchone()
    conn.close()
    assert row["confirmed_at"] is not None  # 仍是第一次确认留下的时间


def test_confirmation_rejected_after_record_change(client):
    _upload(client, HEADER + "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    client.post("/plots/X/confirm", follow_redirects=False)

    # 直接在库中篡改已确认版本所依据的记录，模拟“确认时记录已变”
    from app.db import get_connection
    conn = get_connection()
    conn.execute("UPDATE records SET crop_family='豆科' WHERE plot_id='X' AND season=1")
    conn.commit()
    conn.close()

    client.post("/plots/X/confirm", follow_redirects=False)
    page = client.get("/plots/X").text
    assert "确认被退回" in page


def test_bad_header_and_bad_date_rejected(client):
    r = _upload(client, "地块号,季序号,作物族,修订号\nX,1,禾本科,1\n")
    assert r.status_code == 303
    assert "整份退回" in client.get("/upload").text

    r = _upload(client, HEADER + "X,1,2024-13-40,2024-06-01,禾本科,1\n")
    assert "整份退回" in client.get("/upload").text


def test_combined_date_column_supported(client):
    r = _upload(client,
                "地块号,季序号,种植起止日,作物族,修订号\n"
                "X,1,2024-03-01~2024-06-01,禾本科,1\n")
    assert r.status_code == 303
    assert client.get("/api/plots").json()[0]["plot_id"] == "X"


def test_duplicate_key_inside_file_rejected(client):
    _upload(client, HEADER +
            "X,1,2024-03-01,2024-06-01,禾本科,1\n"
            "X,1,2024-03-01,2024-06-01,禾本科,1\n")
    assert "整份退回" in client.get("/upload").text
