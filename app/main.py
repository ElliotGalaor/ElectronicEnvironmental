"""HTTP server: REST API + web interface.

Run with:  uvicorn app.main:app --host 0.0.0.0 --port 8000
"""

from __future__ import annotations

import html
import ipaddress
import json
import logging
import os
import re
import sqlite3
import time
import unicodedata
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import quote

from fastapi import Cookie, Depends, FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import AfterValidator, BaseModel, Field

from . import (
    alternates,
    auth,
    captcha,
    datasheet,
    datasheet_ai,
    db,
    eccn,
    editors,
    exemptions,
    history,
    mailer,
    manufacturers,
    svhc,
)
from .analyzer import analyze, parse_classifications
from .importer import IMPORT_FIELDS, detect_import_columns, import_table, plan_table
from .reports import database_csv, report_csv, report_xlsx
from .tables import (
    BOM_FIELDS,
    HEADER_ROW_KEY,
    FileReadError,
    TableError,
    apply_substitutions,
    bom_lines,
    detect_columns,
    modified_bom_csv,
    parse_bom,
    read_rows,
    status_choices,
    status_value_summary,
    table_preview,
)

STATIC = Path(__file__).resolve().parent / "static"
EXAMPLES = Path(__file__).resolve().parent.parent / "examples"   # example BOMs, offered on the home page
MAX_UPLOAD = 10 * 1024 * 1024  # 10 MB
MAX_DATASHEET = 30 * 1024 * 1024  # 30 MB
UPLOAD_TOO_LARGE = "File too large (max 10 MB)"
PDF_TOO_LARGE = "PDF too large (max 30 MB)"

app = FastAPI(
    title="RoHS / REACH Checker",
    description="RoHS 2, RoHS 3 and REACH compliance analysis of a bill of materials (BOM) against a component database.",
    version="2.0.0",
)
log = logging.getLogger("rohs_checker")

# Errors on the server side: a JSON answer the interface understands (X-Error-Kind), so that it can tell the user
# that the site is not working, instead of a bare "Internal Server Error".
DATABASE_DOWN = "The database is not available: the site is not working at the moment."
SERVER_ERROR = "Server error: the site is not working properly at the moment."


@app.exception_handler(sqlite3.Error)
async def database_unavailable(request: Request, exc: sqlite3.Error):
    log.error("Database error on %s %s", request.method, request.url.path, exc_info=exc)
    return JSONResponse({"detail": DATABASE_DOWN}, status_code=503, headers={"X-Error-Kind": "database"})


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError):
    # FastAPI's own answer echoes the received value ("input"), which cannot be encoded when it holds a lone
    # surrogate (JSON escape such as \ud800): leave the value out.
    errors = [{k: v for k, v in e.items() if k not in ("input", "ctx")} for e in exc.errors()]
    return JSONResponse({"detail": errors}, status_code=422)


@app.exception_handler(Exception)
async def server_error(request: Request, exc: Exception):
    # Starlette also logs the traceback of these errors
    return JSONResponse({"detail": SERVER_ERROR}, status_code=500, headers={"X-Error-Kind": "server"})


_BODY_MARGIN = 1024 * 1024        # form fields sent with the file (column mapping, replacements…)
_DISCARD_MAX = 200 * 1024 * 1024  # a refused body is read and discarded up to this size


async def _discard_body(receive) -> None:
    """Reads the rest of a refused request body without keeping it, so that the browser, still sending,
    receives the 413 answer instead of a broken connection."""
    left = _DISCARD_MAX
    while left > 0:
        message = await receive()
        if message["type"] != "http.request" or not message.get("more_body"):
            return
        left -= len(message.get("body", b""))


