"""种植核查分析引擎。

在每块地的首末季之间检查：
1. 种植日期重叠（任意两季半开区间相交；相邻季首尾相接不算重叠）；
2. 缺报（首末季之间没有现行记录的季）；
3. 轮作超限：
   - 连种上限：同一作物族连续种植季数 > max_consecutive；
   - 最长未种季数：同一作物族在其“首次种植—末次种植”之间，
     连续未种植季数 > max_fallow（首尾之外的空档不纳入，见 README 规则说明）。
凡判定所跨季段包含缺报季的，一律降级为“待补报”，不直接下违规结论。

分析核心 :func:`analyze_records` 是纯函数，入参为任意一组季报行与规则行，
因此既能判当前数据，也能用历史快照（结论依据存档）做两版交叉重判。
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from .db import utcnow

# 问题类型排序：重叠 > 缺报 > 连种 > 未种，决定“首个问题”
TYPE_ORDER = {"overlap": 0, "missing": 1, "consecutive": 2, "fallow": 3}
TYPE_LABEL = {
    "overlap": "种植日期重叠",
    "missing": "缺报",
    "consecutive": "连种超限",
    "fallow": "未种超限",
}


def _finding(ftype: str, severity: str, season_from: int, season_to: int,
             crop_family: str | None, message: str) -> dict[str, Any]:
    return {
        "type": ftype,
        "severity": severity,  # issue=违规/问题，pending=待补报
        "season": season_from,
        "season_from": season_from,
        "season_to": season_to,
        "crop_family": crop_family,
        "message": message,
    }


def _check_overlap(records: list[Any]) -> list[dict]:
    out: list[dict] = []
    for i in range(len(records)):
        for j in range(i + 1, len(records)):
            a, b = records[i], records[j]
            # 半开区间相交：首尾相接（下一季起始日 == 上一季结束日）不算重叠
            if a["start_date"] < b["end_date"] and b["start_date"] < a["end_date"]:
                out.append(_finding(
                    "overlap", "issue", a["season"], b["season"], None,
                    f"第{a['season']}季（{a['start_date']}~{a['end_date']}，{a['crop_family']}）"
                    f"与第{b['season']}季（{b['start_date']}~{b['end_date']}，{b['crop_family']}）"
                    f"种植日期重叠",
                ))
    return out


def _check_missing(smin: int, smax: int, by_season: dict[int, Any]) -> list[dict]:
    out: list[dict] = []
    s = smin
    while s <= smax:
        if s not in by_season:
            start = s
            while s <= smax and s not in by_season:
                s += 1
            end = s - 1
            label = f"第{start}季" if start == end else f"第{start}~{end}季"
            out.append(_finding(
                "missing", "issue", start, end, None,
                f"{label}缺少种植季报，需补报",
            ))
        else:
            s += 1
    return out


def _check_consecutive(family: str, limit: int, smin: int, smax: int,
                       by_season: dict[int, Any]) -> list[dict]:
    """连种上限：同族连续种植，遇异族种植确定中断，遇缺报不断开但标待补报。"""
    out: list[dict] = []
    run = 0
    block_start: int | None = None
    pending = False
    emitted = False
    for s in range(smin, smax + 1):
        r = by_season.get(s)
        if r is None:
            if run > 0:
                pending = True
        elif r["crop_family"] == family:
            if run == 0:
                block_start = s
                pending = False
                emitted = False
            run += 1
            if run > limit and not emitted:
                emitted = True
                sev = "pending" if pending else "issue"
                tag = "（跨缺报季，待补报）" if pending else ""
                out.append(_finding(
                    "consecutive", sev, block_start, s, family,
                    f"作物族“{family}”自第{block_start}季起连种至第{s}季，"
                    f"超过连种上限 {limit} 季{tag}",
                ))
        else:
            # 异族种植：确定中断
            run = 0
            block_start = None
            pending = False
            emitted = False
    return out


def _check_fallow(family: str, limit: int, by_season: dict[int, Any]) -> list[dict]:
    """最长未种季数：仅在同族首末两次种植之间的空档上判定。

    逐段扫描同族两次种植之间的空档；任一档期包含缺报季，则该空档的
    超限判定降级为“待补报”。每个空档最多产出一条结论。
    """
    planted = [s for s, r in sorted(by_season.items()) if r["crop_family"] == family]
    out: list[dict] = []
    if len(planted) < 2:
        return out

    first_s, last_s = planted[0], planted[-1]
    gap = 0
    gap_start: int | None = None
    pending = False
    emitted = False
    for s in range(first_s + 1, last_s + 1):
        r = by_season.get(s)
        if r is not None and r["crop_family"] == family:
            # 同族再植：结算当前空档（覆盖“恰好结算时才超限”的情形）
            if gap > limit and not emitted:
                sev = "pending" if pending else "issue"
                tag = "（跨缺报季，待补报）" if pending else ""
                out.append(_finding(
                    "fallow", sev, gap_start, s - 1, family,
                    f"作物族“{family}”第{gap_start}~{s - 1}季连续未种植，"
                    f"超过最长未种季数 {limit} 季{tag}",
                ))
            gap = 0
            gap_start = None
            pending = False
            emitted = False
            continue

        if gap == 0:
            gap_start = s
            emitted = False
        gap += 1
        if r is None:  # 缺报季落在空档内
            pending = True
        if gap > limit and not emitted:
            emitted = True
            sev = "pending" if pending else "issue"
            tag = "（跨缺报季，待补报）" if pending else ""
            out.append(_finding(
                "fallow", sev, gap_start, s, family,
                f"作物族“{family}”自第{gap_start}季起连续未种植至第{s}季，"
                f"超过最长未种季数 {limit} 季{tag}",
            ))
    return out


# ---------------- 纯函数分析核心（可喂任意历史快照） ----------------

def analyze_records(records: list[Any], rules_rows: list[Any]) -> dict[str, Any]:
    """对给定的一组季报行与规则行执行全套核查。

    ``records`` 需按季序升序、每季至多一行；每行含
    ``season/start_date/end_date/crop_family``（sqlite Row 或 dict 均可）。
    ``rules_rows`` 每行含 ``crop_family/max_consecutive/max_fallow``。
    """
    if not records:
        return {"status": "ok", "findings": [], "season_min": None, "season_max": None}

    smin, smax = records[0]["season"], records[-1]["season"]
    by_season = {r["season"]: r for r in records}
    rules = {r["crop_family"]: r for r in rules_rows}

    findings: list[dict] = []
    findings += _check_overlap(records)
    findings += _check_missing(smin, smax, by_season)
    for family, rule in rules.items():
        findings += _check_consecutive(
            family, rule["max_consecutive"], smin, smax, by_season)
        findings += _check_fallow(
            family, rule["max_fallow"], by_season)

    findings.sort(key=lambda f: (f["season_from"], TYPE_ORDER[f["type"]],
                                 f["season_to"], f["crop_family"] or ""))
    return {
        "status": "has_issues" if findings else "ok",
        "findings": findings,
        "season_min": smin,
        "season_max": smax,
    }


def current_record_rows(plot_id: str, conn) -> list[sqlite3.Row]:
    """地块当前现行季报行（每季取最高修订号），按季序升序。"""
    return conn.execute(
        """SELECT r.* FROM records r
           JOIN (SELECT plot_id, season, MAX(revision) AS max_rev
                 FROM records WHERE plot_id = ? GROUP BY plot_id, season) m
             ON r.plot_id = m.plot_id AND r.season = m.season
                AND r.revision = m.max_rev
           ORDER BY r.season""",
        (plot_id,),
    ).fetchall()


def current_rule_rows(conn) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT crop_family, max_consecutive, max_fallow FROM rules "
        "ORDER BY crop_family").fetchall()


def analyze_plot(plot_id: str, conn) -> dict[str, Any]:
    records = current_record_rows(plot_id, conn)
    if not records:
        return {"status": "ok", "findings": []}
    return analyze_records(records, current_rule_rows(conn))


def _hash_payload(payload: list[dict]) -> str:
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def record_hash_from_rows(rows: list[Any]) -> str:
    payload = [{k: r[k] for k in
                ("plot_id", "season", "revision", "start_date", "end_date",
                 "crop_family")} for r in rows]
    return _hash_payload(payload)


def rule_hash_from_rows(rows: list[Any]) -> str:
    payload = [dict(r) for r in rows]
    return _hash_payload(payload)


def record_hash(plot_id: str, conn) -> str:
    return record_hash_from_rows(current_record_rows(plot_id, conn))


def rule_hash(conn) -> str:
    return rule_hash_from_rows(current_rule_rows(conn))


def ensure_rule_snapshot(conn, rule_hash_value: str, rules_rows: list[Any]) -> None:
    """按规则指纹写入规则快照；同一套规则（同指纹）只保留一份。"""
    conn.execute(
        """INSERT INTO rule_snapshots (rule_hash, rules_json, created_at)
           VALUES (?, ?, ?)
           ON CONFLICT(rule_hash) DO NOTHING""",
        (rule_hash_value,
         json.dumps([dict(r) for r in rules_rows], ensure_ascii=False),
         utcnow()))


def load_rule_snapshot(conn, rule_hash_value: str) -> list[dict] | None:
    row = conn.execute(
        "SELECT rules_json FROM rule_snapshots WHERE rule_hash = ?",
        (rule_hash_value,)).fetchone()
    return json.loads(row["rules_json"]) if row else None


def list_plot_ids(conn) -> list[str]:
    return [r["plot_id"] for r in conn.execute(
        "SELECT DISTINCT plot_id FROM records ORDER BY plot_id").fetchall()]


def get_basis(conn, conclusion_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM conclusion_basis WHERE conclusion_id = ?",
        (conclusion_id,)).fetchone()


def load_basis_records(conn, basis: sqlite3.Row) -> list[sqlite3.Row]:
    """按依据存档里的 records 主键取回当时所用的季报修订行（复用既有行）。"""
    ids = json.loads(basis["record_snapshot_json"])
    if not ids:
        return []
    placeholders = ",".join("?" for _ in ids)
    rows = conn.execute(
        f"SELECT * FROM records WHERE id IN ({placeholders})", ids).fetchall()
    by_id = {r["id"]: r for r in rows}
    return [by_id[i] for i in ids if i in by_id]


def regenerate_conclusions(plot_ids: list[str], conn) -> None:
    """为指定地块生成新结论版本，并把当时的季报修订与规则依据一同存档。

    结论、规则快照、依据存档在同一事务内写入：任一环节失败则整体回滚，
    旧结论保持原样（调用方的事务边界保证“失败沿用原结论”）。
    """
    rules_rows = current_rule_rows(conn)
    r_hash_global = rule_hash_from_rows(rules_rows)
    ensure_rule_snapshot(conn, r_hash_global, rules_rows)
    for plot_id in plot_ids:
        records = current_record_rows(plot_id, conn)
        if not records:
            continue
        result = analyze_records(records, rules_rows)
        rh = record_hash_from_rows(records)
        conn.execute(
            "UPDATE conclusions SET is_current = 0 WHERE plot_id = ?",
            (plot_id,))
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM conclusions "
            "WHERE plot_id = ?", (plot_id,)).fetchone()
        cur = conn.execute(
            """INSERT INTO conclusions
               (plot_id, version, status, findings_json, record_hash,
                rule_hash, is_current, confirmed, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?)""",
            (plot_id, row["v"] + 1, result["status"],
             json.dumps(result["findings"], ensure_ascii=False),
             rh, r_hash_global, utcnow()),
        )
        # 依据存档：规则用指纹引用去重后的规则快照；季报复用 records 既有修订行，
        # 只存主键列表，不复制内容。
        conn.execute(
            """INSERT INTO conclusion_basis
               (conclusion_id, rule_hash, record_snapshot_json, created_at)
               VALUES (?, ?, ?, ?)""",
            (cur.lastrowid, r_hash_global,
             json.dumps([r["id"] for r in records]), utcnow()),
        )
