"""两版结论对照引擎。

农情员在地块历史页选择两个结论版本与一个作物族后：
1. 列出两版各自的原判定（只取该作物族的连种判定）；
2. 用“新版季报 + 旧版规则”“旧版季报 + 新版规则”各重判一次；
3. 比较连种问题的季段与状态（待补报 / 确定超限）；
4. 两版结果相同标明“无变化”；有差异时归因——哪一种单项变化
   （仅换季报、仅换规则）就足以得到新版结果；两项单换都不行则标明须合用。

历史结论若没有依据存档（早期仅有指纹的版本），原判定仍可查看，
但交叉重判无法进行，对照结果中给出“缺依据”提示。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from . import analyzer
from .analyzer import TYPE_LABEL


def _consecutive_findings(findings: list[dict], family: str) -> list[dict]:
    return [f for f in findings
            if f.get("type") == "consecutive" and f.get("crop_family") == family]


def _block_key(f: dict) -> tuple[str, int, int]:
    return (f["crop_family"], f["season_from"], f["season_to"])


def _severity_label(sev: str) -> str:
    return "待补报" if sev == "pending" else "确定超限"


def compare_block_sets(old: list[dict], new: list[dict]) -> list[dict]:
    """按（作物族、季段）配对两版连种判定，逐条给出状态变化。"""
    old_map = {_block_key(f): f for f in old}
    new_map = {_block_key(f): f for f in new}
    rows: list[dict] = []
    for key in sorted(set(old_map) | set(new_map)):
        of, nf = old_map.get(key), new_map.get(key)
        family, sfrom, sto = key
        if of and nf:
            change = "unchanged" if of["severity"] == nf["severity"] else "severity"
            rows.append({
                "family": family, "season_from": sfrom, "season_to": sto,
                "old_severity": of["severity"], "new_severity": nf["severity"],
                "old_label": _severity_label(of["severity"]),
                "new_label": _severity_label(nf["severity"]),
                "change": change,
            })
        elif nf:
            rows.append({
                "family": family, "season_from": sfrom, "season_to": sto,
                "old_severity": None, "new_severity": nf["severity"],
                "old_label": "无", "new_label": _severity_label(nf["severity"]),
                "change": "added",
            })
        else:
            rows.append({
                "family": family, "season_from": sfrom, "season_to": sto,
                "old_severity": of["severity"], "new_severity": None,
                "old_label": _severity_label(of["severity"]), "new_label": "无",
                "change": "removed",
            })
    return rows


def _same_consecutive(a: list[dict], b: list[dict]) -> bool:
    norm = lambda fs: sorted(
        (_block_key(f), f["severity"]) for f in fs)
    return norm(a) == norm(b)


@dataclass
class CrossResult:
    label: str
    records_desc: str
    rules_desc: str
    findings: list[dict]
    rule_missing_family: bool


def _cross_run(conn, records_basis, rules_hash: str, family: str,
               label: str, records_desc: str, rules_desc: str) -> CrossResult | None:
    """用一组季报行 + 一个规则快照执行一次重判；快照缺失返回 None。"""
    rules_rows = analyzer.load_rule_snapshot(conn, rules_hash)
    if rules_rows is None:
        return None
    records = analyzer.load_basis_records(conn, records_basis)
    result = analyzer.analyze_records(records, rules_rows)
    missing_family = all(r["crop_family"] != family for r in rules_rows)
    return CrossResult(
        label=label, records_desc=records_desc, rules_desc=rules_desc,
        findings=[dict(f) for f in
                  _consecutive_findings(result["findings"], family)],
        rule_missing_family=missing_family,
    )


def build_comparison(conn, plot_id: str, old_conc, new_conc,
                     family: str) -> dict[str, Any]:
    """构造两版对照数据。old_conc/new_conc 为 conclusions 表行（旧版、新版）。"""
    def version_payload(conc):
        basis = analyzer.get_basis(conn, conc["id"])
        findings = json.loads(conc["findings_json"])
        return {
            "version": conc["version"],
            "created_at": conc["created_at"],
            "has_basis": basis is not None,
            "basis": basis,  # 仅本模块交叉重判内部使用，返回前剔除
            "original": [dict(f) for f in _consecutive_findings(findings, family)],
            "all_findings_count": len(findings),
        }

    old_v = version_payload(old_conc)
    new_v = version_payload(new_conc)

    data: dict[str, Any] = {
        "plot_id": plot_id,
        "family": family,
        "old": {k: v for k, v in old_v.items() if k != "basis"},
        "new": {k: v for k, v in new_v.items() if k != "basis"},
        "cross": None,
        "block_rows": compare_block_sets(old_v["original"], new_v["original"]),
        "no_change": _same_consecutive(old_v["original"], new_v["original"]),
        "type_label": TYPE_LABEL["consecutive"],
    }

    # 任一版缺依据 => 只能看原判定，不能交叉重判
    if not old_v["has_basis"] or not new_v["has_basis"]:
        data["cross_unavailable"] = True
        missing_versions = [
            f"v{v['version']}" for v in (old_v, new_v) if not v["has_basis"]]
        data["missing_basis_versions"] = "、".join(missing_versions)
        return data
    data["cross_unavailable"] = False

    # 交叉一：新版季报 + 旧版规则（只换数据）
    cross_data_only = _cross_run(
        conn, new_v["basis"], old_v["basis"]["rule_hash"], family,
        "新版季报 × 旧版规则（只换季报）",
        f"v{new_conc['version']} 季报修订", f"v{old_conc['version']} 规则依据")
    # 交叉二：旧版季报 + 新版规则（只换规则）
    cross_rule_only = _cross_run(
        conn, old_v["basis"], new_v["basis"]["rule_hash"], family,
        "旧版季报 × 新版规则（只换规则）",
        f"v{old_conc['version']} 季报修订", f"v{new_conc['version']} 规则依据")

    data["cross"] = {
        "data_only": vars(cross_data_only) if cross_data_only else None,
        "rule_only": vars(cross_rule_only) if cross_rule_only else None,
    }

    target = new_v["original"]
    data_only_sufficient = (cross_data_only is not None
                            and _same_consecutive(cross_data_only.findings, target))
    rule_only_sufficient = (cross_rule_only is not None
                            and _same_consecutive(cross_rule_only.findings, target))

    if data["no_change"]:
        attribution = "no_change"
    elif data_only_sufficient and rule_only_sufficient:
        attribution = "either"
    elif data_only_sufficient:
        attribution = "data"
    elif rule_only_sufficient:
        attribution = "rule"
    else:
        attribution = "combined"
    data["attribution"] = attribution
    data["attribution_text"] = {
        "no_change": "两版连种结论一致，无变化。",
        "data": "仅更换季报修订（新版季报 × 旧版规则）即得到新版结果，"
                "本变化由季报更正/补报单独导致。",
        "rule": "仅更换规则（旧版季报 × 新版规则）即得到新版结果，"
                "本变化由规则修改单独导致。",
        "either": "只换季报或只换规则，单项都足以得到新版结果。",
        "combined": "两项单换都不能得到新版结果，须季报修订与规则修改合用才成立。",
    }[attribution]
    return data