class UploadLimit:
    """Refuses a request body larger than the upload limit (413) before it is stored.

    Starlette otherwise reads the whole upload (into memory, then a temporary file) before the endpoint can
    look at its size: an 80 MB file would be loaded on a 512 MB instance. A declared size over the limit is
    refused before anything is read; a body sent without its size is counted as it arrives."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        pdf = scope["path"] == "/api/datasheet/extract"
        limit, detail = (MAX_DATASHEET if pdf else MAX_UPLOAD) + _BODY_MARGIN, PDF_TOO_LARGE if pdf else UPLOAD_TOO_LARGE
        declared = dict(scope["headers"]).get(b"content-length", b"")
        if declared.isdigit() and int(declared) > limit:
            await _discard_body(receive)
            return await JSONResponse({"detail": detail}, status_code=413)(scope, receive, send)
        received = 0

        async def counted_receive():
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > limit:
                    if message.get("more_body"):
                        await _discard_body(receive)
                    raise HTTPException(413, detail)  # raised while the form is read: answered by FastAPI
            return message

        await self.app(scope, counted_receive, send)


app.add_middleware(UploadLimit)  # added first: the headers below are also set on its answers
# Answers compressed when the browser accepts it (page, script, JSON lists, analysis results of large BOMs).
# Added before the "http" middlewares below, which stream every answer: it still sees whole answers, so small
# ones are left uncompressed, and the headers those middlewares set are kept.
app.add_middleware(GZipMiddleware, minimum_size=1024)


@app.middleware("http")
async def no_stale_frontend(request, call_next):
    """Force the browser to revalidate the page and its scripts on every load.

    Otherwise a browser may keep an old app.js in cache with a recent index.html,
    and the table columns no longer match the headers.
    """
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


# Content-Security-Policy: scripts, styles, images and requests from the site itself only, plus the Turnstile
# captcha (script and iframe from challenges.cloudflare.com); no inline script or style; no framing by other
# sites (the administrator's Approve button included).
CSP = "; ".join((
    "default-src 'self'",
    "script-src 'self' https://challenges.cloudflare.com",
    "frame-src https://challenges.cloudflare.com",
    "object-src 'none'",
    "base-uri 'none'",
    "form-action 'self'",
    "frame-ancestors 'none'",
))
# The interactive API documentation loads its scripts and styles from a CDN, with inline code: framing only
DOCS_CSP = "frame-ancestors 'none'"


@app.middleware("http")
async def security_headers(request, call_next):
    response = await call_next(request)
    docs = request.url.path in (app.docs_url, app.redoc_url, app.swagger_ui_oauth2_redirect_url)
    response.headers["Content-Security-Policy"] = DOCS_CSP if docs else CSP
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"  # frame-ancestors for older browsers
    # Full addresses never sent to other sites (the captcha still sees the site's origin)
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    if _https(request):
        response.headers["Strict-Transport-Security"] = "max-age=31536000"
    return response


def client_ip(request: Request) -> str:
    """Visitor's address, for the sign-up and sign-in limits and the captcha check: never a value the visitor
    chooses, such as the start of X-Forwarded-For.

    - RRC_CLIENT_IP_HEADER: header set by the hosting's edge proxy, which refuses or overwrites one sent by the
      visitor (CF-Connecting-IP on Render, where Cloudflare is in front of every service);
    - otherwise the address of the connection as uvicorn gives it: behind a proxy whose addresses are listed in
      FORWARDED_ALLOW_IPS, the rightmost X-Forwarded-For entry that is not one of them.
    """
    header = os.environ.get("RRC_CLIENT_IP_HEADER", "").strip()
    if header:
        try:
            return str(ipaddress.ip_address(request.headers.get(header, "").strip()))
        except ValueError:
            pass  # missing header (request that did not go through that proxy): the connection's address
    return request.client.host if request.client else ""


# FORWARDED_ALLOW_IPS="*" makes uvicorn take the leftmost X-Forwarded-For entry, which the visitor writes
if os.environ.get("FORWARDED_ALLOW_IPS", "").strip() == "*" and not os.environ.get("RRC_CLIENT_IP_HEADER", "").strip():
    logging.getLogger("uvicorn.error").warning(
        "FORWARDED_ALLOW_IPS=* trusts the X-Forwarded-For sent by visitors: the sign-up and sign-in limits can be "
        "bypassed. List the proxy's addresses instead, or set RRC_CLIENT_IP_HEADER (docs/GUIDE.md)")


def get_conn():
    conn = db.connect()
    try:
        yield conn
        conn.commit()
    finally:
        conn.close()


def current_user(rrc_session: str | None = Cookie(default=None), conn=Depends(get_conn)) -> dict | None:
    """Signed-in user (session cookie), or None."""
    return auth.user_from_token(conn, rrc_session)


def require_user(user=Depends(current_user)) -> dict:
    if not user:
        raise HTTPException(401, "Sign-in required")
    return user


def require_editor(user=Depends(current_user)) -> dict | None:
    """Database changes: the administrator or an account it approved (anyone with RRC_OPEN_EDITING)."""
    if editors.open_editing():
        return user
    if not user:
        raise HTTPException(401, "Sign in to change the database")
    if not editors.can_edit(user):
        raise HTTPException(403, "Your account cannot change the database yet: request edit access in the Database tab")
    return user


def require_admin(user=Depends(current_user)) -> dict | None:
    """Deleting components: the administrator only (anyone with RRC_OPEN_EDITING)."""
    if editors.open_editing():
        return user
    if not user:
        raise HTTPException(401, "Sign in to change the database")
    if not editors.is_admin(user):
        raise HTTPException(403, "Only the administrator can delete components")
    return user


def require_reviewer(user=Depends(current_user)) -> dict:
    """Edit access requests: decided by the signed-in administrator. The e-mailed link alone is not enough,
    since anyone who gets hold of it (forwarded e-mail, shared screen) could otherwise grant write access."""
    if not user:
        raise HTTPException(401, "Sign in with the administrator's account to review this request")
    if not editors.is_admin(user):
        raise HTTPException(403, "Only the administrator can review edit access requests: "
                                 "sign in with the administrator's account")
    return user


def check_additions(conn, user: dict | None, count: int) -> None:
    try:
        editors.check_additions(conn, user, count)
    except editors.LimitReached as exc:
        # The error cancels the transaction: nothing added by this request is kept
        raise HTTPException(429, str(exc)) from exc
    editors.record_additions(conn, user, count)


Short = Annotated[str, Field(max_length=db.MAX_SHORT)]  # names, codes
ListText = Annotated[str, Field(max_length=db.MAX_LIST)]  # lists of codes
LongText = Annotated[str, Field(max_length=db.MAX_LONG)]  # descriptions, notes


class ComponentIn(BaseModel):
    mpn: Short
    manufacturer: Short = ""
    description: LongText = ""
    rohs2: Short = "unknown"
    rohs3: Short = "unknown"
    reach: Short = "unknown"
    rohs_exemptions: ListText = ""
    svhc_list: ListText = ""
    eccn: Short = ""
    country_of_origin: Short = ""
    source: Short = ""
    last_checked: Short = ""


async def _read_upload(file: UploadFile) -> bytes:
    data = await file.read(MAX_UPLOAD + 1)  # never more than the limit in memory
    if len(data) > MAX_UPLOAD:
        raise HTTPException(413, UPLOAD_TOO_LARGE)
    if not data:
        raise HTTPException(400, "Empty file")
    return data


MAPPING_DOC = ('Column mapping, JSON: {"mpn": "Part Number", "manufacturer": "__none__", "_header_row": 3}. '
               '"__none__" ignores a field; "_header_row" is the number of the header row (0 = no header).')
# Response header that flags a column error: the interface then opens the column mapping dialog.
COLUMNS_ERROR = {"X-Error-Kind": "columns"}


def _table_error(exc: TableError) -> HTTPException:
    """422 for a table that cannot be used; flagged as a column error only when choosing the columns can help
    (not for a file that cannot be read, is empty or has nothing below its header)."""
    return HTTPException(422, str(exc), headers=None if isinstance(exc, FileReadError) else COLUMNS_ERROR)


def _ascii_name(text: str) -> str:
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    return re.sub(r"_+", "_", re.sub(r"[^A-Za-z0-9._-]+", "_", text)).strip("_.")


def attachment(filename: str) -> dict:
    """Content-Disposition header of a download, for any file name (Chinese, Cyrillic, Greek…).

    HTTP headers are Latin-1: the name is given in UTF-8 in filename* (RFC 5987, read by every current browser),
    with an ASCII version in filename for the others.
    """
    stem, ext = os.path.splitext(filename)
    fallback = (_ascii_name(stem) or "file") + ("." + _ascii_name(ext) if _ascii_name(ext) else "")
    return {"Content-Disposition": f"attachment; filename=\"{fallback}\"; filename*=UTF-8''{quote(filename, safe='')}"}


def _parse_mapping(mapping: str) -> dict | None:
    if not mapping:
        return None
    try:
        parsed = json.loads(mapping)
    except ValueError:
        parsed = None
    if not isinstance(parsed, dict):
        raise HTTPException(400, "mapping parameter: a JSON object is expected")
    return parsed


# ---------------------------------------------------------------- Preview and column mapping

def _bom_value(line, role: str) -> str:
    """Value of a field as the analysis will understand it (normalised statuses when possible)."""
    if role == "dnp":
        return "yes" if line.dnp else ""
    value = getattr(line, role)
    if role in ("rohs2", "rohs3", "reach") and value:
        try:
            return db.clean_status(value, db.REACH_STATUSES if role == "reach" else db.ROHS_STATUSES, role)
        except db.ValidationError:
            return value  # unrecognised: shown as is (the analysis will flag it)
    return value


def _bom_result(conn, rows, mapping, sample: int = 10) -> dict:
    """BOM lines as they will be read, and whether each part number is in the database."""
    lines = bom_lines(rows, mapping) if "mpn" in mapping.columns else []
    roles = [k for k, _, _ in BOM_FIELDS if k in mapping.columns]

    def in_base(mpn: str) -> bool:
        return bool(mpn) and conn.execute(
            "SELECT 1 FROM components WHERE mpn_norm = ? OR mpn_loose = ? LIMIT 1", (db.normalize_mpn(mpn), db.loose_mpn(mpn))
        ).fetchone() is not None

    found = [in_base(line.mpn) for line in lines]
    detail = [
        {
            "line": line.line,
            "values": {r: _bom_value(line, r) for r in roles},
            "in_base": ok,
        }
        for line, ok in list(zip(lines, found, strict=True))[:sample]
    ]
    return {"counts": {"lines": len(lines), "in_base": sum(found), "dnp": sum(line.dnp for line in lines)}, "lines": detail}


@app.post("/api/table/preview", summary="Preview a CSV/XLSX file, its column mapping and the result")
async def preview_table(
    file: UploadFile = File(...),
    kind: Literal["bom", "components"] = Query(default="bom", description="bom: BOM analysis; components: database import"),
    mapping: str = Form(default="", description=MAPPING_DOC),
    conn=Depends(get_conn),
):
    """Returns, in addition to the raw preview:

    - detected: the mapping proposed by automatic detection (to highlight manual choices);
    - result: the first lines as they will be interpreted and a summary of the whole file.
      BOM: whether each part number is in the database. Import: creation, change (old → new value),
      unchanged row or error, without writing anything.
    """
    data = await _read_upload(file)
    overrides = _parse_mapping(mapping)
    try:
        rows = read_rows(data, file.filename or "")
        if kind == "bom":
            m = detect_columns(rows, overrides, require_mpn=False)
            preview = table_preview(rows, m.header_row, m.labels, m.columns, BOM_FIELDS)
            auto = detect_columns(rows, {HEADER_ROW_KEY: m.header_row + 1}, require_mpn=False).columns
            result = _bom_result(conn, rows, m)
            values = status_value_summary(rows, m.header_row, m.columns, m.status_values)
        else:
            hr, labels, columns = detect_import_columns(rows, overrides)
            preview = table_preview(rows, hr, labels, columns, IMPORT_FIELDS)
            auto = detect_import_columns(rows, {HEADER_ROW_KEY: hr + 1})[2]
            choices = status_choices(overrides)
            result = plan_table(conn, rows, hr, columns, choices=choices) if "mpn" in columns else {"counts": {}, "lines": []}
            values = status_value_summary(rows, hr, columns, choices)
    except TableError as exc:
        raise HTTPException(422, str(exc)) from exc
    detected = {role: preview["headers"][idx] for role, idx in auto.items()}
    return {"kind": kind, "filename": file.filename or "", **preview, "detected": detected, "result": result,
            "status_values": values}


# ---------------------------------------------------------------- BOM analysis

def _parse_substitutions(text: str) -> dict[int, int]:
    """{"<line number>": <component id>} sent by the interface; HTTP 400 in plain words otherwise."""
    try:
        data = json.loads(text) if text else {}
    except ValueError:  # JSONDecodeError, and the error of an integer with more than 4300 digits
        raise HTTPException(400, "substitutions parameter: invalid JSON") from None
    if not isinstance(data, dict):
        raise HTTPException(400, "substitutions parameter: a JSON object is expected")
    subs = {}
    for line, comp_id in data.items():
        if not (line.isascii() and line.isdigit() and len(line) <= 9):  # int() would also take "١", "1_0" or " 1"
            raise HTTPException(400, f'substitutions parameter: "{line[:20]}" is not a line number')
        # true and 1.5 are not component ids (int() would read them as 1)
        if isinstance(comp_id, bool) or not isinstance(comp_id, int):
            raise HTTPException(400, f"substitutions parameter: the component of line {line} must be a whole number")
        subs[int(line)] = comp_id
    return subs


@app.post("/api/analyze", summary="Analyse a BOM (CSV, TXT or XLSX)")
async def analyze_bom(
    file: UploadFile = File(...),
    mapping: str = Form(default="", description=MAPPING_DOC),
    substitutions: str = Form(default="", description='Replacements, JSON: {"<line number>": <component id>, ...}'),
    classifications: str = Form(default="", description='Statuses given by hand to lines that need review, JSON: '
                                '{"<line number>": {"rohs3": "compliant", ...}}. Analysis only: the database is unchanged.'),
    format: Literal["json", "xlsx", "csv", "bom"] = Query(default="json", description="bom: the modified bill of materials (replacements applied), as CSV"),
    save: str = Form(default="", description="1: save the analysis in the signed-in user's history"),
    history_id: str = Form(default="", description="History entry to update (same BOM, changed settings)"),
    conn=Depends(get_conn),
    user=Depends(current_user),
):
    data = await _read_upload(file)
    overrides = _parse_mapping(mapping)
    subs = _parse_substitutions(substitutions)
    try:
        classified = json.loads(classifications) if classifications else {}
    except ValueError:  # JSONDecodeError, and the error of an integer with more than 4300 digits
        raise HTTPException(400, "classifications parameter: invalid JSON") from None
    try:
        manual = parse_classifications(classified)
    except ValueError as exc:
        raise HTTPException(400, f"classifications parameter: {exc}") from None
    try:
        lines, colmap = parse_bom(data, file.filename or "", overrides)
    except TableError as exc:
        raise _table_error(exc) from exc
    try:
        replaced = apply_substitutions(conn, lines, subs)
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Replacements whose component was deleted since (saved BOM reopened): dropped, also from the history entry
    dropped = [{"line": k, "component_id": v} for k, v in sorted(subs.items()) if k not in replaced]
    if dropped:
        substitutions = json.dumps({str(k): v for k, v in subs.items() if k in replaced}) if replaced else ""
    stem = Path(file.filename or "bom").stem
    if format == "bom":
        return Response(
            modified_bom_csv(data, file.filename or "", overrides, colmap, replaced),
            media_type="text/csv; charset=utf-8",
            headers=attachment(f"{stem}_modified.csv"),
        )
    report = analyze(conn, lines, colmap, file.filename or "", manual)
    if format == "xlsx":
        return Response(
            report_xlsx(report),
            media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            headers=attachment(f"compliance_{stem}.xlsx"),
        )
    if format == "csv":
        return Response(
            report_csv(report),
            media_type="text/csv; charset=utf-8",
            headers=attachment(f"compliance_{stem}.csv"),
        )
    _count_line_equivalents(conn, report["lines"])
    report["dropped_substitutions"] = dropped
    if user and (save == "1" or history_id):
        report["history_id"] = history.save(
            conn, user["id"], file.filename or "bom", data, mapping, substitutions, report,
            history_id=int(history_id) if history_id.isdigit() else None, classifications=classifications,
        )
    return report


def _count_line_equivalents(conn, lines: list[dict]) -> None:
    """Number of equivalents the Equivalents button of each line would list."""
    counter = alternates.EquivalentCounter(conn)
    for line in lines:
        comp = line["component"]
        if line["dnp"] or not line["bom_mpn"]:
            line["equivalents"] = None
        elif comp:
            line["equivalents"] = counter.count(description=comp["description"], mpn=comp["mpn"],
                                                manufacturer=comp["manufacturer"], component_id=comp["id"])
        else:
            line["equivalents"] = counter.count(description=line["bom_description"], mpn=line["bom_mpn"],
                                                manufacturer=line["bom_manufacturer"])


# ---------------------------------------------------------------- User accounts

def _max_length(limit: int, what: str):
    """Refuses a longer text with a 422. Raised as an HTTPException, not a validation error, because that
    error would echo the value, which fails to encode when it holds a lone surrogate."""
    def check(value: str) -> str:
        if len(value) > limit:
            raise HTTPException(422, f"The {what} is too long (at most {limit} characters)")
        return value
    return AfterValidator(check)


# 254 characters is the limit of an e-mail address (RFC 5321)
Email = Annotated[str, _max_length(254, "e-mail address")]
Password = Annotated[str, _max_length(1000, "password")]
Token = Annotated[str, _max_length(200, "link token")]
Name = Annotated[str, _max_length(80, "name")]  # as the sign-up form's maxlength


class RegisterIn(BaseModel):
    email: Email
    password: Password
    name: Name = ""
    captcha: str = ""   # Turnstile token, when the captcha is on


class LoginIn(BaseModel):
    email: Email
    password: Password


class ConfirmIn(BaseModel):
    token: Token
    password: Password


class ResetRequestIn(BaseModel):
    email: Email
    captcha: str = ""   # Turnstile token, when the captcha is on


class ResetIn(BaseModel):
    token: Token
    password: Password


class RateLimit:
    """At most `limit` events per key within `window` seconds, kept in memory (one server process).

    Only events are stored, not every key checked, and keys whose events are all older than the window are
    dropped once there are many of them, so the memory used stays bounded by recent activity."""

    PRUNE_AT = 1000

    def __init__(self, limit: int, window: float):
        self.limit, self.window = limit, window
        self.events: dict[str, list[float]] = {}

    def _recent(self, key: str, now: float) -> list[float]:
        return [t for t in self.events.get(key, ()) if now - t < self.window]

    def full(self, key: str) -> bool:
        return len(self._recent(key, time.monotonic())) >= self.limit

    def add(self, key: str) -> None:
        now = time.monotonic()
        if len(self.events) >= self.PRUNE_AT:
            self.events = {k: v for k, v in self.events.items() if now - v[-1] < self.window}
        self.events[key] = [*self._recent(key, now), now]

    def clear(self, key: str) -> None:
        self.events.pop(key, None)


# Failed sign-ins in 15 minutes: 5 per address (guessing one account's password), 10 per client address
# (one password tried against many accounts)
_failures_by_email = RateLimit(5, 15 * 60)
_failures_by_client = RateLimit(10, 15 * 60)


def _account(conn, user: dict | None) -> dict | None:
    """Signed-in user with their rights on the database."""
    if not user:
        return None
    return user | {"is_admin": editors.is_admin(user), "can_edit": editors.can_edit(user),
                   "additions_left": editors.additions_left(conn, user), "daily_additions": editors.daily_limit()}


def _open_session(conn, user: dict, request: Request, response: Response) -> dict:
    token = auth.create_session(conn, user["id"])
    response.set_cookie(
        auth.SESSION_COOKIE, token, max_age=auth.SESSION_DAYS * 86400, httponly=True, samesite="lax",
        secure=_https(request), path="/",
    )
    return _account(conn, user)


def _configured_url() -> str:
    """Public address of the site, when the environment gives it (Render sets RENDER_EXTERNAL_URL)."""
    return os.environ.get("RRC_PUBLIC_URL") or os.environ.get("RENDER_EXTERNAL_URL") or ""


def _https(request: Request) -> bool:
    """Visit over HTTPS: as the trusted proxy says (X-Forwarded-Proto), or because the site's public address is
    https, so that the session cookie stays Secure even if the proxy's address is missing from FORWARDED_ALLOW_IPS."""
    return request.url.scheme == "https" or _configured_url().startswith("https://")


