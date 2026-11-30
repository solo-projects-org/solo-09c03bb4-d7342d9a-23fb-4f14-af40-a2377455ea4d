"""种植核查分析引擎。

在每块地的首末季之间检查：
1. 种植日期重叠（任意两季半开区间相交；相邻季首尾相接不算重叠）；
2. 缺报（首末季之间没有现行记录的季）；
3. 轮作超限：
   - 连种上限：同一作物族连续种植季数 > max_consecutive；
   - 最长未种季数：同一作物族在其“首次种植—末次种植”之间，
     连续未种植季数 > max_fallow（首尾之外的空档不纳入，见 README 规则说明）。
凡判定所跨季段包含缺报季的，一律降级为“待补报”，不直接下违规结论。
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


def _check_overlap(records: list[sqlite3.Row]) -> list[dict]:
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


def analyze_plot(plot_id: str, conn) -> dict[str, Any]:
    records = conn.execute(
        """SELECT r.* FROM records r
           JOIN (SELECT plot_id, season, MAX(revision) AS max_rev
                 FROM records WHERE plot_id = ? GROUP BY plot_id, season) m
             ON r.plot_id = m.plot_id AND r.season = m.season
                AND r.revision = m.max_rev
           ORDER BY r.season""",
        (plot_id,),
    ).fetchall()
    if not records:
        return {"status": "ok", "findings": []}

    smin, smax = records[0]["season"], records[-1]["season"]
    by_season = {r["season"]: r for r in records}
    rules = {r["crop_family"]: r for r in conn.execute(
        "SELECT * FROM rules ORDER BY crop_family").fetchall()}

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


def record_hash(plot_id: str, conn) -> str:
    rows = conn.execute(
        """SELECT r.plot_id, r.season, r.revision, r.start_date, r.end_date,
                  r.crop_family
           FROM records r
           JOIN (SELECT plot_id, season, MAX(revision) AS max_rev
                 FROM records WHERE plot_id = ? GROUP BY plot_id, season) m
             ON r.plot_id = m.plot_id AND r.season = m.season
                AND r.revision = m.max_rev
           ORDER BY r.season""",
        (plot_id,),
    ).fetchall()
    payload = [dict(r) for r in rows]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def rule_hash(conn) -> str:
    rows = conn.execute(
        "SELECT crop_family, max_consecutive, max_fallow FROM rules "
        "ORDER BY crop_family").fetchall()
    payload = [dict(r) for r in rows]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()


def list_plot_ids(conn) -> list[str]:
    return [r["plot_id"] for r in conn.execute(
        "SELECT DISTINCT plot_id FROM records ORDER BY plot_id").fetchall()]


def regenerate_conclusions(plot_ids: list[str], conn) -> None:
    """为指定地块生成新结论版本；旧版本保留并取消现行标记。"""
    r_hash_global = rule_hash(conn)
    for plot_id in plot_ids:
        result = analyze_plot(plot_id, conn)
        rh = record_hash(plot_id, conn)
        conn.execute(
            "UPDATE conclusions SET is_current = 0 WHERE plot_id = ?",
            (plot_id,))
        row = conn.execute(
            "SELECT COALESCE(MAX(version), 0) AS v FROM conclusions "
            "WHERE plot_id = ?", (plot_id,)).fetchone()
        conn.execute(
            """INSERT INTO conclusions
               (plot_id, version, status, findings_json, record_hash,
                rule_hash, is_current, confirmed, created_at)
               VALUES (?, ?, ?, ?, ?, ?, 1, 0, ?)""",
            (plot_id, row["v"] + 1, result["status"],
             json.dumps(result["findings"], ensure_ascii=False),
             rh, r_hash_global, utcnow()),
        )
