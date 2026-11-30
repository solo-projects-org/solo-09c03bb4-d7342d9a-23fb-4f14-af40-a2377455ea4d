"""作物族规则服务：设置/修改规则并触发全部地块重新分析。"""
from __future__ import annotations

from dataclasses import dataclass

from .analyzer import regenerate_conclusions
from .db import get_connection, utcnow


@dataclass
class RuleResult:
    ok: bool
    message: str = ""
    affected_plots: list[str] = None  # type: ignore[assignment]


def update_rule(crop_family: str, max_consecutive: int,
                max_fallow: int) -> RuleResult:
    crop_family = (crop_family or "").strip()
    if not crop_family:
        return RuleResult(False, "作物族名称不能为空")
    if not (isinstance(max_consecutive, int) and isinstance(max_fallow, int)):
        return RuleResult(False, "连种上限与最长未种季数必须为整数")
    if max_consecutive < 1 or max_fallow < 1:
        return RuleResult(False, "连种上限与最长未种季数必须 >= 1")

    conn = get_connection()
    try:
        old = conn.execute(
            "SELECT * FROM rules WHERE crop_family = ?",
            (crop_family,)).fetchone()
        if old is not None and (old["max_consecutive"] == max_consecutive
                                and old["max_fallow"] == max_fallow):
            return RuleResult(True, "规则无变化，未重新分析", [])

        conn.execute(
            """INSERT INTO rules (crop_family, max_consecutive, max_fallow, updated_at)
               VALUES (?, ?, ?, ?)
               ON CONFLICT(crop_family) DO UPDATE SET
                 max_consecutive = excluded.max_consecutive,
                 max_fallow = excluded.max_fallow,
                 updated_at = excluded.updated_at""",
            (crop_family, max_consecutive, max_fallow, utcnow()))
        conn.execute(
            """INSERT INTO rule_history
               (crop_family, old_max_consecutive, old_max_fallow,
                new_max_consecutive, new_max_fallow, changed_at)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (crop_family,
             old["max_consecutive"] if old else None,
             old["max_fallow"] if old else None,
             max_consecutive, max_fallow, utcnow()))

        plots = [r["plot_id"] for r in conn.execute(
            "SELECT DISTINCT plot_id FROM records ORDER BY plot_id").fetchall()]
        if plots:
            regenerate_conclusions(plots, conn)
        conn.commit()
        return RuleResult(
            True,
            f"规则已保存，{len(plots)} 块地的当前结果已转为待复核",
            plots)
    except Exception as exc:
        conn.rollback()
        return RuleResult(False, f"规则保存失败：{exc}")
    finally:
        conn.close()


def delete_rule(crop_family: str) -> RuleResult:
    conn = get_connection()
    try:
        old = conn.execute(
            "SELECT * FROM rules WHERE crop_family = ?",
            (crop_family,)).fetchone()
        if old is None:
            return RuleResult(False, f"作物族“{crop_family}”没有现行规则")
        conn.execute("DELETE FROM rules WHERE crop_family = ?", (crop_family,))
        conn.execute(
            """INSERT INTO rule_history
               (crop_family, old_max_consecutive, old_max_fallow,
                new_max_consecutive, new_max_fallow, changed_at)
               VALUES (?, ?, ?, NULL, NULL, ?)""",
            (crop_family, old["max_consecutive"], old["max_fallow"], utcnow()))
        plots = [r["plot_id"] for r in conn.execute(
            "SELECT DISTINCT plot_id FROM records ORDER BY plot_id").fetchall()]
        if plots:
            regenerate_conclusions(plots, conn)
        conn.commit()
        return RuleResult(True, f"作物族“{crop_family}”规则已删除并重新分析", plots)
    except Exception as exc:
        conn.rollback()
        return RuleResult(False, f"删除失败：{exc}")
    finally:
        conn.close()