# Sign-ups per client address while confirmation e-mails are sent: 10 per hour
_signups_by_client = RateLimit(10, 60 * 60)


def _check_signup_throttle(ip: str) -> None:
    if _signups_by_client.full(ip):
        raise HTTPException(429, "Too many sign-ups from your connection: try again later")
    _signups_by_client.add(ip)


def _public_url(request: Request) -> str:
    """Base address for the links in e-mails (Render sets RENDER_EXTERNAL_URL)."""
    return (_configured_url() or str(request.base_url)).rstrip("/")


def _confirmation_email(link: str) -> str:
    # The name typed in the form is left out on purpose: a sign-up form must not let anyone
    # send their own text to someone else's mailbox.
    url = html.escape(link, quote=True)
    return (
        "<p>Hello,</p>"
        "<p>An account was created with this e-mail address on the RoHS / REACH Checker. To confirm it, "
        "open the link below and enter the password chosen when creating the account.</p>"
        f'<p><a href="{url}">Confirm my account</a></p>'
        f"<p>Or copy this address into your browser:<br>{url}</p>"
        f"<p>The link is valid for {auth.SIGNUP_HOURS} hours. If you did not create this account, "
        "ignore this e-mail: no account is created without confirmation.</p>"
    )


def _reset_email(link: str) -> str:
    url = html.escape(link, quote=True)
    return (
        "<p>Hello,</p>"
        "<p>A new password was requested for the account of this e-mail address on the RoHS / REACH Checker. "
        "To choose it, open the link below.</p>"
        f'<p><a href="{url}">Choose a new password</a></p>'
        f"<p>Or copy this address into your browser:<br>{url}</p>"
        f"<p>The link can be used once, within {auth.RESET_MINUTES} minutes. If you did not ask for it, ignore "
        "this e-mail: your password stays the same.</p>"
    )


