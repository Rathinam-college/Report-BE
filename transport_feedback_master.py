"""
Transport Feedback Master Manager (Admin CRUD + Google Forms-Style Question Builder).
All changes persist directly in PostgreSQL and immediately power the public student feedback form.
"""
import json
import re
import uuid
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

import database as db

router = APIRouter(prefix="/api/transport/feedback/master", tags=["Transport Feedback Master"])

QUESTION_TYPES = [
    "multiple_choice",
    "dropdown",
    "checkboxes",
    "star_rating",
    "short_answer",
    "paragraph",
    "email",
    "date",
]

VALID_SECTIONS = ("bus", "student", "feedback")

CORE_LOCKED_KEYS = {
    "sys_fleet",
    "sys_route",
    "sys_email",
    "sys_student_name",
    "sys_roll_no",
}

DEFAULT_FLEETS = [
    ("University", "University Fleet", 1),
    ("RPS", "RPS Branch", 2),
    ("KPM", "KPM Branch", 3),
]

DEFAULT_BUS_FIELDS = [
    ("sys_fleet", "BUS Fleet / Institution", "dropdown", [], "", True, 1, "bus"),
    ("sys_route", "Route Name", "short_answer", [], "Select your route name", True, 2, "bus"),
    ("sys_vehicle_no", "Bus / Vehicle Number", "dropdown", [], "", False, 3, "bus"),
    ("sys_boarding_point", "Boarding Point / Stop", "dropdown", [], "e.g. Gandhipuram, Singanallur", False, 4, "bus"),
    ("sys_travel_date", "Travel Date", "date", [], "", False, 5, "bus"),
]

DEFAULT_STUDENT_FIELDS = [
    ("sys_email", "Email", "email", [], "student@rathinam.in", True, 1, "student"),
    ("sys_student_name", "Name", "short_answer", [], "Enter your full name", True, 2, "student"),
    ("sys_roll_no", "Roll No", "short_answer", [], "Enter your roll number", True, 3, "student"),
]

DEFAULT_QUESTIONS = [
    ("q_on_time", "Does the bus arrive and leave on time every day?", "multiple_choice", ["Yes", "Sometimes", "No"], "", True, 1, "feedback"),
    ("q_safe_driving", "Do you feel safe during travel with proper driving and discipline maintained?", "multiple_choice", ["Yes", "Sometimes", "No"], "", True, 2, "feedback"),
    ("q_polite_staff", "Are the driver and attender Polite and professional in their behaviour?", "multiple_choice", ["Yes", "Sometimes", "No"], "", True, 3, "feedback"),
    ("q_sufficient_seats", "Do you get sufficient seating space available for all passengers every day?", "multiple_choice", ["Yes", "Sometimes", "No"], "", True, 4, "feedback"),
    ("q_changes_communicated", "If any route or schedule changes communicated clearly and in advance?", "multiple_choice", ["Yes", "Sometimes", "No", "No Changes"], "", True, 5, "feedback"),
    ("rating_overall", "How would you rate your overall satisfaction with our transport service?", "star_rating", [], "", True, 6, "feedback"),
    ("comments", "Give any suggestions to improve our service:", "paragraph", [], "Write your suggestions or comments here...", False, 7, "feedback"),
]

_MASTER_READY = False


def _parse_json_list(val: Any) -> List[str]:
    if isinstance(val, list):
        return [str(x).strip() for x in val if str(x).strip()]
    if isinstance(val, str):
        try:
            parsed = json.loads(val)
            if isinstance(parsed, list):
                return [str(x).strip() for x in parsed if str(x).strip()]
        except Exception:
            pass
    return []


def _slug_key(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "_", str(text or "").strip().lower()).strip("_")
    return s[:36] or "q"


