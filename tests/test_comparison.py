"""两版结论对照测试：交叉重判、变化归因、依据存档、快照去重与失败沿用原结论。"""
from app.db import get_connection
from app.rules_service import update_rule

HEADER = "地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"


def _upload(client, content: str, filename: str = "r.csv"):
    return client.post(
        "/upload",
        files={"file": (filename, content.encode("utf-8"), "text/csv")},
        follow_redirects=False,
    )


def _plot_versions(plot_id: str = "X"):
    conn = get_connection()
    rows = conn.execute(
        "SELECT * FROM conclusions WHERE plot_id=? ORDER BY version",
        (plot_id,)).fetchall()
    conn.close()
    return rows


def _compare(client, old: int, new: int, family: str = "禾本科", plot_id: str = "X"):
    resp = client.get(
        f"/api/plots/{plot_id}/compare",
        params={"old": old, "new": new, "family": family})
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_basis_archived_with_each_new_conclusion(client):
    update_rule("禾本科", 5, 5)
    _upload(client, HEADER +
            "X,1,2024-01-01,2024-03-01,禾本科,1\n"
            "X,2,2024-04-01,2024-06-01,禾本科,1\n")
    conn = get_connection()
    conc = conn.execute(
        "SELECT * FROM conclusions WHERE plot_id='X' AND is_current=1").fetchone()
    basis = conn.execute(
        "SELECT * FROM conclusion_basis WHERE conclusion_id=?",
        (conc["id"],)).fetchone()
    conn.close()
    assert basis is not None
    assert basis["rule_hash"] == conc["rule_hash"]
    # 依据引用两条既有 records 主键，不复制内容
    import json
    assert len(json.loads(basis["record_snapshot_json"])) == 2


def test_rule_snapshot_deduplicated_one_copy_per_rule_set(client):
    update_rule("禾本科", 5, 5)
    _upload(client, HEADER + "X,1,2024-01-01,2024-03-01,禾本科,1\n")
    _upload(client, HEADER + "Y,1,2024-01-01,2024-03-01,禾本科,1\n")
    # 同一套规则生成多个结论，规则快照只应有一份
    conn = get_connection()
    snaps = conn.execute(
        "SELECT COUNT(*) AS n FROM rule_snapshots").fetchone()["n"]
    assert snaps == 1
    # 两个结论依据指向同一规则指纹
    hashes = {r["rule_hash"] for r in conn.execute(
        "SELECT DISTINCT rule_hash FROM conclusion_basis").fetchall()}
    conn.close()
    assert hashes and len(hashes) == 1


def test_no_change_when_two_versions_agree(client):
    update_rule("禾本科", 5, 5)
    _upload(client, HEADER + "X,1,2024-01-01,2024-03-01,禾本科,1\n")
    # 不影响连种结论的更正：只改日期，仍只一季、无连种问题
    _upload(client, HEADER + "X,1,2024-01-05,2024-03-05,禾本科,2\n")
    data = _compare(client, 1, 2)
    assert data["no_change"] is True
    assert data["attribution"] == "no_change"
    assert "无变化" in data["attribution_text"]


def test_data_only_attribution_supplement_turns_pending_into_violation(client):
    # 旧版：s1/s2 禾本科（=上限2），s3 缺报，s4 禾本科 => 连种待补报
    update_rule("禾本科", 2, 2)
    _upload(client, HEADER +
            "X,1,2024-01-01,2024-03-01,禾本科,1\n"
            "X,2,2024-04-01,2024-06-01,禾本科,1\n"
            "X,4,2024-10-01,2024-12-01,禾本科,1\n")
    # 新版：补报 s3 禾本科 => 连种 4 季，确定超限（规则未变）
    _upload(client, HEADER + "X,3,2024-07-01,2024-09-01,禾本科,1\n")

    data = _compare(client, 1, 2)
    assert data["no_change"] is False
    assert data["attribution"] == "data"
    # 季段状态比较：旧版跨缺报给待补报段 1~4，补报后新版为确定超限段 1~3
    by_key = {(b["season_from"], b["season_to"]): b for b in data["block_rows"]}
    assert by_key[(1, 4)]["old_severity"] == "pending"
    assert by_key[(1, 4)]["new_severity"] is None  # 该季段在新版消失
    assert by_key[(1, 3)]["new_severity"] == "issue"
    assert by_key[(1, 3)]["old_severity"] is None  # 该季段为新版新增
    # 只换季报（新版季报×旧版规则）即复现新版；只换规则（规则其实相同）仍是待补报
    assert data["cross"]["data_only"]["findings"][0]["severity"] == "issue"
    assert data["cross"]["rule_only"]["findings"][0]["severity"] == "pending"


