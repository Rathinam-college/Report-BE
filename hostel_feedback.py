import csv
import io
import json
import re
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

import database as db
import security

router = APIRouter(prefix="/api/hostel/feedback", tags=["Hostel Feedback"])

_READY = False
_READY_LOCK = threading.Lock()

HOSTEL_CATEGORIES = ["Boys", "Girls"]
HOSTEL_SUB_TYPES = ["New Feedback", "Repeated"]
HOSTEL_STATUSES = ["New", "Reviewed", "Completed", "Resolved"]

# Exact 10 rating questions from Boys & Girls Hostel Excel feedback forms (1-10 scale)
HOSTEL_QUESTIONS: List[Dict[str, Any]] = [
    {
        "key": "q_cleaning",
        "short": "Cleaning",
        "text": "Are the rooms, bathrooms/toilets cleaned regularly and properly? How much are you satisfied with our cleaning services?",
    },
    {
        "key": "q_assets",
        "short": "Room Assets",
        "text": "Have all the assets (like cot, cupboard, laundry bag, dry stand, etc.) available and in good condition?",
    },
    {
        "key": "q_electrical",
        "short": "Electrical",
        "text": "Are fans, lights, and electrical points working properly?",
    },
    {
        "key": "q_water_supply",
        "short": "Water Supply",
        "text": "Are water supply and taps/showers functioning properly?",
    },
    {
        "key": "q_drinking_water",
        "short": "Drinking Water",
        "text": "Are you satisfied with the drinking water taste, quality, and availability of drinking water 24/7?",
    },
    {
        "key": "q_safety",
        "short": "Safety",
        "text": "How safe do you feel inside the hostel premises? Is the security helpful?",
    },
    {
        "key": "q_staff_behaviour",
        "short": "Staff & Warden",
        "text": "Are Warden, Housekeeping staff, security, and maintenance persons responsive and polite in manner?",
    },
    {
        "key": "q_space_basics",
        "short": "Space Basics",
        "text": "Is the Space Basics app helpful and are the Space Basics complaints addressed properly?",
    },
    {
        "key": "q_maintenance",
        "short": "Maintenance",
        "text": "Are maintenance issues (plumbing, electrical, etc.) resolved on time?",
    },
    {
        "key": "rating_overall",
        "short": "Overall",
        "text": "How satisfied are you with your overall hostel experience?",
    },
]

DEFAULT_HOSTEL_BLOCKS: List[tuple] = [
    ("Boys", "Kings 1", 1),
    ("Boys", "Kings 2", 2),
    ("Boys", "Kings 3", 3),
    ("Boys", "Kings 4", 4),
    ("Boys", "Westend", 5),
    ("Girls", "Divas 1", 1),
    ("Girls", "Divas 2", 2),
    ("Girls", "Divas 2 Extension", 3),
]


def _csv_safe(val: Any) -> Any:
    if val is None:
        return ""
    s = str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


def _clamp_10(val: Any, label: str, required: bool = True) -> Optional[int]:
    if val is None or str(val).strip() == "":
        if required:
            raise HTTPException(status_code=400, detail=f"Please rate (1–10): {label}")
        return None
    try:
        num = int(round(float(str(val).strip())))
    except Exception:
        raise HTTPException(status_code=400, detail=f"Invalid rating (must be 1–10) for: {label}")
    if num < 1 or num > 10:
        raise HTTPException(status_code=400, detail=f"Rating must be between 1 and 10 for: {label}")
    return num