def _existing_account_email(site: str) -> str:
    # Sent instead of a confirmation link when the address already has an account: the sign-up form answers
    # the same way for every address, and only the owner of the mailbox learns that the account exists.
    url = html.escape(site, quote=True)
    return (
        "<p>Hello,</p>"
        "<p>Someone tried to create an account on the RoHS / REACH Checker with this e-mail address, which "
        "already has an account. Nothing was changed.</p>"
        f'<p>If it was you, sign in with your password: <a href="{url}">{url}</a></p>'
        "<p>If it was not you, ignore this e-mail.</p>"
    )


@app.get("/api/auth/config", summary="Sign-up settings: e-mail confirmation, captcha key")
def auth_config():
    return {"email_confirmation": mailer.available(), "password_reset": mailer.available(),
            "captcha_site_key": captcha.site_key(),
            "open_editing": editors.open_editing(), "edit_requests": bool(editors.admin_email() and mailer.available()),
            "daily_additions": editors.daily_limit()}


@app.post("/api/auth/register", status_code=201,
          summary="Create an account: signed in at once, or 202 when a confirmation e-mail is sent")
def register(body: RegisterIn, request: Request, response: Response, conn=Depends(get_conn)):
    ip = client_ip(request)
    confirm_by_email = mailer.available()
    if confirm_by_email:
        _check_signup_throttle(ip)
    if not captcha.verify(body.captcha, ip or None):
        raise HTTPException(400, "Captcha check failed: try again")
    try:
        if not confirm_by_email:
            return _open_session(conn, auth.create_user(conn, body.email, body.password, body.name), request, response)
        token, exists = auth.create_signup_request(conn, body.email, body.password, body.name)
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    except auth.TooManyRequests as exc:
        raise HTTPException(429, str(exc)) from exc
    except auth.AuthError as exc:
        # Only without e-mail confirmation: the account is created and signed in at once
        raise HTTPException(409, str(exc)) from exc
    email = auth.normalize_email(body.email)
    try:
        if exists:  # same answer as for a new address: only the owner is told, by e-mail
            mailer.send(email, "Sign-up attempt - RoHS / REACH Checker", _existing_account_email(_public_url(request) + "/"))
        else:
            mailer.send(email, "Confirm your account - RoHS / REACH Checker",
                        _confirmation_email(f"{_public_url(request)}/#confirm/{token}"))
    except mailer.MailError as exc:
        # The error cancels the transaction: the sign-up attempt is not kept
        raise HTTPException(502, "The confirmation e-mail could not be sent: try again later") from exc
    response.status_code = 202
    return {"pending": True, "email": email, "hours": auth.SIGNUP_HOURS}