def test_rule_only_attribution(client):
    # 数据不变：3 季禾本科连种。旧规则上限 5 => 无连种问题；新规则上限 1 => 确定超限
    update_rule("禾本科", 5, 5)
    _upload(client, HEADER +
            "X,1,2024-01-01,2024-03-01,禾本科,1\n"
            "X,2,2024-04-01,2024-06-01,禾本科,1\n"
            "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    update_rule("禾本科", 1, 1)

    data = _compare(client, 1, 2)
    assert data["no_change"] is False
    assert data["attribution"] == "rule"
    # 只换规则（旧版季报×新版规则）即得到新版确定超限
    assert data["cross"]["rule_only"]["findings"][0]["severity"] == "issue"
    # 只换季报（两版数据相同）仍是无连种问题
    assert data["cross"]["data_only"]["findings"] == []
    # 新版原判定确实有确定超限
    assert data["new"]["original"][0]["severity"] == "issue"


def test_combined_attribution_requires_both_changes(client):
    # 严格构造“两项单换都不行，须合用”（矩阵经分析引擎验证）：
    # 旧版数据：s1 禾本科、s2 缺报、s3 禾本科；旧规则连种上限 2。
    #   单季均不超 2，旧版无连种判定。
    update_rule("禾本科", 2, 2)
    _upload(client, HEADER +
            "X,1,2024-01-01,2024-03-01,禾本科,1\n"
            "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    # 新版同时变化：规则收紧到上限 1；补报 s2 禾本科 => s1~s3 连种，
    #   新版确定超限段为 s1~s2。
    update_rule("禾本科", 1, 1)
    _upload(client, HEADER + "X,2,2024-04-01,2024-06-01,禾本科,1\n")

    versions = _plot_versions()
    new_version = versions[-1]["version"]
    data = _compare(client, 1, new_version)
    assert data["no_change"] is False
    assert data["attribution"] == "combined"
    assert "合用" in data["attribution_text"]

    # 只换季报（新数据 × 旧规则上限2）：得到确定超限段 s1~s3，
    #   与新版目标段 s1~s2 不一致 => 单换不足。
    data_only = data["cross"]["data_only"]["findings"]
    assert [(f["severity"], f["season_to"]) for f in data_only] == [("issue", 3)]
    # 只换规则（旧数据 s2 缺报 × 新规则上限1）：跨缺报只能给“待补报”段 s1~s3，
    #   状态与季段都不等于新版确定超限 s1~s2 => 单换不足。
    rule_only = data["cross"]["rule_only"]["findings"]
    assert [(f["severity"], f["season_to"]) for f in rule_only] == [("pending", 3)]
    # 新版原判定：确定超限 s1~s2
    assert [(f["severity"], f["season_from"], f["season_to"])
            for f in data["new"]["original"]] == [("issue", 1, 2)]


def test_legacy_fingerprint_only_version_blocks_cross_judgement(client):
    update_rule("禾本科", 2, 2)
    _upload(client, HEADER +
            "X,1,2024-01-01,2024-03-01,禾本科,1\n"
            "X,2,2024-04-01,2024-06-01,禾本科,1\n"
            "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    # 制造第二个版本
    update_rule("禾本科", 1, 1)
    # 模拟早期结论：删除 v1 的依据存档，只保留指纹
    conn = get_connection()
    v1 = conn.execute(
        "SELECT id FROM conclusions WHERE plot_id='X' AND version=1").fetchone()
    conn.execute("DELETE FROM conclusion_basis WHERE conclusion_id=?", (v1["id"],))
    conn.commit()
    conn.close()

    data = _compare(client, 1, 2)
    assert data["cross_unavailable"] is True
    assert "v1" in data["missing_basis_versions"]
    assert data["cross"] is None
    # 原判定仍可查
    assert "original" in data["old"]
    # 网页也给出缺依据提示
    page = client.get("/plots/X/compare",
                      params={"old": 1, "new": 2, "family": "禾本科"}).text
    assert "缺依据" in page


def test_failed_archiving_keeps_original_conclusion(client, monkeypatch):
    update_rule("禾本科", 2, 2)
    _upload(client, HEADER + "X,1,2024-01-01,2024-03-01,禾本科,1\n")
    before = _plot_versions()
    assert len(before) == 1 and before[0]["is_current"] == 1

    # 让依据存档写入失败：模拟规则快照落库异常，整事务须回滚
    import app.analyzer as az

    def boom(*args, **kwargs):
        raise RuntimeError("simulated archive failure")

    monkeypatch.setattr(az, "ensure_rule_snapshot", boom)
    resp = _upload(client, HEADER + "X,1,2024-01-05,2024-03-05,禾本科,2\n")
    # 导入走整批事务：异常导致本次导入整体退回（303 跳到带红条的上传页）
    assert resp.status_code == 303

    # 注意：先在环境变量仍生效时完成查询，再 undo monkeypatch
    after = _plot_versions()
    # 沿用原结论：仍是 v1 现行，没有产生 v2
    assert len(after) == 1
    assert after[0]["version"] == 1 and after[0]["is_current"] == 1
    # 更正行也随事务回滚，未落地
    conn = get_connection()
    revs = [r["revision"] for r in conn.execute(
        "SELECT revision FROM records WHERE plot_id='X' AND season=1")]
    conn.close()
    assert revs == [1]
    monkeypatch.undo()


def test_compare_page_renders_and_same_version_rejected(client):
    update_rule("禾本科", 2, 2)
    _upload(client, HEADER +
            "X,1,2024-01-01,2024-03-01,禾本科,1\n"
            "X,2,2024-04-01,2024-06-01,禾本科,1\n"
            "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    update_rule("禾本科", 1, 1)
    page = client.get("/plots/X/compare",
                      params={"old": 1, "new": 2, "family": "禾本科"})
    assert page.status_code == 200
    assert "两版结论对照" in page.text and "交叉重判" in page.text

    # 同版对照被拒绝（API 400 / 页面错误提示）
    resp = client.get("/api/plots/X/compare",
                      params={"old": 2, "new": 2, "family": "禾本科"})
    assert resp.status_code == 400
    page = client.get("/plots/X/compare",
                      params={"old": 2, "new": 2, "family": "禾本科"})
    assert "两个不同的结论版本" in page.text


def test_archived_basis_immutable_after_later_changes(client):
    update_rule("禾本科", 2, 2)
    _upload(client, HEADER +
            "X,1,2024-01-01,2024-03-01,禾本科,1\n"
            "X,2,2024-04-01,2024-06-01,禾本科,1\n"
            "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    conn = get_connection()
    v1 = conn.execute(
        "SELECT * FROM conclusions WHERE plot_id='X' AND version=1").fetchone()
    basis1 = conn.execute(
        "SELECT * FROM conclusion_basis WHERE conclusion_id=?",
        (v1["id"],)).fetchone()
    old_rule_hash = basis1["rule_hash"]
    conn.close()

    # 后续改规则 + 更正季报
    update_rule("禾本科", 1, 1)
    _upload(client, HEADER + "X,3,2024-07-05,2024-09-05,禾本科,2\n")

    conn = get_connection()
    basis1_after = conn.execute(
        "SELECT * FROM conclusion_basis WHERE conclusion_id=?",
        (v1["id"],)).fetchone()
    # v1 依据照旧：规则指纹不变，引用的仍是 r1 修订行
    assert basis1_after["rule_hash"] == old_rule_hash
    import json
    ids = json.loads(basis1_after["record_snapshot_json"])
    rows = conn.execute(
        "SELECT revision, crop_family FROM records WHERE id IN ({})".format(
            ",".join("?" for _ in ids)), ids).fetchall()
    conn.close()
    assert all(r["revision"] == 1 for r in rows)
