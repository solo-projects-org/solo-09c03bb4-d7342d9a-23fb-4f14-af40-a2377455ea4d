"""FastAPI 网页入口：导入、规则维护、地块核查、复核确认、历史查询。"""
from __future__ import annotations

import json
import os
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from itsdangerous import BadSignature, URLSafeSerializer

from . import analyzer, comparison, rules_service
from .db import get_connection, init_db, utcnow
from .importer import import_csv

BASE_DIR = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))
templates.env.filters["from_json"] = json.loads


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    secret = os.environ.get("APP_SECRET", "dev-only-secret-change-me")
    app.state.signer = URLSafeSerializer(secret, salt="agri-session")
    yield


app = FastAPI(title="种植季报核查平台", lifespan=lifespan)


def _session(self) -> dict:
    return self.scope.setdefault("session", {})


Request.session = property(_session)  # type: ignore[attr-defined]


def _flash(request: Request, level: str, msg: str) -> None:
    request.session.setdefault("flashes", []).append({"level": level, "msg": msg})


def _pop_flashes(request: Request) -> list[dict]:
    return request.session.pop("flashes", [])


@app.middleware("http")
async def session_middleware(request: Request, call_next):
    # 轻量级签名 cookie 会话，仅用于一次性提示消息
    cookie = request.cookies.get("agri_session")
    if cookie:
        try:
            request.scope["session"] = request.app.state.signer.loads(cookie)
        except BadSignature:
            request.scope["session"] = {}
    else:
        request.scope["session"] = {}
    response = await call_next(request)
    data = request.scope.get("session", {})
    if data:
        response.set_cookie(
            "agri_session", request.app.state.signer.dumps(data),
            httponly=True, samesite="lax")
    else:
        response.delete_cookie("agri_session")
    return response


def _current_conclusion(conn, plot_id: str):
    return conn.execute(
        "SELECT * FROM conclusions WHERE plot_id = ? AND is_current = 1",
        (plot_id,)).fetchone()


def _plot_overview_row(conn, plot_id: str) -> dict:
    conc = _current_conclusion(conn, plot_id)
    rec = conn.execute(
        "SELECT MIN(season) AS smin, MAX(season) AS smax, COUNT(*) AS n "
        "FROM (SELECT DISTINCT season FROM records WHERE plot_id = ?)",
        (plot_id,)).fetchone()
    findings = json.loads(conc["findings_json"]) if conc else []
    pending = any(f["severity"] == "pending" for f in findings)
    review_state = "confirmed" if conc and conc["confirmed"] else "pending_review"
    return {
        "plot_id": plot_id,
        "seasons": f"{rec['smin']}~{rec['smax']}" if rec["smin"] else "-",
        "season_count": rec["n"],
        "status": conc["status"] if conc else "ok",
        "issue_count": len(findings),
        "pending_count": sum(1 for f in findings if f["severity"] == "pending"),
        "has_pending": pending,
        "review_state": review_state,
        "version": conc["version"] if conc else 0,
        "confirmed_at": conc["confirmed_at"] if conc else None,
    }


# ---------------- 页面路由 ----------------

@app.get("/", response_class=HTMLResponse)
def dashboard(request: Request):
    conn = get_connection()
    try:
        plots = [_plot_overview_row(conn, p) for p in analyzer.list_plot_ids(conn)]
        uploads = conn.execute(
            "SELECT * FROM uploads ORDER BY id DESC LIMIT 10").fetchall()
        need_attention = [p for p in plots
                          if p["review_state"] == "pending_review"
                          and (p["status"] == "has_issues" or p["has_pending"])]
        return templates.TemplateResponse(request, "dashboard.html", {
            "plots": plots,
            "uploads": uploads,
            "need_attention": need_attention,
            "flashes": _pop_flashes(request),
        })
    finally:
        conn.close()


@app.get("/upload", response_class=HTMLResponse)
def upload_page(request: Request):
    return templates.TemplateResponse(request, "upload.html", {
        "flashes": _pop_flashes(request)})


@app.post("/upload")
async def upload_csv(request: Request, file: UploadFile):
    raw = await file.read()
    if not raw:
        _flash(request, "error", "上传文件为空")
        return RedirectResponse("/upload", status_code=303)
    result = import_csv(file.filename or "未命名.csv", raw)
    if result.accepted:
        msg = (f"导入成功：共 {result.row_count} 行，新增/更正 {result.inserted} 行，"
               f"原样重传 {result.replayed} 行。")
        if result.affected_plots:
            msg += f"受影响地块：{'、'.join(result.affected_plots)}，当前结果待复核。"
        else:
            msg += "无数据变化，沿用原结论。"
        _flash(request, "ok", msg)
    else:
        _flash(request, "error", "整份退回：" + "；".join(result.errors))
    return RedirectResponse("/upload", status_code=303)