def ensure_master_tables_and_seed() -> None:
    global _MASTER_READY
    if _MASTER_READY:
        return
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                CREATE TABLE IF NOT EXISTS transport_feedback_master_fleets (
                    id SERIAL PRIMARY KEY,
                    fleet_name VARCHAR(80) UNIQUE NOT NULL,
                    display_label VARCHAR(120) NOT NULL,
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    display_order INT NOT NULL DEFAULT 0,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE TABLE IF NOT EXISTS transport_feedback_master_buses (
                    id SERIAL PRIMARY KEY,
                    fleet VARCHAR(80) NOT NULL,
                    vehicle_no VARCHAR(80) NOT NULL,
                    route_name VARCHAR(255) NOT NULL DEFAULT '',
                    boarding_points JSONB NOT NULL DEFAULT '[]'::jsonb,
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    display_order INT NOT NULL DEFAULT 0,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                CREATE INDEX IF NOT EXISTS idx_tfbm_buses_fleet ON transport_feedback_master_buses(fleet, display_order, id);
                CREATE TABLE IF NOT EXISTS transport_feedback_master_questions (
                    id SERIAL PRIMARY KEY,
                    question_key VARCHAR(64) UNIQUE NOT NULL,
                    section VARCHAR(24) NOT NULL DEFAULT 'feedback',
                    question_text TEXT NOT NULL,
                    question_type VARCHAR(30) NOT NULL DEFAULT 'multiple_choice',
                    options JSONB NOT NULL DEFAULT '[]'::jsonb,
                    placeholder VARCHAR(200) NOT NULL DEFAULT '',
                    is_required BOOLEAN NOT NULL DEFAULT FALSE,
                    is_active BOOLEAN NOT NULL DEFAULT TRUE,
                    display_order INT NOT NULL DEFAULT 0,
                    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                );
                ALTER TABLE transport_feedback_master_questions ADD COLUMN IF NOT EXISTS section VARCHAR(24) NOT NULL DEFAULT 'feedback';
                """
            )
            # One-time seed for fleets if table is empty (only University active on public form)
            cur.execute("SELECT COUNT(*) FROM transport_feedback_master_fleets;")
            if (cur.fetchone()[0] or 0) == 0:
                for fname, flabel, ord_i in DEFAULT_FLEETS:
                    cur.execute(
                        """
                        INSERT INTO transport_feedback_master_fleets (fleet_name, display_label, is_active, display_order)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (fleet_name) DO NOTHING;
                        """,
                        (fname, flabel, fname.lower() == "university", ord_i),
                    )
            else:
                cur.execute(
                    """
                    UPDATE transport_feedback_master_fleets
                    SET is_active = TRUE
                    WHERE LOWER(fleet_name) = 'university' AND is_active IS FALSE;
                    UPDATE transport_feedback_master_fleets
                    SET is_active = FALSE
                    WHERE LOWER(fleet_name) IN ('rps', 'kpm') AND is_active IS TRUE;
                    """
                )

            # One-time seed for buses from existing transport_vehicle_entries if empty
            cur.execute("SELECT COUNT(*) FROM transport_feedback_master_buses;")
            if (cur.fetchone()[0] or 0) == 0:
                _sync_buses_from_ledger(cur)

            # One-time seed for the 7 starter feedback questions ONLY if feedback section is empty
            cur.execute("SELECT COUNT(*) FROM transport_feedback_master_questions WHERE section = 'feedback';")
            if (cur.fetchone()[0] or 0) == 0:
                for qkey, qtext, qtype, qopts, qph, qreq, qord, qsec in DEFAULT_QUESTIONS:
                    cur.execute(
                        """
                        INSERT INTO transport_feedback_master_questions
                            (question_key, section, question_text, question_type, options, placeholder, is_required, is_active, display_order)
                        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, TRUE, %s)
                        ON CONFLICT (question_key) DO NOTHING;
                        """,
                        (qkey, qsec, qtext, qtype, json.dumps(qopts), qph, qreq, qord),
                    )

            # One-time seed for Bus Details section fields
            cur.execute("SELECT COUNT(*) FROM transport_feedback_master_questions WHERE section = 'bus';")
            if (cur.fetchone()[0] or 0) == 0:
                for qkey, qtext, qtype, qopts, qph, qreq, qord, qsec in DEFAULT_BUS_FIELDS:
                    cur.execute(
                        """
                        INSERT INTO transport_feedback_master_questions
                            (question_key, section, question_text, question_type, options, placeholder, is_required, is_active, display_order)
                        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, TRUE, %s)
                        ON CONFLICT (question_key) DO NOTHING;
                        """,
                        (qkey, qsec, qtext, qtype, json.dumps(qopts), qph, qreq, qord),
                    )

            # One-time seed for Student Details section fields
            cur.execute("SELECT COUNT(*) FROM transport_feedback_master_questions WHERE section = 'student';")
            if (cur.fetchone()[0] or 0) == 0:
                for qkey, qtext, qtype, qopts, qph, qreq, qord, qsec in DEFAULT_STUDENT_FIELDS:
                    cur.execute(
                        """
                        INSERT INTO transport_feedback_master_questions
                            (question_key, section, question_text, question_type, options, placeholder, is_required, is_active, display_order)
                        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, TRUE, %s)
                        ON CONFLICT (question_key) DO NOTHING;
                        """,
                        (qkey, qsec, qtext, qtype, json.dumps(qopts), qph, qreq, qord),
                    )
            # Keep Route Name as core required field and hide Bus / Vehicle Number from student form
            cur.execute(
                """
                UPDATE transport_feedback_master_questions
                SET is_required = TRUE, is_active = TRUE
                WHERE question_key = 'sys_route'
                  AND (is_required IS FALSE OR is_active IS FALSE);
                UPDATE transport_feedback_master_questions
                SET is_required = FALSE, is_active = FALSE
                WHERE question_key = 'sys_vehicle_no'
                  AND (is_required IS TRUE OR is_active IS TRUE);
                """
            )
        conn.commit()
        _MASTER_READY = True
    finally:
        db.release_db_connection(conn)


def _norm_bus_key(fleet: str, vehicle_no: str) -> str:
    fl = str(fleet or "").strip().lower()
    vn = re.sub(r"[^A-Z0-9]", "", str(vehicle_no or "").upper())
    vn = re.sub(r"AC$", "", vn)
    return f"{fl}::{vn}"


def _sync_buses_from_ledger(cur) -> int:
    """Adds missing buses from transport_vehicle_entries without overwriting admin edits or boarding points."""
    cur.execute("SELECT fleet, vehicle_no FROM transport_feedback_master_buses;")
    existing_keys = {_norm_bus_key(r[0], r[1]) for r in cur.fetchall()}

    cur.execute(
        """
        SELECT branch,
               MAX(TRIM(vehicle_no)) AS vehicle_no,
               MAX(NULLIF(TRIM(COALESCE(route, '')), '')) AS route,
               MIN(COALESCE(display_order, 999)) AS disp_ord
        FROM transport_vehicle_entries
        WHERE LOWER(branch) IN ('university', 'rps', 'kpm')
          AND TRIM(COALESCE(vehicle_no, '')) <> ''
        GROUP BY branch, REGEXP_REPLACE(UPPER(REPLACE(TRIM(vehicle_no), ' ', '')), 'AC$', '')
        ORDER BY branch, MIN(COALESCE(display_order, 999)), MAX(TRIM(vehicle_no));
        """
    )
    added = 0
    for br, v_no, route, disp_ord in cur.fetchall():
        br_low = str(br or "").strip().lower()
        fleet = "University" if br_low == "university" else ("RPS" if br_low == "rps" else "KPM")
        key = _norm_bus_key(fleet, v_no)
        if key in existing_keys:
            continue
        cur.execute(
            """
            INSERT INTO transport_feedback_master_buses (fleet, vehicle_no, route_name, boarding_points, is_active, display_order)
            VALUES (%s, %s, %s, '[]'::jsonb, TRUE, %s);
            """,
            (fleet, str(v_no or "").strip(), str(route or "").strip(), int(disp_ord or 0)),
        )
        existing_keys.add(key)
        added += 1
    return added


def get_live_form_options_payload() -> Dict[str, Any]:
    """Builds public student form payload exclusively from active master DB records."""
    ensure_master_tables_and_seed()
    fleets_rows = db.execute_query(
        """
        SELECT id, fleet_name, display_label, display_order
        FROM transport_feedback_master_fleets
        WHERE is_active = TRUE AND LOWER(fleet_name) = 'university'
        ORDER BY display_order ASC, id ASC;
        """
    ) or []
    buses_rows = db.execute_query(
        """
        SELECT id, fleet, vehicle_no, route_name, boarding_points, display_order
        FROM transport_feedback_master_buses
        WHERE is_active = TRUE
        ORDER BY fleet ASC, display_order ASC, id ASC;
        """
    ) or []
    q_rows = db.execute_query(
        """
        SELECT id, question_key, COALESCE(NULLIF(section, ''), 'feedback') AS section,
               question_text, question_type, options, placeholder, is_required, display_order
        FROM transport_feedback_master_questions
        WHERE is_active = TRUE
        ORDER BY section ASC, display_order ASC, id ASC;
        """
    ) or []

    fleet_objs = [
        {"id": int(f["id"]), "name": str(f["fleet_name"]), "label": str(f["display_label"] or f["fleet_name"])}
        for f in fleets_rows
    ]
    fleet_names = [f["name"] for f in fleet_objs]
    vehicles_by_fleet: Dict[str, List[Dict[str, Any]]] = {name: [] for name in fleet_names}

    for b in buses_rows:
        fl = str(b.get("fleet") or "").strip()
        if fl not in vehicles_by_fleet:
            vehicles_by_fleet[fl] = []
        vehicles_by_fleet[fl].append({
            "id": int(b["id"]),
            "vehicle_no": str(b.get("vehicle_no") or "").strip(),
            "route": str(b.get("route_name") or "").strip(),
            "boarding_points": _parse_json_list(b.get("boarding_points")),
        })

    bus_fields: List[Dict[str, Any]] = []
    student_fields: List[Dict[str, Any]] = []
    questions: List[Dict[str, Any]] = []

    for q in q_rows:
        sec = str(q.get("section") or "feedback").strip().lower()
        item = {
            "id": int(q["id"]),
            "question_key": str(q["question_key"]),
            "section": sec if sec in VALID_SECTIONS else "feedback",
            "question_text": str(q["question_text"]),
            "question_type": str(q["question_type"]),
            "options": _parse_json_list(q.get("options")),
            "placeholder": str(q.get("placeholder") or ""),
            "is_required": bool(q.get("is_required")),
            "is_core": str(q["question_key"]) in CORE_LOCKED_KEYS,
            "display_order": int(q.get("display_order") or 0),
        }
        if item["section"] == "bus":
            bus_fields.append(item)
        elif item["section"] == "student":
            student_fields.append(item)
        else:
            questions.append(item)

    # Clean student-facing Route Name list (NEVER exposes internal cab_ref like 'Cab 1')
    clean_routes: List[str] = []
    try:
        r_rows = db.execute_query(
            """
            SELECT route_name
            FROM transport_feedback_routes
            WHERE is_active = TRUE
            ORDER BY display_order ASC, id ASC;
            """
        ) or []
        seen_r = set()
        for rr in r_rows:
            rn = str(rr.get("route_name") or "").strip()
            if rn and rn.lower() not in seen_r:
                seen_r.add(rn.lower())
                clean_routes.append(rn)
    except Exception:
        clean_routes = []

    return {
        "fleets": fleet_names,
        "fleet_items": fleet_objs,
        "routes": clean_routes,
        "submission_types": ["New Feedback", "Repeated"],
        "vehicles_by_fleet": vehicles_by_fleet,
        "bus_fields": bus_fields,
        "student_fields": student_fields,
        "questions": questions,
        "question_types": QUESTION_TYPES,
        "sections": list(VALID_SECTIONS),
    }


def get_all_master_questions(section: Optional[str] = None) -> List[Dict[str, Any]]:
    ensure_master_tables_and_seed()
    if section and section.strip().lower() in VALID_SECTIONS:
        rows = db.execute_query(
            """
            SELECT id, question_key, COALESCE(NULLIF(section, ''), 'feedback') AS section,
                   question_text, question_type, options, placeholder, is_required, is_active, display_order
            FROM transport_feedback_master_questions
            WHERE COALESCE(NULLIF(section, ''), 'feedback') = %s
            ORDER BY display_order ASC, id ASC;
            """,
            (section.strip().lower(),),
        ) or []
    else:
        rows = db.execute_query(
            """
            SELECT id, question_key, COALESCE(NULLIF(section, ''), 'feedback') AS section,
                   question_text, question_type, options, placeholder, is_required, is_active, display_order
            FROM transport_feedback_master_questions
            ORDER BY section ASC, display_order ASC, id ASC;
            """
        ) or []
    return [
        {
            "id": int(r["id"]),
            "question_key": str(r["question_key"]),
            "section": str(r.get("section") or "feedback"),
            "question_text": str(r["question_text"]),
            "question_type": str(r["question_type"]),
            "options": _parse_json_list(r.get("options")),
            "placeholder": str(r.get("placeholder") or ""),
            "is_required": bool(r.get("is_required")),
            "is_active": bool(r.get("is_active")),
            "is_core": str(r["question_key"]) in CORE_LOCKED_KEYS,
            "display_order": int(r.get("display_order") or 0),
        }
        for r in rows
    ]


# ---------------------------------------------------------------------------
# Pydantic Schemas
# ---------------------------------------------------------------------------
class FleetPayload(BaseModel):
    fleet_name: str
    display_label: Optional[str] = ""
    is_active: Optional[bool] = True
    display_order: Optional[int] = 0


class BusPayload(BaseModel):
    fleet: str
    vehicle_no: str
    route_name: Optional[str] = ""
    boarding_points: Optional[List[str]] = None
    is_active: Optional[bool] = True
    display_order: Optional[int] = 0


class QuestionPayload(BaseModel):
    section: Optional[str] = None
    question_text: str
    question_type: str = "multiple_choice"
    options: Optional[List[str]] = None
    placeholder: Optional[str] = ""
    is_required: Optional[bool] = False
    is_active: Optional[bool] = True
    display_order: Optional[int] = None


class QuestionReorderPayload(BaseModel):
    ordered_ids: List[int]


# ---------------------------------------------------------------------------
# FLEETS CRUD
# ---------------------------------------------------------------------------
@router.get("/fleets")
def list_master_fleets():
    ensure_master_tables_and_seed()
    rows = db.execute_query(
        """
        SELECT id, fleet_name, display_label, is_active, display_order
        FROM transport_feedback_master_fleets
        ORDER BY display_order ASC, id ASC;
        """
    ) or []
    return {"items": rows}


@router.post("/fleets")
def create_master_fleet(req: FleetPayload):
    ensure_master_tables_and_seed()
    fname = str(req.fleet_name or "").strip()[:80]
    if not fname:
        raise HTTPException(status_code=400, detail="Fleet name is required")
    label = str(req.display_label or fname).strip()[:120]
    existing = db.execute_query(
        "SELECT id FROM transport_feedback_master_fleets WHERE LOWER(fleet_name) = LOWER(%s);",
        (fname,),
        fetch_all=False,
    )
    if existing:
        raise HTTPException(status_code=400, detail=f"Fleet '{fname}' already exists")
    row = db.execute_query(
        """
        INSERT INTO transport_feedback_master_fleets (fleet_name, display_label, is_active, display_order)
        VALUES (%s, %s, %s, %s)
        RETURNING id, fleet_name, display_label, is_active, display_order;
        """,
        (fname, label, bool(req.is_active if req.is_active is not None else True), int(req.display_order or 0)),
        fetch_all=False,
    )
    return {"status": "success", "item": row}


@router.put("/fleets/{fleet_id}")
def update_master_fleet(fleet_id: int, req: FleetPayload):
    ensure_master_tables_and_seed()
    existing = db.execute_query(
        "SELECT id, fleet_name FROM transport_feedback_master_fleets WHERE id = %s;",
        (fleet_id,),
        fetch_all=False,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Fleet not found")
    old_name = str(existing["fleet_name"])
    new_name = str(req.fleet_name or old_name).strip()[:80]
    if not new_name:
        raise HTTPException(status_code=400, detail="Fleet name cannot be empty")
    label = str(req.display_label or new_name).strip()[:120]
    dup = db.execute_query(
        "SELECT id FROM transport_feedback_master_fleets WHERE LOWER(fleet_name) = LOWER(%s) AND id <> %s;",
        (new_name, fleet_id),
        fetch_all=False,
    )
    if dup:
        raise HTTPException(status_code=400, detail=f"Fleet '{new_name}' already exists")

    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE transport_feedback_master_fleets
                SET fleet_name = %s, display_label = %s, is_active = %s, display_order = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
                """,
                (new_name, label, bool(req.is_active if req.is_active is not None else True), int(req.display_order or 0), fleet_id),
            )
            if new_name != old_name:
                cur.execute(
                    "UPDATE transport_feedback_master_buses SET fleet = %s WHERE LOWER(fleet) = LOWER(%s);",
                    (new_name, old_name),
                )
        conn.commit()
    finally:
        db.release_db_connection(conn)
    return {"status": "success", "id": fleet_id}


