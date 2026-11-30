"""CSV 导入服务。

规则：
- 同地块同季的更正必须提高修订号；
- 现行版原样重传沿用原结果（不产生新结论版本）；
- 遇到旧版（修订号低于现行）或同版异文，整份退回（全有或全无事务）；
- 全部行通过后才落库，并对受影响地块重新分析。
"""
from __future__ import annotations

import csv
import io
from dataclasses import dataclass, field
from datetime import datetime

from .analyzer import regenerate_conclusions
from .db import get_connection, utcnow

HEADER_MAP = {
    "地块号": "plot_id", "plot_id": "plot_id", "plot": "plot_id",
    "季序号": "season", "season": "season",
    "种植起始日": "start_date", "start_date": "start_date",
    "种植起止日": None,  # 特殊：单列复合日期
    "种植结束日": "end_date", "end_date": "end_date",
    "作物族": "crop_family", "crop_family": "crop_family",
    "family": "crop_family",
    "修订号": "revision", "revision": "revision", "rev": "revision",
}
REQUIRED = {"plot_id", "season", "start_date", "end_date",
            "crop_family", "revision"}


@dataclass
class ImportResult:
    accepted: bool
    row_count: int = 0
    replayed: int = 0
    inserted: int = 0
    affected_plots: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)


def _decode(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gbk"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    raise ValueError("文件编码无法识别，请使用 UTF-8 或 GBK 编码的 CSV")


def _parse_date(value: str, line: int, field_name: str) -> str:
    value = value.strip()
    for fmt in ("%Y-%m-%d", "%Y/%m/%d", "%Y.%m.%d"):
        try:
            return datetime.strptime(value, fmt).date().isoformat()
        except ValueError:
            pass
    raise ValueError(f"第 {line} 行：{field_name} 日期格式无效（应为 YYYY-MM-DD）：{value}")


def parse_csv(raw: bytes) -> list[dict]:
    text = _decode(raw)
    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader)
    except StopIteration:
        raise ValueError("CSV 文件为空")
    header = [h.strip() for h in header]

    combined_idx = None
    col: dict[str, int] = {}
    for idx, h in enumerate(header):
        if h == "种植起止日":
            combined_idx = idx
        elif h in HEADER_MAP and HEADER_MAP[h] is not None:
            col[HEADER_MAP[h]] = idx

    use_combined = False
    if combined_idx is not None and "start_date" not in col and "end_date" not in col:
        use_combined = True
        col["start_date"] = combined_idx
        col["end_date"] = combined_idx

    missing = REQUIRED - set(col)
    if missing:
        labels = {"plot_id": "地块号", "season": "季序号",
                  "start_date": "种植起始日", "end_date": "种植结束日",
                  "crop_family": "作物族", "revision": "修订号"}
        raise ValueError("CSV 表头缺少必需列：" + "、".join(labels[m] for m in sorted(missing)))

    rows: list[dict] = []
    seen: set[tuple[str, int, int]] = set()
    line_no = 1
    for raw_row in reader:
        line_no += 1
        if not raw_row or all(not c.strip() for c in raw_row):
            continue  # 跳过空行
        if len(raw_row) < len(header):
            raw_row = raw_row + [""] * (len(header) - len(raw_row))

        def cell(name: str, row=raw_row) -> str:
            return row[col[name]].strip()

        plot_id = cell("plot_id")
        if not plot_id:
            raise ValueError(f"第 {line_no} 行：地块号不能为空")
        try:
            season = int(cell("season"))
            revision = int(cell("revision"))
        except ValueError:
            raise ValueError(f"第 {line_no} 行：季序号与修订号必须为整数")
        if season < 1 or revision < 1:
            raise ValueError(f"第 {line_no} 行：季序号与修订号必须 >= 1")
        family = cell("crop_family")
        if not family:
            raise ValueError(f"第 {line_no} 行：作物族不能为空")

        if use_combined:
            parts = raw_row[combined_idx].replace("～", "~").split("~")
            if len(parts) != 2:
                raise ValueError(
                    f"第 {line_no} 行：种植起止日应为“起始~结束”格式")
            start = _parse_date(parts[0], line_no, "种植起始日")
            end = _parse_date(parts[1], line_no, "种植结束日")
        else:
            start = _parse_date(cell("start_date"), line_no, "种植起始日")
            end = _parse_date(cell("end_date"), line_no, "种植结束日")
        if end < start:
            raise ValueError(f"第 {line_no} 行：种植结束日不得早于起始日")

        key = (plot_id, season, revision)
        if key in seen:
            raise ValueError(
                f"第 {line_no} 行：文件内重复的地块号/季序号/修订号组合 "
                f"{plot_id}-第{season}季-r{revision}")
        seen.add(key)
        rows.append({
            "plot_id": plot_id, "season": season, "revision": revision,
            "start_date": start, "end_date": end,
            "crop_family": family,
        })

    if not rows:
        raise ValueError("CSV 没有有效数据行")
    return rows


