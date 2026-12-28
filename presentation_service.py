import os
import re
import io
import uuid
import html
import json
import secrets
import mimetypes
from datetime import datetime
from typing import Optional, List, Dict, Any

from fastapi import APIRouter, HTTPException, UploadFile, File, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel

import database as db

router = APIRouter(prefix="/api/presentations", tags=["Presentations"])

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
MEDIA_ROOT = os.path.join(BASE_DIR, "media")
LEGACY_UPLOADS_DIR = os.path.join(BASE_DIR, "uploads", "presentations")
os.makedirs(MEDIA_ROOT, exist_ok=True)


def _safe_pres_slug(value: Optional[str], fallback: str = "item", max_len: int = 36) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(value or "").strip()).strip("_").lower()
    if not cleaned:
        return fallback
    return cleaned[:max_len].strip("_") or fallback


def _get_pres_media_dir(module: str = "food") -> str:
    mod_slug = _safe_pres_slug(module, fallback="food")
    d = os.path.join(MEDIA_ROOT, mod_slug, "presentations")
    os.makedirs(d, exist_ok=True)
    return d


def _find_pres_media_path(filename: str) -> Optional[str]:
    safe = os.path.basename(filename)
    if not safe:
        return None
    if os.path.isdir(MEDIA_ROOT):
        for entry in os.listdir(MEDIA_ROOT):
            candidate = os.path.join(MEDIA_ROOT, entry, "presentations", safe)
            if os.path.isfile(candidate):
                return candidate
    legacy = os.path.join(LEGACY_UPLOADS_DIR, safe)
    if os.path.isfile(legacy):
        return legacy
    return None

ALLOWED_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"}
ALLOWED_VIDEO_EXTS = {".mp4", ".webm", ".mov", ".m4v"}
ALLOWED_MEDIA_EXTS = ALLOWED_IMAGE_EXTS | ALLOWED_VIDEO_EXTS
MAX_MEDIA_BYTES = 50 * 1024 * 1024  # 50 MB
_TABLES_ENSURED = False