@router.delete("/fleets/{fleet_id}")
def delete_master_fleet(fleet_id: int):
    ensure_master_tables_and_seed()
    existing = db.execute_query(
        "SELECT id, fleet_name FROM transport_feedback_master_fleets WHERE id = %s;",
        (fleet_id,),
        fetch_all=False,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Fleet not found")
    db.execute_commit("DELETE FROM transport_feedback_master_fleets WHERE id = %s;", (fleet_id,))
    return {"status": "success", "id": fleet_id}


# ---------------------------------------------------------------------------
# BUSES, ROUTES & BOARDING POINTS CRUD
# ---------------------------------------------------------------------------
@router.get("/buses")
def list_master_buses(fleet: Optional[str] = None):
    ensure_master_tables_and_seed()
    if fleet and fleet.strip().lower() != "all":
        rows = db.execute_query(
            """
            SELECT id, fleet, vehicle_no, route_name, boarding_points, is_active, display_order
            FROM transport_feedback_master_buses
            WHERE LOWER(fleet) = LOWER(%s)
            ORDER BY display_order ASC, id ASC;
            """,
            (fleet.strip(),),
        ) or []
    else:
        rows = db.execute_query(
            """
            SELECT id, fleet, vehicle_no, route_name, boarding_points, is_active, display_order
            FROM transport_feedback_master_buses
            ORDER BY fleet ASC, display_order ASC, id ASC;
            """
        ) or []
    items = [
        {
            "id": int(r["id"]),
            "fleet": str(r["fleet"]),
            "vehicle_no": str(r["vehicle_no"]),
            "route_name": str(r.get("route_name") or ""),
            "boarding_points": _parse_json_list(r.get("boarding_points")),
            "is_active": bool(r.get("is_active")),
            "display_order": int(r.get("display_order") or 0),
        }
        for r in rows
    ]
    return {"items": items}


@router.post("/buses")
def create_master_bus(req: BusPayload):
    ensure_master_tables_and_seed()
    fleet = str(req.fleet or "").strip()[:80]
    v_no = str(req.vehicle_no or "").strip()[:80]
    if not fleet or not v_no:
        raise HTTPException(status_code=400, detail="Fleet and Bus / Vehicle Number are required")
    route = str(req.route_name or "").strip()[:255]
    stops = [s[:120] for s in _parse_json_list(req.boarding_points or [])][:60]
    order_val = req.display_order
    if order_val is None or order_val == 0:
        mx = db.execute_query(
            "SELECT COALESCE(MAX(display_order), 0) AS mx FROM transport_feedback_master_buses WHERE LOWER(fleet) = LOWER(%s);",
            (fleet,),
            fetch_all=False,
        )
        order_val = int((mx or {}).get("mx") or 0) + 1
    row = db.execute_query(
        """
        INSERT INTO transport_feedback_master_buses (fleet, vehicle_no, route_name, boarding_points, is_active, display_order)
        VALUES (%s, %s, %s, %s::jsonb, %s, %s)
        RETURNING id, fleet, vehicle_no, route_name, boarding_points, is_active, display_order;
        """,
        (fleet, v_no, route, json.dumps(stops), bool(req.is_active if req.is_active is not None else True), int(order_val)),
        fetch_all=False,
    )
    row["boarding_points"] = _parse_json_list(row.get("boarding_points"))
    return {"status": "success", "item": row}


@router.put("/buses/{bus_id}")
def update_master_bus(bus_id: int, req: BusPayload):
    ensure_master_tables_and_seed()
    existing = db.execute_query("SELECT id FROM transport_feedback_master_buses WHERE id = %s;", (bus_id,), fetch_all=False)
    if not existing:
        raise HTTPException(status_code=404, detail="Bus entry not found")
    fleet = str(req.fleet or "").strip()[:80]
    v_no = str(req.vehicle_no or "").strip()[:80]
    if not fleet or not v_no:
        raise HTTPException(status_code=400, detail="Fleet and Bus / Vehicle Number are required")
    route = str(req.route_name or "").strip()[:255]
    stops = [s[:120] for s in _parse_json_list(req.boarding_points or [])][:60]
    db.execute_commit(
        """
        UPDATE transport_feedback_master_buses
        SET fleet = %s, vehicle_no = %s, route_name = %s, boarding_points = %s::jsonb,
            is_active = %s, display_order = %s, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s;
        """,
        (fleet, v_no, route, json.dumps(stops), bool(req.is_active if req.is_active is not None else True), int(req.display_order or 0), bus_id),
    )
    return {"status": "success", "id": bus_id}


@router.delete("/buses/{bus_id}")
def delete_master_bus(bus_id: int):
    ensure_master_tables_and_seed()
    existing = db.execute_query("SELECT id FROM transport_feedback_master_buses WHERE id = %s;", (bus_id,), fetch_all=False)
    if not existing:
        raise HTTPException(status_code=404, detail="Bus entry not found")
    db.execute_commit("DELETE FROM transport_feedback_master_buses WHERE id = %s;", (bus_id,))
    return {"status": "success", "id": bus_id}


@router.post("/buses/sync-from-fleet")
def sync_buses_from_vehicle_ledger():
    ensure_master_tables_and_seed()
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            added = _sync_buses_from_ledger(cur)
        conn.commit()
    finally:
        db.release_db_connection(conn)
    return {"status": "success", "added": added, "message": f"Synced {added} new vehicle(s) from Fleet Ledger."}


# ---------------------------------------------------------------------------
# QUESTIONS BUILDER CRUD (Google Forms Style)
# ---------------------------------------------------------------------------
@router.get("/questions")
def list_master_questions(section: Optional[str] = None):
    return {
        "items": get_all_master_questions(section=section),
        "question_types": QUESTION_TYPES,
        "sections": list(VALID_SECTIONS),
    }


@router.post("/questions")
def create_master_question(req: QuestionPayload):
    ensure_master_tables_and_seed()
    sec = str(req.section or "feedback").strip().lower()
    if sec not in VALID_SECTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid section. Allowed: {', '.join(VALID_SECTIONS)}")
    q_text = str(req.question_text or "").strip()[:500]
    if not q_text:
        raise HTTPException(status_code=400, detail="Field / Question label is required")
    q_type = str(req.question_type or "multiple_choice").strip().lower()
    if q_type not in QUESTION_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid field type. Allowed: {', '.join(QUESTION_TYPES)}")
    opts = [o[:160] for o in _parse_json_list(req.options or [])][:40]
    if q_type in ("multiple_choice", "dropdown", "checkboxes") and not opts:
        opts = ["Yes", "Sometimes", "No"] if q_type == "multiple_choice" else ["Option 1", "Option 2"]

    prefix = "cb" if sec == "bus" else ("cs" if sec == "student" else "cq")
    q_key = f"{prefix}_{_slug_key(q_text)}_{uuid.uuid4().hex[:6]}"
    ord_val = req.display_order
    if ord_val is None:
        mx = db.execute_query(
            "SELECT COALESCE(MAX(display_order), 0) AS mx FROM transport_feedback_master_questions WHERE section = %s;",
            (sec,),
            fetch_all=False,
        )
        ord_val = int((mx or {}).get("mx") or 0) + 1

    row = db.execute_query(
        """
        INSERT INTO transport_feedback_master_questions
            (question_key, section, question_text, question_type, options, placeholder, is_required, is_active, display_order)
        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s, %s)
        RETURNING id, question_key, section, question_text, question_type, options, placeholder, is_required, is_active, display_order;
        """,
        (q_key, sec, q_text, q_type, json.dumps(opts), str(req.placeholder or "").strip()[:200], bool(req.is_required), bool(req.is_active if req.is_active is not None else True), int(ord_val)),
        fetch_all=False,
    )
    row["options"] = _parse_json_list(row.get("options"))
    row["is_core"] = False
    return {"status": "success", "item": row}


@router.put("/questions/{question_id}")
def update_master_question(question_id: int, req: QuestionPayload):
    ensure_master_tables_and_seed()
    existing = db.execute_query(
        "SELECT id, question_key, COALESCE(NULLIF(section, ''), 'feedback') AS section, display_order FROM transport_feedback_master_questions WHERE id = %s;",
        (question_id,),
        fetch_all=False,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Field / Question not found")
    q_key = str(existing["question_key"])
    sec = str(req.section or existing["section"] or "feedback").strip().lower()
    if sec not in VALID_SECTIONS:
        raise HTTPException(status_code=400, detail=f"Invalid section. Allowed: {', '.join(VALID_SECTIONS)}")
    q_text = str(req.question_text or "").strip()[:500]
    if not q_text:
        raise HTTPException(status_code=400, detail="Field / Question label is required")
    q_type = str(req.question_type or "multiple_choice").strip().lower()
    if q_type not in QUESTION_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid field type. Allowed: {', '.join(QUESTION_TYPES)}")
    opts = [o[:160] for o in _parse_json_list(req.options or [])][:40]
    is_dynamic_sys_dropdown = q_key in ("sys_fleet", "sys_vehicle_no", "sys_boarding_point")
    if q_type in ("multiple_choice", "dropdown", "checkboxes") and not opts and not is_dynamic_sys_dropdown:
        raise HTTPException(status_code=400, detail="Choice fields require at least one option")
    ord_val = existing["display_order"] if req.display_order is None else int(req.display_order)
    is_req = True if q_key in CORE_LOCKED_KEYS else bool(req.is_required)
    is_act = True if q_key in CORE_LOCKED_KEYS else bool(req.is_active if req.is_active is not None else True)
    db.execute_commit(
        """
        UPDATE transport_feedback_master_questions
        SET section = %s, question_text = %s, question_type = %s, options = %s::jsonb, placeholder = %s,
            is_required = %s, is_active = %s, display_order = %s, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s;
        """,
        (sec, q_text, q_type, json.dumps(opts), str(req.placeholder or "").strip()[:200], is_req, is_act, ord_val, question_id),
    )
    return {"status": "success", "id": question_id}


@router.delete("/questions/{question_id}")
def delete_master_question(question_id: int):
    ensure_master_tables_and_seed()
    existing = db.execute_query(
        "SELECT id, question_key FROM transport_feedback_master_questions WHERE id = %s;",
        (question_id,),
        fetch_all=False,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Field / Question not found")
    if str(existing.get("question_key") or "") in CORE_LOCKED_KEYS:
        raise HTTPException(
            status_code=400,
            detail="This is a core required field used to identify submissions. You can rename its label or edit its placeholder instead of deleting it.",
        )
    db.execute_commit("DELETE FROM transport_feedback_master_questions WHERE id = %s;", (question_id,))
    return {"status": "success", "id": question_id}


@router.post("/questions/reorder")
def reorder_master_questions(req: QuestionReorderPayload):
    ensure_master_tables_and_seed()
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            for idx, qid in enumerate(req.ordered_ids, start=1):
                cur.execute(
                    "UPDATE transport_feedback_master_questions SET display_order = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s;",
                    (idx, int(qid)),
                )
        conn.commit()
    finally:
        db.release_db_connection(conn)
    return {"status": "success", "items": get_all_master_questions()}