def import_rows(filename: str, rows: list[dict]) -> ImportResult:
    result = ImportResult(accepted=False)
    conn = get_connection()
    try:
        cur = conn.execute(
            "INSERT INTO uploads (filename, status, row_count, message, created_at) "
            "VALUES (?, 'accepted', ?, '', ?)",
            (filename, len(rows), utcnow()))
        upload_id = cur.lastrowid

        inserted, replayed = 0, 0
        affected: set[str] = set()
        for row in rows:
            existing = conn.execute(
                "SELECT * FROM records WHERE plot_id = ? AND season = ? "
                "ORDER BY revision DESC LIMIT 1",
                (row["plot_id"], row["season"])).fetchone()
            if existing is not None:
                if row["revision"] < existing["revision"]:
                    raise ValueError(
                        f"地块 {row['plot_id']} 第{row['season']}季："
                        f"提交修订号 r{row['revision']} 低于现行 r{existing['revision']}（旧版退回）")
                if row["revision"] == existing["revision"]:
                    same = (existing["start_date"] == row["start_date"]
                            and existing["end_date"] == row["end_date"]
                            and existing["crop_family"] == row["crop_family"])
                    if not same:
                        raise ValueError(
                            f"地块 {row['plot_id']} 第{row['season']}季："
                            f"同修订号 r{row['revision']} 内容与存档不一致（同版异文，整份退回）")
                    # 现行版原样重传：沿用原结果
                    replayed += 1
                    continue
            # 同修订号但不是现行（理论上被唯一约束拦截）再兜底
            clash = conn.execute(
                "SELECT 1 FROM records WHERE plot_id = ? AND season = ? AND revision = ?",
                (row["plot_id"], row["season"], row["revision"])).fetchone()
            if clash is not None:
                raise ValueError(
                    f"地块 {row['plot_id']} 第{row['season']}季：修订号 r{row['revision']} 已存在")

            conn.execute(
                """INSERT INTO records
                   (plot_id, season, revision, start_date, end_date,
                    crop_family, upload_id, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                (row["plot_id"], row["season"], row["revision"],
                 row["start_date"], row["end_date"], row["crop_family"],
                 upload_id, utcnow()))
            inserted += 1
            affected.add(row["plot_id"])

        if affected:
            regenerate_conclusions(sorted(affected), conn)
        conn.commit()
        result.accepted = True
        result.row_count = len(rows)
        result.replayed = replayed
        result.inserted = inserted
        result.affected_plots = sorted(affected)
        conn.execute(
            "UPDATE uploads SET message = ? WHERE id = ?",
            (f"新增/更正 {inserted} 行，原样重传 {replayed} 行", upload_id))
        conn.commit()
        return result
    except Exception as exc:
        conn.rollback()
        result.errors.append(str(exc))
        # 记录退回批次（独立事务，避免随业务回滚丢失审计）
        try:
            conn.execute(
                "INSERT INTO uploads (filename, status, row_count, message, created_at) "
                "VALUES (?, 'rejected', ?, ?, ?)",
                (filename, len(rows), str(exc), utcnow()))
            conn.commit()
        except Exception:
            conn.rollback()
        return result
    finally:
        conn.close()


def import_csv(filename: str, raw: bytes) -> ImportResult:
    try:
        rows = parse_csv(raw)
    except Exception as exc:
        result = ImportResult(accepted=False)
        result.errors.append(str(exc))
        conn = get_connection()
        try:
            conn.execute(
                "INSERT INTO uploads (filename, status, row_count, message, created_at) "
                "VALUES (?, 'rejected', 0, ?, ?)",
                (filename, str(exc), utcnow()))
            conn.commit()
        finally:
            conn.close()
        return result
    return import_rows(filename, rows)