@app.get("/rules", response_class=HTMLResponse)
def rules_page(request: Request):
    conn = get_connection()
    try:
        rules = conn.execute(
            "SELECT * FROM rules ORDER BY crop_family").fetchall()
        families = [r["crop_family"] for r in conn.execute(
            "SELECT DISTINCT crop_family FROM records ORDER BY crop_family"
        ).fetchall()]
        history = conn.execute(
            "SELECT * FROM rule_history ORDER BY id DESC LIMIT 30").fetchall()
        missing = [f for f in families
                   if f not in {r["crop_family"] for r in rules}]
        return templates.TemplateResponse(request, "rules.html", {
            "rules": rules,
            "families_without_rule": missing,
            "history": history,
            "flashes": _pop_flashes(request),
        })
    finally:
        conn.close()


@app.post("/rules")
def rules_submit(request: Request, crop_family: str = Form(...),
                 max_consecutive: int = Form(...),
                 max_fallow: int = Form(...)):
    result = rules_service.update_rule(crop_family, max_consecutive, max_fallow)
    _flash(request, "ok" if result.ok else "error", result.message)
    return RedirectResponse("/rules", status_code=303)


@app.post("/rules/delete")
def rules_delete(request: Request, crop_family: str = Form(...)):
    result = rules_service.delete_rule(crop_family)
    _flash(request, "ok" if result.ok else "error", result.message)
    return RedirectResponse("/rules", status_code=303)


@app.get("/plots/{plot_id}", response_class=HTMLResponse)
def plot_detail(request: Request, plot_id: str):
    conn = get_connection()
    try:
        records = conn.execute(
            """SELECT r.* FROM records r
               JOIN (SELECT plot_id, season, MAX(revision) AS max_rev
                     FROM records WHERE plot_id = ? GROUP BY plot_id, season) m
                 ON r.plot_id = m.plot_id AND r.season = m.season
                    AND r.revision = m.max_rev
               ORDER BY r.season""", (plot_id,)).fetchall()
        all_revisions = conn.execute(
            "SELECT * FROM records WHERE plot_id = ? ORDER BY season, revision",
            (plot_id,)).fetchall()
        conclusion = _current_conclusion(conn, plot_id)
        findings = json.loads(conclusion["findings_json"]) if conclusion else []
        history = conn.execute(
            "SELECT * FROM conclusions WHERE plot_id = ? ORDER BY version DESC",
            (plot_id,)).fetchall()
        rules = conn.execute("SELECT * FROM rules ORDER BY crop_family").fetchall()
        basis_versions = {
            row["conclusion_id"]: row for row in conn.execute(
                "SELECT * FROM conclusion_basis").fetchall()}
        family_options = _comparison_family_options(conn, plot_id)
        return templates.TemplateResponse(request, "plot.html", {
            "plot_id": plot_id,
            "records": records,
            "all_revisions": all_revisions,
            "conclusion": conclusion,
            "findings": findings,
            "history": history,
            "basis_versions": basis_versions,
            "family_options": family_options,
            "rules": rules,
            "flashes": _pop_flashes(request),
        })
    finally:
        conn.close()


@app.post("/plots/{plot_id}/confirm")
def confirm_plot(request: Request, plot_id: str):
    conn = get_connection()
    try:
        conc = _current_conclusion(conn, plot_id)
        if conc is None:
            _flash(request, "error", "该地块尚无分析结论，无法确认")
            return RedirectResponse(f"/plots/{plot_id}", status_code=303)

        conn.execute("UPDATE conclusions SET confirm_attempts = confirm_attempts + 1 "
                     "WHERE id = ?", (conc["id"],))
        live_rec_hash = analyzer.record_hash(plot_id, conn)
        live_rule_hash = analyzer.rule_hash(conn)
        if live_rec_hash != conc["record_hash"] or live_rule_hash != conc["rule_hash"]:
            conn.commit()
            _flash(request, "error",
                   "确认被退回：自本版结论生成以来，种植记录或轮作规则已变更，"
                   "系统已生成新版待复核结论，请重新查看后再确认。")
            return RedirectResponse(f"/plots/{plot_id}", status_code=303)

        conn.execute(
            "UPDATE conclusions SET confirmed = 1, confirmed_at = ? WHERE id = ?",
            (utcnow(), conc["id"]))
        conn.commit()
        _flash(request, "ok",
               f"地块 {plot_id} 第 {conc['version']} 版结论已复核确认。")
        return RedirectResponse(f"/plots/{plot_id}", status_code=303)
    finally:
        conn.close()


@app.get("/plots/{plot_id}/versions/{version}", response_class=HTMLResponse)
def conclusion_version(request: Request, plot_id: str, version: int):
    conn = get_connection()
    try:
        conc = conn.execute(
            "SELECT * FROM conclusions WHERE plot_id = ? AND version = ?",
            (plot_id, version)).fetchone()
        if conc is None:
            return HTMLResponse("结论版本不存在", status_code=404)
        findings = json.loads(conc["findings_json"])
        basis = analyzer.get_basis(conn, conc["id"])
        basis_rules = analyzer.load_rule_snapshot(conn, basis["rule_hash"]) if basis else None
        basis_records = analyzer.load_basis_records(conn, basis) if basis else None
        return templates.TemplateResponse(request, "version.html", {
            "plot_id": plot_id,
            "conc": conc, "findings": findings,
            "basis": basis, "basis_rules": basis_rules,
            "basis_records": basis_records,
        })
    finally:
        conn.close()