@app.post("/api/auth/confirm", summary="Confirm a sign-up with the token of the e-mailed link (and sign in)")
def confirm(body: ConfirmIn, request: Request, response: Response, conn=Depends(get_conn)):
    try:
        user = auth.confirm_signup(conn, body.token, body.password)
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _open_session(conn, user, request, response)


# Password reset requests per client address: 10 per hour
_resets_by_client = RateLimit(10, 60 * 60)


@app.post("/api/auth/password-reset/request", status_code=202,
          summary="E-mail a link to choose a new password (the same answer for every address)")
def request_password_reset(body: ResetRequestIn, request: Request, conn=Depends(get_conn)):
    if not mailer.available():
        raise HTTPException(503, "This server sends no e-mail: ask the administrator to set a new password")
    ip = client_ip(request)
    if _resets_by_client.full(ip):
        raise HTTPException(429, "Too many requests from your connection: try again later")
    _resets_by_client.add(ip)
    if not captcha.verify(body.captcha, ip or None):
        raise HTTPException(400, "Captcha check failed: try again")
    email = auth.normalize_email(body.email)
    token = auth.create_password_reset(conn, email)
    if token:
        try:
            mailer.send(email, "Choose a new password - RoHS / REACH Checker",
                        _reset_email(f"{_public_url(request)}/#reset/{token}"))
        except mailer.MailError:
            # Same answer as for an address without an account: the form must not reveal which ones have one
            log.warning("Password reset e-mail not sent", exc_info=True)
    return {"pending": True, "email": email, "minutes": auth.RESET_MINUTES}