def _is_valid_email(email: str) -> bool:
    return bool(re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", str(email or "").strip()))


def ensure_tables() -> None:
    global _READY
    if _READY:
        return
    with _READY_LOCK:
        if _READY:
            return
        db.execute_commit(
            """
            CREATE TABLE IF NOT EXISTS hostel_feedback_blocks (
                id SERIAL PRIMARY KEY,
                category VARCHAR(16) NOT NULL,
                block_name VARCHAR(120) NOT NULL,
                display_order INT NOT NULL DEFAULT 1,
                is_active BOOLEAN NOT NULL DEFAULT TRUE,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                UNIQUE (category, block_name)
            );
            CREATE TABLE IF NOT EXISTS hostel_feedback_responses (
                id SERIAL PRIMARY KEY,
                ticket_ref VARCHAR(32) NOT NULL DEFAULT '',
                hostel_category VARCHAR(16) NOT NULL DEFAULT 'Boys',
                hostel_name VARCHAR(120) NOT NULL DEFAULT '',
                room_no VARCHAR(60) NOT NULL DEFAULT '',
                student_name VARCHAR(120) NOT NULL DEFAULT '',
                roll_no VARCHAR(80) NOT NULL DEFAULT '',
                email VARCHAR(255) NOT NULL DEFAULT '',
                mobile_no VARCHAR(40) NOT NULL DEFAULT '',
                submission_type VARCHAR(40) NOT NULL DEFAULT 'New Feedback',
                feedback_type VARCHAR(40) NOT NULL DEFAULT 'Suggestion',
                q_cleaning SMALLINT,
                q_assets SMALLINT,
                q_electrical SMALLINT,
                q_water_supply SMALLINT,
                q_drinking_water SMALLINT,
                q_safety SMALLINT,
                q_staff_behaviour SMALLINT,
                q_space_basics SMALLINT,
                q_maintenance SMALLINT,
                rating_overall SMALLINT,
                low_score_remarks JSONB NOT NULL DEFAULT '{}'::jsonb,
                comments TEXT NOT NULL DEFAULT '',
                status VARCHAR(24) NOT NULL DEFAULT 'New',
                admin_note TEXT NOT NULL DEFAULT '',
                reviewed_by VARCHAR(120) NOT NULL DEFAULT '',
                resolved_at TIMESTAMP,
                resolution_email_status VARCHAR(24) NOT NULL DEFAULT '',
                resolution_email_sent_at TIMESTAMP,
                resolution_email_error TEXT NOT NULL DEFAULT '',
                ip_address VARCHAR(64) NOT NULL DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            ALTER TABLE hostel_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_status VARCHAR(24) NOT NULL DEFAULT '';
            ALTER TABLE hostel_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_sent_at TIMESTAMP;
            ALTER TABLE hostel_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_error TEXT NOT NULL DEFAULT '';
            CREATE INDEX IF NOT EXISTS idx_hfb_created_at ON hostel_feedback_responses(created_at DESC);
            CREATE INDEX IF NOT EXISTS idx_hfb_category ON hostel_feedback_responses(hostel_category);
            CREATE INDEX IF NOT EXISTS idx_hfb_status ON hostel_feedback_responses(status);
            """
        )
        for cat, bname, order in DEFAULT_HOSTEL_BLOCKS:
            db.execute_commit(
                """
                INSERT INTO hostel_feedback_blocks (category, block_name, display_order, is_active)
                VALUES (%s, %s, %s, TRUE)
                ON CONFLICT (category, block_name) DO NOTHING;
                """,
                (cat, bname, order),
            )
        _READY = True


def _require_admin(request: Request) -> Dict[str, Any]:
    auth_u = getattr(request.state, "auth_user", None) or {}
    if not auth_u:
        raise HTTPException(status_code=401, detail="Authentication required.")
    if str(auth_u.get("role") or "").strip().lower() != "admin":
        raise HTTPException(status_code=403, detail="Only administrators can perform this action.")
    return auth_u


class HostelFeedbackSubmitPayload(BaseModel):
    hostel_category: str
    hostel_name: str
    room_no: Optional[str] = ""
    student_name: str
    roll_no: Optional[str] = ""
    email: str
    mobile_no: Optional[str] = ""
    submission_type: Optional[str] = "New Feedback"
    q_cleaning: Any = None
    q_assets: Any = None
    q_electrical: Any = None
    q_water_supply: Any = None
    q_drinking_water: Any = None
    q_safety: Any = None
    q_staff_behaviour: Any = None
    q_space_basics: Any = None
    q_maintenance: Any = None
    rating_overall: Any = None
    low_score_remarks: Optional[Dict[str, Any]] = None
    comments: Optional[str] = ""


class HostelFeedbackUpdatePayload(BaseModel):
    status: Optional[str] = None
    admin_note: Optional[str] = None


class HostelBlockCreatePayload(BaseModel):
    category: str
    block_name: str


@router.get("/form-options")
def get_hostel_form_options():
    """Public endpoint: returns Boys/Girls hostel block lists and the 10-question rating form schema."""
    ensure_tables()
    rows = db.execute_query(
        """
        SELECT id, category, block_name, display_order
        FROM hostel_feedback_blocks
        WHERE is_active = TRUE
        ORDER BY category ASC, display_order ASC, block_name ASC;
        """
    ) or []
    blocks_by_cat: Dict[str, List[str]] = {"Boys": [], "Girls": []}
    for r in rows:
        cat = str(r.get("category") or "")
        if cat in blocks_by_cat:
            blocks_by_cat[cat].append(str(r.get("block_name") or ""))
    return {
        "categories": HOSTEL_CATEGORIES,
        "blocks_by_category": blocks_by_cat,
        "submission_types": HOSTEL_SUB_TYPES,
        "questions": HOSTEL_QUESTIONS,
    }


@router.post("/submit")
def submit_hostel_feedback(req: HostelFeedbackSubmitPayload, request: Request):
    """Public rate-limited endpoint: submit Boys/Girls hostel student feedback."""
    ensure_tables()
    ip = str(request.client.host if request.client else "unknown")[:64]
    security.check_sensitive_rate_limit(ip, "hostel_fb_submit", max_hits=15, window_s=60)

    raw_cat = str(req.hostel_category or "").strip().lower()
    cat = "Boys" if raw_cat.startswith("boy") else ("Girls" if raw_cat.startswith("girl") else "")
    if not cat:
        raise HTTPException(status_code=400, detail="Please select Hostel Category (Boys or Girls).")

    hostel_name = str(req.hostel_name or "").strip()[:120]
    if not hostel_name:
        raise HTTPException(status_code=400, detail="Please select or enter your Hostel Name.")

    s_name = str(req.student_name or "").strip()[:120]
    if not s_name:
        raise HTTPException(status_code=400, detail="Please enter your Name.")

    s_email = str(req.email or "").strip()[:255]
    if not _is_valid_email(s_email):
        raise HTTPException(status_code=400, detail="Please enter a valid Email address.")

    raw_sub = str(req.submission_type or "New Feedback").strip().lower()
    sub_type = "Repeated" if "repeat" in raw_sub else "New Feedback"

    scores: Dict[str, int] = {}
    for q in HOSTEL_QUESTIONS:
        qk = q["key"]
        scores[qk] = _clamp_10(getattr(req, qk), q["text"], required=True)

    clean_remarks: Dict[str, str] = {}
    raw_rem = req.low_score_remarks or {}
    if isinstance(raw_rem, dict):
        allowed_keys = {q["key"] for q in HOSTEL_QUESTIONS}
        for k, v in raw_rem.items():
            if k in allowed_keys and scores.get(k, 10) <= 4:
                txt = str(v or "").strip()[:800]
                if txt:
                    clean_remarks[k] = txt

    comments = str(req.comments or "").strip()[:1500]
    overall = scores["rating_overall"]
    min_score = min(scores.values())
    if scores["q_safety"] <= 4:
        fb_type = "Safety Concern"
    elif overall <= 4 or min_score <= 4:
        fb_type = "Complaint"
    elif overall >= 8:
        fb_type = "Appreciation"
    else:
        fb_type = "Suggestion"

    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO hostel_feedback_responses (
                    hostel_category, hostel_name, room_no,
                    student_name, roll_no, email, mobile_no,
                    submission_type, feedback_type,
                    q_cleaning, q_assets, q_electrical, q_water_supply, q_drinking_water,
                    q_safety, q_staff_behaviour, q_space_basics, q_maintenance, rating_overall,
                    low_score_remarks, comments, status, ip_address
                )
                VALUES (
                    %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s::jsonb, %s, 'New', %s
                )
                RETURNING id;
                """,
                (
                    cat, hostel_name, str(req.room_no or "").strip()[:60],
                    s_name, str(req.roll_no or "").strip()[:80], s_email, str(req.mobile_no or "").strip()[:40],
                    sub_type, fb_type,
                    scores["q_cleaning"], scores["q_assets"], scores["q_electrical"],
                    scores["q_water_supply"], scores["q_drinking_water"], scores["q_safety"],
                    scores["q_staff_behaviour"], scores["q_space_basics"], scores["q_maintenance"],
                    overall,
                    json.dumps(clean_remarks), comments, ip,
                ),
            )
            new_id = int(cur.fetchone()[0])
            ticket_ref = f"HFB-{new_id:04d}"
            cur.execute("UPDATE hostel_feedback_responses SET ticket_ref = %s WHERE id = %s;", (ticket_ref, new_id))
        conn.commit()
    finally:
        db.release_db_connection(conn)

    return {
        "status": "success",
        "id": new_id,
        "ticket_ref": ticket_ref,
        "hostel_category": cat,
        "hostel_name": hostel_name,
        "rating_overall": overall,
        "message": "Thank you! Your hostel feedback has been submitted.",
    }


def _query_rows(
    category: Optional[str] = None,
    hostel_name: Optional[str] = None,
    submission_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> Dict[str, Any]:
    ensure_tables()
    raw_rows = db.execute_query(
        """
        SELECT id, ticket_ref, hostel_category, hostel_name, room_no,
               student_name, roll_no, email, mobile_no,
               submission_type, feedback_type,
               q_cleaning, q_assets, q_electrical, q_water_supply, q_drinking_water,
               q_safety, q_staff_behaviour, q_space_basics, q_maintenance, rating_overall,
               low_score_remarks, comments, status, admin_note, reviewed_by, resolved_at,
               resolution_email_status, resolution_email_sent_at, resolution_email_error,
               created_at, updated_at
        FROM hostel_feedback_responses
        ORDER BY created_at DESC, id DESC;
        """
    ) or []

    def _ser(r: Dict[str, Any]) -> Dict[str, Any]:
        rem = r.get("low_score_remarks")
        if isinstance(rem, str):
            try:
                rem = json.loads(rem)
            except Exception:
                rem = {}
        if not isinstance(rem, dict):
            rem = {}
        ca = r.get("created_at")
        ua = r.get("updated_at")
        ra = r.get("resolved_at")
        return {
            "id": int(r["id"]),
            "ticket_ref": str(r.get("ticket_ref") or f"HFB-{int(r['id']):04d}"),
            "hostel_category": str(r.get("hostel_category") or "Boys"),
            "hostel_name": str(r.get("hostel_name") or ""),
            "room_no": str(r.get("room_no") or ""),
            "student_name": str(r.get("student_name") or ""),
            "roll_no": str(r.get("roll_no") or ""),
            "email": str(r.get("email") or ""),
            "mobile_no": str(r.get("mobile_no") or ""),
            "submission_type": str(r.get("submission_type") or "New Feedback"),
            "feedback_type": str(r.get("feedback_type") or "Suggestion"),
            "q_cleaning": int(r["q_cleaning"]) if r.get("q_cleaning") is not None else None,
            "q_assets": int(r["q_assets"]) if r.get("q_assets") is not None else None,
            "q_electrical": int(r["q_electrical"]) if r.get("q_electrical") is not None else None,
            "q_water_supply": int(r["q_water_supply"]) if r.get("q_water_supply") is not None else None,
            "q_drinking_water": int(r["q_drinking_water"]) if r.get("q_drinking_water") is not None else None,
            "q_safety": int(r["q_safety"]) if r.get("q_safety") is not None else None,
            "q_staff_behaviour": int(r["q_staff_behaviour"]) if r.get("q_staff_behaviour") is not None else None,
            "q_space_basics": int(r["q_space_basics"]) if r.get("q_space_basics") is not None else None,
            "q_maintenance": int(r["q_maintenance"]) if r.get("q_maintenance") is not None else None,
            "rating_overall": int(r["rating_overall"]) if r.get("rating_overall") is not None else None,
            "low_score_remarks": rem,
            "comments": str(r.get("comments") or ""),
            "status": str(r.get("status") or "New"),
            "admin_note": str(r.get("admin_note") or ""),
            "reviewed_by": str(r.get("reviewed_by") or ""),
            "resolved_at": ra.isoformat() if ra else "",
            "resolution_email_status": str(r.get("resolution_email_status") or ""),
            "resolution_email_sent_at": r.get("resolution_email_sent_at").isoformat() if r.get("resolution_email_sent_at") else "",
            "resolution_email_error": str(r.get("resolution_email_error") or ""),
            "created_at": ca.isoformat() if ca else "",
            "updated_at": ua.isoformat() if ua else "",
        }

    norm_unfiltered = [_ser(r) for r in raw_rows]
    available_months = sorted(
        {x["created_at"][:7] for x in norm_unfiltered if len(x.get("created_at") or "") >= 7},
        reverse=True,
    )

    # Apply date/month scope before computing KPIs & breakdowns
    scoped = norm_unfiltered
    if month and month.strip().lower() not in ("all", ""):
        mk = month.strip()[:7]
        scoped = [x for x in scoped if (x.get("created_at") or "")[:7] == mk]
    if date_from and date_from.strip():
        df = date_from.strip()[:10]
        scoped = [x for x in scoped if (x.get("created_at") or "")[:10] >= df]
    if date_to and date_to.strip():
        dt = date_to.strip()[:10]
        scoped = [x for x in scoped if (x.get("created_at") or "")[:10] <= dt]

    # Compute KPIs over period-scoped rows
    boys_rows = [x for x in scoped if x["hostel_category"] == "Boys"]
    girls_rows = [x for x in scoped if x["hostel_category"] == "Girls"]
    overall_vals = [x["rating_overall"] for x in scoped if x["rating_overall"] is not None]
    boys_vals = [x["rating_overall"] for x in boys_rows if x["rating_overall"] is not None]
    girls_vals = [x["rating_overall"] for x in girls_rows if x["rating_overall"] is not None]

    question_stats = []
    for q in HOSTEL_QUESTIONS:
        qk = q["key"]
        vals = [x[qk] for x in scoped if x.get(qk) is not None]
        question_stats.append({
            "key": qk,
            "short": q["short"],
            "label": q["text"],
            "answered": len(vals),
            "avg": round(sum(vals) / len(vals), 2) if vals else 0.0,
            "low_count": sum(1 for v in vals if v <= 4),
        })

    block_map: Dict[tuple, List[int]] = {}
    for x in scoped:
        key = (x["hostel_category"], x["hostel_name"] or "Unspecified")
        block_map.setdefault(key, [])
        if x["rating_overall"] is not None:
            block_map[key].append(x["rating_overall"])

    by_hostel = [
        {
            "category": cat,
            "hostel_name": bname,
            "count": sum(1 for x in scoped if x["hostel_category"] == cat and (x["hostel_name"] or "Unspecified") == bname),
            "avg_rating": round(sum(vs) / len(vs), 2) if vs else 0.0,
        }
        for (cat, bname), vs in sorted(block_map.items(), key=lambda kv: (kv[0][0], kv[0][1]))
    ]

    # Apply view filters for rows list
    filtered = scoped
    if category and category.lower() != "all":
        cl = category.strip().lower()
        filtered = [x for x in filtered if x["hostel_category"].lower() == cl]
    if hostel_name and hostel_name.lower() != "all":
        hl = hostel_name.strip().lower()
        filtered = [x for x in filtered if x["hostel_name"].lower() == hl]
    if submission_type and submission_type.lower() != "all":
        sl = submission_type.strip().lower()
        filtered = [x for x in filtered if x["submission_type"].lower() == sl]
    if status and status.lower() != "all":
        stl = status.strip().lower()
        if stl in ("completed", "resolved"):
            filtered = [x for x in filtered if x["status"].lower() in ("completed", "resolved")]
        else:
            filtered = [x for x in filtered if x["status"].lower() == stl]
    if rating_bucket and rating_bucket.lower() != "all":
        rb = rating_bucket.strip().lower()
        if rb == "low":
            filtered = [x for x in filtered if x["rating_overall"] is not None and x["rating_overall"] <= 4]
        elif rb == "mid":
            filtered = [x for x in filtered if x["rating_overall"] is not None and 5 <= x["rating_overall"] <= 7]
        elif rb == "high":
            filtered = [x for x in filtered if x["rating_overall"] is not None and x["rating_overall"] >= 8]
    if search and search.strip():
        sq = search.strip().lower()
        filtered = [
            x for x in filtered
            if sq in x["ticket_ref"].lower()
            or sq in x["hostel_name"].lower()
            or sq in x["room_no"].lower()
            or sq in x["student_name"].lower()
            or sq in x["roll_no"].lower()
            or sq in x["email"].lower()
            or sq in x["comments"].lower()
            or sq in json.dumps(x["low_score_remarks"]).lower()
        ]

    summary = {
        "total": len(scoped),
        "total_all": len(norm_unfiltered),
        "filtered_count": len(filtered),
        "avg_overall": round(sum(overall_vals) / len(overall_vals), 2) if overall_vals else 0.0,
        "boys_count": len(boys_rows),
        "boys_avg": round(sum(boys_vals) / len(boys_vals), 2) if boys_vals else 0.0,
        "girls_count": len(girls_rows),
        "girls_avg": round(sum(girls_vals) / len(girls_vals), 2) if girls_vals else 0.0,
        "new_count": sum(1 for x in scoped if x["status"] == "New"),
        "reviewed_count": sum(1 for x in scoped if x["status"] == "Reviewed"),
        "resolved_count": sum(1 for x in scoped if x["status"] in ("Completed", "Resolved")),
        "low_count": sum(1 for x in scoped if x["rating_overall"] is not None and x["rating_overall"] <= 4),
        "question_stats": question_stats,
        "by_hostel": by_hostel,
        "available_months": available_months,
    }
    return {"rows": filtered, "summary": summary, "questions": HOSTEL_QUESTIONS}


@router.get("/responses")
def list_hostel_feedback_responses(
    category: Optional[str] = None,
    hostel_name: Optional[str] = None,
    submission_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    return _query_rows(category, hostel_name, submission_type, status, rating_bucket, search, month, date_from, date_to)


@router.patch("/responses/{feedback_id}")
def update_hostel_feedback_response(feedback_id: int, req: HostelFeedbackUpdatePayload, request: Request):
    ensure_tables()
    existing = db.execute_query(
        """
        SELECT id, ticket_ref, hostel_category, hostel_name, room_no,
               student_name, email, comments, status, admin_note
        FROM hostel_feedback_responses
        WHERE id = %s;
        """,
        (feedback_id,),
        fetch_all=False,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Hostel feedback response not found.")

    auth_u = getattr(request.state, "auth_user", None) or {}
    is_admin = str(auth_u.get("role") or "").strip().lower() == "admin"
    was_closed = str(existing.get("status") or "") in ("Completed", "Resolved")
    if was_closed and not is_admin:
        raise HTTPException(
            status_code=403,
            detail="This feedback is already completed. Only an Admin can edit or reopen it.",
        )

    new_status = existing["status"]
    if req.status is not None:
        matched = next((s for s in HOSTEL_STATUSES if s.lower() == str(req.status).strip().lower()), None)
        if not matched:
            raise HTTPException(status_code=400, detail="Invalid status. Use New, Reviewed, Completed, or Resolved.")
        new_status = matched

    new_note = str(existing.get("admin_note") or "").strip() if req.admin_note is None else str(req.admin_note).strip()[:1000]
    is_closing = new_status in ("Completed", "Resolved")
    if is_closing and not new_note:
        raise HTTPException(status_code=400, detail="Please enter a closing / resolution remark before marking as Completed.")

    reviewer = str(auth_u.get("full_name") or auth_u.get("username") or "Admin")[:120]
    if is_closing:
        db.execute_commit(
            """
            UPDATE hostel_feedback_responses
            SET status = %s, admin_note = %s, reviewed_by = %s,
                resolved_at = COALESCE(resolved_at, CURRENT_TIMESTAMP),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s;
            """,
            (new_status, new_note, reviewer, feedback_id),
        )
    else:
        db.execute_commit(
            """
            UPDATE hostel_feedback_responses
            SET status = %s, admin_note = %s, reviewed_by = %s, updated_at = CURRENT_TIMESTAMP
            WHERE id = %s;
            """,
            (new_status, new_note, reviewer, feedback_id),
        )

    mail_status = ""
    mail_error = ""
    if is_closing and (not was_closed or req.admin_note is not None):
        import transport_feedback_email
        mail_res = transport_feedback_email.send_hostel_resolution_email_sync(
            feedback_id,
            {
                "ticket_ref": str(existing.get("ticket_ref") or f"HFB-{feedback_id:04d}"),
                "student_name": str(existing.get("student_name") or "Student"),
                "email": str(existing.get("email") or "").strip(),
                "hostel_category": str(existing.get("hostel_category") or "Hostel"),
                "hostel_name": str(existing.get("hostel_name") or ""),
                "room_no": str(existing.get("room_no") or ""),
                "status_label": new_status,
                "admin_note": new_note,
                "reviewed_by": reviewer,
                "closed_at": datetime.now().strftime("%d-%m-%Y %I:%M %p"),
                "comments": str(existing.get("comments") or ""),
            },
        )
        mail_status = str(mail_res.get("status") or "")
        mail_error = str(mail_res.get("error") or "")

    return {
        "status": "success",
        "id": feedback_id,
        "new_status": new_status,
        "admin_note": new_note,
        "reviewed_by": reviewer,
        "resolution_email_status": mail_status,
        "resolution_email_error": mail_error,
    }


@router.post("/responses/{feedback_id}/resend-completion-email")
def resend_hostel_completion_email(feedback_id: int):
    ensure_tables()
    existing = db.execute_query(
        """
        SELECT id, ticket_ref, hostel_category, hostel_name, room_no,
               student_name, email, comments, status, admin_note, reviewed_by, resolved_at
        FROM hostel_feedback_responses
        WHERE id = %s;
        """,
        (feedback_id,),
        fetch_all=False,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Hostel feedback response not found.")
    if str(existing.get("status") or "") not in ("Completed", "Resolved"):
        raise HTTPException(status_code=400, detail="Only Completed or Resolved feedback can send a completion email.")
    import transport_feedback_email
    res = transport_feedback_email.send_hostel_resolution_email_sync(
        feedback_id,
        {
            "ticket_ref": str(existing.get("ticket_ref") or f"HFB-{feedback_id:04d}"),
            "student_name": str(existing.get("student_name") or "Student"),
            "email": str(existing.get("email") or "").strip(),
            "hostel_category": str(existing.get("hostel_category") or "Hostel"),
            "hostel_name": str(existing.get("hostel_name") or ""),
            "room_no": str(existing.get("room_no") or ""),
            "status_label": str(existing.get("status") or "Completed"),
            "admin_note": str(existing.get("admin_note") or "").strip(),
            "reviewed_by": str(existing.get("reviewed_by") or "Hostel Operations Team"),
            "closed_at": (existing.get("resolved_at").strftime("%d-%m-%Y %I:%M %p") if existing.get("resolved_at") else datetime.now().strftime("%d-%m-%Y %I:%M %p")),
            "comments": str(existing.get("comments") or ""),
        },
    )
    return {
        "status": "success" if res.get("status") == "sent" else "error",
        "resolution_email_status": str(res.get("status") or ""),
        "resolution_email_error": str(res.get("error") or ""),
    }


@router.delete("/responses/{feedback_id}")
def delete_hostel_feedback_response(feedback_id: int, request: Request):
    _require_admin(request)
    ensure_tables()
    db.execute_commit("DELETE FROM hostel_feedback_responses WHERE id = %s;", (feedback_id,))
    return {"status": "success", "deleted_id": feedback_id}


@router.get("/blocks")
def list_hostel_blocks():
    ensure_tables()
    return db.execute_query(
        "SELECT id, category, block_name, display_order, is_active FROM hostel_feedback_blocks ORDER BY category, display_order, block_name;"
    ) or []


@router.post("/blocks")
def add_hostel_block(req: HostelBlockCreatePayload, request: Request):
    _require_admin(request)
    ensure_tables()
    raw_cat = str(req.category or "").strip().lower()
    cat = "Boys" if raw_cat.startswith("boy") else ("Girls" if raw_cat.startswith("girl") else "")
    if not cat:
        raise HTTPException(status_code=400, detail="Category must be Boys or Girls.")
    bname = str(req.block_name or "").strip()[:120]
    if not bname:
        raise HTTPException(status_code=400, detail="Block / Hostel name is required.")
    db.execute_commit(
        """
        INSERT INTO hostel_feedback_blocks (category, block_name, display_order, is_active)
        VALUES (%s, %s, 99, TRUE)
        ON CONFLICT (category, block_name) DO UPDATE SET is_active = TRUE;
        """,
        (cat, bname),
    )
    return {"status": "success", "category": cat, "block_name": bname}


@router.delete("/blocks/{block_id}")
def delete_hostel_block(block_id: int, request: Request):
    _require_admin(request)
    ensure_tables()
    db.execute_commit("DELETE FROM hostel_feedback_blocks WHERE id = %s;", (block_id,))
    return {"status": "success", "deleted_id": block_id}


@router.get("/export")
def export_hostel_feedback_csv(
    category: Optional[str] = None,
    hostel_name: Optional[str] = None,
    submission_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    data = _query_rows(category, hostel_name, submission_type, status, rating_bucket, search, month, date_from, date_to)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        ["Ticket Ref", "Submitted At", "Category", "Hostel Name", "Room No", "Type", "Student Name", "Roll No", "Email", "Mobile"]
        + [f"{q['short']} (/10)" for q in HOSTEL_QUESTIONS]
        + ["Low Score Remarks", "Suggestions", "Status", "Admin / Closing Remark", "Reviewed By", "Closed On"]
    )
    for r in data["rows"]:
        rem_txt = "; ".join(f"{k}: {v}" for k, v in (r.get("low_score_remarks") or {}).items() if v)
        writer.writerow(
            [
                _csv_safe(r["ticket_ref"]),
                _csv_safe((r["created_at"] or "")[:19].replace("T", " ")),
                _csv_safe(r["hostel_category"]),
                _csv_safe(r["hostel_name"]),
                _csv_safe(r["room_no"]),
                _csv_safe(r["submission_type"]),
                _csv_safe(r["student_name"]),
                _csv_safe(r["roll_no"]),
                _csv_safe(r["email"]),
                _csv_safe(r["mobile_no"]),
            ]
            + [r.get(q["key"]) if r.get(q["key"]) is not None else "" for q in HOSTEL_QUESTIONS]
            + [
                _csv_safe(rem_txt),
                _csv_safe(r["comments"]),
                _csv_safe(r["status"]),
                _csv_safe(r["admin_note"]),
                _csv_safe(r["reviewed_by"]),
                _csv_safe((r["resolved_at"] or "")[:19].replace("T", " ")),
            ]
        )
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        iter([buf.getvalue()]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="hostel_feedback_{ts}.csv"'},
    )


@router.get("/export-excel")
def export_hostel_feedback_excel(
    category: Optional[str] = None,
    hostel_name: Optional[str] = None,
    submission_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    import openpyxl
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    data = _query_rows(category, hostel_name, submission_type, status, rating_bucket, search, month, date_from, date_to)
    rows = data["rows"]
    s = data["summary"]

    wb = openpyxl.Workbook()
    navy_fill = PatternFill("solid", fgColor="14245C")
    gold_fill = PatternFill("solid", fgColor="FEF3C7")
    soft_fill = PatternFill("solid", fgColor="F1F5F9")
    green_fill = PatternFill("solid", fgColor="E4F6EC")
    rose_fill = PatternFill("solid", fgColor="FDE8E8")
    thin = Side(border_style="thin", color="CBD5E1")
    grid = Border(left=thin, right=thin, top=thin, bottom=thin)

    # Sheet 1: Summary & Report
    ws1 = wb.active
    ws1.title = "Summary & Report"
    ws1.merge_cells("A1:E1")
    ws1["A1"] = "RATHINAM GLOBAL UNIVERSITY — HOSTEL FEEDBACK REPORT (BOYS & GIRLS)"
    ws1["A1"].font = Font(bold=True, size=13, color="FFFFFF")
    ws1["A1"].fill = navy_fill
    ws1["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws1.row_dimensions[1].height = 28

    ws1.merge_cells("A2:E2")
    ws1["A2"] = f"Generated: {datetime.now().strftime('%d-%m-%Y %I:%M %p')}  |  Showing {len(rows)} filtered response(s)"
    ws1["A2"].font = Font(bold=True, size=10, color="14245C")
    ws1["A2"].fill = gold_fill
    ws1["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws1.row_dimensions[2].height = 20

    kpis = [
        ("Total (Period)", s["total"]),
        ("Overall Avg (/10)", s["avg_overall"]),
        ("Boys Hostel Responses / Avg", f"{s['boys_count']}  ({s['boys_avg']}/10)"),
        ("Girls Hostel Responses / Avg", f"{s['girls_count']}  ({s['girls_avg']}/10)"),
        ("Completed / Closed", s["resolved_count"]),
        ("Low Scores (<= 4/10)", s["low_count"]),
    ]
    ws1["A4"] = "KEY SUMMARY"
    ws1["A4"].font = Font(bold=True, size=11, color="14245C")
    for idx, (lbl, val) in enumerate(kpis, start=5):
        c1 = ws1.cell(idx, 1, lbl)
        c2 = ws1.cell(idx, 2, val)
        c1.font = Font(bold=True, size=10)
        c1.fill = soft_fill
        c2.font = Font(bold=True, size=10, color="14245C")
        c1.border = c2.border = grid

    row_ptr = 12
    ws1.cell(row_ptr, 1, "QUESTION-WISE AVERAGE (/10)").font = Font(bold=True, size=11, color="14245C")
    row_ptr += 1
    for ci, htxt in enumerate(["Question", "Avg Score (/10)", "Responses", "Low (<=4)"], start=1):
        c = ws1.cell(row_ptr, ci, htxt)
        c.font = Font(bold=True, size=10, color="FFFFFF")
        c.fill = navy_fill
        c.border = grid
    for qs in s["question_stats"]:
        row_ptr += 1
        vals = [qs["label"], qs["avg"], qs["answered"], qs["low_count"]]
        for ci, v in enumerate(vals, start=1):
            c = ws1.cell(row_ptr, ci, v)
            c.border = grid
            if ci == 1:
                c.alignment = Alignment(wrap_text=True)

    for ci, w in [(1, 56), (2, 18), (3, 14), (4, 14), (5, 16)]:
        ws1.column_dimensions[get_column_letter(ci)].width = w

    # Sheet 2: Detailed Responses
    ws2 = wb.create_sheet("Hostel Feedback Responses")
    headers = (
        ["Ticket Ref", "Submitted At", "Category", "Hostel Name", "Room No", "Type", "Student Name", "Roll No", "Email", "Mobile"]
        + [f"{q['short']} (/10)" for q in HOSTEL_QUESTIONS]
        + ["Low Score Remarks", "Suggestions", "Status", "Closing / Admin Remark", "Reviewed By", "Closed On"]
    )
    for ci, htxt in enumerate(headers, start=1):
        c = ws2.cell(1, ci, htxt)
        c.font = Font(bold=True, size=10, color="FFFFFF")
        c.fill = navy_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = grid
    ws2.row_dimensions[1].height = 28

    status_col = headers.index("Status") + 1
    for ri, r in enumerate(rows, start=2):
        rem_txt = "; ".join(f"{k}: {v}" for k, v in (r.get("low_score_remarks") or {}).items() if v)
        vals = (
            [
                _csv_safe(r["ticket_ref"]),
                _csv_safe((r["created_at"] or "")[:19].replace("T", " ")),
                _csv_safe(r["hostel_category"]),
                _csv_safe(r["hostel_name"]),
                _csv_safe(r["room_no"]),
                _csv_safe(r["submission_type"]),
                _csv_safe(r["student_name"]),
                _csv_safe(r["roll_no"]),
                _csv_safe(r["email"]),
                _csv_safe(r["mobile_no"]),
            ]
            + [r.get(q["key"]) if r.get(q["key"]) is not None else "" for q in HOSTEL_QUESTIONS]
            + [
                _csv_safe(rem_txt),
                _csv_safe(r["comments"]),
                _csv_safe(r["status"]),
                _csv_safe(r["admin_note"]),
                _csv_safe(r["reviewed_by"]),
                _csv_safe((r["resolved_at"] or "")[:19].replace("T", " ")),
            ]
        )
        for ci, v in enumerate(vals, start=1):
            c = ws2.cell(ri, ci, v)
            c.border = grid
            if ci == status_col:
                if v in ("Completed", "Resolved"):
                    c.fill = green_fill
                elif v == "Reviewed":
                    c.fill = gold_fill
            elif 11 <= ci <= 20 and isinstance(v, int):
                if v <= 4:
                    c.fill = rose_fill
                elif v <= 7:
                    c.fill = gold_fill
                else:
                    c.fill = green_fill

    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(len(rows) + 1, 1)}"
    for ci in range(1, len(headers) + 1):
        ws2.column_dimensions[get_column_letter(ci)].width = 16 if ci <= 10 or ci > 20 else 13
    ws2.column_dimensions[get_column_letter(headers.index("Suggestions") + 1)].width = 34
    ws2.column_dimensions[get_column_letter(headers.index("Low Score Remarks") + 1)].width = 30
    ws2.column_dimensions[get_column_letter(headers.index("Email") + 1)].width = 26

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    return StreamingResponse(
        out,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="hostel_feedback_report_{ts}.xlsx"'},
    )