def _comparison_family_options(conn, plot_id: str) -> list[str]:
    """可选作物族：当前记录 ∪ 两版依据快照中出现过的作物族。"""
    families = {r["crop_family"] for r in conn.execute(
        "SELECT DISTINCT crop_family FROM records WHERE plot_id = ?",
        (plot_id,)).fetchall()}
    for basis in conn.execute(
            """SELECT b.record_snapshot_json FROM conclusion_basis b
               JOIN conclusions c ON c.id = b.conclusion_id
               WHERE c.plot_id = ?""", (plot_id,)).fetchall():
        ids = json.loads(basis["record_snapshot_json"])
        if not ids:
            continue
        placeholders = ",".join("?" for _ in ids)
        for r in conn.execute(
                f"SELECT DISTINCT crop_family FROM records WHERE id IN ({placeholders})",
                ids).fetchall():
            families.add(r["crop_family"])
    return sorted(families)


def _load_two_versions(conn, plot_id: str, old_version: int, new_version: int):
    old_conc = conn.execute(
        "SELECT * FROM conclusions WHERE plot_id = ? AND version = ?",
        (plot_id, old_version)).fetchone()
    new_conc = conn.execute(
        "SELECT * FROM conclusions WHERE plot_id = ? AND version = ?",
        (plot_id, new_version)).fetchone()
    return old_conc, new_conc


@app.get("/plots/{plot_id}/compare", response_class=HTMLResponse)
def compare_page(request: Request, plot_id: str,
                 old: int | None = None, new: int | None = None,
                 family: str | None = None):
    conn = get_connection()
    try:
        versions = conn.execute(
            "SELECT id, version, created_at, is_current FROM conclusions "
            "WHERE plot_id = ? ORDER BY version", (plot_id,)).fetchall()
        families = _comparison_family_options(conn, plot_id)
        data = None
        error = None
        if old is not None and new is not None and family:
            if old == new:
                error = "请选择两个不同的结论版本进行对照。"
            elif not families:
                error = "该地块暂无可对照的作物族。"
            else:
                old_conc, new_conc = _load_two_versions(conn, plot_id, old, new)
                if old_conc is None or new_conc is None:
                    error = "所选结论版本不存在，请重新选择。"
                elif family not in families:
                    error = f"所选作物族“{family}”在该地块两版记录中均不存在。"
                else:
                    data = comparison.build_comparison(
                        conn, plot_id, old_conc, new_conc, family)
        return templates.TemplateResponse(request, "compare.html", {
            "plot_id": plot_id,
            "versions": versions,
            "families": families,
            "sel_old": old, "sel_new": new, "sel_family": family,
            "data": data, "error": error,
            "flashes": _pop_flashes(request),
        })
    finally:
        conn.close()


@app.get("/api/plots/{plot_id}/compare")
def api_compare(plot_id: str, old: int, new: int, family: str):
    conn = get_connection()
    try:
        old_conc, new_conc = _load_two_versions(conn, plot_id, old, new)
        if old_conc is None or new_conc is None:
            return JSONResponse({"detail": "结论版本不存在"}, status_code=404)
        if old == new:
            return JSONResponse({"detail": "两版版本号不能相同"}, status_code=400)
        data = comparison.build_comparison(conn, plot_id, old_conc, new_conc, family)
        return JSONResponse(data)
    finally:
        conn.close()


@app.get("/history", response_class=HTMLResponse)
def history_page(request: Request):
    conn = get_connection()
    try:
        uploads = conn.execute(
            "SELECT * FROM uploads ORDER BY id DESC LIMIT 50").fetchall()
        conclusions = conn.execute(
            "SELECT * FROM conclusions ORDER BY id DESC LIMIT 50").fetchall()
        return templates.TemplateResponse(request, "history.html", {
            "uploads": uploads,
            "conclusions": conclusions,
            "flashes": _pop_flashes(request),
        })
    finally:
        conn.close()


# ---------------- 只读 JSON API（供自测/集成用） ----------------

@app.get("/api/plots")
def api_plots():
    conn = get_connection()
    try:
        return JSONResponse([
            _plot_overview_row(conn, p) for p in analyzer.list_plot_ids(conn)])
    finally:
        conn.close()


@app.get("/api/plots/{plot_id}")
def api_plot(plot_id: str):
    conn = get_connection()
    try:
        conc = _current_conclusion(conn, plot_id)
        if conc is None:
            return JSONResponse({"detail": "地块不存在"}, status_code=404)
        return JSONResponse({
            "plot_id": plot_id,
            "version": conc["version"],
            "status": conc["status"],
            "confirmed": bool(conc["confirmed"]),
            "confirm_attempts": conc["confirm_attempts"],
            "findings": json.loads(conc["findings_json"]),
        })
    finally:
        conn.close()