@app.post("/api/auth/password-reset", summary="Choose a new password with the token of the e-mailed link (and sign in)")
def password_reset(body: ResetIn, request: Request, response: Response, conn=Depends(get_conn)):
    try:
        user = auth.reset_password(conn, body.token, body.password)
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    except auth.AuthError as exc:
        raise HTTPException(400, str(exc)) from exc
    return _open_session(conn, user, request, response)


@app.post("/api/auth/login", summary="Sign in")
def login(body: LoginIn, request: Request, response: Response, conn=Depends(get_conn)):
    email, ip = auth.normalize_email(body.email), client_ip(request)
    if _failures_by_client.full(ip) or _failures_by_email.full(email):
        raise HTTPException(429, "Too many attempts: try again in a few minutes")
    try:
        user = auth.authenticate(conn, email, body.password)
    except auth.AuthError as exc:
        if auth.signup_pending(conn, email, body.password):
            raise HTTPException(403, "Confirm your e-mail address first: open the link sent to you "
                                     "when you created the account") from exc
        _failures_by_client.add(ip)
        _failures_by_email.add(email)
        raise HTTPException(401, str(exc)) from exc
    # The client's failures are kept: signing in to one's own account must not reset the count
    _failures_by_email.clear(email)
    return _open_session(conn, user, request, response)


@app.post("/api/auth/logout", status_code=204, summary="Sign out")
def logout(response: Response, rrc_session: str | None = Cookie(default=None), conn=Depends(get_conn)):
    auth.delete_session(conn, rrc_session)
    response.delete_cookie(auth.SESSION_COOKIE, path="/")
    response.status_code = 204
    return response


@app.get("/api/auth/me", summary="Signed-in user and their rights on the database (null if nobody)")
def me(user=Depends(current_user), conn=Depends(get_conn)):
    return _account(conn, user)


# ---------------------------------------------------------------- edit access, approved by the administrator

class TokenIn(BaseModel):
    token: str


class ReviewIn(BaseModel):
    token: str
    approve: bool


def _request_email(email: str, created_at: str, link: str) -> str:
    url = html.escape(link, quote=True)
    return (
        "<p>Hello,</p>"
        f"<p><strong>{html.escape(email)}</strong> (account created on {html.escape(created_at[:10])}) asks for "
        "permission to add and edit components in the database of the RoHS / REACH Checker.</p>"
        f'<p><a href="{url}">Review the request</a> (sign in with your administrator account, then approve or refuse)</p>'
        f"<p>Or copy this address into your browser:<br>{url}</p>"
        f"<p>The link is valid for {editors.REVIEW_DAYS} days. An approved account can add up to "
        f"{editors.daily_limit()} new components per day; only you can delete components.</p>"
    )


def _decision_email(approved: bool, site: str) -> str:
    url = html.escape(site, quote=True)
    if approved:
        text = ("Your request to edit the database of the RoHS / REACH Checker was approved: you can now add "
                f"and edit components (up to {editors.daily_limit()} new components per day).")
    else:
        text = "Your request to edit the database of the RoHS / REACH Checker was not approved."
    return f'<p>Hello,</p><p>{text}</p><p><a href="{url}">{url}</a></p>'


@app.post("/api/edit-access/request", summary="Ask the administrator for the right to change the database")
def request_edit_access(request: Request, user=Depends(require_user), conn=Depends(get_conn)):
    admin = editors.admin_email()
    if not (admin and mailer.available()):
        raise HTTPException(503, "Edit access requests are not set up on this server")
    try:
        token = editors.request_access(conn, user)
    except editors.EditAccessError as exc:
        raise HTTPException(409, str(exc)) from exc
    try:
        mailer.send(admin, "Edit access request - RoHS / REACH Checker",
                    _request_email(user["email"], user["created_at"], f"{_public_url(request)}/#review/{token}"))
    except mailer.MailError as exc:
        # The error cancels the transaction: the request is not kept
        raise HTTPException(502, "The request could not be sent to the administrator: try again later") from exc
    return _account(conn, user | {"edit_access": "pending"})


@app.post("/api/edit-access/lookup", dependencies=[Depends(require_reviewer)],
          summary="Request matching an administrator's review link (signed-in administrator)")
def lookup_edit_access(body: TokenIn, conn=Depends(get_conn)):
    row = editors.find_request(conn, body.token)
    if not row:
        raise HTTPException(404, "This link is invalid, has expired or was already used")
    return {"email": row["email"], "name": row["name"], "created_at": row["created_at"],
            "requested_at": row["edit_requested_at"]}


@app.post("/api/edit-access/review", dependencies=[Depends(require_reviewer)],
          summary="Approve or refuse a request (token of the administrator's link, signed-in administrator)")
def review_edit_access(body: ReviewIn, request: Request, conn=Depends(get_conn)):
    try:
        row = editors.review(conn, body.token, body.approve)
    except editors.EditAccessError as exc:
        raise HTTPException(404, str(exc)) from exc
    try:  # the user is told; a failure here does not cancel the decision
        mailer.send(row["email"], "Your edit access request - RoHS / REACH Checker",
                    _decision_email(body.approve, _public_url(request) + "/#database"))
    except mailer.MailError:
        pass
    return {"email": row["email"], "edit_access": row["edit_access"]}


# ---------------------------------------------------------------- BOM history

@app.get("/api/history", summary="Latest BOMs analysed by the signed-in user")
def list_history(user=Depends(require_user), conn=Depends(get_conn)):
    return history.list_for(conn, user["id"])


@app.get("/api/history/{history_id}/file", summary="Original file of a BOM from the history")
def history_file(history_id: int, user=Depends(require_user), conn=Depends(get_conn)):
    found = history.get_file(conn, user["id"], history_id)
    if not found:
        raise HTTPException(404, "Analysis not found")
    filename, data = found
    return Response(data, media_type="application/octet-stream", headers=attachment(filename))


@app.delete("/api/history/{history_id}", status_code=204, summary="Delete a BOM from the history")
def delete_history(history_id: int, user=Depends(require_user), conn=Depends(get_conn)):
    if not history.delete(conn, user["id"], history_id):
        raise HTTPException(404, "Analysis not found")
    return Response(status_code=204)


# ---------------------------------------------------------------- Component database