def ensure_presentation_tables(cur=None):
    """Idempotently create presentation module tables and indexes once per process."""
    global _TABLES_ENSURED
    if _TABLES_ENSURED:
        return
    stmts = [
        """
        CREATE TABLE IF NOT EXISTS presentations (
            id SERIAL PRIMARY KEY,
            module VARCHAR(50) NOT NULL DEFAULT 'food',
            period_id INT REFERENCES billing_periods(id) ON DELETE SET NULL,
            title VARCHAR(255) NOT NULL,
            description TEXT DEFAULT '',
            created_by_id INT REFERENCES users(id) ON DELETE SET NULL,
            created_by_name VARCHAR(150) DEFAULT 'User',
            share_token VARCHAR(64) UNIQUE NOT NULL,
            is_public_link_enabled BOOLEAN NOT NULL DEFAULT TRUE,
            default_access VARCHAR(30) NOT NULL DEFAULT 'module_view',
            default_slide_duration INT NOT NULL DEFAULT 5,
            default_transition VARCHAR(30) NOT NULL DEFAULT 'fade',
            theme_settings JSONB NOT NULL DEFAULT '{}'::jsonb,
            slides_count INT NOT NULL DEFAULT 1,
            thumbnail_slide JSONB NOT NULL DEFAULT '{}'::jsonb,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_presentations_module_period
            ON presentations(module, period_id);
        """,
        """
        CREATE TABLE IF NOT EXISTS presentation_slides (
            id SERIAL PRIMARY KEY,
            presentation_id INT NOT NULL REFERENCES presentations(id) ON DELETE CASCADE,
            slide_order INT NOT NULL DEFAULT 0,
            title VARCHAR(255) DEFAULT '',
            template_key VARCHAR(60) DEFAULT 'blank',
            background JSONB NOT NULL DEFAULT '{"type":"color","color":"#ffffff"}'::jsonb,
            elements JSONB NOT NULL DEFAULT '[]'::jsonb,
            speaker_notes TEXT DEFAULT '',
            transition VARCHAR(30) DEFAULT 'inherit',
            duration_sec INT DEFAULT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_presentation_slides_order
            ON presentation_slides(presentation_id, slide_order);
        """,
        """
        CREATE TABLE IF NOT EXISTS presentation_shares (
            id SERIAL PRIMARY KEY,
            presentation_id INT NOT NULL REFERENCES presentations(id) ON DELETE CASCADE,
            user_id INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            permission VARCHAR(20) NOT NULL DEFAULT 'view',
            shared_by_id INT REFERENCES users(id) ON DELETE SET NULL,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            CONSTRAINT uq_presentation_share_user UNIQUE (presentation_id, user_id)
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS presentation_assets (
            id SERIAL PRIMARY KEY,
            presentation_id INT REFERENCES presentations(id) ON DELETE CASCADE,
            file_name VARCHAR(255) NOT NULL,
            file_path TEXT NOT NULL,
            saved_filename VARCHAR(255) NOT NULL,
            mime_type VARCHAR(120) DEFAULT '',
            file_size BIGINT DEFAULT 0,
            uploaded_by VARCHAR(150) DEFAULT 'User',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
    ]
    if cur is not None:
        for sql in stmts:
            cur.execute(sql)
    else:
        for sql in stmts:
            db.execute_commit(sql)
    _TABLES_ENSURED = True


# =============================================================================
# PYDANTIC SCHEMAS
# =============================================================================

class SlidePayload(BaseModel):
    id: Optional[int] = None
    slide_order: int = 0
    title: str = ""
    template_key: str = "blank"
    background: Dict[str, Any] = {"type": "color", "color": "#ffffff"}
    elements: List[Dict[str, Any]] = []
    speaker_notes: str = ""
    transition: str = "inherit"
    duration_sec: Optional[int] = None


class PresentationCreateRequest(BaseModel):
    module: str = "food"
    period_id: Optional[int] = None
    title: str
    description: str = ""
    default_slide_duration: int = 5
    default_transition: str = "fade"
    default_access: str = "module_view"
    theme_settings: Dict[str, Any] = {}
    slides: Optional[List[SlidePayload]] = None


class PresentationUpdateRequest(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    period_id: Optional[int] = None
    clear_period: bool = False
    default_slide_duration: Optional[int] = None
    default_transition: Optional[str] = None
    default_access: Optional[str] = None
    is_public_link_enabled: Optional[bool] = None
    theme_settings: Optional[Dict[str, Any]] = None
    slides: Optional[List[SlidePayload]] = None


class ShareUserRequest(BaseModel):
    user_id: int
    permission: str = "view"  # 'view' | 'edit'


class ShareSettingsRequest(BaseModel):
    is_public_link_enabled: Optional[bool] = None
    default_access: Optional[str] = None


# =============================================================================
# ACTOR RESOLUTION & RBAC PERMISSIONS
# =============================================================================

def _resolve_actor(request: Request, cur) -> Optional[Dict[str, Any]]:
    # Trust only the server-verified session user attached by security middleware.
    auth_user = getattr(request.state, "auth_user", None)
    if not auth_user or not auth_user.get("id"):
        return None
    try:
        uid = int(auth_user["id"])
    except (TypeError, ValueError):
        return None
    cur.execute(
        "SELECT id, username, full_name, role, is_active FROM users WHERE id = %s;",
        (uid,),
    )
    row = cur.fetchone()
    if not row:
        return None
    actor = {
        "id": int(row[0]),
        "username": str(row[1] or ""),
        "full_name": str(row[2] or row[1] or "User"),
        "role": str(row[3] or "viewer").lower(),
        "is_active": bool(row[4]),
    }
    if not actor["is_active"]:
        raise HTTPException(status_code=403, detail="User account is inactive")
    return actor


def _is_admin(actor: Optional[Dict[str, Any]]) -> bool:
    if not actor:
        return False
    return (
        actor["id"] == 1
        or actor["username"].lower() == "admin"
        or actor["role"] == "admin"
    )


def _can_create_in_module(cur, actor: Optional[Dict[str, Any]], module: str) -> bool:
    if not actor:
        return False
    if _is_admin(actor):
        return True
    if actor["role"] in ("viewer",):
        return False
    # Respect per-user and role page permissions if explicitly configured
    for page_id in ("data_entry", f"dept_{module}"):
        cur.execute(
            "SELECT can_access FROM user_page_permissions WHERE user_id = %s AND page_id = %s;",
            (actor["id"], page_id),
        )
        up = cur.fetchone()
        if up is not None:
            if not bool(up[0]):
                return False
            continue
        cur.execute(
            "SELECT can_access FROM role_page_permissions WHERE role = %s AND page_id = %s;",
            (actor["role"], page_id),
        )
        rp = cur.fetchone()
        if rp is not None and not bool(rp[0]):
            return False
    return True


def _resolve_presentation_permission(cur, pres_row: dict, actor: Optional[Dict[str, Any]]) -> str:
    """Returns 'owner', 'edit', 'view', or 'none'."""
    if not actor:
        return "none"
    if _is_admin(actor):
        return "owner"
    if pres_row.get("created_by_id") and int(pres_row["created_by_id"]) == actor["id"]:
        return "owner"
    cur.execute(
        "SELECT permission FROM presentation_shares WHERE presentation_id = %s AND user_id = %s;",
        (pres_row["id"], actor["id"]),
    )
    sh = cur.fetchone()
    if sh:
        return "edit" if str(sh[0]).lower() == "edit" else "view"
    if str(pres_row.get("default_access") or "module_view") == "module_view":
        return "view"
    return "none"


def _row_to_pres_dict(cur, row_tuple) -> Dict[str, Any]:
    cols = [desc[0] for desc in cur.description]
    raw = dict(zip(cols, row_tuple))
    for k in ("created_at", "updated_at"):
        if raw.get(k) is not None and hasattr(raw[k], "isoformat"):
            raw[k] = raw[k].isoformat()
    if raw.get("theme_settings") is None:
        raw["theme_settings"] = {}
    if raw.get("thumbnail_slide") is None:
        raw["thumbnail_slide"] = {}
    return raw


def _fetch_slides_for_presentation(cur, presentation_id: int, include_notes: bool = True) -> List[Dict[str, Any]]:
    cur.execute(
        """
        SELECT id, presentation_id, slide_order, title, template_key,
               background, elements, speaker_notes, transition, duration_sec,
               created_at, updated_at
        FROM presentation_slides
        WHERE presentation_id = %s
        ORDER BY slide_order ASC, id ASC;
        """,
        (presentation_id,),
    )
    rows = cur.fetchall()
    cols = [d[0] for d in cur.description]
    slides = []
    for r in rows:
        item = dict(zip(cols, r))
        for k in ("created_at", "updated_at"):
            if item.get(k) is not None and hasattr(item[k], "isoformat"):
                item[k] = item[k].isoformat()
        if item.get("background") is None:
            item["background"] = {"type": "color", "color": "#ffffff"}
        if item.get("elements") is None:
            item["elements"] = []
        if not include_notes:
            item["speaker_notes"] = ""
        slides.append(item)
    return slides


def _fetch_shares_for_presentation(cur, presentation_id: int) -> List[Dict[str, Any]]:
    cur.execute(
        """
        SELECT ps.id, ps.user_id, ps.permission, ps.created_at,
               u.username, u.full_name, u.role, u.email
        FROM presentation_shares ps
        JOIN users u ON u.id = ps.user_id
        WHERE ps.presentation_id = %s
        ORDER BY u.full_name ASC, u.username ASC;
        """,
        (presentation_id,),
    )
    out = []
    for r in cur.fetchall():
        out.append({
            "id": r[0],
            "user_id": r[1],
            "permission": r[2],
            "created_at": r[3].isoformat() if hasattr(r[3], "isoformat") else str(r[3]),
            "username": r[4],
            "full_name": r[5] or r[4],
            "role": r[6],
            "email": r[7] or "",
        })
    return out


def _build_thumbnail_snapshot(slides: List[Dict[str, Any]]) -> Dict[str, Any]:
    if not slides:
        return {}
    first = slides[0]
    return {
        "title": first.get("title") or "",
        "template_key": first.get("template_key") or "blank",
        "background": first.get("background") or {"type": "color", "color": "#ffffff"},
        "elements": first.get("elements") or [],
    }


def _default_starter_slide(title: str, creator: str) -> Dict[str, Any]:
    return {
        "slide_order": 0,
        "title": title,
        "template_key": "title",
        "background": {
            "type": "gradient",
            "color": "#14245C",
            "gradient": "linear-gradient(135deg, #14245C 0%, #2F4BB8 100%)",
        },
        "elements": [
            {
                "id": f"el_{uuid.uuid4().hex[:8]}",
                "type": "shape",
                "shapeKind": "pill",
                "x": 70,
                "y": 95,
                "w": 220,
                "h": 34,
                "bgColor": "#F5A524",
                "borderColor": "#F5A524",
                "borderWidth": 0,
                "text": "RATHINAM OPERATIONS",
                "textColor": "#14245C",
                "fontSize": 12,
                "bold": True,
                "zIndex": 1,
            },
            {
                "id": f"el_{uuid.uuid4().hex[:8]}",
                "type": "text",
                "variant": "heading",
                "content": title or "Food Operations Presentation",
                "x": 70,
                "y": 160,
                "w": 820,
                "h": 130,
                "fontFamily": "Plus Jakarta Sans",
                "fontSize": 42,
                "bold": True,
                "italic": False,
                "underline": False,
                "align": "left",
                "color": "#ffffff",
                "bgColor": "transparent",
                "zIndex": 2,
            },
            {
                "id": f"el_{uuid.uuid4().hex[:8]}",
                "type": "text",
                "variant": "subheading",
                "content": f"Prepared by {creator} • Monthly Review Deck",
                "x": 70,
                "y": 310,
                "w": 760,
                "h": 56,
                "fontFamily": "Plus Jakarta Sans",
                "fontSize": 20,
                "bold": False,
                "italic": False,
                "underline": False,
                "align": "left",
                "color": "#CBD5E1",
                "bgColor": "transparent",
                "zIndex": 3,
            },
        ],
        "speaker_notes": "",
        "transition": "inherit",
        "duration_sec": None,
    }


def _load_presentation_full(cur, pres_row: dict, perm: str) -> Dict[str, Any]:
    can_notes = perm in ("owner", "edit")
    slides = _fetch_slides_for_presentation(cur, pres_row["id"], include_notes=can_notes)
    shares = _fetch_shares_for_presentation(cur, pres_row["id"]) if can_notes else []
    period_label = ""
    if pres_row.get("period_id"):
        cur.execute("SELECT period_label FROM billing_periods WHERE id = %s;", (pres_row["period_id"],))
        pr = cur.fetchone()
        if pr:
            period_label = pr[0] or ""
    return {
        **pres_row,
        "period_label": period_label,
        "slides": slides,
        "slides_count": len(slides),
        "shares": shares,
        "user_permission": perm,
    }


# =============================================================================
# CRUD & PERMISSIONS ENDPOINTS
# =============================================================================

@router.get("")
def list_presentations(
    request: Request,
    module: str = "food",
    period_id: Optional[str] = None,
    search: str = "",
):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            conn.commit()
            actor = _resolve_actor(request, cur)
            if not actor:
                raise HTTPException(status_code=401, detail="Authentication required")

            where_clauses = ["p.module = %s"]
            params: List[Any] = [module.strip().lower() or "food"]

            if period_id and str(period_id).lower() not in ("all", "none", ""):
                try:
                    pid_int = int(period_id)
                    # Include period-specific presentations AND unassigned ("All Months") decks
                    where_clauses.append("(p.period_id = %s OR p.period_id IS NULL)")
                    params.append(pid_int)
                except ValueError:
                    pass

            if search.strip():
                like_q = f"%{search.strip()}%"
                where_clauses.append("(LOWER(p.title) LIKE LOWER(%s) OR LOWER(p.description) LIKE LOWER(%s) OR LOWER(p.created_by_name) LIKE LOWER(%s))")
                params.extend([like_q, like_q, like_q])

            sql = f"""
                SELECT p.*, bp.period_label
                FROM presentations p
                LEFT JOIN billing_periods bp ON bp.id = p.period_id
                WHERE {' AND '.join(where_clauses)}
                ORDER BY p.updated_at DESC, p.id DESC;
            """
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
            cols = [d[0] for d in cur.description]

            items = []
            for r in rows:
                item = dict(zip(cols, r))
                for k in ("created_at", "updated_at"):
                    if item.get(k) is not None and hasattr(item[k], "isoformat"):
                        item[k] = item[k].isoformat()
                if item.get("theme_settings") is None:
                    item["theme_settings"] = {}
                if item.get("thumbnail_slide") is None:
                    item["thumbnail_slide"] = {}
                perm = _resolve_presentation_permission(cur, item, actor)
                if perm == "none":
                    continue
                item["user_permission"] = perm
                items.append(item)

            return {
                "status": "success",
                "presentations": items,
                "can_create": _can_create_in_module(cur, actor, module.strip().lower() or "food"),
            }
    finally:
        db.release_db_connection(conn)


@router.get("/shared/{share_token}")
def get_shared_presentation(share_token: str, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            conn.commit()
            cur.execute("SELECT * FROM presentations WHERE share_token = %s;", (share_token.strip(),))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Shared presentation link not found")
            pres = _row_to_pres_dict(cur, row)

            actor = _resolve_actor(request, cur)
            perm = _resolve_presentation_permission(cur, pres, actor) if actor else "none"
            if perm == "none":
                if not pres.get("is_public_link_enabled"):
                    raise HTTPException(status_code=403, detail="Public viewing link is disabled and you do not have direct access")
                perm = "view"
            if not pres.get("is_public_link_enabled") and perm == "none":
                raise HTTPException(status_code=403, detail="Access denied")

            return {
                "status": "success",
                "presentation": _load_presentation_full(cur, pres, perm),
            }
    finally:
        db.release_db_connection(conn)


@router.get("/media/{filename}")
def get_presentation_media(filename: str):
    target = _find_pres_media_path(filename)
    if not target:
        raise HTTPException(status_code=404, detail="Media file not found")
    ext = os.path.splitext(target)[1].lower()
    mime = mimetypes.guess_type(target)[0] or "application/octet-stream"
    disp = "attachment" if ext in (".svg", ".html", ".htm", ".js", ".xml") else "inline"
    return FileResponse(
        path=target,
        media_type=mime,
        filename=os.path.basename(target) if disp == "attachment" else None,
        content_disposition_type=disp,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@router.get("/{presentation_id}")
def get_presentation(presentation_id: int, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            conn.commit()
            actor = _resolve_actor(request, cur)
            if not actor:
                raise HTTPException(status_code=401, detail="Authentication required")
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            perm = _resolve_presentation_permission(cur, pres, actor)
            if perm == "none":
                raise HTTPException(status_code=403, detail="You do not have permission to view this presentation")
            return {
                "status": "success",
                "presentation": _load_presentation_full(cur, pres, perm),
            }
    finally:
        db.release_db_connection(conn)


@router.post("")
def create_presentation(req: PresentationCreateRequest, request: Request):
    title = (req.title or "").strip()
    if not title:
        raise HTTPException(status_code=400, detail="Presentation name is required")
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            mod = (req.module or "food").strip().lower()
            if not _can_create_in_module(cur, actor, mod):
                raise HTTPException(status_code=403, detail="Your role does not have permission to create presentations")

            slides_in = [s.model_dump() for s in req.slides] if req.slides else [_default_starter_slide(title, actor["full_name"])]
            for idx, s in enumerate(slides_in):
                s["slide_order"] = idx

            thumb = _build_thumbnail_snapshot(slides_in)
            share_token = secrets.token_urlsafe(16)
            default_acc = req.default_access if req.default_access in ("module_view", "private") else "module_view"

            cur.execute(
                """
                INSERT INTO presentations (
                    module, period_id, title, description, created_by_id, created_by_name,
                    share_token, is_public_link_enabled, default_access, default_slide_duration,
                    default_transition, theme_settings, slides_count, thumbnail_slide
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, true, %s, %s, %s, %s::jsonb, %s, %s::jsonb)
                RETURNING *;
                """,
                (
                    mod,
                    req.period_id,
                    title,
                    (req.description or "").strip(),
                    actor["id"],
                    actor["full_name"],
                    share_token,
                    default_acc,
                    max(1, min(120, int(req.default_slide_duration or 5))),
                    req.default_transition or "fade",
                    json.dumps(req.theme_settings or {}),
                    len(slides_in),
                    json.dumps(thumb),
                ),
            )
            pres_row = _row_to_pres_dict(cur, cur.fetchone())

            for idx, s in enumerate(slides_in):
                cur.execute(
                    """
                    INSERT INTO presentation_slides (
                        presentation_id, slide_order, title, template_key,
                        background, elements, speaker_notes, transition, duration_sec
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s);
                    """,
                    (
                        pres_row["id"],
                        idx,
                        s.get("title") or f"Slide {idx + 1}",
                        s.get("template_key") or "blank",
                        json.dumps(s.get("background") or {"type": "color", "color": "#ffffff"}),
                        json.dumps(s.get("elements") or []),
                        s.get("speaker_notes") or "",
                        s.get("transition") or "inherit",
                        s.get("duration_sec"),
                    ),
                )

            conn.commit()
            return {
                "status": "success",
                "message": "Presentation created",
                "presentation": _load_presentation_full(cur, pres_row, "owner"),
            }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to create presentation: {str(e)}")
    finally:
        db.release_db_connection(conn)


@router.put("/{presentation_id}")
def update_presentation(presentation_id: int, req: PresentationUpdateRequest, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            perm = _resolve_presentation_permission(cur, pres, actor)
            if perm not in ("owner", "edit"):
                raise HTTPException(status_code=403, detail="View-only permission: editing is not allowed")

            updates = ["updated_at = CURRENT_TIMESTAMP"]
            params: List[Any] = []

            if req.title is not None:
                clean_title = req.title.strip()
                if not clean_title:
                    raise HTTPException(status_code=400, detail="Presentation name cannot be empty")
                updates.append("title = %s")
                params.append(clean_title)
            if req.description is not None:
                updates.append("description = %s")
                params.append(req.description.strip())
            if req.clear_period:
                updates.append("period_id = NULL")
            elif req.period_id is not None:
                updates.append("period_id = %s")
                params.append(req.period_id)
            if req.default_slide_duration is not None:
                updates.append("default_slide_duration = %s")
                params.append(max(1, min(120, int(req.default_slide_duration))))
            if req.default_transition is not None:
                updates.append("default_transition = %s")
                params.append(req.default_transition)
            if req.default_access is not None and req.default_access in ("module_view", "private") and perm == "owner":
                updates.append("default_access = %s")
                params.append(req.default_access)
            if req.is_public_link_enabled is not None and perm == "owner":
                updates.append("is_public_link_enabled = %s")
                params.append(bool(req.is_public_link_enabled))
            if req.theme_settings is not None:
                updates.append("theme_settings = %s::jsonb")
                params.append(json.dumps(req.theme_settings))

            if req.slides is not None:
                slides_in = [s.model_dump() for s in req.slides]
                if len(slides_in) == 0:
                    raise HTTPException(status_code=400, detail="Presentation must keep at least 1 slide")
                cur.execute("DELETE FROM presentation_slides WHERE presentation_id = %s;", (presentation_id,))
                for idx, s in enumerate(slides_in):
                    cur.execute(
                        """
                        INSERT INTO presentation_slides (
                            presentation_id, slide_order, title, template_key,
                            background, elements, speaker_notes, transition, duration_sec
                        )
                        VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s);
                        """,
                        (
                            presentation_id,
                            idx,
                            s.get("title") or f"Slide {idx + 1}",
                            s.get("template_key") or "blank",
                            json.dumps(s.get("background") or {"type": "color", "color": "#ffffff"}),
                            json.dumps(s.get("elements") or []),
                            s.get("speaker_notes") or "",
                            s.get("transition") or "inherit",
                            s.get("duration_sec"),
                        ),
                    )
                thumb = _build_thumbnail_snapshot(slides_in)
                updates.append("slides_count = %s")
                params.append(len(slides_in))
                updates.append("thumbnail_slide = %s::jsonb")
                params.append(json.dumps(thumb))

            params.append(presentation_id)
            cur.execute(
                f"UPDATE presentations SET {', '.join(updates)} WHERE id = %s RETURNING *;",
                tuple(params),
            )
            updated_pres = _row_to_pres_dict(cur, cur.fetchone())
            conn.commit()
            return {
                "status": "success",
                "message": "Presentation saved",
                "presentation": _load_presentation_full(cur, updated_pres, perm),
            }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to save presentation: {str(e)}")
    finally:
        db.release_db_connection(conn)


@router.post("/{presentation_id}/duplicate")
def duplicate_presentation(presentation_id: int, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            if not actor:
                raise HTTPException(status_code=401, detail="Authentication required")
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            src = _row_to_pres_dict(cur, row)
            perm = _resolve_presentation_permission(cur, src, actor)
            if perm == "none" or not _can_create_in_module(cur, actor, src.get("module") or "food"):
                raise HTTPException(status_code=403, detail="Permission denied to duplicate presentation")

            slides = _fetch_slides_for_presentation(cur, presentation_id, include_notes=(perm in ("owner", "edit")))
            new_title = f"{src['title']} (Copy)"[:250]
            new_token = secrets.token_urlsafe(16)

            cur.execute(
                """
                INSERT INTO presentations (
                    module, period_id, title, description, created_by_id, created_by_name,
                    share_token, is_public_link_enabled, default_access, default_slide_duration,
                    default_transition, theme_settings, slides_count, thumbnail_slide
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, true, %s, %s, %s, %s::jsonb, %s, %s::jsonb)
                RETURNING *;
                """,
                (
                    src.get("module") or "food",
                    src.get("period_id"),
                    new_title,
                    src.get("description") or "",
                    actor["id"],
                    actor["full_name"],
                    new_token,
                    src.get("default_access") or "module_view",
                    src.get("default_slide_duration") or 5,
                    src.get("default_transition") or "fade",
                    json.dumps(src.get("theme_settings") or {}),
                    len(slides),
                    json.dumps(_build_thumbnail_snapshot(slides)),
                ),
            )
            new_pres = _row_to_pres_dict(cur, cur.fetchone())
            for idx, s in enumerate(slides):
                cur.execute(
                    """
                    INSERT INTO presentation_slides (
                        presentation_id, slide_order, title, template_key,
                        background, elements, speaker_notes, transition, duration_sec
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s, %s, %s);
                    """,
                    (
                        new_pres["id"],
                        idx,
                        s.get("title") or f"Slide {idx + 1}",
                        s.get("template_key") or "blank",
                        json.dumps(s.get("background") or {"type": "color", "color": "#ffffff"}),
                        json.dumps(s.get("elements") or []),
                        s.get("speaker_notes") or "",
                        s.get("transition") or "inherit",
                        s.get("duration_sec"),
                    ),
                )
            conn.commit()
            return {
                "status": "success",
                "message": "Presentation duplicated",
                "presentation": _load_presentation_full(cur, new_pres, "owner"),
            }
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to duplicate presentation: {str(e)}")
    finally:
        db.release_db_connection(conn)


@router.delete("/{presentation_id}")
def delete_presentation(presentation_id: int, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            perm = _resolve_presentation_permission(cur, pres, actor)
            if perm != "owner":
                raise HTTPException(status_code=403, detail="Only the creator or an admin can delete this presentation")

            cur.execute("SELECT saved_filename FROM presentation_assets WHERE presentation_id = %s;", (presentation_id,))
            asset_files = [r[0] for r in cur.fetchall() if r[0]]
            cur.execute("DELETE FROM presentations WHERE id = %s;", (presentation_id,))
            conn.commit()

            for fname in asset_files:
                fpath = _find_pres_media_path(fname)
                if fpath and os.path.exists(fpath):
                    try:
                        os.remove(fpath)
                    except Exception:
                        pass

            return {"status": "success", "deleted_id": presentation_id}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Failed to delete presentation: {str(e)}")
    finally:
        db.release_db_connection(conn)


# =============================================================================
# SHARING & PERMISSIONS ENDPOINTS
# =============================================================================

@router.get("/{presentation_id}/shares")
def get_presentation_shares(presentation_id: int, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            perm = _resolve_presentation_permission(cur, pres, actor)
            if perm not in ("owner", "edit"):
                raise HTTPException(status_code=403, detail="Access denied")
            return {
                "status": "success",
                "share_token": pres["share_token"],
                "is_public_link_enabled": pres["is_public_link_enabled"],
                "default_access": pres["default_access"],
                "shares": _fetch_shares_for_presentation(cur, presentation_id),
            }
    finally:
        db.release_db_connection(conn)


@router.post("/{presentation_id}/shares")
def upsert_presentation_share(presentation_id: int, req: ShareUserRequest, request: Request):
    perm_val = str(req.permission or "view").lower()
    if perm_val not in ("view", "edit"):
        raise HTTPException(status_code=400, detail="Permission must be 'view' or 'edit'")
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            if _resolve_presentation_permission(cur, pres, actor) != "owner":
                raise HTTPException(status_code=403, detail="Only owner or admin can change sharing permissions")

            cur.execute("SELECT id FROM users WHERE id = %s;", (req.user_id,))
            if not cur.fetchone():
                raise HTTPException(status_code=404, detail="Target user not found")

            cur.execute(
                """
                INSERT INTO presentation_shares (presentation_id, user_id, permission, shared_by_id)
                VALUES (%s, %s, %s, %s)
                ON CONFLICT (presentation_id, user_id)
                DO UPDATE SET permission = EXCLUDED.permission, shared_by_id = EXCLUDED.shared_by_id;
                """,
                (presentation_id, req.user_id, perm_val, actor["id"]),
            )
            conn.commit()
            return {"status": "success", "shares": _fetch_shares_for_presentation(cur, presentation_id)}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        db.release_db_connection(conn)


@router.delete("/{presentation_id}/shares/{user_id}")
def remove_presentation_share(presentation_id: int, user_id: int, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            if _resolve_presentation_permission(cur, pres, actor) != "owner":
                raise HTTPException(status_code=403, detail="Only owner or admin can remove shared users")
            cur.execute(
                "DELETE FROM presentation_shares WHERE presentation_id = %s AND user_id = %s;",
                (presentation_id, user_id),
            )
            conn.commit()
            return {"status": "success", "shares": _fetch_shares_for_presentation(cur, presentation_id)}
    finally:
        db.release_db_connection(conn)


@router.put("/{presentation_id}/share-settings")
def update_share_settings(presentation_id: int, req: ShareSettingsRequest, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            if _resolve_presentation_permission(cur, pres, actor) != "owner":
                raise HTTPException(status_code=403, detail="Only owner or admin can update sharing settings")
            updates = ["updated_at = CURRENT_TIMESTAMP"]
            params: List[Any] = []
            if req.is_public_link_enabled is not None:
                updates.append("is_public_link_enabled = %s")
                params.append(bool(req.is_public_link_enabled))
            if req.default_access is not None and req.default_access in ("module_view", "private"):
                updates.append("default_access = %s")
                params.append(req.default_access)
            params.append(presentation_id)
            cur.execute(f"UPDATE presentations SET {', '.join(updates)} WHERE id = %s RETURNING *;", tuple(params))
            updated = _row_to_pres_dict(cur, cur.fetchone())
            conn.commit()
            return {
                "status": "success",
                "is_public_link_enabled": updated["is_public_link_enabled"],
                "default_access": updated["default_access"],
                "share_token": updated["share_token"],
            }
    finally:
        db.release_db_connection(conn)


# =============================================================================
# MEDIA UPLOAD & SERVING
# =============================================================================

@router.post("/{presentation_id}/upload-media")
async def upload_presentation_media(
    presentation_id: int,
    request: Request,
    files: List[UploadFile] = File(...),
):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            if _resolve_presentation_permission(cur, pres, actor) not in ("owner", "edit"):
                raise HTTPException(status_code=403, detail="Edit permission required to upload media")

            uploaded_items = []
            for f in files:
                orig_name = f.filename or "media.png"
                _, ext = os.path.splitext(orig_name.lower())
                if ext not in ALLOWED_MEDIA_EXTS:
                    raise HTTPException(status_code=400, detail=f"Unsupported media file format: {ext or 'unknown'}")

                content = await f.read()
                if len(content) > MAX_MEDIA_BYTES:
                    raise HTTPException(status_code=400, detail=f"{orig_name} exceeds 50 MB size limit")

                pres_mod_slug = _safe_pres_slug(pres.get("module"), fallback="food")
                pres_title_slug = _safe_pres_slug(pres.get("title"), fallback="deck", max_len=30)
                dest_dir = _get_pres_media_dir(pres_mod_slug)
                safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", orig_name)
                saved_filename = f"{pres_mod_slug}_pres{presentation_id}_{pres_title_slug}_{uuid.uuid4().hex[:8]}_{safe_name}"
                dest_path = os.path.join(dest_dir, saved_filename)
                with open(dest_path, "wb") as out_f:
                    out_f.write(content)

                mime = f.content_type or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
                media_url = f"/api/presentations/media/{saved_filename}"

                cur.execute(
                    """
                    INSERT INTO presentation_assets (
                        presentation_id, file_name, file_path, saved_filename, mime_type, file_size, uploaded_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s)
                    RETURNING id;
                    """,
                    (presentation_id, orig_name, media_url, saved_filename, mime, len(content), actor["full_name"]),
                )
                asset_id = cur.fetchone()[0]
                uploaded_items.append({
                    "id": asset_id,
                    "file_name": orig_name,
                    "url": media_url,
                    "mime_type": mime,
                    "file_size": len(content),
                    "is_video": ext in ALLOWED_VIDEO_EXTS,
                })
            conn.commit()
            return {"status": "success", "assets": uploaded_items}
    except HTTPException:
        conn.rollback()
        raise
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=500, detail=f"Media upload failed: {str(e)}")
    finally:
        db.release_db_connection(conn)


# Export & utility helpers follow below


# =============================================================================
# EXPORT HELPERS (PDF via ReportLab & PPTX via python-pptx)
# =============================================================================

def _resolve_local_image_path(url: str) -> Optional[str]:
    if not url or not isinstance(url, str):
        return None
    clean = url.split("?")[0]
    for prefix in ("/Report/api/presentations/media/", "/api/presentations/media/"):
        if prefix in clean:
            fname = os.path.basename(clean.split(prefix, 1)[1])
            p = _find_pres_media_path(fname)
            if p:
                return p
    for prefix in ("/Report/uploads/presentations/", "/uploads/presentations/"):
        if prefix in clean:
            fname = os.path.basename(clean.split(prefix, 1)[1])
            p = _find_pres_media_path(fname)
            if p:
                return p
    return None


def _hex_to_rgb(hex_str: Optional[str], fallback=(20, 36, 92)):
    if not hex_str or not isinstance(hex_str, str):
        return fallback
    s = hex_str.strip()
    if s.startswith("#"):
        s = s[1:]
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    if len(s) >= 6:
        try:
            return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16))
        except ValueError:
            return fallback
    return fallback


def _get_cropped_image_bytes(local_path: str, crop: Optional[dict] = None) -> Optional[io.BytesIO]:
    """Loads local image via Pillow, applies optional crop, and returns PNG/JPEG bytes."""
    if not local_path or local_path.lower().endswith(".svg"):
        return None
    try:
        from PIL import Image, ImageOps
        with Image.open(local_path) as im:
            im = ImageOps.exif_transpose(im)
            if crop and isinstance(crop, dict):
                top_pct = max(0.0, min(45.0, float(crop.get("top", 0) or 0))) / 100.0
                right_pct = max(0.0, min(45.0, float(crop.get("right", 0) or 0))) / 100.0
                bottom_pct = max(0.0, min(45.0, float(crop.get("bottom", 0) or 0))) / 100.0
                left_pct = max(0.0, min(45.0, float(crop.get("left", 0) or 0))) / 100.0
                if top_pct + bottom_pct < 0.95 and left_pct + right_pct < 0.95:
                    w, h = im.size
                    box = (
                        int(w * left_pct),
                        int(h * top_pct),
                        max(int(w * left_pct) + 2, int(w * (1.0 - right_pct))),
                        max(int(h * top_pct) + 2, int(h * (1.0 - bottom_pct))),
                    )
                    im = im.crop(box)
            if im.mode in ("RGBA", "LA", "P"):
                im = im.convert("RGBA")
                fmt = "PNG"
            else:
                im = im.convert("RGB")
                fmt = "JPEG"
            buf = io.BytesIO()
            im.save(buf, format=fmt)
            buf.seek(0)
            return buf
    except Exception:
        return None


def _safe_filename(name: str, ext: str) -> str:
    base = re.sub(r"[^a-zA-Z0-9 _-]", "_", (name or "presentation")).strip() or "presentation"
    return f"{base[:80]}.{ext}"


@router.get("/{presentation_id}/export/pdf")
def export_presentation_pdf(presentation_id: int, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            perm = _resolve_presentation_permission(cur, pres, actor) if actor else ("view" if pres.get("is_public_link_enabled") else "none")
            if perm == "none":
                raise HTTPException(status_code=403, detail="Access denied")
            slides = _fetch_slides_for_presentation(cur, presentation_id, include_notes=False)
    finally:
        db.release_db_connection(conn)

    from reportlab.pdfgen import canvas as rl_canvas
    from reportlab.lib.colors import Color
    from reportlab.lib.utils import ImageReader
    from reportlab.platypus import Paragraph, Table, TableStyle
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_LEFT, TA_CENTER, TA_RIGHT

    buf = io.BytesIO()
    PAGE_W, PAGE_H = 960.0, 540.0
    c = rl_canvas.Canvas(buf, pagesize=(PAGE_W, PAGE_H))
    c.setTitle(pres.get("title") or "Presentation")

    def rl_color(hex_val, fallback=(255, 255, 255)):
        r, g, b = _hex_to_rgb(hex_val, fallback=fallback)
        return Color(r / 255.0, g / 255.0, b / 255.0)

    for s_idx, slide in enumerate(slides):
        bg = slide.get("background") or {}
        bg_hex = bg.get("color") or "#ffffff"
        c.setFillColor(rl_color(bg_hex, (255, 255, 255)))
        c.rect(0, 0, PAGE_W, PAGE_H, stroke=0, fill=1)

        if bg.get("imageUrl"):
            local_bg = _resolve_local_image_path(bg.get("imageUrl"))
            img_buf = _get_cropped_image_bytes(local_bg) if local_bg else None
            if img_buf:
                c.drawImage(ImageReader(img_buf), 0, 0, width=PAGE_W, height=PAGE_H, preserveAspectRatio=False, mask="auto")

        elements = sorted(slide.get("elements") or [], key=lambda e: int(e.get("zIndex", 1) or 1))
        for el in elements:
            etype = el.get("type")
            x = float(el.get("x", 40) or 0)
            y_top = float(el.get("y", 40) or 0)
            w = max(20.0, float(el.get("w", 200) or 200))
            h = max(12.0, float(el.get("h", 60) or 60))
            y_pdf = PAGE_H - y_top - h

            if etype == "shape":
                kind = el.get("shapeKind") or "rect"
                fill_hex = el.get("bgColor") or "#14245C"
                stroke_hex = el.get("borderColor") or fill_hex
                bw = float(el.get("borderWidth", 0) or 0)
                if fill_hex != "transparent":
                    c.setFillColor(rl_color(fill_hex, (20, 36, 92)))
                c.setStrokeColor(rl_color(stroke_hex, (20, 36, 92)))
                c.setLineWidth(bw)
                do_fill = 1 if fill_hex != "transparent" else 0
                do_stroke = 1 if bw > 0 else 0
                if kind == "circle":
                    c.ellipse(x, y_pdf, x + w, y_pdf + h, stroke=do_stroke, fill=do_fill)
                elif kind == "line":
                    c.setStrokeColor(rl_color(fill_hex if fill_hex != "transparent" else stroke_hex, (20, 36, 92)))
                    c.setLineWidth(max(2.0, min(8.0, h)))
                    c.line(x, y_pdf + h / 2.0, x + w, y_pdf + h / 2.0)
                else:
                    rad = min(h / 2.0, 20.0) if kind in ("pill", "rounded", "callout") else 0.0
                    c.roundRect(x, y_pdf, w, h, rad, stroke=do_stroke, fill=do_fill)
                if el.get("text"):
                    tc = rl_color(el.get("textColor") or "#ffffff", (255, 255, 255))
                    fs = float(el.get("fontSize", 13) or 13)
                    style = ParagraphStyle(
                        name=f"sh_{s_idx}",
                        fontName="Helvetica-Bold" if el.get("bold", True) else "Helvetica",
                        fontSize=fs,
                        leading=fs * 1.25,
                        textColor=tc,
                        alignment=TA_CENTER,
                    )
                    p = Paragraph(html.escape(str(el["text"])).replace("\n", "<br/>"), style)
                    pw, ph = p.wrap(max(10, w - 12), h)
                    p.drawOn(c, x + 6, y_pdf + max(0, (h - ph) / 2.0))

            elif etype == "text":
                bg_box = el.get("bgColor")
                if bg_box and bg_box != "transparent":
                    c.setFillColor(rl_color(bg_box, (255, 248, 225)))
                    c.roundRect(x, y_pdf, w, h, 8, stroke=0, fill=1)
                variant = el.get("variant") or "paragraph"
                fs = float(el.get("fontSize", 16) or 16)
                is_b = bool(el.get("bold", variant in ("heading", "subheading")))
                is_i = bool(el.get("italic", False))
                font_name = "Helvetica-BoldOblique" if (is_b and is_i) else ("Helvetica-Bold" if is_b else ("Helvetica-Oblique" if is_i else "Helvetica"))
                align_map = {"left": TA_LEFT, "center": TA_CENTER, "right": TA_RIGHT}
                style = ParagraphStyle(
                    name=f"tx_{s_idx}_{id(el)}",
                    fontName=font_name,
                    fontSize=fs,
                    leading=fs * 1.32,
                    textColor=rl_color(el.get("color") or "#0f172a", (15, 23, 42)),
                    alignment=align_map.get(el.get("align", "left"), TA_LEFT),
                )
                lines = str(el.get("content") or "").splitlines() or [""]
                formatted_lines = []
                for li, ln in enumerate(lines):
                    esc = html.escape(ln)
                    if variant == "bullets" and ln.strip():
                        esc = f"&bull;  {esc}"
                    elif variant == "numbered" and ln.strip():
                        esc = f"{li + 1}.  {esc}"
                    if el.get("underline"):
                        esc = f"<u>{esc}</u>"
                    formatted_lines.append(esc)
                p = Paragraph("<br/>".join(formatted_lines), style)
                _, ph = p.wrap(max(10, w - 16), max(20, h - 10))
                p.drawOn(c, x + 8, y_pdf + h - min(h - 6, ph + 8))

            elif etype == "image":
                cap_h = 22.0 if el.get("caption") else 0.0
                img_h = max(20.0, h - cap_h)
                local_img = _resolve_local_image_path(el.get("url") or "")
                img_buf = _get_cropped_image_bytes(local_img, el.get("crop")) if local_img else None
                if img_buf:
                    c.drawImage(ImageReader(img_buf), x, y_pdf + cap_h, width=w, height=img_h, preserveAspectRatio=True, anchor="c", mask="auto")
                else:
                    c.setFillColor(rl_color("#f1f5f9"))
                    c.setStrokeColor(rl_color("#cbd5e1"))
                    c.roundRect(x, y_pdf + cap_h, w, img_h, 6, stroke=1, fill=1)
                if el.get("caption"):
                    cap_style = ParagraphStyle(name="cap", fontName="Helvetica", fontSize=10.5, textColor=rl_color("#475569"), alignment=TA_CENTER)
                    cp = Paragraph(html.escape(str(el["caption"])), cap_style)
                    cp.wrap(w, cap_h)
                    cp.drawOn(c, x, y_pdf + 4)

            elif etype == "gallery":
                imgs = el.get("images") or []
                cols = max(1, min(3, int(el.get("columns", 2) or 2)))
                if imgs:
                    rows_cnt = max(1, (len(imgs) + cols - 1) // cols)
                    gap = 10.0
                    cw = (w - gap * (cols - 1)) / cols
                    ch = (h - gap * (rows_cnt - 1)) / rows_cnt
                    for gi, gitem in enumerate(imgs):
                        col_i = gi % cols
                        row_i = gi // cols
                        gx = x + col_i * (cw + gap)
                        gy = y_pdf + h - (row_i + 1) * ch - row_i * gap
                        cap = gitem.get("caption") or ""
                        gh = ch - (18.0 if cap else 0.0)
                        local_g = _resolve_local_image_path(gitem.get("url") or "")
                        gbuf = _get_cropped_image_bytes(local_g) if local_g else None
                        if gbuf:
                            c.drawImage(ImageReader(gbuf), gx, gy + (18.0 if cap else 0.0), width=cw, height=max(16, gh), preserveAspectRatio=True, anchor="c", mask="auto")
                        if cap:
                            cap_p = Paragraph(html.escape(cap), ParagraphStyle(name="gcap", fontName="Helvetica", fontSize=9.5, textColor=rl_color("#475569"), alignment=TA_CENTER))
                            cap_p.wrap(cw, 16)
                            cap_p.drawOn(c, gx, gy + 2)

            elif etype == "link":
                variant = el.get("styleVariant") or "button"
                bg_l = el.get("bgColor") or ("#2F4BB8" if variant == "button" else "#F8FAFC")
                tc_l = el.get("textColor") or ("#ffffff" if variant == "button" else "#2F4BB8")
                if variant != "text":
                    c.setFillColor(rl_color(bg_l))
                    c.setStrokeColor(rl_color("#CBD5E1"))
                    c.roundRect(x, y_pdf, w, h, 8, stroke=1 if variant == "card" else 0, fill=1)
                lbl = el.get("label") or el.get("url") or "Open Link"
                lstyle = ParagraphStyle(name="lnk", fontName="Helvetica-Bold", fontSize=float(el.get("fontSize", 14) or 14), textColor=rl_color(tc_l), alignment=TA_CENTER if variant == "button" else TA_LEFT)
                lp = Paragraph(html.escape(lbl), lstyle)
                _, lph = lp.wrap(max(10, w - 16), h)
                lp.drawOn(c, x + 8, y_pdf + max(2, (h - lph) / 2.0))
                raw_url = str(el.get("url") or "").strip()
                if el.get("linkKind", "external") == "external" and raw_url:
                    full_url = raw_url if raw_url.startswith(("http://", "https://")) else f"https://{raw_url}"
                    c.linkURL(full_url, (x, y_pdf, x + w, y_pdf + h), relative=0)

            elif etype == "table":
                rows_data = el.get("rows") or [["Column 1", "Column 2"], ["Value 1", "Value 2"]]
                num_cols = max(1, max((len(r) for r in rows_data), default=1))
                norm_rows = [[str(r[ci]) if ci < len(r) else "" for ci in range(num_cols)] for r in rows_data]
                col_w = w / num_cols
                t = Table(norm_rows, colWidths=[col_w] * num_cols)
                hdr_col = rl_color(el.get("headerColor") or "#14245C", (20, 36, 92))
                t.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, 0), hdr_col),
                    ("TEXTCOLOR", (0, 0), (-1, 0), rl_color("#ffffff")),
                    ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                    ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
                    ("FONTSIZE", (0, 0), (-1, -1), 11),
                    ("GRID", (0, 0), (-1, -1), 0.75, rl_color("#CBD5E1")),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("TOPPADDING", (0, 0), (-1, -1), 6),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ]))
                _, th = t.wrapOn(c, w, h)
                t.drawOn(c, x, y_pdf + h - min(h, th))

            elif etype == "icon":
                c.setFillColor(rl_color(el.get("bgColor") or "#EEF2FF"))
                c.roundRect(x, y_pdf, w, h, 12, stroke=0, fill=1)
                lbl = el.get("label") or el.get("iconName") or "Icon"
                ip = Paragraph(html.escape(str(lbl)), ParagraphStyle(name="ic", fontName="Helvetica-Bold", fontSize=11, textColor=rl_color(el.get("color") or "#14245C"), alignment=TA_CENTER))
                _, iph = ip.wrap(w - 8, h)
                ip.drawOn(c, x + 4, y_pdf + max(2, (h - iph) / 2.0))

            elif etype == "video":
                c.setFillColor(rl_color("#0F172A"))
                c.roundRect(x, y_pdf, w, h, 10, stroke=0, fill=1)
                vtxt = f"Video: {el.get('title') or el.get('url') or 'Embedded Video'}"
                vp = Paragraph(html.escape(vtxt), ParagraphStyle(name="vid", fontName="Helvetica-Bold", fontSize=13, textColor=rl_color("#ffffff"), alignment=TA_CENTER))
                _, vph = vp.wrap(w - 20, h)
                vp.drawOn(c, x + 10, y_pdf + max(4, (h - vph) / 2.0))
                if el.get("url"):
                    c.linkURL(str(el["url"]), (x, y_pdf, x + w, y_pdf + h), relative=0)

        c.showPage()

    c.save()
    buf.seek(0)
    out_name = _safe_filename(pres.get("title"), "pdf")
    return StreamingResponse(
        buf,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )


@router.get("/{presentation_id}/export/pptx")
def export_presentation_pptx(presentation_id: int, request: Request):
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            ensure_presentation_tables(cur)
            actor = _resolve_actor(request, cur)
            cur.execute("SELECT * FROM presentations WHERE id = %s;", (presentation_id,))
            row = cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="Presentation not found")
            pres = _row_to_pres_dict(cur, row)
            perm = _resolve_presentation_permission(cur, pres, actor) if actor else ("view" if pres.get("is_public_link_enabled") else "none")
            if perm == "none":
                raise HTTPException(status_code=403, detail="Access denied")
            slides = _fetch_slides_for_presentation(cur, presentation_id, include_notes=(perm in ("owner", "edit")))
    finally:
        db.release_db_connection(conn)

    from pptx import Presentation as PptxPresentation
    from pptx.util import Inches, Pt
    from pptx.dml.color import RGBColor
    from pptx.enum.text import PP_ALIGN
    from pptx.enum.shapes import MSO_SHAPE

    prs = PptxPresentation()
    prs.slide_width = Inches(13.333)
    prs.slide_height = Inches(7.5)
    blank_layout = prs.slide_layouts[6]

    SX = 13.333 / 960.0
    SY = 7.5 / 540.0

    def to_rgb(hex_val, fallback=(255, 255, 255)):
        r, g, b = _hex_to_rgb(hex_val, fallback=fallback)
        return RGBColor(r, g, b)

    align_map = {"left": PP_ALIGN.LEFT, "center": PP_ALIGN.CENTER, "right": PP_ALIGN.RIGHT}

    for slide in slides:
        s = prs.slides.add_slide(blank_layout)
        bg = slide.get("background") or {}
        bg_fill = s.background.fill
        bg_fill.solid()
        bg_fill.fore_color.rgb = to_rgb(bg.get("color") or "#ffffff", (255, 255, 255))

        if bg.get("imageUrl"):
            local_bg = _resolve_local_image_path(bg.get("imageUrl"))
            img_buf = _get_cropped_image_bytes(local_bg) if local_bg else None
            if img_buf:
                s.shapes.add_picture(img_buf, Inches(0), Inches(0), Inches(13.333), Inches(7.5))

        elements = sorted(slide.get("elements") or [], key=lambda e: int(e.get("zIndex", 1) or 1))
        for el in elements:
            etype = el.get("type")
            x_in = Inches(float(el.get("x", 40) or 0) * SX)
            y_in = Inches(float(el.get("y", 40) or 0) * SY)
            w_in = Inches(max(20.0, float(el.get("w", 200) or 200)) * SX)
            h_in = Inches(max(12.0, float(el.get("h", 60) or 60)) * SY)

            if etype == "shape":
                kind = el.get("shapeKind") or "rect"
                mso = MSO_SHAPE.OVAL if kind == "circle" else (MSO_SHAPE.ROUNDED_RECTANGLE if kind in ("pill", "rounded", "callout") else MSO_SHAPE.RECTANGLE)
                shp = s.shapes.add_shape(mso, x_in, y_in, w_in, h_in)
                fill_hex = el.get("bgColor") or "#14245C"
                if fill_hex == "transparent":
                    shp.fill.background()
                else:
                    shp.fill.solid()
                    shp.fill.fore_color.rgb = to_rgb(fill_hex, (20, 36, 92))
                bw = float(el.get("borderWidth", 0) or 0)
                if bw > 0:
                    shp.line.color.rgb = to_rgb(el.get("borderColor") or "#14245C", (20, 36, 92))
                    shp.line.width = Pt(bw)
                else:
                    shp.line.fill.background()
                if el.get("text"):
                    tf = shp.text_frame
                    tf.word_wrap = True
                    p = tf.paragraphs[0]
                    p.text = str(el["text"])
                    p.alignment = PP_ALIGN.CENTER
                    p.font.size = Pt(float(el.get("fontSize", 13) or 13))
                    p.font.bold = bool(el.get("bold", True))
                    p.font.color.rgb = to_rgb(el.get("textColor") or "#ffffff", (255, 255, 255))

            elif etype == "text":
                tb = s.shapes.add_textbox(x_in, y_in, w_in, h_in)
                if el.get("bgColor") and el.get("bgColor") != "transparent":
                    tb.fill.solid()
                    tb.fill.fore_color.rgb = to_rgb(el["bgColor"], (255, 248, 225))
                tf = tb.text_frame
                tf.word_wrap = True
                variant = el.get("variant") or "paragraph"
                lines = str(el.get("content") or "").splitlines() or [""]
                fs = float(el.get("fontSize", 16) or 16)
                is_b = bool(el.get("bold", variant in ("heading", "subheading")))
                is_i = bool(el.get("italic", False))
                is_u = bool(el.get("underline", False))
                col = to_rgb(el.get("color") or "#0f172a", (15, 23, 42))
                al = align_map.get(el.get("align", "left"), PP_ALIGN.LEFT)

                for li, ln in enumerate(lines):
                    p = tf.paragraphs[0] if li == 0 else tf.add_paragraph()
                    txt = ln
                    if variant == "bullets" and ln.strip():
                        txt = f"• {ln}"
                    elif variant == "numbered" and ln.strip():
                        txt = f"{li + 1}. {ln}"
                    p.text = txt
                    p.alignment = al
                    p.font.size = Pt(fs)
                    p.font.bold = is_b
                    p.font.italic = is_i
                    p.font.underline = is_u
                    p.font.color.rgb = col

            elif etype == "image":
                cap = str(el.get("caption") or "").strip()
                img_h = max(20.0, float(el.get("h", 180) or 180) - (24.0 if cap else 0.0))
                local_img = _resolve_local_image_path(el.get("url") or "")
                img_buf = _get_cropped_image_bytes(local_img, el.get("crop")) if local_img else None
                if img_buf:
                    s.shapes.add_picture(img_buf, x_in, y_in, w_in, Inches(img_h * SY))
                if cap:
                    ctb = s.shapes.add_textbox(x_in, Inches((float(el.get("y", 40) or 0) + img_h) * SY), w_in, Inches(24.0 * SY))
                    cp = ctb.text_frame.paragraphs[0]
                    cp.text = cap
                    cp.alignment = PP_ALIGN.CENTER
                    cp.font.size = Pt(11)
                    cp.font.color.rgb = to_rgb("#475569", (71, 85, 105))

            elif etype == "gallery":
                imgs = el.get("images") or []
                cols = max(1, min(3, int(el.get("columns", 2) or 2)))
                if imgs:
                    rows_cnt = max(1, (len(imgs) + cols - 1) // cols)
                    gap = 10.0
                    cw = (float(el.get("w", 400) or 400) - gap * (cols - 1)) / cols
                    ch = (float(el.get("h", 260) or 260) - gap * (rows_cnt - 1)) / rows_cnt
                    for gi, gitem in enumerate(imgs):
                        ci = gi % cols
                        ri = gi // cols
                        gx = float(el.get("x", 40) or 0) + ci * (cw + gap)
                        gy = float(el.get("y", 40) or 0) + ri * (ch + gap)
                        gcap = str(gitem.get("caption") or "").strip()
                        gh = max(16.0, ch - (18.0 if gcap else 0.0))
                        local_g = _resolve_local_image_path(gitem.get("url") or "")
                        gbuf = _get_cropped_image_bytes(local_g) if local_g else None
                        if gbuf:
                            s.shapes.add_picture(gbuf, Inches(gx * SX), Inches(gy * SY), Inches(cw * SX), Inches(gh * SY))
                        if gcap:
                            gtb = s.shapes.add_textbox(Inches(gx * SX), Inches((gy + gh) * SY), Inches(cw * SX), Inches(18.0 * SY))
                            gp = gtb.text_frame.paragraphs[0]
                            gp.text = gcap
                            gp.alignment = PP_ALIGN.CENTER
                            gp.font.size = Pt(9.5)

            elif etype == "link":
                variant = el.get("styleVariant") or "button"
                shp = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE if variant != "text" else MSO_SHAPE.RECTANGLE, x_in, y_in, w_in, h_in)
                if variant == "text":
                    shp.fill.background()
                    shp.line.fill.background()
                else:
                    shp.fill.solid()
                    shp.fill.fore_color.rgb = to_rgb(el.get("bgColor") or "#2F4BB8", (47, 75, 184))
                    shp.line.fill.background()
                p = shp.text_frame.paragraphs[0]
                run = p.add_run()
                run.text = str(el.get("label") or el.get("url") or "Open Link")
                run.font.size = Pt(float(el.get("fontSize", 14) or 14))
                run.font.bold = True
                run.font.color.rgb = to_rgb(el.get("textColor") or ("#ffffff" if variant == "button" else "#2F4BB8"), (255, 255, 255))
                raw_url = str(el.get("url") or "").strip()
                if el.get("linkKind", "external") == "external" and raw_url:
                    run.hyperlink.address = raw_url if raw_url.startswith(("http://", "https://")) else f"https://{raw_url}"

            elif etype == "table":
                rows_data = el.get("rows") or [["Col 1", "Col 2"], ["Val 1", "Val 2"]]
                nr = max(1, len(rows_data))
                nc = max(1, max((len(r) for r in rows_data), default=1))
                tbl_shape = s.shapes.add_table(nr, nc, x_in, y_in, w_in, h_in)
                tbl = tbl_shape.table
                hdr_rgb = to_rgb(el.get("headerColor") or "#14245C", (20, 36, 92))
                for ri in range(nr):
                    for ci in range(nc):
                        cell = tbl.cell(ri, ci)
                        cell.text = str(rows_data[ri][ci]) if ci < len(rows_data[ri]) else ""
                        if ri == 0:
                            cell.fill.solid()
                            cell.fill.fore_color.rgb = hdr_rgb
                            for p in cell.text_frame.paragraphs:
                                p.font.bold = True
                                p.font.size = Pt(11)
                                p.font.color.rgb = RGBColor(255, 255, 255)
                        else:
                            for p in cell.text_frame.paragraphs:
                                p.font.size = Pt(11)

            elif etype == "video":
                vshp = s.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x_in, y_in, w_in, h_in)
                vshp.fill.solid()
                vshp.fill.fore_color.rgb = to_rgb("#0F172A", (15, 23, 42))
                p = vshp.text_frame.paragraphs[0]
                run = p.add_run()
                run.text = f"Video: {el.get('title') or el.get('url') or 'Embedded Video'}"
                run.font.color.rgb = RGBColor(255, 255, 255)
                run.font.size = Pt(13)
                if el.get("url"):
                    run.hyperlink.address = str(el["url"])

        if slide.get("speaker_notes"):
            try:
                notes_tf = s.notes_slide.notes_text_frame
                notes_tf.text = str(slide["speaker_notes"])
            except Exception:
                pass

    buf = io.BytesIO()
    prs.save(buf)
    buf.seek(0)
    out_name = _safe_filename(pres.get("title"), "pptx")
    return StreamingResponse(
        buf,
        media_type="application/vnd.openxmlformats-officedocument.presentationml.presentation",
        headers={"Content-Disposition": f'attachment; filename="{out_name}"'},
    )
