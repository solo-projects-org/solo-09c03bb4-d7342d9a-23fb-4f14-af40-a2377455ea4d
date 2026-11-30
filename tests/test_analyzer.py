"""分析引擎测试：重叠、缺报、连种/未种超限、跨缺报待补报。"""
from app.importer import import_csv
from app.rules_service import update_rule


def _seed(rows_csv: str):
    return import_csv("t.csv", rows_csv.encode("utf-8"))


def test_overlap_and_clean_boundary(client):
    # 相邻季首尾相接（end == next start）不算重叠
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-03-01,2024-06-01,禾本科,1\n"
          "X,2,2024-06-01,2024-09-01,豆科,1\n")
    update_rule("禾本科", 2, 2)
    c = client.get("/api/plots/X").json()
    assert c["status"] == "ok" and c["findings"] == []

    # 同日相交 => 重叠
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,2,2024-05-20,2024-09-01,豆科,2\n")
    c = client.get("/api/plots/X").json()
    types = [f["type"] for f in c["findings"]]
    assert types[0] == "overlap"
    ov = c["findings"][0]
    assert ov["season_from"] == 1 and ov["season_to"] == 2


def test_missing_season_reporting(client):
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-03-01,2024-06-01,禾本科,1\n"
          "X,4,2025-03-01,2025-06-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    missing = [f for f in c["findings"] if f["type"] == "missing"]
    assert len(missing) == 1
    assert missing[0]["season_from"] == 2 and missing[0]["season_to"] == 3


def test_consecutive_limit_violation(client):
    update_rule("禾本科", 2, 2)
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-03-01,禾本科,1\n"
          "X,2,2024-04-01,2024-06-01,禾本科,1\n"
          "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    cons = [f for f in c["findings"] if f["type"] == "consecutive"]
    assert len(cons) == 1
    assert cons[0]["severity"] == "issue"
    assert cons[0]["season_from"] == 1 and cons[0]["season_to"] == 3


def test_consecutive_broken_by_other_family(client):
    update_rule("禾本科", 2, 2)
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-03-01,禾本科,1\n"
          "X,2,2024-04-01,2024-06-01,豆科,1\n"
          "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    assert not [f for f in c["findings"] if f["type"] == "consecutive"]


def test_fallow_limit_violation_between_first_and_last(client):
    update_rule("禾本科", 2, 2)
    # 禾本科：s1 种植，s2/s3 空档（2 季，等于上限），s4 种植 => 不超限
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-03-01,禾本科,1\n"
          "X,2,2024-04-01,2024-06-01,豆科,1\n"
          "X,3,2024-07-01,2024-09-01,豆科,1\n"
          "X,4,2024-10-01,2024-12-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    assert not [f for f in c["findings"] if f["type"] == "fallow"]

    # 再加 s5/s6 豆科（2 季空档，等于上限不超限）、s7 豆科使空档变 3 季、s8 禾本科 => 超限
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,5,2025-01-01,2025-03-01,豆科,1\n"
          "X,6,2025-04-01,2025-06-01,豆科,1\n"
          "X,7,2025-07-01,2025-09-01,豆科,1\n"
          "X,8,2025-10-01,2025-12-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    fallow = [f for f in c["findings"] if f["type"] == "fallow"]
    assert len(fallow) == 1
    assert fallow[0]["severity"] == "issue"
    assert fallow[0]["season_from"] == 5 and fallow[0]["season_to"] == 7


def test_rotation_across_missing_season_is_pending(client):
    update_rule("禾本科", 2, 2)
    # s1、s2 禾本科（连种 2，等于上限），s3 缺报，s4 禾本科 => 跨缺报待补报
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-03-01,禾本科,1\n"
          "X,2,2024-04-01,2024-06-01,禾本科,1\n"
          "X,4,2024-10-01,2024-12-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    cons = [f for f in c["findings"] if f["type"] == "consecutive"]
    assert len(cons) == 1
    assert cons[0]["severity"] == "pending"
    assert cons[0]["season_to"] == 4
    # 缺报本身仍是确定问题
    assert any(f["type"] == "missing" and f["severity"] == "issue"
               for f in c["findings"])


def test_pending_becomes_definitive_after_supplement(client):
    update_rule("禾本科", 2, 2)
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-03-01,禾本科,1\n"
          "X,2,2024-04-01,2024-06-01,禾本科,1\n"
          "X,4,2024-10-01,2024-12-01,禾本科,1\n")
    before = client.get("/api/plots/X").json()
    assert any(f["severity"] == "pending" for f in before["findings"])

    # 补报 s3 为禾本科 => 连种 3 季，确定超限
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    after = client.get("/api/plots/X").json()
    cons = [f for f in after["findings"] if f["type"] == "consecutive"]
    assert cons and all(f["severity"] == "issue" for f in cons)
    assert not any(f["type"] == "missing" for f in after["findings"])


def test_fallow_across_missing_season_is_pending(client):
    update_rule("禾本科", 2, 1)
    # 禾本科 s1 种植，s2 异族，s3 缺报，s4 禾本科：
    # 同族首末之间空档 s2~s3 共 2 季 > 上限 1，且含缺报 => 待补报
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-03-01,禾本科,1\n"
          "X,2,2024-04-01,2024-06-01,豆科,1\n"
          "X,4,2024-10-01,2024-12-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    fallow = [f for f in c["findings"] if f["type"] == "fallow"]
    assert len(fallow) == 1
    assert fallow[0]["severity"] == "pending"
    assert fallow[0]["season_from"] == 2 and fallow[0]["season_to"] == 3

    # 补报 s3 为异族后，空档确定为 2 季 => 转为确定违规
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,3,2024-07-01,2024-09-01,豆科,1\n")
    c = client.get("/api/plots/X").json()
    fallow = [f for f in c["findings"] if f["type"] == "fallow"]
    assert len(fallow) == 1 and fallow[0]["severity"] == "issue"


def test_first_finding_follows_season_order(client):
    update_rule("禾本科", 1, 1)
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-04-01,禾本科,1\n"
          "X,2,2024-03-01,2024-06-01,禾本科,1\n"  # 与 s1 重叠，且连种超限
          "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    c = client.get("/api/plots/X").json()
    # 同季时重叠优先于连种
    assert c["findings"][0]["type"] == "overlap"


def test_rule_change_regenerates_and_keeps_history(client):
    update_rule("禾本科", 5, 5)
    _seed("地块号,季序号,种植起始日,种植结束日,作物族,修订号\n"
          "X,1,2024-01-01,2024-03-01,禾本科,1\n"
          "X,2,2024-04-01,2024-06-01,禾本科,1\n"
          "X,3,2024-07-01,2024-09-01,禾本科,1\n")
    assert client.get("/api/plots/X").json()["status"] == "ok"

    update_rule("禾本科", 1, 1)
    c = client.get("/api/plots/X").json()
    assert c["status"] == "has_issues"

    page = client.get("/plots/X").text
    assert "v2" in page and "v1" in page  # 旧结论保留