@app.get("/api/components", summary="Search components")
def list_components(
    q: str = Query(default="", max_length=200),
    status: Literal["", "issues", "ko", "unknown", "svhc", "eccn"] = Query(
        default="", description="'issues': non-compliant or unknown components; 'ko': non-compliant; 'unknown': a status "
                                "unknown; 'svhc': an SVHC above 0.1 % or a RoHS exemption; 'eccn': a controlled ECCN"),
    limit: int = Query(default=50, ge=1, le=1000),
    offset: int = Query(default=0, ge=0, le=db.MAX_ID),
    conn=Depends(get_conn),
):
    items, total = db.search(conn, q, limit, offset, status)
    return {"total": total, "items": alternates.EquivalentCounter(conn).annotate(items)}


@app.get("/api/components/export", summary="Export the whole database as CSV")
def export_components(conn=Depends(get_conn)):
    return Response(
        database_csv(db.all_components(conn)),
        media_type="text/csv; charset=utf-8",
        headers=attachment("component_database.csv"),
    )


@app.get("/api/alternatives", summary="Equivalents from other manufacturers for any part number (e.g. a BOM line not in the database)")
def alternatives_for(mpn: str = "", manufacturer: str = "", description: str = "", conn=Depends(get_conn)):
    return alternates.find(conn, mpn=mpn, manufacturer=manufacturer, description=description)


@app.get("/api/components/{comp_id}/alternatives", summary="Equivalents from other manufacturers for a database component")
def component_alternatives(comp_id: int, conn=Depends(get_conn)):
    if not db.get(conn, comp_id):
        raise HTTPException(404, "Component not found")
    return alternates.find(conn, component_id=comp_id)


class EquivalentIn(BaseModel):
    other_id: int


@app.post("/api/components/{comp_id}/equivalents", status_code=204, dependencies=[Depends(require_editor)],
          summary="Confirm that another component is equivalent")
def add_equivalent(comp_id: int, body: EquivalentIn, conn=Depends(get_conn)):
    try:
        alternates.confirm(conn, comp_id, body.other_id)
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    return Response(status_code=204)


@app.delete("/api/components/{comp_id}/equivalents/{other_id}", status_code=204, dependencies=[Depends(require_editor)],
            summary="Remove a confirmed equivalence")
def remove_equivalent(comp_id: int, other_id: int, conn=Depends(get_conn)):
    alternates.unconfirm(conn, comp_id, other_id)
    return Response(status_code=204)


@app.get("/api/components/{comp_id}/sheet",
         summary="A component's page: its record and the details of its regulations (exemptions, SVHC, ECCN)")
def component_sheet(comp_id: int, conn=Depends(get_conn)):
    comp = db.get(conn, comp_id)
    if not comp:
        raise HTTPException(404, "Component not found")
    alternates.EquivalentCounter(conn).annotate([comp])
    return {
        "component": comp,
        "exemptions": [exemptions.describe(c) for c in exemptions.split_codes(comp.get("rohs_exemptions", ""))],
        "eccn": eccn.describe(comp["eccn"]) if comp.get("eccn") else None,
        "svhc": svhc.match_text(comp.get("svhc_list", "")),
        "svhc_list": svhc.info(),  # whether the Candidate List is loaded, and its version
    }


@app.get("/api/svhc", summary="REACH Candidate List (SVHC) and the number of database components containing each substance")
def list_svhc(conn=Depends(get_conn)):
    return svhc.list_all(conn)


@app.get("/api/svhc/{sid}", summary="An SVHC substance of the Candidate List and the components that contain it")
def get_svhc(sid: str, conn=Depends(get_conn)):
    info = svhc.get(conn, sid)
    if info is None:
        raise HTTPException(404, "Substance not found in the Candidate List")
    alternates.EquivalentCounter(conn).annotate(info["components"])
    return info


@app.get("/api/components/{comp_id}")
def get_component(comp_id: int, conn=Depends(get_conn)):
    comp = db.get(conn, comp_id)
    if not comp:
        raise HTTPException(404, "Component not found")
    return comp


@app.post("/api/components", status_code=201)
def create_component(body: ComponentIn, user=Depends(require_editor), conn=Depends(get_conn)):
    try:
        cid = db.create(conn, body.model_dump())
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    check_additions(conn, user, 1)
    return db.get(conn, cid)


@app.put("/api/components/{comp_id}", dependencies=[Depends(require_editor)])
def update_component(comp_id: int, body: ComponentIn, conn=Depends(get_conn)):
    try:
        ok = db.update(conn, comp_id, body.model_dump())
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    if not ok:
        raise HTTPException(404, "Component not found")
    return db.get(conn, comp_id)


@app.delete("/api/components/{comp_id}", status_code=204, dependencies=[Depends(require_admin)])
def delete_component(comp_id: int, conn=Depends(get_conn)):
    if not db.delete(conn, comp_id):
        raise HTTPException(404, "Component not found")
    return Response(status_code=204)


@app.post("/api/components/import", summary="Import / update the database from a CSV or XLSX file")
async def import_components(
    file: UploadFile = File(...),
    mapping: str = Form(default="", description=MAPPING_DOC),
    user=Depends(require_editor),
    conn=Depends(get_conn),
):
    data = await _read_upload(file)
    overrides = _parse_mapping(mapping)
    try:
        result = import_table(conn, data, file.filename or "", overrides)
    except TableError as exc:
        raise _table_error(exc) from exc
    check_additions(conn, user, result["created"])
    return result


# ---------------------------------------------------------------- PDF datasheet

@app.post(
    "/api/datasheet/extract",
    summary="Extract a component's information from its PDF datasheet (proposal to review)",
    dependencies=[Depends(require_editor)],
)
def extract_datasheet(
    file: UploadFile = File(...),
    method: Literal["auto", "heuristic", "ai"] = Query(default="auto", description="auto: AI if an API key is configured, otherwise heuristic"),
    conn=Depends(get_conn),
):
    data = file.file.read(MAX_DATASHEET + 1)
    if len(data) > MAX_DATASHEET:
        raise HTTPException(413, PDF_TOO_LARGE)
    if not data:
        raise HTTPException(400, "Empty file")
    name = file.filename or "datasheet.pdf"

    try:
        heur = datasheet.extract(data, name)
    except datasheet.DatasheetError as exc:
        raise HTTPException(422, str(exc)) from exc

    use_ai = method == "ai" or (method == "auto" and datasheet_ai.available())
    if method == "ai" and not datasheet_ai.available():
        raise HTTPException(400, "AI extraction unavailable: no ANTHROPIC_API_KEY configured on the server")
    result = heur
    if use_ai:
        try:
            result = datasheet_ai.extract(data, name)
            # Fill empty fields from the heuristic
            for key, val in heur["fields"].items():
                if not result["fields"].get(key) and val:
                    result["fields"][key] = val
            if not result["candidates"]["manufacturer"]:
                result["candidates"]["manufacturer"] = heur["candidates"]["manufacturer"]
            result["pages"] = heur["pages"]
        except datasheet_ai.AIExtractionError as exc:
            heur["warnings"].append(f"AI extraction failed ({exc}): heuristic result shown")

    # Does the component already exist?
    f = result["fields"]
    existing = None
    if f.get("mpn"):
        row = conn.execute(
            "SELECT id FROM components WHERE mpn_norm = ? AND manufacturer_norm = ?",
            (db.normalize_mpn(f["mpn"]), db.normalize_manufacturer(f.get("manufacturer", ""))),
        ).fetchone()
        existing = row["id"] if row else None
    result["existing_id"] = existing
    result["ai_available"] = datasheet_ai.available()
    result.pop("manufacturer_norm", None)
    return result


# ---------------------------------------------------------------- Manufacturers
# Key = normalised manufacturer name; "_" stands for components without a manufacturer.

class ManufacturerIn(BaseModel):
    name: Short = ""
    website: Short = ""
    country: Short = ""
    notes: LongText = ""


def _mfr_key(key: str) -> str:
    """Key of the URL, normalised like the components' manufacturers: "TI", "Texas Instruments" and
    "Texas Instruments Inc." lead to the same record."""
    if key == "_":
        return ""
    norm = db.normalize_manufacturer(key)
    if not norm:  # only symbols: not the "no manufacturer" group
        raise HTTPException(404, "Manufacturer not found")
    return norm


@app.get("/api/manufacturers", summary="List of manufacturers with their statistics")
def list_manufacturers(conn=Depends(get_conn)):
    return manufacturers.list_all(conn)


@app.get("/api/manufacturers/{key}", summary="A manufacturer's record and its components")
def get_manufacturer(key: str, conn=Depends(get_conn)):
    info = manufacturers.get(conn, _mfr_key(key))
    if info is None:
        raise HTTPException(404, "Manufacturer not found")
    alternates.EquivalentCounter(conn).annotate(info["components"])
    return info


@app.put("/api/manufacturers/{key}", dependencies=[Depends(require_editor)], summary="Edit a manufacturer's information")
def update_manufacturer(key: str, body: ManufacturerIn, conn=Depends(get_conn)):
    key = _mfr_key(key)
    if manufacturers.get(conn, key) is None:
        raise HTTPException(404, "Manufacturer not found")
    try:
        info = manufacturers.update(conn, key, body.model_dump())
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    # Same answer as the GET route: the page replaces its data with this response
    alternates.EquivalentCounter(conn).annotate(info["components"])
    return info


# ---------------------------------------------------------------- RoHS exemptions

class ExemptionNotesIn(BaseModel):
    notes: LongText = ""


@app.get("/api/exemptions", summary="RoHS exemptions used by the database components")
def list_exemptions(conn=Depends(get_conn)):
    return exemptions.list_all(conn)


@app.get("/api/exemptions/{code}", summary="A RoHS exemption's record: official text, dates, components")
def get_exemption(code: str, conn=Depends(get_conn)):
    info = exemptions.get(conn, code)
    alternates.EquivalentCounter(conn).annotate(info["components"])
    return info


@app.put("/api/exemptions/{code}", dependencies=[Depends(require_editor)], summary="Edit an exemption's notes")
def update_exemption(code: str, body: ExemptionNotesIn, conn=Depends(get_conn)):
    try:
        return exemptions.update(conn, code, body.notes)
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc


# ---------------------------------------------------------------- ECCN codes

class EccnIn(BaseModel):
    title: Short = ""
    notes: LongText = ""


@app.get("/api/eccn", summary="ECCN codes in the database, with their explanation")
def list_eccn(conn=Depends(get_conn)):
    return eccn.list_all(conn)


@app.get("/api/eccn/{code}", summary="An ECCN code's record: scope, official definition, components")
def get_eccn(code: str, conn=Depends(get_conn)):
    try:
        info = eccn.get(conn, code)
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc
    alternates.EquivalentCounter(conn).annotate(info["components"])
    return info


@app.put("/api/eccn/{code}", dependencies=[Depends(require_editor)], summary="Edit an ECCN code's title and notes")
def update_eccn(code: str, body: EccnIn, conn=Depends(get_conn)):
    try:
        return eccn.update(conn, code, body.model_dump())
    except db.ValidationError as exc:
        raise HTTPException(422, str(exc)) from exc


@app.get("/api/countries", summary="Recognised ISO country codes and their names")
def get_countries():
    return db.COUNTRIES


@app.get("/api/health", summary="Is the site working? Checks that the database answers (503 otherwise)")
def health(conn=Depends(get_conn)):
    conn.execute("SELECT 1 FROM components LIMIT 1").fetchone()
    return {"status": "ok"}


@app.get("/api/stats")
def get_stats(conn=Depends(get_conn)):
    return db.stats(conn) | {"ai_available": datasheet_ai.available()}


# ---------------------------------------------------------------- Web interface

@app.get("/", include_in_schema=False)
def index():
    return FileResponse(STATIC / "index.html")


@app.get("/favicon.ico", include_in_schema=False)
def favicon():
    # Asked for by browsers and tools that do not read the page's <link rel="icon">
    return FileResponse(STATIC / "favicon.svg", media_type="image/svg+xml")


app.mount("/static", StaticFiles(directory=STATIC), name="static")
app.mount("/examples", StaticFiles(directory=EXAMPLES, check_dir=False), name="examples")
