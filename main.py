from fastapi import FastAPI, HTTPException, Depends, UploadFile, File, Form, Response, Request, BackgroundTasks
from fastapi.responses import FileResponse, JSONResponse
import os
import csv
import uuid
import mimetypes
import shutil
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, List, Dict, Any, Union
from datetime import datetime, date
from decimal import Decimal
import re
import json
import bcrypt
import math
import database as db
import system_manager
import formula_engine as fe
import migrate
import presentation_service
import transport_feedback_master
import transport_feedback_qr
import transport_feedback_email
import hostel_feedback
import feedback_qr
import security

_docs_enabled = security.is_api_docs_enabled()
app = FastAPI(
    title="Rathinam Report & Analytics API",
    description="Backend API for Food, Hostel & Transport Operations Management System",
    version="1.4.0",
    docs_url="/docs" if _docs_enabled else None,
    redoc_url="/redoc" if _docs_enabled else None,
    openapi_url="/openapi.json" if _docs_enabled else None,
)
app.include_router(presentation_service.router)
app.include_router(transport_feedback_master.router)
app.include_router(transport_feedback_qr.router)
app.include_router(transport_feedback_email.router)
app.include_router(hostel_feedback.router)
app.include_router(feedback_qr.router)

# Primary media storage directory (all new uploads saved under backend/media/<dept>/...)
media_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "media")
os.makedirs(media_dir, exist_ok=True)

# Legacy uploads directory retained read-only for backward compatibility with older DB records
uploads_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "uploads")
os.makedirs(uploads_dir, exist_ok=True)
FOOD_DASHBOARD_IMAGE_TOPIC = "Food Dashboard Images"


def _serve_protected_file(root_dir: str, relative_path: str):
    if not relative_path or "\x00" in relative_path:
        raise HTTPException(status_code=400, detail="Invalid file path")
    parts = [p for p in relative_path.replace("\\", "/").split("/") if p]
    if not parts or any(p in (".", "..") or p.startswith(".") for p in parts):
        raise HTTPException(status_code=400, detail="Invalid file path")
    real_root = os.path.realpath(root_dir)
    local_path = os.path.realpath(os.path.join(real_root, *parts))
    try:
        if os.path.commonpath((real_root, local_path)) != real_root:
            raise HTTPException(status_code=400, detail="Invalid file path")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid file path")
    if not os.path.isfile(local_path):
        raise HTTPException(status_code=404, detail="File not found")
    mime_type = mimetypes.guess_type(local_path)[0] or "application/octet-stream"
    disp = "inline" if security.is_safe_inline_extension(local_path) else "attachment"
    return FileResponse(
        path=local_path,
        media_type=mime_type,
        filename=os.path.basename(local_path) if disp == "attachment" else None,
        content_disposition_type=disp,
        headers={"X-Content-Type-Options": "nosniff"},
    )


@app.get("/media/{file_path:path}")
def serve_media_file(file_path: str):
    return _serve_protected_file(media_dir, file_path)


@app.get("/uploads/{file_path:path}")
def serve_legacy_upload_file(file_path: str):
    return _serve_protected_file(uploads_dir, file_path)


def _safe_media_slug(value: Optional[str], fallback: str = "item", max_len: int = 40) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(value or "").strip()).strip("_").lower()
    if not cleaned:
        return fallback
    return cleaned[:max_len].strip("_") or fallback


def _resolve_uploaded_file_path(file_path: str):
    if file_path.startswith("/media/"):
        root_dir = media_dir
        relative_path = file_path[len("/media/"):].replace("/", os.sep)
    elif file_path.startswith("/uploads/"):
        root_dir = uploads_dir
        relative_path = file_path[len("/uploads/"):].replace("/", os.sep)
    else:
        return None

    real_root = os.path.realpath(root_dir)
    local_path = os.path.realpath(os.path.join(real_root, relative_path))
    try:
        if os.path.commonpath((real_root, local_path)) != real_root:
            raise HTTPException(status_code=400, detail="Invalid uploaded file path")
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid uploaded file path")
    return local_path


@app.middleware("http")
async def rewrite_report_subpath(request: Request, call_next):
    path = request.scope.get("path", "")
    if path.startswith("/Report/api"):
        request.scope["path"] = path.replace("/Report/api", "/api", 1)
    elif path.startswith("/report/api"):
        request.scope["path"] = path.replace("/report/api", "/api", 1)
    elif path.startswith("/Report/media"):
        request.scope["path"] = path.replace("/Report/media", "/media", 1)
    elif path.startswith("/report/media"):
        request.scope["path"] = path.replace("/report/media", "/media", 1)
    elif path.startswith("/Report/uploads"):
        request.scope["path"] = path.replace("/Report/uploads", "/uploads", 1)
    elif path.startswith("/report/uploads"):
        request.scope["path"] = path.replace("/report/uploads", "/uploads", 1)

    norm_path = request.scope.get("path", "")
    request.state.auth_user = None

    # Enforce authentication & admin RBAC for all protected API, media, and upload routes
    if security.requires_auth(norm_path) and not security.is_public_path(norm_path, request.method):
        try:
            auth_user = security.resolve_session_user(request)
        except Exception:
            auth_user = None
        if not auth_user:
            unauth_res = JSONResponse(
                status_code=401,
                content={"detail": "Authentication required. Please sign in."},
            )
            security.apply_security_headers(request, unauth_res, norm_path)
            return unauth_res
        request.state.auth_user = auth_user
        if security.requires_admin(norm_path, request.method) and str(auth_user.get("role", "")).lower() != "admin":
            forb_res = JSONResponse(
                status_code=403,
                content={"detail": "Administrator permission required."},
            )
            security.apply_security_headers(request, forb_res, norm_path)
            return forb_res
    elif norm_path.startswith("/api/presentations/shared/"):
        # Attach authenticated user if present so private presentation shares still resolve
        try:
            request.state.auth_user = security.resolve_session_user(request)
        except Exception:
            request.state.auth_user = None

    response = await call_next(request)
    security.apply_security_headers(request, response, norm_path)

    try:
        if (
            request.method in ("POST", "PUT", "PATCH", "DELETE")
            and response.status_code < 400
            and norm_path.startswith("/api/")
            and not norm_path.startswith("/api/logs")
            and not norm_path.startswith("/api/auth/")
        ):
            _log_http_mutation(request, norm_path)
    except Exception:
        pass
    return response


# Register CORS AFTER @app.middleware("http") so CORSMiddleware is outermost
# and attaches CORS headers even to 401/403 security responses.
app.add_middleware(
    CORSMiddleware,
    allow_origins=security.get_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Content-Type", "Authorization", "Accept"],
)

def ensure_schema_compatibility():
    """
    Safely and idempotently ensures all required columns exist in the database,
    even if full migrations previously stopped or encountered non-critical errors.
    """
    stmts = [
        """
        CREATE TABLE IF NOT EXISTS monthly_attachments (
            id SERIAL PRIMARY KEY,
            module VARCHAR(50) NOT NULL,
            period_id INT NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            branch VARCHAR(50) DEFAULT 'Common',
            file_name VARCHAR(255) NOT NULL,
            file_type VARCHAR(50) NOT NULL,
            file_path TEXT NOT NULL,
            file_size BIGINT DEFAULT 0,
            mime_type VARCHAR(100) DEFAULT '',
            is_link BOOLEAN NOT NULL DEFAULT FALSE,
            uploaded_by VARCHAR(100) DEFAULT 'User',
            topic VARCHAR(255) DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_monthly_attachments_module_period ON monthly_attachments(module, period_id);
        """,
        "ALTER TABLE monthly_attachments ADD COLUMN IF NOT EXISTS topic VARCHAR(255) DEFAULT '';",
        "ALTER TABLE monthly_expense_entries ADD COLUMN IF NOT EXISTS branch VARCHAR(50) NOT NULL DEFAULT 'Common';",
        "CREATE INDEX IF NOT EXISTS idx_monthly_expense_entries_branch ON monthly_expense_entries(branch);",
        "ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS branch VARCHAR(50) NOT NULL DEFAULT 'Common';",
        "CREATE INDEX IF NOT EXISTS idx_transport_census_entries_branch ON transport_census_entries(branch);",
        "ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS category_type VARCHAR(20) NOT NULL DEFAULT 'DIRECT';",
        "ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS formula_expression TEXT DEFAULT NULL;",
        "ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS formula_definition JSONB DEFAULT NULL;",
        "ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS formula_version INT NOT NULL DEFAULT 1;",
        "ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP;",
        "ALTER TABLE expense_categories ADD COLUMN IF NOT EXISTS module VARCHAR(50) NOT NULL DEFAULT 'food';",
        "ALTER TABLE billing_periods ADD COLUMN IF NOT EXISTS module VARCHAR(50) NOT NULL DEFAULT 'food';",

        "ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS custom_metrics JSONB DEFAULT '{}'::jsonb;",
        "ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS new_admissions INT DEFAULT NULL;",
        "ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_demand NUMERIC(15, 2) DEFAULT 0.00;",
        "ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_paid NUMERIC(15, 2) DEFAULT 0.00;",
        "ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_unpaid NUMERIC(15, 2) DEFAULT 0.00;",
        "ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_as_of_date DATE;",
        "ALTER TABLE hostel_census_entries ADD COLUMN IF NOT EXISTS income_period_type VARCHAR(20);",
        """
        UPDATE hostel_census_entries h
        SET income_as_of_date = bp.end_date
        FROM billing_periods bp
        WHERE bp.id = h.period_id
          AND h.income_as_of_date IS NULL
          AND (COALESCE(h.income_demand, 0) <> 0 OR COALESCE(h.income_paid, 0) <> 0 OR COALESCE(h.income_unpaid, 0) <> 0);
        """,
        """
        INSERT INTO hostel_master_parameters (
            s_no, param_key, param_name, section, section_order,
            input_type, unit, formula, display_order, is_system, is_active
        )
        SELECT '', 'new_admissions', 'New Admissions', 'Occupancy & Census', 1,
               'single_count', 'Students', NULL, 11, TRUE, TRUE
        WHERE NOT EXISTS (
            SELECT 1 FROM deleted_master_parameters WHERE module = 'hostel' AND param_key = 'new_admissions'
        )
        AND EXISTS (
            SELECT 1 FROM information_schema.tables WHERE table_name = 'hostel_master_parameters'
        )
        ON CONFLICT (param_key) DO NOTHING;
        """,
        "ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS custom_metrics JSONB DEFAULT '{}'::jsonb;",
        """
        CREATE TABLE IF NOT EXISTS hostel_budget_tracking (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL,
            budget_head VARCHAR(100) UNIQUE NOT NULL,
            sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
            month_limit NUMERIC(14,2) DEFAULT 0.0,
            sep_25_actual NUMERIC(14,2) DEFAULT 0.0,
            oct_26_actual NUMERIC(14,2) DEFAULT 0.0,
            nov_26_actual NUMERIC(14,2) DEFAULT 0.0,
            dec_26_actual NUMERIC(14,2) DEFAULT 0.0,
            jan_27_actual NUMERIC(14,2) DEFAULT 0.0,
            feb_27_actual NUMERIC(14,2) DEFAULT 0.0,
            mar_27_actual NUMERIC(14,2) DEFAULT 0.0,
            apr_27_actual NUMERIC(14,2) DEFAULT 0.0,
            may_27_actual NUMERIC(14,2) DEFAULT 0.0,
            jun_27_actual NUMERIC(14,2) DEFAULT 0.0,
            jul_27_actual NUMERIC(14,2) DEFAULT 0.0,
            aug_27_actual NUMERIC(14,2) DEFAULT 0.0,
            sep_27_actual NUMERIC(14,2) DEFAULT 0.0,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        INSERT INTO hostel_budget_tracking (s_no, budget_head, sanctioned_amount, month_limit)
        VALUES 
            (1, 'Rent', 84762516, 10595314.5),
            (2, 'Printing & Stationary Expenses', 15000, 1875),
            (3, 'Rates & Taxes', 731612, 91451.5),
            (4, 'Employee Cost', 15402907, 1925363.38),
            (5, 'Hostel Management Services', 30490064, 3811258),
            (6, 'Utility', 32893042, 4111630.25),
            (7, 'Laundry Expenses', 11728517, 1466064.63),
            (8, 'Repairs and Maintenance', 5425960, 678245),
            (9, 'Events', 4000000, 500000)
        ON CONFLICT (budget_head) DO NOTHING;
        """,
        "ALTER TABLE hostel_budget_tracking ADD COLUMN IF NOT EXISTS sep_25_actual NUMERIC DEFAULT 0.0;",
        "ALTER TABLE hostel_budget_tracking ADD COLUMN IF NOT EXISTS jun_27_actual NUMERIC DEFAULT 0.0;",
        "ALTER TABLE hostel_budget_tracking ADD COLUMN IF NOT EXISTS jul_27_actual NUMERIC DEFAULT 0.0;",
        "ALTER TABLE hostel_budget_tracking ADD COLUMN IF NOT EXISTS aug_27_actual NUMERIC DEFAULT 0.0;",
        "ALTER TABLE hostel_budget_tracking ADD COLUMN IF NOT EXISTS sep_27_actual NUMERIC DEFAULT 0.0;",
        """
        CREATE TABLE IF NOT EXISTS food_power_water_entries (
            id SERIAL PRIMARY KEY,
            period_id INT UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            power_units NUMERIC(14,2) DEFAULT 0.0,
            power_cost NUMERIC(14,2) DEFAULT 0.0,
            students_staff_count NUMERIC(14,2) DEFAULT 0.0,
            normal_water_litres NUMERIC(14,2) DEFAULT 0.0,
            normal_water_cost NUMERIC(14,2) DEFAULT 0.0,
            students_count NUMERIC(14,2) DEFAULT 0.0,
            drinking_water_litres NUMERIC(14,2) DEFAULT 0.0,
            drinking_water_cost NUMERIC(14,2) DEFAULT 0.0,
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
        "ALTER TABLE food_power_water_entries ADD COLUMN IF NOT EXISTS remarks TEXT DEFAULT '';",
        """
        CREATE TABLE IF NOT EXISTS audit_non_academic_reports (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            s_no INT DEFAULT 1,
            department VARCHAR(200) NOT NULL,
            auditees TEXT DEFAULT '',
            admin_score VARCHAR(30) DEFAULT '',
            maintenance_support VARCHAR(30) DEFAULT '',
            equipment_maintenance VARCHAR(30) DEFAULT '',
            cafeteria VARCHAR(30) DEFAULT '',
            site_infra VARCHAR(30) DEFAULT '',
            transport VARCHAR(30) DEFAULT '',
            security VARCHAR(30) DEFAULT '',
            restroom VARCHAR(30) DEFAULT '',
            sick_bay VARCHAR(30) DEFAULT '',
            library VARCHAR(30) DEFAULT '',
            total_score NUMERIC(10,2) DEFAULT 0.0,
            max_score NUMERIC(10,2) DEFAULT NULL,
            score_pct NUMERIC(6,2) DEFAULT 0.0,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS audit_non_academic_schedules (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            s_no INT DEFAULT 1,
            department VARCHAR(200) NOT NULL,
            auditees TEXT DEFAULT '',
            planned_date VARCHAR(120) DEFAULT '',
            time_slot VARCHAR(120) DEFAULT '',
            auditors TEXT DEFAULT '',
            status VARCHAR(150) DEFAULT '',
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS audit_nc_tracker (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            s_no INT DEFAULT 1,
            nc_no VARCHAR(80) DEFAULT '',
            department VARCHAR(200) NOT NULL,
            area VARCHAR(200) DEFAULT '',
            nc_description TEXT DEFAULT '',
            severity VARCHAR(50) DEFAULT 'Low',
            root_cause TEXT DEFAULT '',
            corrective_action TEXT DEFAULT '',
            responsible_person VARCHAR(150) DEFAULT '',
            target_date VARCHAR(80) DEFAULT '',
            closed_date VARCHAR(80) DEFAULT '',
            status VARCHAR(80) DEFAULT 'Open',
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS audit_internal_reports (
            id SERIAL PRIMARY KEY,
            period_id INT REFERENCES billing_periods(id) ON DELETE CASCADE,
            cycle_no VARCHAR(50) DEFAULT '',
            criteria VARCHAR(200) DEFAULT 'QMS - 9001:2015',
            s_no INT DEFAULT 1,
            department VARCHAR(200) NOT NULL,
            status VARCHAR(100) DEFAULT '',
            total_scores NUMERIC(10,2) DEFAULT 0.0,
            remarks TEXT DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS hostel_master_parameters (
            id SERIAL PRIMARY KEY,
            s_no VARCHAR(20) DEFAULT '',
            param_key VARCHAR(100) UNIQUE NOT NULL,
            param_name VARCHAR(255) NOT NULL,
            section VARCHAR(100) NOT NULL,
            section_order INT NOT NULL DEFAULT 1,
            input_type VARCHAR(50) NOT NULL DEFAULT 'boys_girls_total',
            unit VARCHAR(50) DEFAULT '',
            formula TEXT DEFAULT NULL,
            display_order INT NOT NULL DEFAULT 1,
            is_system BOOLEAN NOT NULL DEFAULT FALSE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
        "ALTER TABLE hostel_master_parameters ADD COLUMN IF NOT EXISTS s_no VARCHAR(20) DEFAULT '';",
        "UPDATE hostel_master_parameters SET s_no = CAST(display_order AS VARCHAR) WHERE s_no IS NULL OR s_no = '';",
        """
        CREATE TABLE IF NOT EXISTS transport_master_parameters (
            id SERIAL PRIMARY KEY,
            param_key VARCHAR(100) UNIQUE NOT NULL,
            param_name VARCHAR(255) NOT NULL,
            section VARCHAR(100) NOT NULL,
            section_order INT NOT NULL DEFAULT 1,
            input_type VARCHAR(50) NOT NULL DEFAULT 'cost',
            unit VARCHAR(50) DEFAULT '',
            formula TEXT DEFAULT NULL,
            display_order INT NOT NULL DEFAULT 1,
            is_system BOOLEAN NOT NULL DEFAULT FALSE,
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
        """
        CREATE TABLE IF NOT EXISTS transport_vehicle_entries (
            id SERIAL PRIMARY KEY,
            period_id INT NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            branch VARCHAR(50) NOT NULL DEFAULT 'Common',
            vehicle_no VARCHAR(50) NOT NULL,
            make VARCHAR(100) DEFAULT '',
            model VARCHAR(100) DEFAULT '',
            fuel_expenses NUMERIC(12,2) DEFAULT 0.0,
            fc_cost NUMERIC(12,2) DEFAULT 0.0,
            statutory_cost NUMERIC(12,2) DEFAULT 0.0,
            repair_maintenance NUMERIC(12,2) DEFAULT 0.0,
            parking_fastag NUMERIC(12,2) DEFAULT 0.0,
            employee_cost NUMERIC(12,2) DEFAULT 0.0,
            other_cost NUMERIC(12,2) DEFAULT 0.0,
            total_expenses NUMERIC(12,2) DEFAULT 0.0,
            diesel_litres NUMERIC(10,2) DEFAULT 0.0,
            km_run NUMERIC(10,2) DEFAULT 0.0,
            mileage NUMERIC(10,2) DEFAULT 0.0,
            display_order INT DEFAULT 0,
            remarks TEXT DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_trans_veh_period_branch ON transport_vehicle_entries(period_id, branch);
        """,
        "ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_kpm ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_rps ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_university ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_common ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS parking_fastag NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_kpm ADD COLUMN IF NOT EXISTS parking_fastag NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_rps ADD COLUMN IF NOT EXISTS parking_fastag NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_university ADD COLUMN IF NOT EXISTS parking_fastag NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_common ADD COLUMN IF NOT EXISTS parking_fastag NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_vehicle_entries ADD COLUMN IF NOT EXISTS cctv_replacement NUMERIC(15, 2) DEFAULT 0.0;",
        "ALTER TABLE transport_census_entries ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_kpm ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_rps ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_university ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_census_common ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(14, 2) DEFAULT 0.00;",
        "ALTER TABLE transport_vehicle_entries ADD COLUMN IF NOT EXISTS emi_cost NUMERIC(15, 2) DEFAULT 0.0;",
        "ALTER TABLE audit_non_academic_reports ADD COLUMN IF NOT EXISTS remarks TEXT DEFAULT '';",
        "ALTER TABLE audit_non_academic_reports ADD COLUMN IF NOT EXISTS max_score NUMERIC(10,2) DEFAULT NULL;",
        """
        CREATE TABLE IF NOT EXISTS hostel_daily_institute_occupancy (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL DEFAULT 1,
            institute VARCHAR(100) UNIQUE NOT NULL,
            boys INT NOT NULL DEFAULT 0,
            girls INT NOT NULL DEFAULT 0,
            updated_date DATE NOT NULL DEFAULT CURRENT_DATE,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE TABLE IF NOT EXISTS hostel_daily_bed_summary (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL DEFAULT 1,
            metric_key VARCHAR(100) UNIQUE NOT NULL,
            metric_label VARCHAR(150) NOT NULL,
            boys INT NOT NULL DEFAULT 0,
            girls INT NOT NULL DEFAULT 0,
            updated_date DATE NOT NULL DEFAULT CURRENT_DATE,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        """,
        "ALTER TABLE hostel_daily_institute_occupancy ADD COLUMN IF NOT EXISTS remarks TEXT DEFAULT '';",
        "ALTER TABLE hostel_daily_bed_summary ADD COLUMN IF NOT EXISTS remarks TEXT DEFAULT '';",
        "ALTER TABLE transport_census_kpm ADD COLUMN IF NOT EXISTS custom_metrics JSONB DEFAULT '{}'::jsonb;",
        "ALTER TABLE transport_census_rps ADD COLUMN IF NOT EXISTS custom_metrics JSONB DEFAULT '{}'::jsonb;",
        "ALTER TABLE transport_census_university ADD COLUMN IF NOT EXISTS custom_metrics JSONB DEFAULT '{}'::jsonb;",
        "ALTER TABLE transport_census_common ADD COLUMN IF NOT EXISTS custom_metrics JSONB DEFAULT '{}'::jsonb;"
    ]
    for stmt in stmts:
        try:
            db.execute_commit(stmt)
        except Exception as e:
            print(f"[SchemaCompat] Notice: {e}")
    try:
        presentation_service.ensure_presentation_tables()
    except Exception as e:
        print(f"[SchemaCompat] Presentation tables notice: {e}")

@app.on_event("startup")
def startup_event():
    try:
        ensure_schema_compatibility()
    except Exception as e:
        print(f"Startup schema compatibility warning: {e}")
    try:
        db.auto_migrate()
    except Exception as e:
        print(f"Startup schema migration warning: {e}")

@app.get("/api/system/schema-compat")
@app.post("/api/system/schema-compat")
def run_schema_compat():
    try:
        ensure_schema_compatibility()
        try:
            db.auto_migrate()
        except Exception:
            pass
        return {"status": "ok", "message": "Schema compatibility verified and updated successfully."}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# -------------------------------------------------------------
# PYDANTIC MODELS
# -------------------------------------------------------------
class LoginRequest(BaseModel):
    username: str
    password: str

class ExpenseEntryCreate(BaseModel):
    period_id: int
    cost_head_id: int
    vendor_id: Optional[int] = None
    amount: float
    remarks: Optional[str] = None

class BatchEntryItem(BaseModel):
    cost_head_id: int
    vendor_id: Optional[int] = None
    amount: float
    remarks: Optional[str] = None

class BatchSaveRequest(BaseModel):
    period_id: int
    entries: List[BatchEntryItem]
    active_students: Optional[int] = None
    active_staff: Optional[int] = None
    others_count: Optional[int] = None
    total_persons: Optional[int] = None
    production_meals: Optional[int] = None
    operating_days: Optional[int] = None
    hostel_census: Optional[Dict[str, Any]] = None
    transport_census: Optional[Dict[str, Any]] = None
    module: Optional[str] = "food"
    branch: Optional[str] = "Common"
    updated_cost_heads: Optional[List[Dict[str, Any]]] = None
    updated_categories: Optional[List[Dict[str, Any]]] = None

class SpreadsheetSaveRequest(BaseModel):
    module: str = "food"
    branch: Optional[str] = "Common"
    entries_by_period: Optional[Dict[str, List[Dict[str, Any]]]] = None
    updated_cost_heads: Optional[List[Dict[str, Any]]] = None
    updated_categories: Optional[List[Dict[str, Any]]] = None
    new_cost_heads: Optional[List[Dict[str, Any]]] = None
    census_by_period: Optional[Dict[str, Dict[str, Any]]] = None
    hostel_census_by_period: Optional[Dict[str, Dict[str, Any]]] = None
    transport_census_by_period: Optional[Dict[str, Dict[str, Any]]] = None

class ClonePeriodRequest(BaseModel):
    source_period_id: int
    target_period_id: int

class LockPeriodRequest(BaseModel):
    period_id: int
    is_closed: bool

class PeriodCreate(BaseModel):
    period_label: str
    period_code: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    operating_days: Optional[int] = None
    module: Optional[str] = "food"
    clone_from_period_id: Optional[int] = None
    branch: Optional[str] = "all"

class PeriodUpdate(BaseModel):
    period_label: str
    period_code: Optional[str] = None
    is_closed: Optional[bool] = None

# Master Data Models
class CostHeadCreate(BaseModel):
    category_id: Optional[Union[int, str]] = None
    name: str
    code: Optional[str] = None
    cost_behavior: Optional[str] = "variable"
    default_vendor_id: Optional[int] = None
    default_vendor: Optional[str] = None
    display_order: Optional[int] = None
    module: Optional[str] = "food"

class CostHeadUpdate(BaseModel):
    category_id: Optional[Union[int, str]] = None
    name: Optional[str] = None
    code: Optional[str] = None
    cost_behavior: Optional[str] = "variable"
    default_vendor_id: Optional[int] = None
    default_vendor: Optional[str] = None
    display_order: Optional[int] = None
    is_active: Optional[bool] = True
    module: Optional[str] = None

class ReorderCostHeadsRequest(BaseModel):
    cost_head_ids: List[int]

class ReorderCategoriesRequest(BaseModel):
    category_ids: List[int]

class ReorderParametersRequest(BaseModel):
    parameter_ids: List[int]

class BatchDeleteRequest(BaseModel):
    ids: List[int]

class CategoryCreate(BaseModel):
    name: str
    code: Optional[str] = None
    display_order: Optional[int] = None
    module: Optional[str] = "food"
    category_type: Optional[str] = "DIRECT"  # 'DIRECT' | 'FORMULA'
    formula_expression: Optional[str] = None
    formula_definition: Optional[Dict[str, Any]] = None
    formula_version: Optional[int] = 1

class CategoryUpdate(BaseModel):
    name: Optional[str] = None
    code: Optional[str] = None
    display_order: Optional[int] = None
    is_active: Optional[bool] = True
    module: Optional[str] = None
    category_type: Optional[str] = None
    formula_expression: Optional[str] = None
    formula_definition: Optional[Dict[str, Any]] = None
    formula_version: Optional[int] = None

class CategoryFormulaCreate(BaseModel):
    module: Optional[str] = "food"
    name: str
    expression: str
    description: Optional[str] = ""
    unit_type: Optional[str] = "currency"
    display_order: Optional[int] = 0

class CategoryFormulaUpdate(BaseModel):
    name: Optional[str] = None
    expression: Optional[str] = None
    description: Optional[str] = None
    unit_type: Optional[str] = None
    display_order: Optional[int] = None

class UserCreate(BaseModel):
    username: str
    full_name: str
    email: str
    password: str
    role: str
    department: Optional[str] = "Campus Operations"

class UserUpdate(BaseModel):
    full_name: Optional[str] = None
    email: Optional[str] = None
    password: Optional[str] = None
    role: Optional[str] = None
    department: Optional[str] = None
    is_active: Optional[bool] = None

class PagePermissionItem(BaseModel):
    role: str
    page_id: str
    can_access: bool

class PagePermissionsBatch(BaseModel):
    permissions: List[PagePermissionItem]

class UserPagePermissionItem(BaseModel):
    user_id: int
    page_id: str
    can_access: bool

class UserPagePermissionsBatch(BaseModel):
    permissions: List[UserPagePermissionItem]

class ClearDataRequest(BaseModel):
    confirmation_code: str

# -------------------------------------------------------------
# AUTHENTICATION ENDPOINTS
# -------------------------------------------------------------
@app.post("/api/auth/login")
def login(req: LoginRequest, request: Request, response: Response):
    ip = security.get_client_ip(request)
    uname_in = (req.username or "").strip()
    security.check_login_rate_limit(ip, uname_in)
    try:
        user = db.execute_query(
            "SELECT * FROM users WHERE username = %s OR email = %s",
            (uname_in, uname_in),
            fetch_all=False
        )
        if not user or not bcrypt.checkpw(req.password.encode('utf-8'), user["password_hash"].encode('utf-8')):
            security.record_login_failure(ip, uname_in)
            try:
                _record_activity_log(
                    user_id=user["id"] if user else None,
                    username=uname_in,
                    full_name=uname_in or "Unknown",
                    role="",
                    action="LOGIN_FAILED",
                    page="System Login",
                    module="auth",
                    method="POST",
                    endpoint="/api/auth/login",
                    details=f"Failed login attempt for '{uname_in}' from IP {ip}"
                )
            except Exception:
                pass
            raise HTTPException(status_code=401, detail="Invalid username or password")

        if not user["is_active"]:
            raise HTTPException(status_code=403, detail="User account is deactivated")

        security.clear_login_failures(ip, uname_in)
        raw_token, expires_at = security.create_session(user["id"], request)
        security.set_session_cookie(response, request, raw_token)

        db.execute_commit("UPDATE users SET last_login = CURRENT_TIMESTAMP WHERE id = %s", (user["id"],))
        _record_activity_log(
            user_id=user["id"],
            username=user["username"],
            full_name=user["full_name"] or user["username"],
            role=user["role"],
            action="LOGIN",
            page="System Login",
            module="auth",
            method="POST",
            endpoint="/api/auth/login",
            details=f"Signed in as {user['full_name'] or user['username']} ({user['role']}) from IP {ip}"
        )

        return {
            "status": "success",
            "expires_at": expires_at.isoformat() + "Z",
            "user": {
                "id": user["id"],
                "username": user["username"],
                "email": user["email"],
                "full_name": user["full_name"],
                "role": user["role"],
                "department": user["department"]
            }
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/auth/me")
def get_current_auth_session(request: Request):
    u = getattr(request.state, "auth_user", None)
    if not u:
        raise HTTPException(status_code=401, detail="Authentication required")
    return {
        "status": "authenticated",
        "user": {
            "id": u["id"],
            "username": u["username"],
            "email": u["email"],
            "full_name": u["full_name"],
            "role": u["role"],
            "department": u["department"],
        },
    }


@app.post("/api/auth/logout")
def logout(request: Request, response: Response):
    raw_token = security.extract_token(request)
    security.revoke_session_token(raw_token)
    security.clear_session_cookie(response, request)
    return {"status": "success", "message": "Signed out"}


@app.post("/api/auth/logout-all")
def logout_all_devices(request: Request, response: Response):
    u = getattr(request.state, "auth_user", None)
    if not u:
        raise HTTPException(status_code=401, detail="Authentication required")
    revoked = security.revoke_all_user_sessions(u["id"])
    security.clear_session_cookie(response, request)
    try:
        _record_activity_log(
            user_id=u["id"],
            username=u["username"],
            full_name=u["full_name"],
            role=u["role"],
            action="LOGOUT_ALL",
            page="Security",
            module="auth",
            method="POST",
            endpoint="/api/auth/logout-all",
            details=f"Revoked {revoked} active session(s) across all devices"
        )
    except Exception:
        pass
    return {"status": "success", "revoked_sessions": revoked, "message": f"Signed out from {revoked} active session(s)."}


@app.get("/api/health")
def health_check():
    try:
        res = db.execute_query("SELECT 1 AS status", fetch_all=False)
        return {"status": "ok", "database": "connected", "postgres_check": res["status"] == 1}
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database connection error: {str(e)}")

@app.get("/api/development/report")
def get_development_report():
    try:
        row = db.execute_query(
            "SELECT report_data, updated_at FROM development_report_store WHERE id = 1",
            fetch_all=False
        )
        if not row:
            return {"exists": False}
        updated_at = row["updated_at"]
        return {
            "exists": True,
            "data": row["report_data"],
            "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not load Development Operations data: {str(e)}")

@app.post("/api/development/report/initialize")
async def initialize_development_report(request: Request):
    try:
        payload = await request.json()
        report_data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(report_data, dict) or not isinstance(report_data.get("projects"), list):
            raise HTTPException(status_code=400, detail="Report data must be an object containing a projects array.")

        row = db.execute_query(
            """
            INSERT INTO development_report_store (id, report_data, updated_at)
            VALUES (1, %s::jsonb, CURRENT_TIMESTAMP)
            ON CONFLICT (id) DO NOTHING
            RETURNING report_data, updated_at
            """,
            (json.dumps(report_data, ensure_ascii=False),),
            fetch_all=False
        )
        if not row:
            row = db.execute_query(
                "SELECT report_data, updated_at FROM development_report_store WHERE id = 1",
                fetch_all=False
            )
        updated_at = row["updated_at"]
        return {
            "exists": True,
            "data": row["report_data"],
            "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at)
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not initialize Development Operations data: {str(e)}")

@app.put("/api/development/report")
async def save_development_report(request: Request):
    try:
        payload = await request.json()
        report_data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(report_data, dict) or not isinstance(report_data.get("projects"), list):
            raise HTTPException(status_code=400, detail="Report data must be an object containing a projects array.")
        expected_updated_at = payload.get("expected_updated_at")
        if not isinstance(expected_updated_at, str) or not expected_updated_at:
            raise HTTPException(status_code=400, detail="The report version is required when saving.")

        row = db.execute_query(
            """
            UPDATE development_report_store
            SET report_data = %s::jsonb, updated_at = CURRENT_TIMESTAMP
            WHERE id = 1 AND updated_at = %s::timestamptz
            RETURNING report_data, updated_at
            """,
            (json.dumps(report_data, ensure_ascii=False), expected_updated_at),
            fetch_all=False
        )
        if not row:
            raise HTTPException(status_code=409, detail="Report data changed by another user.")
        updated_at = row["updated_at"]
        return {
            "exists": True,
            "data": row["report_data"],
            "updated_at": updated_at.isoformat() if hasattr(updated_at, "isoformat") else str(updated_at)
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not save Development Operations data: {str(e)}")

# -------------------------------------------------------------
# BILLING PERIODS ENDPOINTS
# -------------------------------------------------------------
@app.get("/api/periods")
def get_periods(module: Optional[str] = None):
    try:
        if module and module != "all":
            return db.execute_query(
                "SELECT id, period_code, period_label, start_date, end_date, operating_days, is_closed, module, COALESCE(branch, 'all') AS branch "
                "FROM billing_periods WHERE module = %s ORDER BY start_date",
                (module,)
            )
        return db.execute_query(
            "SELECT id, period_code, period_label, start_date, end_date, operating_days, is_closed, module, COALESCE(branch, 'all') AS branch "
            "FROM billing_periods ORDER BY start_date"
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/master/periods")
def get_master_periods(module: Optional[str] = None):
    return get_periods(module)

@app.post("/api/periods")
def create_period(req: PeriodCreate):
    try:
        import re
        import calendar

        label = req.period_label.strip()
        mod = (req.module or "food").strip().lower()

        months = {
            'jan': '01', 'feb': '02', 'mar': '03', 'apr': '04',
            'may': '05', 'jun': '06', 'jul': '07', 'aug': '08',
            'sep': '09', 'sept': '09', 'oct': '10', 'nov': '11', 'dec': '12'
        }
        derived_code = (req.period_code or "").strip()
        if not derived_code:
            match = re.search(r'([A-Za-z]+)[\'\s_-]*(\d{2,4})', label)
            if match:
                m_str = match.group(1).lower()[:3]
                m_num = months.get(m_str, '01')
                y_str = match.group(2)
                if len(y_str) == 2:
                    y_str = '20' + y_str
                derived_code = f"{y_str}-{m_num}"
            else:
                existing = db.execute_query("SELECT COUNT(*) as cnt FROM billing_periods WHERE module = %s", (mod,), fetch_all=False)
                cnt = (existing['cnt'] if existing else 0) + 1
                derived_code = f"2026-{cnt:02d}"

        # Calculate start_date, end_date, operating_days
        parts = derived_code.split('-')
        year = int(parts[0]) if len(parts) > 0 and parts[0].isdigit() else 2026
        month = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 1
        _, last_day = calendar.monthrange(year, month)

        start_date = req.start_date or f"{year:04d}-{month:02d}-01"
        end_date = req.end_date or f"{year:04d}-{month:02d}-{last_day:02d}"
        operating_days = req.operating_days if req.operating_days is not None else last_day

        insert_sql = """
        INSERT INTO billing_periods (fiscal_year_id, period_code, period_label, start_date, end_date, operating_days, is_closed, module, branch)
        VALUES (1, %s, %s, %s, %s, %s, false, %s, %s)
        RETURNING id, period_code, period_label, module, branch;
        """
        new_period = db.execute_query(
            insert_sql,
            (derived_code, label, start_date, end_date, operating_days, mod, req.branch or 'all'),
            fetch_all=False
        )

        if req.clone_from_period_id:
            clone_sql = """
            INSERT INTO monthly_expense_entries (module, period_id, cost_head_id, vendor_id, amount, remarks, status, branch)
            SELECT %s, %s, cost_head_id, vendor_id, amount, 'Cloned from baseline', 'draft', COALESCE(branch, 'Common')
            FROM monthly_expense_entries
            WHERE period_id = %s
            ON CONFLICT (module, period_id, cost_head_id, branch) DO NOTHING;
            """
            db.execute_commit(clone_sql, (mod, new_period["id"], req.clone_from_period_id))

            if mod == "hostel":
                db.execute_commit("""
                INSERT INTO hostel_census_entries (
                    period_id, bed_capacity_boys, bed_capacity_girls, bed_capacity_total,
                    students_boys, students_girls, students_total, staff_boys, staff_girls, staff_total,
                    total_occupied, vacant_total, vacant_college, occupied_pct, vacant_pct, new_admissions, students_vacated,
                    tickets_received, tickets_closed, tickets_open, tat_hours, quality_issues_received,
                    quality_issues_closed, quality_issues_open, incidents_count, power_units, power_cost,
                    water_purchase_cost, normal_water_litres, normal_water_cost, drinking_water_litres,
                    drinking_water_cost, sq_feet, approved_budget, cumulative_budget_spent
                )
                SELECT %s, bed_capacity_boys, bed_capacity_girls, bed_capacity_total,
                    students_boys, students_girls, students_total, staff_boys, staff_girls, staff_total,
                    total_occupied, vacant_total, vacant_college, occupied_pct, vacant_pct, new_admissions, students_vacated,
                    tickets_received, tickets_closed, tickets_open, tat_hours, quality_issues_received,
                    quality_issues_closed, quality_issues_open, incidents_count, power_units, power_cost,
                    water_purchase_cost, normal_water_litres, normal_water_cost, drinking_water_litres,
                    drinking_water_cost, sq_feet, approved_budget, cumulative_budget_spent
                FROM hostel_census_entries WHERE period_id = %s
                ON CONFLICT (period_id) DO NOTHING;
                """, (new_period["id"], req.clone_from_period_id))
            elif mod == "transport":
                db.execute_commit("""
                INSERT INTO transport_census_entries (
                    period_id, branch, vehicles_count, passengers_count, students_count, staff_count,
                    approved_kms, actual_kms, additional_kms, diesel_litres, fuel_expenses,
                    fc_cost, statutory_cost, repair_maintenance_cost, employee_cost, other_cost, total_expenses,
                    fee_demand, fee_collected, fee_unpaid, approved_budget, cumulative_budget_spent, balance,
                    service_tickets_raised, service_tickets_closed, service_tickets_open,
                    quality_issues_received, quality_issues_closed, quality_issues_open,
                    statutory_compliance, incidents_count, custom_metrics
                )
                SELECT %s, COALESCE(branch, 'Common'), vehicles_count, passengers_count, students_count, staff_count,
                    approved_kms, actual_kms, additional_kms, diesel_litres, fuel_expenses,
                    fc_cost, statutory_cost, repair_maintenance_cost, employee_cost, other_cost, total_expenses,
                    fee_demand, fee_collected, fee_unpaid, approved_budget, cumulative_budget_spent, balance,
                    service_tickets_raised, service_tickets_closed, service_tickets_open,
                    quality_issues_received, quality_issues_closed, quality_issues_open,
                    statutory_compliance, incidents_count, custom_metrics
                FROM transport_census_entries WHERE period_id = %s
                ON CONFLICT (period_id, branch) DO NOTHING;
                """, (new_period["id"], req.clone_from_period_id))

                conn = db.get_db_connection()
                try:
                    with conn.cursor() as cur:
                        for b_name in ["Common", "RPS", "KPM", "University"]:
                            _clone_transport_vehicles_to_period(cur, req.clone_from_period_id, new_period["id"], b_name)
                    conn.commit()
                finally:
                    db.release_db_connection(conn)
            elif mod == "audit":
                conn = db.get_db_connection()
                try:
                    with conn.cursor() as cur:
                        _seed_audit_period_from_master(cur, new_period["id"])
                    conn.commit()
                finally:
                    db.release_db_connection(conn)
            elif mod == "purchase":
                conn = db.get_db_connection()
                try:
                    with conn.cursor() as cur:
                        _seed_purchase_period_from_last_month(cur, new_period["id"], req.clone_from_period_id, team="A")
                        _seed_purchase_summary2_from_last_month(cur, new_period["id"], req.clone_from_period_id, team="A")
                        _seed_purchase_period_from_last_month(cur, new_period["id"], req.clone_from_period_id, team="B")
                        _seed_purchase_summary2_from_last_month(cur, new_period["id"], req.clone_from_period_id, team="B")
                    conn.commit()
                finally:
                    db.release_db_connection(conn)
            elif mod == "asset_audit":
                conn = db.get_db_connection()
                try:
                    with conn.cursor() as cur:
                        _ensure_asset_audit_tables(cur)
                        cur.execute(
                            """
                            INSERT INTO asset_audit_entries (
                                period_id, section_key, row_order, s_no, label_primary, label_secondary,
                                row_kind, count_value, details_text, updated_by
                            )
                            SELECT %s, section_key, row_order, s_no, label_primary, label_secondary,
                                   row_kind, count_value, details_text, 'cloned_month'
                            FROM asset_audit_entries
                            WHERE period_id = %s
                            ORDER BY section_key, row_order ASC, id ASC;
                            """,
                            (new_period["id"], req.clone_from_period_id),
                        )
                    conn.commit()
                finally:
                    db.release_db_connection(conn)
        elif mod == "audit":
            conn = db.get_db_connection()
            try:
                with conn.cursor() as cur:
                    _seed_audit_period_from_master(cur, new_period["id"])
                conn.commit()
            finally:
                db.release_db_connection(conn)
        elif mod == "purchase":
            # New un-cloned Purchase billing periods start clean without auto-copying prior month numbers.
            pass
        elif mod == "cctv":
            conn = db.get_db_connection()
            try:
                with conn.cursor() as cur:
                    _seed_cctv_camera_locations(cur, new_period["id"])
                conn.commit()
            finally:
                db.release_db_connection(conn)
        elif mod == "transport":
            # Distinct baseline initialization: if req.branch is specified (e.g. 'KPM'), ONLY initialize for that branch!
            target_branch = req.branch if (req.branch and req.branch != "all") else None
            branches_to_seed = [target_branch] if target_branch else ["Common", "RPS", "KPM", "University"]

            DISTINCT_TRANSPORT_BRANCH_DEFAULTS = {
                "RPS": {
                    "vehicles": "19", "passengers": 482, "students": 447, "staff": 35,
                    "approved_kms": 33046.0, "actual_kms": 0.0, "additional_kms": 0.0,
                    "diesel_litres": 0.0, "fuel_expense": 0.0,
                    "repair_maint": 0.0, "employee_cost": 0.0, "other_ops": 0.0,
                    "statutory_fc": 0.0, "insurance": 0.0,
                    "budget_approved": 8500000.0, "budget_spent": 0.0,
                    "fee_demand": 4200000.0, "fee_collected": 0.0,
                    "tickets_raised": 0, "tickets_closed": 0, "incidents": 0
                },
                "KPM": {
                    "vehicles": "5", "passengers": 270, "students": 250, "staff": 20,
                    "approved_kms": 6006.0, "actual_kms": 0.0, "additional_kms": 0.0,
                    "diesel_litres": 0.0, "fuel_expense": 0.0,
                    "repair_maint": 0.0, "employee_cost": 0.0, "other_ops": 0.0,
                    "statutory_fc": 0.0, "insurance": 0.0,
                    "budget_approved": 6200000.0, "budget_spent": 0.0,
                    "fee_demand": 2100000.0, "fee_collected": 0.0,
                    "tickets_raised": 0, "tickets_closed": 0, "incidents": 0
                },
                "Common": {
                    "vehicles": "18", "passengers": 120, "students": 0, "staff": 120,
                    "approved_kms": 8500.0, "actual_kms": 0.0, "additional_kms": 0.0,
                    "diesel_litres": 0.0, "fuel_expense": 0.0,
                    "repair_maint": 0.0, "employee_cost": 0.0, "other_ops": 0.0,
                    "statutory_fc": 0.0, "insurance": 0.0,
                    "budget_approved": 3800000.0, "budget_spent": 0.0,
                    "fee_demand": 0.0, "fee_collected": 0.0,
                    "tickets_raised": 0, "tickets_closed": 0, "incidents": 0
                },
                "University": {
                    "vehicles": "16", "passengers": 1230, "students": 1150, "staff": 80,
                    "approved_kms": 55097.0, "actual_kms": 0.0, "additional_kms": 0.0,
                    "diesel_litres": 0.0, "fuel_expense": 0.0,
                    "repair_maint": 0.0, "employee_cost": 0.0, "other_ops": 0.0,
                    "statutory_fc": 0.0, "insurance": 0.0,
                    "budget_approved": 14000000.0, "budget_spent": 0.0,
                    "fee_demand": 9500000.0, "fee_collected": 0.0,
                    "tickets_raised": 0, "tickets_closed": 0, "incidents": 0
                }
            }
            for b_name in branches_to_seed:
                b_data = DISTINCT_TRANSPORT_BRANCH_DEFAULTS.get(b_name)
                if not b_data:
                    continue
                db.execute_commit("""
                INSERT INTO transport_census_entries (
                    period_id, branch, vehicles_count, passengers_count, students_count, staff_count,
                    approved_kms, actual_kms, additional_kms, diesel_litres, fuel_expenses,
                    fc_cost, statutory_cost, repair_maintenance_cost, employee_cost, other_cost, total_expenses,
                    fee_demand, fee_collected, fee_unpaid, approved_budget, cumulative_budget_spent, balance,
                    service_tickets_raised, service_tickets_closed, service_tickets_open,
                    statutory_compliance, incidents_count, remarks
                ) VALUES (
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    1, %s, %s
                )
                ON CONFLICT (period_id, branch) DO NOTHING;
                """, (
                    new_period["id"], b_name, b_data["vehicles"], b_data["passengers"], b_data["students"], b_data["staff"],
                    b_data["approved_kms"], b_data["actual_kms"], b_data["additional_kms"], b_data["diesel_litres"], b_data["fuel_expense"],
                    b_data["statutory_fc"], b_data["insurance"], b_data["repair_maint"], b_data["employee_cost"], b_data["other_ops"], 0.0,
                    b_data["fee_demand"], b_data["fee_collected"], b_data["fee_demand"] - b_data["fee_collected"],
                    b_data["budget_approved"], b_data["budget_spent"], b_data["budget_approved"] - b_data["budget_spent"],
                    b_data["tickets_raised"], b_data["tickets_closed"], 0,
                    b_data["incidents"], f"{b_name} fleet metrics"
                ))

            # Clone each fleet's full vehicle roster (including any newly added buses) from its latest existing period
            conn = db.get_db_connection()
            try:
                with conn.cursor() as cur:
                    for b_name in branches_to_seed:
                        cur.execute(
                            """
                            SELECT bp.id
                            FROM billing_periods bp
                            WHERE bp.module = 'transport'
                              AND bp.id != %s
                              AND (bp.branch = 'all' OR bp.branch IS NULL OR LOWER(bp.branch) = LOWER(%s))
                              AND EXISTS (
                                  SELECT 1 FROM transport_vehicle_entries tve
                                  WHERE tve.period_id = bp.id AND LOWER(tve.branch) = LOWER(%s)
                              )
                            ORDER BY bp.start_date DESC, bp.id DESC
                            LIMIT 1;
                            """,
                            (new_period["id"], b_name, b_name),
                        )
                        src = cur.fetchone()
                        if not src:
                            cur.execute(
                                """
                                SELECT bp.id
                                FROM billing_periods bp
                                WHERE bp.module = 'transport'
                                  AND bp.id != %s
                                  AND EXISTS (
                                      SELECT 1 FROM transport_vehicle_entries tve
                                      WHERE tve.period_id = bp.id AND LOWER(tve.branch) = LOWER(%s)
                                  )
                                ORDER BY bp.start_date DESC, bp.id DESC
                                LIMIT 1;
                                """,
                                (new_period["id"], b_name),
                            )
                            src = cur.fetchone()
                        if src:
                            _clone_transport_vehicles_to_period(cur, src[0], new_period["id"], b_name)
                conn.commit()
            finally:
                db.release_db_connection(conn)

            # Initialize monthly expense entries for target branches
            for b_name in branches_to_seed:
                db.execute_commit("""
                    INSERT INTO monthly_expense_entries (module, period_id, cost_head_id, amount, remarks, status, branch)
                    SELECT 'transport', %s, ch.id, 0.0, '', 'draft', %s
                    FROM cost_heads ch
                    JOIN expense_categories ec ON ch.category_id = ec.id
                    WHERE ec.module = 'transport'
                    ON CONFLICT (module, period_id, cost_head_id, branch) DO NOTHING;
                """, (new_period["id"], b_name))

        return {"status": "success", "period": new_period, "branch": req.branch or "all"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/periods/batch-delete")
def batch_delete_periods(req: Dict[str, Any]):
    """
    Batch delete multiple selected billing periods in a single transaction.
    """
    period_ids = req.get("period_ids") or req.get("ids") or []
    if not period_ids:
        raise HTTPException(status_code=400, detail="No billing period IDs provided for deletion")

    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                p_tuple = tuple(int(x) for x in period_ids)
                cur.execute("DELETE FROM monthly_expense_entries WHERE period_id IN %s", (p_tuple,))
                cur.execute("DELETE FROM dining_census_entries WHERE period_id IN %s", (p_tuple,))
                cur.execute("DELETE FROM utility_meter_logs WHERE period_id IN %s", (p_tuple,))
                cur.execute("DELETE FROM hostel_census_entries WHERE period_id IN %s", (p_tuple,))
                cur.execute("DELETE FROM transport_census_entries WHERE period_id IN %s", (p_tuple,))
                cur.execute("DELETE FROM billing_periods WHERE id IN %s RETURNING id, period_label", (p_tuple,))
                deleted_rows = cur.fetchall()
                conn.commit()
                deleted_labels = [r[1] for r in deleted_rows]
                return {
                    "status": "success",
                    "message": f"Successfully deleted {len(deleted_labels)} billing cycle(s): {', '.join(deleted_labels)}",
                    "deleted_count": len(deleted_labels),
                    "deleted_ids": [r[0] for r in deleted_rows]
                }
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/hostel/budget-tracking")
def update_hostel_budget_tracking(req: Dict[str, Any]):
    """
    Updates or inserts budget heads and actual monthly expenses for all billing cycle months.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS hostel_budget_tracking (
                        id SERIAL PRIMARY KEY,
                        s_no INT NOT NULL,
                        budget_head VARCHAR(100) UNIQUE NOT NULL,
                        sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
                        month_limit NUMERIC(14,2) DEFAULT 0.0,
                        sep_25_actual NUMERIC(14,2) DEFAULT 0.0,
                        oct_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        nov_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        dec_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        jan_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        feb_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        mar_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        apr_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        may_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        jun_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        jul_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        aug_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        sep_27_actual NUMERIC(14,2) DEFAULT 0.0,
                        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                items = req.get("items") if isinstance(req, dict) and "items" in req else ([req] if isinstance(req, dict) else req)
                month_cols = [
                    "sep_25_actual", "oct_26_actual", "nov_26_actual", "dec_26_actual",
                    "jan_27_actual", "feb_27_actual", "mar_27_actual", "apr_27_actual",
                    "may_27_actual", "jun_27_actual", "jul_27_actual", "aug_27_actual",
                    "sep_27_actual"
                ]
                for item in items:
                    b_head = item.get("budget_head")
                    if not b_head:
                        continue
                    
                    cols = ["s_no", "budget_head", "sanctioned_amount", "month_limit"] + month_cols
                    vals = [
                        item.get("s_no", 1), b_head, item.get("sanctioned_amount") or 0.0, item.get("month_limit") or 0.0
                    ] + [item.get(col) for col in month_cols]
                    
                    placeholders = ", ".join(["%s"] * len(cols))
                    col_names = ", ".join(cols)
                    
                    update_set = [
                        "sanctioned_amount = CASE WHEN EXCLUDED.sanctioned_amount IS NOT NULL AND EXCLUDED.sanctioned_amount >= 0 THEN EXCLUDED.sanctioned_amount ELSE hostel_budget_tracking.sanctioned_amount END",
                        "month_limit = CASE WHEN EXCLUDED.month_limit IS NOT NULL AND EXCLUDED.month_limit >= 0 THEN EXCLUDED.month_limit ELSE hostel_budget_tracking.month_limit END"
                    ]
                    for col in month_cols:
                        update_set.append(f"{col} = CASE WHEN EXCLUDED.{col} IS NOT NULL THEN EXCLUDED.{col} ELSE hostel_budget_tracking.{col} END")
                    
                    update_clause = ", ".join(update_set)
                    
                    cur.execute(f"""
                        INSERT INTO hostel_budget_tracking ({col_names})
                        VALUES ({placeholders})
                        ON CONFLICT (budget_head) DO UPDATE SET
                            {update_clause};
                    """, tuple(vals))

                # Synchronize period 30 (Oct) actual spend and balance in hostel_census_entries
                try:
                    cur.execute("SELECT SUM(oct_26_actual) FROM hostel_budget_tracking")
                    tot_oct_sum = float(cur.fetchone()[0] or 0.0)
                    if tot_oct_sum > 0.0:
                        cur.execute("""
                            UPDATE hostel_census_entries 
                            SET expenses_occurred = %s,
                                cumulative_budget_spent = %s,
                                balance = COALESCE(approved_budget, 142010789.0) - %s
                            WHERE period_id IN (30, 246)
                        """, (tot_oct_sum, tot_oct_sum, tot_oct_sum))
                except Exception as sync_err:
                    print(f"[Hostel Census Sync Notice] {sync_err}")

                conn.commit()
                return {"status": "success", "message": "Hostel budget tracking updated successfully"}
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/food/budget-tracking")
def get_food_budget_tracking():
    """
    Returns the official 8-head Food Budget Tracking Summary directly from PostgreSQL.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS food_budget_tracking (
                        id SERIAL PRIMARY KEY,
                        s_no INT NOT NULL,
                        budget_head VARCHAR(120) UNIQUE NOT NULL,
                        sanctioned_amount NUMERIC(14,2) DEFAULT 0.0,
                        month_limit NUMERIC(14,2) DEFAULT 0.0,
                        jun_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        jul_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        aug_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        sep_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        oct_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        nov_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        dec_26_actual NUMERIC(14,2) DEFAULT 0.0,
                        monthly_actuals JSONB DEFAULT '{}',
                        created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
                    );
                """)
                cur.execute("SELECT * FROM food_budget_tracking ORDER BY s_no ASC")
                rows = cur.fetchall()
                desc = [d[0] for d in cur.description]
                items = []
                for r in rows:
                    row_dict = dict(zip(desc, r))
                    conv = {}
                    for k, v in row_dict.items():
                        if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool):
                            conv[k] = float(v)
                        else:
                            conv[k] = v
                    items.append(conv)

                months = ["jun_26_actual", "jul_26_actual", "aug_26_actual", "sep_26_actual", "oct_26_actual", "nov_26_actual", "dec_26_actual"]
                monthly_totals = {m: sum(float(r.get(m) or 0) for r in items) for m in months}

                return {
                    "status": "success",
                    "items": items,
                    "total_sanctioned": sum(float(r.get("sanctioned_amount") or 0) for r in items),
                    "total_month_limit": sum(float(r.get("month_limit") or 0) for r in items),
                    "monthly_totals": monthly_totals
                }
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/food/budget-tracking")
def update_food_budget_tracking(req: Dict[str, Any]):
    """
    Updates or inserts budget heads and monthly targets/actuals for Food.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                items = req.get("items") if isinstance(req, dict) and "items" in req else ([req] if isinstance(req, dict) else req)
                month_cols = ["jun_26_actual", "jul_26_actual", "aug_26_actual", "sep_26_actual", "oct_26_actual", "nov_26_actual", "dec_26_actual"]
                for item in items:
                    b_head = item.get("budget_head")
                    if not b_head:
                        continue
                    cols = ["s_no", "budget_head", "sanctioned_amount", "month_limit"] + month_cols
                    vals = [
                        item.get("s_no", 1), b_head, float(item.get("sanctioned_amount") or 0.0), float(item.get("month_limit") or 0.0)
                    ] + [float(item.get(c) or 0.0) for c in month_cols]

                    if "monthly_actuals" in item and item["monthly_actuals"] is not None:
                        cols.append("monthly_actuals")
                        vals.append(json.dumps(item["monthly_actuals"]) if isinstance(item["monthly_actuals"], dict) else str(item["monthly_actuals"]))

                    placeholders = ", ".join(["%s"] * len(cols))
                    col_names = ", ".join(cols)
                    
                    update_set = [
                        "s_no = EXCLUDED.s_no",
                        "sanctioned_amount = EXCLUDED.sanctioned_amount",
                        "month_limit = EXCLUDED.month_limit",
                        "updated_at = CURRENT_TIMESTAMP"
                    ]
                    for col in month_cols:
                        update_set.append(f"{col} = EXCLUDED.{col}")
                    if "monthly_actuals" in cols:
                        update_set.append("monthly_actuals = EXCLUDED.monthly_actuals")

                    cur.execute(f"""
                        INSERT INTO food_budget_tracking ({col_names})
                        VALUES ({placeholders})
                        ON CONFLICT (budget_head) DO UPDATE SET
                            {', '.join(update_set)};
                    """, tuple(vals))

                conn.commit()
                return {"status": "success", "message": "Food budget tracking updated successfully"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/food/power-water")
def get_food_power_water():
    """
    Returns Power & Water consumption entries for Food/Kitchen keyed by period_id.
    """
    try:
        rows = db.execute_query(
            """
            SELECT fpw.*, bp.period_label, bp.period_code, bp.operating_days, bp.is_closed
            FROM food_power_water_entries fpw
            JOIN billing_periods bp ON bp.id = fpw.period_id
            ORDER BY bp.period_code ASC;
            """
        )
        entries = {}
        for r in rows:
            pid = str(r["period_id"])
            entries[pid] = {
                "period_id": r["period_id"],
                "power_units": float(r["power_units"] or 0.0),
                "power_cost": float(r["power_cost"] or 0.0),
                "students_staff_count": float(r["students_staff_count"] or 0.0),
                "normal_water_litres": float(r["normal_water_litres"] or 0.0),
                "normal_water_cost": float(r["normal_water_cost"] or 0.0),
                "students_count": float(r["students_count"] or 0.0),
                "drinking_water_litres": float(r["drinking_water_litres"] or 0.0),
                "drinking_water_cost": float(r["drinking_water_cost"] or 0.0),
                "remarks": str(r.get("remarks") or ""),
            }
        return {"status": "success", "entries": entries}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/food/power-water")
def save_food_power_water(req: Dict[str, Any]):
    """
    Saves Power & Water consumption entries for a single Food billing period.
    Enforces billing_periods.is_closed lock check.
    """
    try:
        period_id = req.get("period_id")
        if not period_id:
            raise HTTPException(status_code=400, detail="period_id is required")

        p_rows = db.execute_query(
            "SELECT id, period_label, is_closed FROM billing_periods WHERE id = %s;",
            (int(period_id),)
        )
        if not p_rows:
            raise HTTPException(status_code=404, detail="Billing period not found")
        if p_rows[0]["is_closed"]:
            raise HTTPException(
                status_code=403,
                detail=f"{p_rows[0]['period_label']} is locked. Unlock the month first to edit Power & Water."
            )

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO food_power_water_entries (
                        period_id, power_units, power_cost, students_staff_count,
                        normal_water_litres, normal_water_cost, students_count,
                        drinking_water_litres, drinking_water_cost, remarks, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (period_id) DO UPDATE SET
                        power_units = EXCLUDED.power_units,
                        power_cost = EXCLUDED.power_cost,
                        students_staff_count = EXCLUDED.students_staff_count,
                        normal_water_litres = EXCLUDED.normal_water_litres,
                        normal_water_cost = EXCLUDED.normal_water_cost,
                        students_count = EXCLUDED.students_count,
                        drinking_water_litres = EXCLUDED.drinking_water_litres,
                        drinking_water_cost = EXCLUDED.drinking_water_cost,
                        remarks = EXCLUDED.remarks,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (
                        int(period_id),
                        float(req.get("power_units") or 0.0),
                        float(req.get("power_cost") or 0.0),
                        float(req.get("students_staff_count") or 0.0),
                        float(req.get("normal_water_litres") or 0.0),
                        float(req.get("normal_water_cost") or 0.0),
                        float(req.get("students_count") or 0.0),
                        float(req.get("drinking_water_litres") or 0.0),
                        float(req.get("drinking_water_cost") or 0.0),
                        str(req.get("remarks") or "").strip(),
                    ),
                )
                conn.commit()
                return {
                    "status": "success",
                    "message": f"Saved Power & Water for {p_rows[0]['period_label']} successfully"
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/food/budget-tracking/sync")
def sync_food_budget_tracking():
    """
    Recalculates and synchronizes actual food expense entries directly into the 8 food budget heads.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    SELECT ch.id, ch.name, ec.name as category_name
                    FROM cost_heads ch
                    JOIN expense_categories ec ON ch.category_id = ec.id
                    WHERE ec.module = 'food';
                """)
                cost_heads_map = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

                cur.execute("""
                    SELECT m.cost_head_id, m.period_id, p.period_code, p.period_label, m.amount
                    FROM monthly_expense_entries m
                    JOIN billing_periods p ON m.period_id = p.id
                    JOIN cost_heads ch ON m.cost_head_id = ch.id
                    JOIN expense_categories ec ON ch.category_id = ec.id
                    WHERE ec.module = 'food';
                """)
                entries = cur.fetchall()

                budget_head_sums = {
                    "Food Material": {},
                    "Food Team Salary": {},
                    "Contract Labour Expenses": {},
                    "Catering Vendor Expenses": {},
                    "FC Maintenance/Power/Water/Vehicle": {},
                    "Event/Additional Food": {},
                    "Food Festival": {},
                    "Staff Welfare": {}
                }

                for ch_id, pid, pcode, plabel, amt in entries:
                    if ch_id not in cost_heads_map:
                        continue
                    ch_name, cat_name = cost_heads_map[ch_id]
                    ch_lower = ch_name.lower()
                    cat_lower = cat_name.lower()
                    amount = float(amt or 0.0)

                    target_head = None
                    if "material" in cat_lower or "material" in ch_lower or "gas" in ch_lower:
                        target_head = "Food Material"
                    elif "salary" in ch_lower:
                        target_head = "Food Team Salary"
                    elif "housekeeping" in ch_lower or "adithya" in ch_lower or "contract" in ch_lower:
                        target_head = "Contract Labour Expenses"
                    elif "catering" in ch_lower or "vendor" in ch_lower:
                        target_head = "Catering Vendor Expenses"
                    elif "maintenance" in cat_lower or "power" in cat_lower or "vehicle" in ch_lower or "water" in ch_lower or "food court" in ch_lower:
                        target_head = "FC Maintenance/Power/Water/Vehicle"
                    elif "festival" in cat_lower or "festival" in ch_lower:
                        target_head = "Food Festival"
                    elif "event" in cat_lower or "event" in ch_lower:
                        target_head = "Event/Additional Food"
                    elif "welfare" in cat_lower or "welfare" in ch_lower:
                        target_head = "Staff Welfare"
                    else:
                        target_head = "Food Material"

                    if target_head:
                        budget_head_sums[target_head][str(pid)] = budget_head_sums[target_head].get(str(pid), 0.0) + amount

                cur.execute("""
                    SELECT id, period_code
                    FROM billing_periods
                    WHERE module = 'food';
                """)
                food_code_to_pid = {str(pcode or '').strip(): str(pid) for pid, pcode in cur.fetchall() if pcode}

                for b_head, period_dict in budget_head_sums.items():
                    jun_val = period_dict.get(food_code_to_pid.get('2026-06', '12'), period_dict.get('12', 0.0))
                    jul_val = period_dict.get(food_code_to_pid.get('2026-07', '14'), period_dict.get('14', 0.0))
                    aug_val = period_dict.get(food_code_to_pid.get('2026-08', '18'), period_dict.get('18', 0.0))
                    sep_val = period_dict.get(food_code_to_pid.get('2026-09', '19'), period_dict.get('19', 0.0))
                    oct_val = period_dict.get(food_code_to_pid.get('2026-10', '311'), period_dict.get('311', 0.0))
                    nov_val = period_dict.get(food_code_to_pid.get('2026-11', ''), 0.0)
                    dec_val = period_dict.get(food_code_to_pid.get('2026-12', ''), 0.0)
                    cur.execute("""
                        UPDATE food_budget_tracking
                        SET jun_26_actual = %s,
                            jul_26_actual = %s,
                            aug_26_actual = %s,
                            sep_26_actual = %s,
                            oct_26_actual = %s,
                            nov_26_actual = %s,
                            dec_26_actual = %s,
                            monthly_actuals = %s,
                            updated_at = CURRENT_TIMESTAMP
                        WHERE budget_head = %s;
                    """, (jun_val, jul_val, aug_val, sep_val, oct_val, nov_val, dec_val, json.dumps(period_dict), b_head))

                conn.commit()
                return {"status": "success", "message": "Food budget tracking synced successfully from monthly ledger"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/periods/{period_id}")
def update_period(period_id: int, req: PeriodUpdate):
    """
    Update a billing period's label, code, or lock status.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                label = req.period_label.strip()
                if req.period_code:
                    code = req.period_code.strip()
                    if req.is_closed is not None:
                        cur.execute("UPDATE billing_periods SET period_label = %s, period_code = %s, is_closed = %s WHERE id = %s", (label, code, req.is_closed, period_id))
                    else:
                        cur.execute("UPDATE billing_periods SET period_label = %s, period_code = %s WHERE id = %s", (label, code, period_id))
                else:
                    if req.is_closed is not None:
                        cur.execute("UPDATE billing_periods SET period_label = %s, is_closed = %s WHERE id = %s", (label, req.is_closed, period_id))
                    else:
                        cur.execute("UPDATE billing_periods SET period_label = %s WHERE id = %s", (label, period_id))
                conn.commit()
                return {"status": "success", "message": f"Period #{period_id} updated successfully"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/periods/{period_id}")
def delete_period(period_id: int):
    """
    Delete a billing period and its dependent expense/census entries.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                # Delete dependent entries across all modules
                cur.execute("DELETE FROM monthly_expense_entries WHERE period_id = %s", (period_id,))
                cur.execute("DELETE FROM dining_census_entries WHERE period_id = %s", (period_id,))
                cur.execute("DELETE FROM utility_meter_logs WHERE period_id = %s", (period_id,))
                cur.execute("DELETE FROM hostel_census_entries WHERE period_id = %s", (period_id,))
                cur.execute("DELETE FROM transport_census_entries WHERE period_id = %s", (period_id,))
                cur.execute("DELETE FROM billing_periods WHERE id = %s RETURNING period_label", (period_id,))
                row = cur.fetchone()
                if not row:
                    raise HTTPException(status_code=404, detail="Period not found")
                conn.commit()
                return {"status": "success", "message": f"Billing period '{row[0]}' and associated entries deleted successfully"}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))




# -------------------------------------------------------------
# CORE ANALYTICAL REPORTING & DYNAMIC MATRIX
# -------------------------------------------------------------
# EXECUTIVE OVERVIEW API (SCOPED BY MODULE)
# -------------------------------------------------------------
@app.get("/api/overview")
def get_overview(module: str = "food"):
    try:
        mod = (module or "food").lower()
        rows = db.execute_query("""
            SELECT 
                p.period_code,
                p.period_label,
                p.start_date,
                COALESCE(SUM(
                    CASE 
                        WHEN ch.is_active = FALSE OR ec.is_active = FALSE THEN 0
                        WHEN %s = 'food' AND (
                            LOWER(TRIM(ec.name)) IN ('person', 'persons', 'total person', 'total persons')
                            OR LOWER(ec.name) LIKE '%%person%%' 
                            OR LOWER(ec.name) LIKE '%%diners%%' 
                            OR LOWER(ec.name) LIKE '%%census%%'
                            OR LOWER(ec.name) LIKE '%%unit economics%%'
                            OR LOWER(ch.name) LIKE '%%person%%' 
                            OR LOWER(ch.name) LIKE '%%student%%' 
                            OR LOWER(ch.name) LIKE '%%staff count%%'
                            OR LOWER(ch.name) LIKE '%%diners%%'
                            OR LOWER(ch.name) LIKE '%%census%%'
                            OR (LOWER(TRIM(ec.name)) = 'person' AND LOWER(TRIM(ch.name)) = 'others')
                        )
                        THEN 0 
                        ELSE e.amount 
                    END
                ), 0) AS total
            FROM billing_periods p
            LEFT JOIN monthly_expense_entries e ON p.id = e.period_id AND e.module = %s
            LEFT JOIN cost_heads ch ON e.cost_head_id = ch.id
            LEFT JOIN expense_categories ec ON ch.category_id = ec.id
            WHERE p.module = %s
            GROUP BY p.period_code, p.period_label, p.start_date
            ORDER BY p.start_date
        """, (mod, mod, mod))

        grand_total = sum(float(r["total"]) for r in rows)
        avg_monthly = grand_total / len(rows) if rows else 0

        trend = [{
            "period_code": r["period_code"],
            "period_label": r["period_label"],
            "total": float(r["total"])
        } for r in rows]

        return {
            "summary": {
                "grand_total": round(grand_total, 2),
                "monthly_avg": round(avg_monthly, 2)
            },
            "trend": trend
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/matrix")
def get_matrix(module: str = "food", branch: Optional[str] = None):
    """
    Dynamically generates the operational matrix for periods, categories, and active cost heads.
    Supports filtering by module ('food', 'hostel', 'transport', 'all') and branch for transport.
    """
    try:
        if module and module != "all":
            periods = db.execute_query(
                "SELECT id, period_code, period_label, start_date, operating_days, is_closed, module, COALESCE(branch, 'all') AS branch FROM billing_periods WHERE module = %s ORDER BY start_date",
                (module,)
            )
        else:
            periods = db.execute_query(
                "SELECT id, period_code, period_label, start_date, operating_days, is_closed, module, COALESCE(branch, 'all') AS branch FROM billing_periods ORDER BY start_date"
            )
        num_periods = len(periods) or 1

        if module and module != "all":
            categories = db.execute_query(
                "SELECT id, code, name, display_order, module, category_type, formula_expression, formula_definition FROM expense_categories WHERE is_active = true AND module = %s ORDER BY display_order",
                (module,)
            )
            cost_heads = db.execute_query("""
                SELECT ch.id, ch.category_id, ch.name, ch.code, ch.cost_behavior, ch.display_order, ch.default_vendor_id, v.name AS vendor_name
                FROM cost_heads ch
                JOIN expense_categories ec ON ch.category_id = ec.id
                LEFT JOIN vendors v ON ch.default_vendor_id = v.id
                WHERE ch.is_active = true AND ec.module = %s
                ORDER BY ch.display_order
            """, (module,))
        else:
            categories = db.execute_query(
                "SELECT id, code, name, display_order, module, category_type, formula_expression, formula_definition FROM expense_categories WHERE is_active = true ORDER BY display_order"
            )
            cost_heads = db.execute_query("""
                SELECT ch.id, ch.category_id, ch.name, ch.code, ch.cost_behavior, ch.display_order, ch.default_vendor_id, v.name AS vendor_name
                FROM cost_heads ch
                LEFT JOIN vendors v ON ch.default_vendor_id = v.id
                WHERE ch.is_active = true
                ORDER BY ch.display_order
            """)

        TRANSPORT_BRANCHES = ["RPS", "KPM", "Common", "University"]

        entries = []
        try:
            if module and module != "all":
                entries = db.execute_query(
                    "SELECT cost_head_id, period_id, amount, remarks, branch FROM monthly_expense_entries WHERE module = %s",
                    (module,)
                )
            else:
                entries = db.execute_query("SELECT cost_head_id, period_id, amount, remarks, branch FROM monthly_expense_entries")
        except Exception as q_err:
            if "branch" in str(q_err).lower():
                try:
                    ensure_schema_compatibility()
                except Exception:
                    pass
                try:
                    if module and module != "all":
                        entries = db.execute_query(
                            "SELECT cost_head_id, period_id, amount, remarks, branch FROM monthly_expense_entries WHERE module = %s",
                            (module,)
                        )
                    else:
                        entries = db.execute_query("SELECT cost_head_id, period_id, amount, remarks, branch FROM monthly_expense_entries")
                except Exception:
                    if module and module != "all":
                        entries = db.execute_query(
                            "SELECT cost_head_id, period_id, amount, remarks, 'Common' AS branch FROM monthly_expense_entries WHERE module = %s",
                            (module,)
                        )
                    else:
                        entries = db.execute_query("SELECT cost_head_id, period_id, amount, remarks, 'Common' AS branch FROM monthly_expense_entries")
            else:
                raise q_err

        entry_map = {}
        entry_map_by_branch = {b: {} for b in TRANSPORT_BRANCHES}
        matrix_by_branch = {}

        if module == "transport":
            for e in entries:
                ch_id = e["cost_head_id"]
                p_id = e["period_id"]
                amt = float(e["amount"]) if e["amount"] is not None else 0.0
                b = e.get("branch") or "Common"
                entry_map_by_branch.setdefault(b, {})[(ch_id, p_id)] = {
                    "amount": amt,
                    "remarks": e.get("remarks") or ""
                }

            if branch and branch != "all" and branch in entry_map_by_branch:
                entry_map = entry_map_by_branch[branch]
            else:
                # Consolidated: sum of all branches
                for b in TRANSPORT_BRANCHES:
                    for (ch_id, p_id), it_data in entry_map_by_branch.get(b, {}).items():
                        if (ch_id, p_id) not in entry_map:
                            entry_map[(ch_id, p_id)] = {"amount": 0.0, "remarks": ""}
                        entry_map[(ch_id, p_id)]["amount"] += it_data["amount"]

            for b in TRANSPORT_BRANCHES:
                b_map = entry_map_by_branch.get(b, {})
                matrix_by_branch[b] = {
                    "amounts": {
                        f"{ch['id']}_{p['id']}": b_map.get((ch["id"], p["id"]), {}).get("amount", 0.0)
                        for ch in cost_heads for p in periods
                    }
                }
        else:
            for e in entries:
                entry_map[(e["cost_head_id"], e["period_id"])] = {
                    "amount": float(e["amount"]),
                    "remarks": e.get("remarks") or ""
                }

        grand_total_by_period = {p["id"]: 0.0 for p in periods}
        overall_grand_total = 0.0

        def is_excluded_from_grand_total(cat_name: str, item_name: str = "") -> bool:
            if (module or "food").lower() != "food":
                return False
            c = str(cat_name or "").lower().strip()
            i = str(item_name or "").lower().strip()
            s = f"{c} {i}".strip()
            if (
                c == "person"
                or c == "persons"
                or "person" in c
                or "diners" in c
                or "census" in c
                or "unit economics" in c
                or "economics" in c
            ):
                return True
            return (
                "student" in i
                or "staff count" in i
                or "staffs count" in i
                or "cost per person" in i
                or "cost/person" in i
                or "cost / person" in i
                or "per person" in i
                or "per meal" in i
                or "diners" in i
                or "census" in i
                or "headcount" in i
                or "total person" in s
                or "total persons" in s
                or "cost per person" in s
                or "student count" in s
                or "students count" in s
                or "staff count" in s
                or (c in ("person", "persons") and "other" in i)
            )

        categories_data = []

        for cat in categories:
            cat_id = cat["id"]
            cat_name = cat.get("name") or ""
            is_non_expense = is_excluded_from_grand_total(cat_name)
            cat_items = [ch for ch in cost_heads if ch["category_id"] == cat_id]
            if not cat_items:
                continue

            # Sort items by display_order
            cat_items.sort(key=lambda x: x["display_order"])

            cat_subtotal_by_period = {p["id"]: 0.0 for p in periods}
            cat_total = 0.0

            formatted_items = []
            for ch in cat_items:
                ch_id = ch["id"]
                ch_name = ch.get("name") or ""
                is_item_non_expense = is_non_expense or is_excluded_from_grand_total(cat_name, ch_name)
                amounts_dict = {}
                remarks_dict = {}
                row_total = 0.0

                for p in periods:
                    p_id = p["id"]
                    item_data = entry_map.get((ch_id, p_id))
                    val = item_data["amount"] if item_data else None
                    rem = item_data["remarks"] if item_data else ""
                    amounts_dict[str(p_id)] = val
                    remarks_dict[str(p_id)] = rem
                    if val is not None:
                        row_total += val
                        cat_subtotal_by_period[p_id] += val
                        if not is_item_non_expense:
                            grand_total_by_period[p_id] += val

                row_avg = round(row_total / num_periods, 2)
                cat_total += row_total
                if not is_item_non_expense:
                    overall_grand_total += row_total

                formatted_items.append({
                    "cost_head_id": ch_id,
                    "category_id": cat_id,
                    "description": ch["name"],
                    "code": ch["code"],
                    "cost_behavior": ch["cost_behavior"],
                    "default_vendor_name": ch["vendor_name"],
                    "display_order": ch["display_order"],
                    "amounts": amounts_dict,
                    "remarks": remarks_dict,
                    "total": row_total,
                    "avg": row_avg
                })

            cat_avg = round(cat_total / num_periods, 2)

            f_def = cat.get("formula_definition")
            if isinstance(f_def, str):
                try:
                    f_def = json.loads(f_def)
                except Exception:
                    f_def = None

            categories_data.append({
                "category_id": cat_id,
                "category_name": cat["name"],
                "category_code": cat["code"],
                "display_order": cat["display_order"],
                "category_type": cat.get("category_type") or "DIRECT",
                "formula_expression": cat.get("formula_expression"),
                "formula_definition": f_def,
                "items": formatted_items,
                "subtotal": {
                    "amounts": {str(k): round(v, 2) for k, v in cat_subtotal_by_period.items()},
                    "total": round(cat_total, 2),
                    "avg": cat_avg
                }
            })

        # Dynamically evaluate FORMULA categories across all periods using safe formula engine
        period_cat_values = {p["id"]: {} for p in periods}
        for cdata in categories_data:
            cid = cdata["category_id"]
            cname = cdata["category_name"].strip().lower()
            for p in periods:
                pid = p["id"]
                val = cdata["subtotal"]["amounts"].get(str(pid), 0.0)
                period_cat_values[pid][cid] = val
                period_cat_values[pid][cname] = val

        formula_cats = [c for c in categories_data if c.get("category_type") == "FORMULA"]
        # Multi-pass evaluation to safely resolve chained formula dependencies (e.g. C = A + B, D = C * 0.18)
        max_passes = max(1, len(formula_cats))
        for _ in range(max_passes):
            for fcat in formula_cats:
                fdef = fcat.get("formula_definition")
                fc_id = fcat["category_id"]
                fc_name = fcat["category_name"].strip().lower()
                for p in periods:
                    pid = p["id"]
                    val = fe.evaluate_formula(fdef, period_cat_values[pid])
                    val = round(val, 2)
                    fcat["subtotal"]["amounts"][str(pid)] = val
                    period_cat_values[pid][fc_id] = val
                    period_cat_values[pid][fc_name] = val
                    if fcat["items"]:
                        fcat["items"][0]["amounts"][str(pid)] = val

        for fcat in formula_cats:
            fc_total = 0.0
            is_fcat_non_expense = is_excluded_from_grand_total(fcat.get("category_name"))
            for p in periods:
                pid = p["id"]
                val = fcat["subtotal"]["amounts"].get(str(pid), 0.0)
                fc_total += val
                if not is_fcat_non_expense:
                    grand_total_by_period[pid] += val
                    overall_grand_total += val
            fcat["subtotal"]["total"] = round(fc_total, 2)
            fcat["subtotal"]["avg"] = round(fc_total / num_periods, 2)
            if fcat["items"]:
                fcat["items"][0]["total"] = round(fc_total, 2)
                fcat["items"][0]["avg"] = round(fc_total / num_periods, 2)

        grand_total_data = {
            "amounts": {str(k): round(v, 2) for k, v in grand_total_by_period.items()},
            "total": round(overall_grand_total, 2),
            "avg": round(overall_grand_total / num_periods, 2)
        }

        # Dining Census / Headcounts removed for Food module
        census_data = {}

        # Query Food Budget Tracking
        food_budget_tracking_data = []
        if module in ('food', 'all', None):
            try:
                fb_rows = db.execute_query("SELECT * FROM food_budget_tracking ORDER BY s_no ASC")
                for fbr in fb_rows:
                    food_budget_tracking_data.append({
                        k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                        for k, v in fbr.items()
                    })
            except Exception as fbe:
                print(f"[Food Budget Query Notice] {fbe}")

        # Query Hostel Census / Operational Metrics (when module == 'hostel')
        hostel_census_data = {}
        hostel_budget_tracking_data = []
        try:
            h_rows = db.execute_query("SELECT * FROM hostel_census_entries")
            for hr in h_rows:
                h_dict = {
                    k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                    for k, v in hr.items()
                }
                c_metrics = hr.get("custom_metrics") or {}
                if isinstance(c_metrics, str):
                    try:
                        c_metrics = json.loads(c_metrics)
                    except Exception:
                        c_metrics = {}
                if isinstance(c_metrics, dict):
                    for ck, cv in c_metrics.items():
                        if ck not in h_dict:
                            h_dict[ck] = cv

                # Ensure budget, cumulative spent, and remaining balance are always strictly synchronized
                exp_occ = float(h_dict.get("expenses_occurred") or 0.0)
                app_bud = float(h_dict.get("approved_budget") or 185449618.0)
                cum_sp = float(h_dict.get("cumulative_budget_spent") or 0.0)
                if cum_sp < exp_occ and exp_occ > 0.0:
                    cum_sp = exp_occ
                    h_dict["cumulative_budget_spent"] = cum_sp
                h_dict["approved_budget"] = app_bud
                h_dict["balance"] = round(app_bud - cum_sp, 2)

                hostel_census_data[str(hr["period_id"])] = h_dict

            if module in ('hostel', 'all', None):
                try:
                    hb_rows = db.execute_query("SELECT * FROM hostel_budget_tracking ORDER BY s_no ASC")
                    for hbr in hb_rows:
                        hostel_budget_tracking_data.append({
                            k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                            for k, v in hbr.items()
                        })
                    tot_sanctioned_sum = sum(float(r.get("sanctioned_amount") or 0.0) for r in hostel_budget_tracking_data)
                    if tot_sanctioned_sum > 0:
                        for p_str, hc_row in hostel_census_data.items():
                            hc_row["approved_budget"] = tot_sanctioned_sum
                            c_spent = float(hc_row.get("cumulative_budget_spent") or hc_row.get("expenses_occurred") or 0.0)
                            hc_row["balance"] = round(tot_sanctioned_sum - c_spent, 2)
                except Exception as b_err:
                    print(f"[Hostel Budget Query Notice] {b_err}")
        except Exception as he:
            print(f"[Hostel Census Query Notice] {he}")

        # Query Transport Census / Fleet Metrics
        transport_census_data = {}
        transport_census_by_branch = {b: {} for b in TRANSPORT_BRANCHES}
        try:
            veh_extra_rows = db.execute_query(
                """
                SELECT period_id, branch,
                       COALESCE(SUM(parking_fastag), 0) AS sum_park,
                       COALESCE(SUM(cctv_replacement), 0) AS sum_cctv,
                       COALESCE(SUM(emi_cost), 0) AS sum_emi
                FROM transport_vehicle_entries
                GROUP BY period_id, branch;
                """
            )
            veh_extra_map = {
                (str(vr.get("branch") or "Common"), str(vr["period_id"])): {
                    "sum_park": float(vr["sum_park"] or 0),
                    "sum_cctv": float(vr["sum_cctv"] or 0),
                    "sum_emi": float(vr["sum_emi"] or 0),
                }
                for vr in (veh_extra_rows or [])
            }
            t_rows = db.execute_query("SELECT * FROM transport_census_entries")
            for tr in t_rows:
                b = tr.get("branch") or "Common"
                p_str = str(tr["period_id"])
                conv = {
                    k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                    for k, v in tr.items()
                }
                extra = veh_extra_map.get((b, p_str))
                if extra:
                    if not (conv.get("parking_fastag") or 0) and extra["sum_park"] > 0:
                        conv["parking_fastag"] = extra["sum_park"]
                    if not (conv.get("cctv_replacement") or 0) and extra["sum_cctv"] > 0:
                        conv["cctv_replacement"] = extra["sum_cctv"]
                    if not (conv.get("emi_cost") or 0) and extra["sum_emi"] > 0:
                        conv["emi_cost"] = extra["sum_emi"]
                c_metrics = tr.get("custom_metrics") or {}
                if isinstance(c_metrics, str):
                    try:
                        c_metrics = json.loads(c_metrics)
                    except Exception:
                        c_metrics = {}
                if isinstance(c_metrics, dict):
                    for ck, cv in c_metrics.items():
                        if ck not in conv:
                            conv[ck] = cv
                sc_db = int(_clean_num(conv.get("students_count"), 0))
                sc_inc = int(_clean_num(conv.get("students_count_income"), 0))
                sc_fee = int(_clean_num(conv.get("students_count_fee"), 0))
                resolved_sc = sc_inc if sc_inc > 0 else (sc_fee if sc_fee > 0 else sc_db)
                if resolved_sc > 0:
                    if sc_db == 0 or (sc_inc > 0 and sc_db != sc_inc):
                        conv["students_count"] = resolved_sc
                    if "students_count_income" not in conv or sc_inc == 0:
                        conv["students_count_income"] = conv["students_count"]
                    if "students_count_fee" not in conv or sc_fee == 0:
                        conv["students_count_fee"] = conv["students_count"]
                sf_db = int(_clean_num(conv.get("staff_count"), 0))
                sf_inc = int(_clean_num(conv.get("staff_count_income"), 0))
                resolved_sf = sf_inc if sf_inc > 0 else sf_db
                if resolved_sf > 0:
                    if sf_db == 0 or (sf_inc > 0 and sf_db != sf_inc):
                        conv["staff_count"] = resolved_sf
                    if "staff_count_income" not in conv or sf_inc == 0:
                        conv["staff_count_income"] = conv["staff_count"]
                transport_census_by_branch.setdefault(b, {})[p_str] = conv

            if module == "transport" and branch and branch != "all" and branch in transport_census_by_branch:
                transport_census_data = transport_census_by_branch[branch]
            else:
                for p in periods:
                    p_str = str(p["id"])
                    c_veh_list = []
                    tot_passengers = 0
                    tot_students = 0
                    tot_staff = 0
                    tot_approved_kms = 0.0
                    tot_actual_kms = 0.0
                    tot_additional_kms = 0.0
                    tot_diesel_litres = 0.0
                    tot_fuel_expenses = 0.0
                    tot_fc_cost = 0.0
                    tot_statutory_cost = 0.0
                    tot_repair_maintenance_cost = 0.0
                    tot_other_cost = 0.0
                    tot_employee_cost = 0.0
                    tot_parking_fastag = 0.0
                    tot_cctv_replacement = 0.0
                    tot_emi_cost = 0.0
                    tot_cab_billing = 0.0
                    tot_total_expenses = 0.0
                    tot_fee_demand = 0.0
                    tot_fee_collected = 0.0
                    tot_fee_unpaid = 0.0
                    tot_approved_budget = 0.0
                    tot_cumulative_budget_spent = 0.0
                    tot_tickets_raised = 0
                    tot_tickets_closed = 0
                    tot_tickets_open = 0
                    tot_incidents = 0
                    has_data = False

                    for b in TRANSPORT_BRANCHES:
                        b_census = transport_census_by_branch.get(b, {}).get(p_str)
                        if b_census:
                            has_data = True
                            if b_census.get("vehicles_count"):
                                c_veh_list.append(f"{b}: {b_census['vehicles_count']}")
                            tot_passengers += int(b_census.get("passengers_count") or 0)
                            tot_students += int(b_census.get("students_count") or 0)
                            tot_staff += int(b_census.get("staff_count") or 0)
                            tot_approved_kms += float(b_census.get("approved_kms") or 0.0)
                            tot_actual_kms += float(b_census.get("actual_kms") or 0.0)
                            tot_additional_kms += float(b_census.get("additional_kms") or 0.0)
                            tot_diesel_litres += float(b_census.get("diesel_litres") or 0.0)
                            tot_fuel_expenses += float(b_census.get("fuel_expenses") or 0.0)
                            tot_fc_cost += float(b_census.get("fc_cost") or 0.0)
                            tot_statutory_cost += float(b_census.get("statutory_cost") or 0.0)
                            tot_repair_maintenance_cost += float(b_census.get("repair_maintenance_cost") or 0.0)
                            tot_other_cost += float(b_census.get("other_cost") or 0.0)
                            tot_employee_cost += float(b_census.get("employee_cost") or 0.0)
                            tot_parking_fastag += float(b_census.get("parking_fastag") or 0.0)
                            tot_cctv_replacement += float(b_census.get("cctv_replacement") or 0.0)
                            tot_emi_cost += float(b_census.get("emi_cost") or 0.0)
                            tot_cab_billing += float(b_census.get("cab_billing") or 0.0)
                            tot_total_expenses += float(b_census.get("total_expenses") or 0.0)
                            tot_fee_demand += float(b_census.get("fee_demand") or 0.0)
                            tot_fee_collected += float(b_census.get("fee_collected") or 0.0)
                            tot_fee_unpaid += float(b_census.get("fee_unpaid") or 0.0)
                            tot_approved_budget += float(b_census.get("approved_budget") or 0.0)
                            tot_cumulative_budget_spent += float(b_census.get("cumulative_budget_spent") or 0.0)
                            tot_tickets_raised += int(b_census.get("service_tickets_raised") or 0)
                            tot_tickets_closed += int(b_census.get("service_tickets_closed") or 0)
                            tot_tickets_open += int(b_census.get("service_tickets_open") or 0)
                            tot_incidents += int(b_census.get("incidents_count") or 0)

                    if has_data:
                        transport_census_data[p_str] = {
                            "vehicles_count": " / ".join(c_veh_list) if c_veh_list else "0 fleet",
                            "passengers_count": tot_passengers,
                            "students_count": tot_students,
                            "staff_count": tot_staff,
                            "approved_kms": round(tot_approved_kms, 2),
                            "actual_kms": round(tot_actual_kms, 2),
                            "additional_kms": round(tot_additional_kms, 2),
                            "diesel_litres": round(tot_diesel_litres, 2),
                            "fuel_expenses": round(tot_fuel_expenses, 2),
                            "fc_cost": round(tot_fc_cost, 2),
                            "statutory_cost": round(tot_statutory_cost, 2),
                            "repair_maintenance_cost": round(tot_repair_maintenance_cost, 2),
                            "other_cost": round(tot_other_cost, 2),
                            "employee_cost": round(tot_employee_cost, 2),
                            "parking_fastag": round(tot_parking_fastag, 2),
                            "cctv_replacement": round(tot_cctv_replacement, 2),
                            "emi_cost": round(tot_emi_cost, 2),
                            "cab_billing": round(tot_cab_billing, 2),
                            "total_expenses": round(tot_total_expenses, 2),
                            "fee_demand": round(tot_fee_demand, 2),
                            "fee_collected": round(tot_fee_collected, 2),
                            "fee_unpaid": round(tot_fee_unpaid, 2),
                            "approved_budget": round(tot_approved_budget, 2),
                            "cumulative_budget_spent": round(tot_cumulative_budget_spent, 2),
                            "balance": round(tot_approved_budget - tot_cumulative_budget_spent, 2),
                            "service_tickets_raised": tot_tickets_raised,
                            "service_tickets_closed": tot_tickets_closed,
                            "service_tickets_open": tot_tickets_open,
                            "incidents_count": tot_incidents,
                            "statutory_compliance": 1
                        }
                    elif p_str in transport_census_by_branch.get("Common", {}):
                        transport_census_data[p_str] = transport_census_by_branch["Common"][p_str]
        except Exception as te:
            print(f"[Transport Census Query Notice] {te}")

        # Query CCTV Entries & Parameters if module == 'cctv' or 'all'
        cctv_entries_data = {}
        cctv_parameters_data = []
        if module == "cctv":
            try:
                c_rows = db.execute_query("SELECT * FROM cctv_monthly_entries;")
                for cr in c_rows:
                    p_str = str(cr["period_id"])
                    cctv_entries_data[p_str] = {
                        k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                        for k, v in cr.items()
                    }
                p_rows = db.execute_query("""
                    SELECT id, s_no, param_key, param_name, section, section_order,
                           input_type, unit, formula, display_order, is_system, is_active
                    FROM cctv_master_parameters
                    WHERE is_active = TRUE
                    ORDER BY display_order ASC, section_order ASC, id ASC;
                """)
                cctv_parameters_data = [dict(pr) for pr in p_rows]

                # Populate grand_total for CCTV
                cctv_amounts = {}
                tot_cctv = 0.0
                for p in periods:
                    p_id = p["id"]
                    p_str = str(p_id)
                    exp = float(cctv_entries_data.get(p_str, {}).get("total_expenses") or 0.0)
                    cctv_amounts[p_id] = exp
                    cctv_amounts[p_str] = exp
                    tot_cctv += exp
                grand_total_data = {
                    "total": round(tot_cctv, 2),
                    "amounts": cctv_amounts
                }
            except Exception as ce:
                print(f"[CCTV Matrix Query Notice] {ce}")

        # Query Transport Fleet Sanctioned Branch Budgets
        transport_branch_budgets = {}
        if module in ("transport", "all", None):
            try:
                t_budgets_rows = db.execute_query("SELECT * FROM transport_budget_tracking ORDER BY branch, display_order ASC, id ASC;")
                for r in t_budgets_rows:
                    b = r.get("branch")
                    if b not in transport_branch_budgets:
                        transport_branch_budgets[b] = {
                            "branch": b,
                            "sanctioned": 0.0,
                            "lineItems": []
                        }
                    item = {
                        "id": r.get("id"),
                        "param": r.get("param_name"),
                        "amount": float(r.get("sanctioned_amount") or 0.0),
                        "order": r.get("display_order"),
                        "color": r.get("color"),
                        "bg": r.get("bg"),
                        "isTotal": bool(r.get("is_total")),
                        "isBlank": bool(r.get("is_blank"))
                    }
                    transport_branch_budgets[b]["lineItems"].append(item)
                    if item["isTotal"]:
                        transport_branch_budgets[b]["sanctioned"] = item["amount"]
                    elif "emi" in str(item["param"] or "").lower():
                        transport_branch_budgets[b]["emiSanctioned"] = transport_branch_budgets[b].get("emiSanctioned", 0.0) + item["amount"]
                for b_key, b_obj in transport_branch_budgets.items():
                    b_obj["lineItems"].sort(key=lambda it: (_transport_budget_canonical_rank(b_key, it.get("param"), it.get("isTotal")), int(it.get("order") or 999), int(it.get("id") or 0)))
            except Exception as tbe:
                print(f"[Transport Budget Matrix Query Notice] {tbe}")

        return {
            "periods": periods,
            "categories": categories_data,
            "grand_total": grand_total_data,
            "census": census_data,
            "hostel_census": hostel_census_data,
            "hostel_budget_tracking": hostel_budget_tracking_data if (module in ('hostel', 'all', None) or hostel_budget_tracking_data) else None,
            "food_budget_tracking": food_budget_tracking_data if (module in ('food', 'all', None) or food_budget_tracking_data) else None,
            "transport_census": transport_census_data,
            "transport_census_by_branch": transport_census_by_branch if module == "transport" else None,
            "transport_branch_budgets": transport_branch_budgets if module in ("transport", "all", None) else None,
            "matrix_by_branch": matrix_by_branch if module == "transport" else None,
            "branches": ["all", "RPS", "KPM", "Common", "University"] if module == "transport" else None,
            "active_branch": branch or "all",
            "cctv_entries": cctv_entries_data if module in ("cctv", "all") else None,
            "cctv_parameters": cctv_parameters_data if module in ("cctv", "all") else None,
            "module": module
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/mom-variance")
def get_mom_variance():
    try:
        rows = db.execute_query("SELECT * FROM vw_food_mom_variance ORDER BY category_name, line_item")
        res = []
        for r in rows:
            res.append({
                "period_label": r["period_label"],
                "category_name": r["category_name"],
                "line_item": r["line_item"],
                "current_amount": float(r["current_amount"]) if r["current_amount"] is not None else 0,
                "prev_month_amount": float(r["prev_month_amount"]) if r["prev_month_amount"] is not None else None,
                "mom_diff_inr": float(r["mom_diff_inr"]) if r["mom_diff_inr"] is not None else None,
                "mom_growth_pct": float(r["mom_growth_pct"]) if r["mom_growth_pct"] is not None else None
            })
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/api/master-data")
def get_master_data(module: Optional[str] = "food"):
    try:
        if module and module != "all":
            periods = db.execute_query(
                "SELECT id, period_code, period_label, start_date, end_date, operating_days, is_closed, module "
                "FROM billing_periods WHERE module = %s ORDER BY start_date",
                (module,)
            )
            categories = db.execute_query(
                "SELECT id, code, name, display_order, is_active, module FROM expense_categories WHERE is_active = true AND module = %s ORDER BY display_order",
                (module,)
            )
        else:
            periods = db.execute_query("SELECT id, period_code, period_label, start_date, end_date, operating_days, is_closed, module FROM billing_periods ORDER BY start_date")
            categories = db.execute_query("SELECT id, code, name, display_order, is_active, module FROM expense_categories WHERE is_active = true ORDER BY display_order")
        cost_heads = db.execute_query("""
            SELECT ch.id, ch.category_id, c.name AS category_name, ch.code, ch.name, ch.cost_behavior, ch.display_order, ch.default_vendor_id, ch.is_active, v.name AS default_vendor_name
            FROM cost_heads ch
            JOIN expense_categories c ON ch.category_id = c.id
            LEFT JOIN vendors v ON ch.default_vendor_id = v.id
            WHERE ch.is_active = true
            ORDER BY c.display_order, ch.display_order
        """)
        vendors = db.execute_query("SELECT id, vendor_code, name, vendor_type FROM vendors WHERE is_active = true ORDER BY id")
        
        return {
            "periods": periods,
            "categories": categories,
            "cost_heads": cost_heads,
            "vendors": vendors
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# -------------------------------------------------------------
# MASTER DATA MANAGEMENT CRUD & REORDER (DRAG & DROP)
# -------------------------------------------------------------
@app.get("/api/master/cost-heads")
def get_all_cost_heads(module: Optional[str] = None, include_inactive: bool = False):
    try:
        conditions = []
        params = []
        if not include_inactive:
            conditions.append("ch.is_active = true")
        if module and module != "all":
            conditions.append("c.module = %s")
            params.append(module)

        where_clause = ("WHERE " + " AND ".join(conditions)) if conditions else ""
        query = f"""
        SELECT 
            ch.id,
            ch.category_id,
            c.name AS category_name,
            c.code AS category_code,
            c.module,
            ch.name AS name,
            ch.code AS code,
            ch.cost_behavior,
            ch.display_order,
            ch.default_vendor_id,
            v.name AS vendor_name,
            ch.is_active,
            (SELECT COUNT(*) FROM monthly_expense_entries WHERE cost_head_id = ch.id) AS entry_count
        FROM cost_heads ch
        JOIN expense_categories c ON ch.category_id = c.id
        LEFT JOIN vendors v ON ch.default_vendor_id = v.id
        {where_clause}
        ORDER BY c.display_order, ch.display_order;
        """
        return db.execute_query(query, tuple(params) if params else None)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/master/cost-heads")
def create_cost_head(req: CostHeadCreate):
    try:
        name = (req.name or "").strip()
        if not name:
            raise HTTPException(status_code=400, detail="Cost head name cannot be empty")

        # Resolve category_id safely
        cat_id = None
        if req.category_id is not None:
            try:
                parsed_id = int(req.category_id)
                if parsed_id > 0:
                    cat_id = parsed_id
            except (ValueError, TypeError):
                cat_id = None

        if not cat_id:
            mod = (req.module or "food").lower()
            first_cat = db.execute_query(
                "SELECT id FROM expense_categories WHERE LOWER(module) = %s AND is_active = true ORDER BY display_order ASC, id ASC LIMIT 1",
                (mod,),
                fetch_all=False
            )
            if not first_cat:
                first_cat = db.execute_query(
                    "SELECT id FROM expense_categories WHERE is_active = true ORDER BY display_order ASC, id ASC LIMIT 1",
                    fetch_all=False
                )
            if first_cat:
                cat_id = first_cat["id"]
            else:
                def_cat = db.execute_query(
                    "INSERT INTO expense_categories (name, code, module, display_order, is_active) VALUES (%s, %s, %s, 1, true) RETURNING id",
                    ("General Operational Expenses", f"CAT_{mod.upper()}_GEN", mod),
                    fetch_all=False
                )
                cat_id = def_cat["id"]

        code = req.code
        if not code or not code.strip():
            clean = re.sub(r'[^a-zA-Z0-9]+', '_', name).strip('_').upper()
            code = f"CH_{clean[:20]}"
        else:
            code = code.strip().upper()

        # Ensure unique code in cost_heads to avoid duplicate key violations
        existing = db.execute_query("SELECT id FROM cost_heads WHERE code = %s", (code,), fetch_all=False)
        counter = 1
        base_code = code
        while existing:
            code = f"{base_code[:16]}_{counter}"
            existing = db.execute_query("SELECT id FROM cost_heads WHERE code = %s", (code,), fetch_all=False)
            counter += 1

        behavior = req.cost_behavior or "variable"

        display_order = req.display_order
        if display_order is None:
            max_row = db.execute_query(
                "SELECT COALESCE(MAX(display_order), 0) + 1 AS next_order FROM cost_heads WHERE category_id = %s",
                (cat_id,),
                fetch_all=False
            )
            display_order = max_row["next_order"] if max_row else 10

        insert_sql = """
        INSERT INTO cost_heads (category_id, name, code, cost_behavior, default_vendor_id, display_order, is_active)
        VALUES (%s, %s, %s, %s, %s, %s, true)
        RETURNING id, name, code, display_order;
        """
        new_row = db.execute_query(
            insert_sql,
            (cat_id, name, code, behavior, req.default_vendor_id, display_order),
            fetch_all=False
        )
        return {"status": "success", "message": f"Cost head '{name}' created successfully", "cost_head": new_row}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/master/cost-heads/{cost_head_id}")
def update_cost_head(cost_head_id: int, req: CostHeadUpdate):
    try:
        existing = db.execute_query("SELECT id, category_id, code, cost_behavior, default_vendor_id, name FROM cost_heads WHERE id = %s", (cost_head_id,), fetch_all=False)
        if not existing:
            raise HTTPException(status_code=404, detail="Cost head not found")

        cat_id = None
        if req.category_id is not None:
            try:
                parsed_id = int(req.category_id)
                if parsed_id > 0:
                    cat_id = parsed_id
            except (ValueError, TypeError):
                cat_id = existing["category_id"]
        else:
            cat_id = existing["category_id"]

        name = (req.name or existing.get("name") or "").strip()
        code = req.code or existing["code"]
        behavior = req.cost_behavior or existing["cost_behavior"] or "variable"
        vendor_id = req.default_vendor_id if req.default_vendor_id is not None else existing["default_vendor_id"]
        is_active = req.is_active if req.is_active is not None else True

        update_sql = """
        UPDATE cost_heads
        SET 
            category_id = %s,
            name = %s,
            code = %s,
            cost_behavior = %s,
            default_vendor_id = %s,
            display_order = COALESCE(%s, display_order),
            is_active = %s
        WHERE id = %s;
        """
        db.execute_commit(
            update_sql,
            (cat_id, name, code, behavior, vendor_id, req.display_order, is_active, cost_head_id)
        )
        return {"status": "success", "message": "Cost head updated successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/master/reorder-cost-heads")
def reorder_cost_heads(req: ReorderCostHeadsRequest):
    """
    Updates the display order of cost heads following a drag-and-drop event.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for idx, ch_id in enumerate(req.cost_head_ids, start=1):
                    cur.execute("UPDATE cost_heads SET display_order = %s WHERE id = %s", (idx, ch_id))
                conn.commit()
                return {"status": "success", "message": "Cost heads reordered successfully in database"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/master/cost-heads/{cost_head_id}")
def delete_cost_head(cost_head_id: int):
    try:
        ch_row = db.execute_query("SELECT code FROM cost_heads WHERE id = %s", (cost_head_id,), fetch_all=False)
        ch_code = ch_row.get("code") if ch_row else None
        if ch_code:
            db.execute_commit("""
                INSERT INTO deleted_master_parameters (module, param_key)
                VALUES ('food_cost_head', %s)
                ON CONFLICT (module, param_key) DO NOTHING;
            """, (ch_code,))

        entry_count = db.execute_query(
            "SELECT COUNT(*) AS cnt FROM monthly_expense_entries WHERE cost_head_id = %s",
            (cost_head_id,),
            fetch_all=False
        )["cnt"]

        # Keep as inactive tombstone so migrations/reinstall will never re-insert or reactivate it
        db.execute_commit("UPDATE cost_heads SET is_active = false WHERE id = %s", (cost_head_id,))
        if entry_count > 0:
            return {
                "status": "deactivated",
                "message": f"Cost head has {entry_count} historical financial entries; soft-deactivated to preserve ledger audit trail."
            }
        else:
            return {"status": "deleted", "message": "Cost head removed successfully"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/master/cost-heads/batch-delete")
def batch_delete_cost_heads(req: BatchDeleteRequest):
    try:
        if not req.ids:
            return {"status": "success", "deleted": 0, "deactivated": 0, "message": "No items chosen"}
        
        deleted = 0
        deactivated = 0
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for ch_id in req.ids:
                    cur.execute("SELECT code FROM cost_heads WHERE id = %s", (ch_id,))
                    code_row = cur.fetchone()
                    if code_row and code_row[0]:
                        cur.execute("INSERT INTO deleted_master_parameters (module, param_key) VALUES ('food_cost_head', %s) ON CONFLICT DO NOTHING;", (code_row[0],))
                    cur.execute("UPDATE cost_heads SET is_active = false WHERE id = %s", (ch_id,))
                    deleted += 1
                conn.commit()
            return {
                "status": "success",
                "deleted": deleted,
                "deactivated": deactivated,
                "message": f"Successfully deleted {deleted + deactivated} selected line item(s)."
            }
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/master/categories")
def get_categories(module: Optional[str] = None):
    try:
        select_cols = """
            c.id, c.code, c.name, c.display_order, c.is_active, c.module,
            c.category_type, c.formula_expression, c.formula_definition, c.formula_version, c.updated_at,
            COUNT(ch.id) AS cost_head_count
        """
        group_cols = """
            c.id, c.code, c.name, c.display_order, c.is_active, c.module,
            c.category_type, c.formula_expression, c.formula_definition, c.formula_version, c.updated_at
        """
        if module and module != "all":
            cats = db.execute_query(f"""
                SELECT {select_cols}
                FROM expense_categories c
                LEFT JOIN cost_heads ch ON c.id = ch.category_id AND ch.is_active = true
                WHERE c.is_active = true AND c.module = %s
                GROUP BY {group_cols}
                ORDER BY c.display_order;
            """, (module,))
        else:
            cats = db.execute_query(f"""
                SELECT {select_cols}
                FROM expense_categories c
                LEFT JOIN cost_heads ch ON c.id = ch.category_id AND ch.is_active = true
                WHERE c.is_active = true
                GROUP BY {group_cols}
                ORDER BY c.display_order;
            """)
        for cat in cats:
            fdef = cat.get("formula_definition")
            if isinstance(fdef, str):
                try:
                    cat["formula_definition"] = json.loads(fdef)
                except Exception:
                    cat["formula_definition"] = None
        return cats
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/master/categories")
def create_category(req: CategoryCreate):
    try:
        name = req.name.strip()
        if not name:
            raise HTTPException(status_code=400, detail="Category name cannot be empty")

        code = req.code
        if not code or not code.strip():
            clean = re.sub(r'[^a-zA-Z0-9]+', '_', name).strip('_').upper()
            if not clean:
                clean = "EXPENSE"
            code = f"CAT_{clean[:20]}"
        else:
            code = code.strip().upper()

        # Ensure unique code to prevent duplicate key constraint violations
        existing = db.execute_query("SELECT id FROM expense_categories WHERE code = %s", (code,), fetch_all=False)
        counter = 1
        base_code = code
        while existing:
            code = f"{base_code[:16]}_{counter}"
            existing = db.execute_query("SELECT id FROM expense_categories WHERE code = %s", (code,), fetch_all=False)
            counter += 1

        display_order = req.display_order
        if display_order is None:
            max_row = db.execute_query("SELECT COALESCE(MAX(display_order), 0) + 1 AS next_order FROM expense_categories", fetch_all=False)
            display_order = max_row["next_order"] if max_row else 10

        mod = req.module or "food"
        cat_type = (req.category_type or "DIRECT").upper()
        if cat_type not in ("DIRECT", "FORMULA"):
            cat_type = "DIRECT"

        formula_expr = req.formula_expression.strip() if req.formula_expression else None
        formula_def = req.formula_definition

        if cat_type == "FORMULA":
            if not formula_expr:
                raise HTTPException(status_code=400, detail="Formula expression is required for formula-based category")
            
            all_cats = db.execute_query("SELECT id, name, code, category_type, formula_definition FROM expense_categories WHERE is_active = true")
            try:
                norm_expr, id_expr, cat_ids, cat_names = fe.normalize_expression(formula_expr, all_cats)
                has_cycle, cycle_err = fe.detect_circular_dependencies(all_cats, None, cat_ids)
                if has_cycle:
                    raise HTTPException(status_code=400, detail=cycle_err or "Circular dependency detected")
                
                # Test parse to tokens and rpn to ensure valid syntax
                tokens = fe.tokenize(id_expr)
                fe.to_rpn(tokens)
                
                formula_def = {
                    "raw_expression": formula_expr,
                    "normalized_expression": norm_expr,
                    "id_expression": id_expr,
                    "category_ids": cat_ids,
                    "category_names": cat_names
                }
                formula_expr = norm_expr
            except fe.FormulaError as fe_err:
                raise HTTPException(status_code=400, detail=str(fe_err))

        f_def_json = json.dumps(formula_def) if formula_def else None

        insert_sql = """
        INSERT INTO expense_categories (name, code, display_order, is_active, module, category_type, formula_expression, formula_definition, formula_version) 
        VALUES (%s, %s, %s, true, %s, %s, %s, %s, %s) 
        RETURNING id, name, code, display_order, module, category_type, formula_expression, formula_definition, formula_version;
        """
        cat = db.execute_query(insert_sql, (name, code, display_order, mod, cat_type, formula_expr, f_def_json, req.formula_version or 1), fetch_all=False)

        # Automatically create a default line item so it appears in spreadsheets and matrix
        db.execute_commit("""
            INSERT INTO cost_heads (category_id, name, code, cost_behavior, display_order, is_active)
            VALUES (%s, %s, %s, 'fixed', 1, true)
            ON CONFLICT DO NOTHING
        """, (cat["id"], name, f"{code}_HEAD"))

        return {
            "status": "success",
            "message": f"Category '{name}' created successfully",
            "category": cat
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/master/categories/{category_id}")
def update_category(category_id: int, req: CategoryUpdate):
    try:
        existing = db.execute_query(
            "SELECT id, name, code, display_order, is_active, module, category_type, formula_expression, formula_definition FROM expense_categories WHERE id = %s",
            (category_id,),
            fetch_all=False
        )
        if not existing:
            raise HTTPException(status_code=404, detail=f"Category ID {category_id} not found")

        name = req.name.strip() if req.name and req.name.strip() else existing["name"]
        display_order = req.display_order if req.display_order is not None else existing["display_order"]
        is_active = req.is_active if req.is_active is not None else existing["is_active"]
        module = req.module.strip() if (req.module and req.module.strip()) else existing["module"]
        cat_type = req.category_type.upper() if req.category_type else (existing.get("category_type") or "DIRECT")

        code = existing["code"]
        if req.code and req.code.strip():
            new_code = req.code.strip().upper()
            if new_code != existing["code"]:
                dup = db.execute_query(
                    "SELECT id FROM expense_categories WHERE code = %s AND id != %s",
                    (new_code, category_id),
                    fetch_all=False
                )
                if dup:
                    raise HTTPException(status_code=400, detail=f"Category code '{new_code}' is already in use by another category")
                code = new_code

        formula_expr = req.formula_expression if req.formula_expression is not None else existing.get("formula_expression")
        formula_def = req.formula_definition if req.formula_definition is not None else existing.get("formula_definition")

        if cat_type == "FORMULA":
            if not formula_expr or not formula_expr.strip():
                raise HTTPException(status_code=400, detail="Formula expression is required for formula-based category")
            
            all_cats = db.execute_query("SELECT id, name, code, category_type, formula_definition FROM expense_categories WHERE is_active = true AND id != %s", (category_id,))
            try:
                norm_expr, id_expr, cat_ids, cat_names = fe.normalize_expression(formula_expr, all_cats)
                has_cycle, cycle_err = fe.detect_circular_dependencies(all_cats, category_id, cat_ids)
                if has_cycle:
                    raise HTTPException(status_code=400, detail=cycle_err or "Circular dependency detected")
                
                # Test parse to tokens and rpn
                tokens = fe.tokenize(id_expr)
                fe.to_rpn(tokens)
                
                formula_def = {
                    "raw_expression": formula_expr,
                    "normalized_expression": norm_expr,
                    "id_expression": id_expr,
                    "category_ids": cat_ids,
                    "category_names": cat_names
                }
                formula_expr = norm_expr
            except fe.FormulaError as fe_err:
                raise HTTPException(status_code=400, detail=str(fe_err))

        f_def_json = json.dumps(formula_def) if (formula_def and isinstance(formula_def, dict)) else (formula_def if isinstance(formula_def, str) else None)

        update_sql = """
        UPDATE expense_categories 
        SET name = %s, code = %s, display_order = %s, is_active = %s, module = %s,
            category_type = %s, formula_expression = %s, formula_definition = %s, updated_at = NOW()
        WHERE id = %s
        RETURNING id, name, code, display_order, is_active, module, category_type, formula_expression, formula_definition, updated_at;
        """
        updated = db.execute_query(update_sql, (name, code, display_order, is_active, module, cat_type, formula_expr, f_def_json, category_id), fetch_all=False)
        return {
            "status": "success",
            "message": f"Category '{name}' updated successfully",
            "category": updated
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/master/categories/{category_id}")
def delete_category(category_id: int):
    """
    Delete or deactivate an expense category. Checks for historical entries and formula references first.
    """
    try:
        # Check if another formula-based category references this category_id
        cat_row = db.execute_query("SELECT name FROM expense_categories WHERE id = %s", (category_id,), fetch_all=False)
        if cat_row:
            cat_name = cat_row["name"]
            other_formula_cats = db.execute_query("""
                SELECT id, name, formula_expression, formula_definition 
                FROM expense_categories 
                WHERE is_active = true AND id != %s AND category_type = 'FORMULA'
            """, (category_id,))
            ref_names = []
            for ofc in other_formula_cats:
                fdef = ofc.get("formula_definition")
                if isinstance(fdef, str):
                    try:
                        fdef = json.loads(fdef)
                    except Exception:
                        fdef = None
                if fdef and isinstance(fdef, dict):
                    cids = fdef.get("category_ids") or []
                    if category_id in cids:
                        ref_names.append(ofc["name"])
                elif ofc.get("formula_expression") and cat_name.lower() in ofc["formula_expression"].lower():
                    ref_names.append(ofc["name"])
            
            if ref_names:
                raise HTTPException(
                    status_code=400, 
                    detail=f"Cannot delete category '{cat_name}' because it is referenced in the formula of: {', '.join(set(ref_names))}. Please update or remove those formulas first."
                )

        cost_heads = db.execute_query("SELECT id FROM cost_heads WHERE category_id = %s", (category_id,))
        if cost_heads:
            ch_ids = [ch["id"] for ch in cost_heads]
            placeholders = ','.join(['%s'] * len(ch_ids))
            entry_cnt = db.execute_query(
                f"SELECT COUNT(*) AS cnt FROM monthly_expense_entries WHERE cost_head_id IN ({placeholders})",
                tuple(ch_ids),
                fetch_all=False
            )["cnt"]
        cat_code = cat_row.get("code") if cat_row else None
        if cat_code:
            db.execute_commit("""
                INSERT INTO deleted_master_parameters (module, param_key)
                VALUES ('food', %s)
                ON CONFLICT (module, param_key) DO NOTHING;
            """, (cat_code,))

        # Mark as inactive tombstone so migrations/reinstall will never re-insert or reactivate it
        db.execute_commit("UPDATE expense_categories SET is_active = false WHERE id = %s", (category_id,))
        db.execute_commit("UPDATE cost_heads SET is_active = false WHERE category_id = %s", (category_id,))
        return {
            "status": "deleted",
            "message": f"Category '{cat_name}' removed successfully."
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/master/categories/batch-delete")
def batch_delete_categories(req: BatchDeleteRequest):
    try:
        if not req.ids:
            return {"status": "success", "deleted": 0, "deactivated": 0, "message": "No categories chosen"}
        
        # Check if any chosen category is referenced by another formula category not in req.ids
        other_formula_cats = db.execute_query("""
            SELECT id, name, formula_expression, formula_definition 
            FROM expense_categories 
            WHERE is_active = true AND category_type = 'FORMULA'
        """)
        for cat_id in req.ids:
            cat_row = db.execute_query("SELECT name FROM expense_categories WHERE id = %s", (cat_id,), fetch_all=False)
            if not cat_row:
                continue
            cat_name = cat_row["name"]
            for ofc in other_formula_cats:
                if ofc["id"] in req.ids:
                    continue  # Both are being deleted
                fdef = ofc.get("formula_definition")
                if isinstance(fdef, str):
                    try:
                        fdef = json.loads(fdef)
                    except Exception:
                        fdef = None
                if fdef and isinstance(fdef, dict):
                    cids = fdef.get("category_ids") or []
                    if cat_id in cids:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Cannot delete category '{cat_name}' because it is referenced in the formula of: {ofc['name']}."
                        )
                elif ofc.get("formula_expression") and cat_name.lower() in ofc["formula_expression"].lower():
                    raise HTTPException(
                        status_code=400,
                        detail=f"Cannot delete category '{cat_name}' because it is referenced in the formula of: {ofc['name']}."
                    )

        deleted = 0
        deactivated = 0
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for cat_id in req.ids:
                    cur.execute("SELECT id FROM cost_heads WHERE category_id = %s", (cat_id,))
                    ch_rows = cur.fetchall()
                    ch_ids = [r[0] for r in ch_rows]
                    has_entries = False
                    if ch_ids:
                        placeholders = ','.join(['%s'] * len(ch_ids))
                        cur.execute(f"SELECT COUNT(*) FROM monthly_expense_entries WHERE cost_head_id IN ({placeholders})", tuple(ch_ids))
                        if cur.fetchone()[0] > 0:
                            has_entries = True
                    
                    cur.execute("SELECT code FROM expense_categories WHERE id = %s", (cat_id,))
                    code_row = cur.fetchone()
                    if code_row and code_row[0]:
                        cur.execute("INSERT INTO deleted_master_parameters (module, param_key) VALUES ('food', %s) ON CONFLICT DO NOTHING;", (code_row[0],))
                    cur.execute("UPDATE expense_categories SET is_active = false WHERE id = %s", (cat_id,))
                    cur.execute("UPDATE cost_heads SET is_active = false WHERE category_id = %s", (cat_id,))
                    deleted += 1
                conn.commit()
            return {
                "status": "success",
                "deleted": deleted,
                "deactivated": deactivated,
                "message": f"Successfully processed {deleted + deactivated} selected category(ies)."
            }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/master/categories/reorder")
@app.post("/api/master/reorder-categories")
def reorder_categories(req: ReorderCategoriesRequest):
    """
    Updates the display order of categories following a drag-and-drop or move step event.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for idx, cat_id in enumerate(req.category_ids, start=1):
                    cur.execute("UPDATE expense_categories SET display_order = %s WHERE id = %s", (idx, cat_id))
                conn.commit()
                return {"status": "success", "message": "Categories reordered successfully in database"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/master/category-formulas")
def get_category_formulas(module: Optional[str] = None):
    try:
        query = "SELECT * FROM category_formulas"
        params = []
        if module:
            query += " WHERE LOWER(module) = %s"
            params.append(module.lower())
        query += " ORDER BY display_order ASC, id ASC;"
        res = db.execute_query(query, params)
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/master/category-formulas")
def create_category_formula(req: CategoryFormulaCreate):
    try:
        mod = (req.module or "food").lower()
        query = """
            INSERT INTO category_formulas (module, name, expression, description, unit_type, display_order)
            VALUES (%s, %s, %s, %s, %s, %s)
            RETURNING id, module, name, expression, description, unit_type, display_order, created_at, updated_at;
        """
        row = db.execute_query(query, (
            mod,
            req.name.strip(),
            req.expression.strip(),
            req.description or "",
            req.unit_type or "currency",
            req.display_order or 0
        ), fetch_all=False)
        return row
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.put("/api/master/category-formulas/{formula_id}")
def update_category_formula(formula_id: int, req: CategoryFormulaUpdate):
    try:
        updates = []
        params = []
        if req.name is not None:
            updates.append("name = %s")
            params.append(req.name.strip())
        if req.expression is not None:
            updates.append("expression = %s")
            params.append(req.expression.strip())
        if req.description is not None:
            updates.append("description = %s")
            params.append(req.description)
        if req.unit_type is not None:
            updates.append("unit_type = %s")
            params.append(req.unit_type)
        if req.display_order is not None:
            updates.append("display_order = %s")
            params.append(req.display_order)

        if not updates:
            raise HTTPException(status_code=400, detail="No fields provided to update")

        updates.append("updated_at = CURRENT_TIMESTAMP")
        query = f"UPDATE category_formulas SET {', '.join(updates)} WHERE id = %s RETURNING id, module, name, expression, description, unit_type, display_order, created_at, updated_at;"
        params.append(formula_id)
        row = db.execute_query(query, params, fetch_all=False)
        if not row:
            raise HTTPException(status_code=404, detail="Formula not found")
        return row
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/master/category-formulas/{formula_id}")
def delete_category_formula(formula_id: int):
    try:
        query = "DELETE FROM category_formulas WHERE id = %s RETURNING id;"
        row = db.execute_query(query, (formula_id,), fetch_all=False)
        if not row:
            raise HTTPException(status_code=404, detail="Formula not found")
        return {"status": "success", "message": "Formula deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------
# HOSTEL MASTER PARAMETERS CRUD ENDPOINTS
# -------------------------------------------------------------
@app.get("/api/hostel/parameters")
def get_hostel_parameters():
    """
    Returns the list of active hostel master parameters grouped into sections.
    Self-heals and seeds parameters if table is missing or unpopulated in production.
    """
    try:
        rows = db.execute_query(
            """
            SELECT id, s_no, param_key, param_name, section, section_order,
                   input_type, unit, formula, display_order, is_system, is_active
            FROM hostel_master_parameters
            WHERE is_active = TRUE
            ORDER BY display_order ASC, section_order ASC, id ASC;
            """
        )
        if rows is not None and len(rows) > 0:
            return rows
    except Exception as query_err:
        print(f"[HostelParameters] Notice on query: {query_err}. Running self-healing sync...")

    # Auto-heal: Ensure table exists and canonical parameters are seeded
    try:
        import seed_hostel_canonical
        seed_hostel_canonical.ensure_and_seed_hostel_parameters()
        rows = db.execute_query(
            """
            SELECT id, s_no, param_key, param_name, section, section_order,
                   input_type, unit, formula, display_order, is_system, is_active
            FROM hostel_master_parameters
            WHERE is_active = TRUE
            ORDER BY display_order ASC, section_order ASC, id ASC;
            """
        )
        return rows or []
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/hostel/parameters")
def create_hostel_parameter(req: Dict[str, Any]):
    """
    Creates a new hostel parameter row in Master Data.
    """
    try:
        param_name = (req.get("param_name") or "").strip()
        if not param_name:
            raise HTTPException(status_code=400, detail="Parameter name is required")

        s_no = str(req.get("s_no") or "").strip()
        section = (req.get("section") or "Custom Parameters").strip()
        section_order = int(req.get("section_order") or 7)
        input_type = (req.get("input_type") or "cost").strip()
        unit = (req.get("unit") or "").strip()
        formula = req.get("formula") or None
        display_order = int(req.get("display_order") or 50)
        if not s_no:
            s_no = str(display_order)

        # Generate a safe unique param_key
        base_key = re.sub(r'[^a-z0-9_]', '', param_name.lower().replace(' ', '_'))
        if not base_key:
            base_key = f"param_{int(datetime.now().timestamp())}"
        param_key = base_key

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                # Remove from deleted tombstones if re-adding
                cur.execute("DELETE FROM deleted_master_parameters WHERE module = 'hostel' AND param_key = %s;", (param_key,))

                # Check collision
                cur.execute("SELECT id FROM hostel_master_parameters WHERE param_key = %s;", (param_key,))
                existing_row = cur.fetchone()
                if existing_row:
                    cur.execute(
                        """
                        UPDATE hostel_master_parameters
                        SET s_no = %s, param_name = %s, section = %s, section_order = %s,
                            input_type = %s, unit = %s, formula = %s, display_order = %s, is_active = TRUE
                        WHERE id = %s
                        RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;
                        """,
                        (s_no, param_name, section, section_order, input_type, unit, formula, display_order, existing_row[0])
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO hostel_master_parameters (
                            s_no, param_key, param_name, section, section_order,
                            input_type, unit, formula, display_order, is_system, is_active
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, TRUE)
                        RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;
                        """,
                        (s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order)
                    )
                new_row = cur.fetchone()
                conn.commit()
                col_names = [d[0] for d in cur.description]
                res_dict = dict(zip(col_names, new_row))
                return {
                    "status": "success",
                    "message": f"Created parameter '{param_name}' successfully",
                    "parameter": res_dict
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/hostel/parameters/{param_id}")
def update_hostel_parameter(param_id: int, req: Dict[str, Any]):
    """
    Updates an existing hostel parameter (s_no, name, section, formula, input_type, display_order).
    """
    try:
        fields = []
        vals = []
        if "s_no" in req:
            fields.append("s_no = %s")
            vals.append(str(req["s_no"]).strip())
        if "param_name" in req:
            fields.append("param_name = %s")
            vals.append(str(req["param_name"]).strip())
        if "section" in req:
            fields.append("section = %s")
            vals.append(str(req["section"]).strip())
        if "section_order" in req:
            fields.append("section_order = %s")
            vals.append(int(req["section_order"]))
        if "input_type" in req:
            fields.append("input_type = %s")
            vals.append(str(req["input_type"]).strip())
        if "unit" in req:
            fields.append("unit = %s")
            vals.append(str(req["unit"]).strip())
        if "formula" in req:
            fields.append("formula = %s")
            vals.append(req["formula"])
        if "display_order" in req:
            fields.append("display_order = %s")
            vals.append(int(req["display_order"]))
        if "is_active" in req:
            fields.append("is_active = %s")
            vals.append(bool(req["is_active"]))

        if not fields:
            return {"status": "success", "message": "No changes requested"}

        vals.append(param_id)
        query = f"UPDATE hostel_master_parameters SET {', '.join(fields)} WHERE id = %s RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;"
        row = db.execute_query(query, tuple(vals), fetch_all=False)
        if not row:
            raise HTTPException(status_code=404, detail="Hostel parameter not found")
        return {
            "status": "success",
            "message": "Hostel parameter updated successfully",
            "parameter": row
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/hostel/parameters/{param_id}")
def delete_hostel_parameter(param_id: int):
    """
    Soft-deletes a hostel parameter and records a permanent deletion tombstone.
    """
    try:
        param = db.execute_query("SELECT id, param_key, param_name, is_system FROM hostel_master_parameters WHERE id = %s;", (param_id,), fetch_all=False)
        if not param:
            raise HTTPException(status_code=404, detail="Parameter not found")

        pkey = param.get("param_key")
        db.execute_commit("UPDATE hostel_master_parameters SET is_active = FALSE WHERE id = %s;", (param_id,))
        if pkey:
            db.execute_commit("""
                INSERT INTO deleted_master_parameters (module, param_key)
                VALUES ('hostel', %s)
                ON CONFLICT (module, param_key) DO NOTHING;
            """, (pkey,))
        return {"status": "success", "message": f"Hostel parameter '{param.get('param_name')}' removed successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------
# TRANSPORT MASTER PARAMETERS CRUD ENDPOINTS
# -------------------------------------------------------------
@app.get("/api/transport/parameters")
def get_transport_parameters():
    """
    Returns active transport master parameters grouped into sections.
    Self-heals and seeds parameters if table is missing or unpopulated in production.
    """
    try:
        rows = db.execute_query(
            """
            SELECT id, s_no, param_key, param_name, section, section_order,
                   input_type, unit, formula, display_order, is_system, is_active
            FROM transport_master_parameters
            WHERE is_active = TRUE
            ORDER BY display_order ASC, section_order ASC, id ASC;
            """
        )
        if rows is not None and len(rows) > 0:
            return rows
    except Exception as query_err:
        print(f"[TransportParameters] Notice on query: {query_err}. Running self-healing sync...")

    # Auto-heal: Ensure table exists and 47 canonical parameters are seeded
    try:
        import seed_transport_canonical
        seed_transport_canonical.ensure_and_seed_transport_parameters()
        rows = db.execute_query(
            """
            SELECT id, s_no, param_key, param_name, section, section_order,
                   input_type, unit, formula, display_order, is_system, is_active
            FROM transport_master_parameters
            WHERE is_active = TRUE
            ORDER BY display_order ASC, section_order ASC, id ASC;
            """
        )
        return rows or []
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/transport/parameters")
def create_transport_parameter(req: Dict[str, Any]):
    """
    Creates a new transport parameter row in Master Data.
    """
    try:
        param_name = (req.get("param_name") or "").strip()
        if not param_name:
            raise HTTPException(status_code=400, detail="Parameter name is required")

        s_no = str(req.get("s_no") or "").strip()
        section = (req.get("section") or "Custom Parameters").strip()
        section_order = int(req.get("section_order") or 8)
        input_type = (req.get("input_type") or "cost").strip()
        unit = (req.get("unit") or "").strip()
        formula = req.get("formula") or None
        display_order = int(req.get("display_order") or 50)
        if not s_no:
            s_no = str(display_order)

        base_key = re.sub(r'[^a-z0-9_]', '', param_name.lower().replace(' ', '_'))
        if not base_key:
            base_key = f"param_{int(datetime.now().timestamp())}"
        param_key = base_key

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                # Remove from deleted tombstones if re-adding
                cur.execute("DELETE FROM deleted_master_parameters WHERE module = 'transport' AND param_key = %s;", (param_key,))

                cur.execute("SELECT id FROM transport_master_parameters WHERE param_key = %s;", (param_key,))
                existing_row = cur.fetchone()
                if existing_row:
                    cur.execute(
                        """
                        UPDATE transport_master_parameters
                        SET s_no = %s, param_name = %s, section = %s, section_order = %s,
                            input_type = %s, unit = %s, formula = %s, display_order = %s, is_active = TRUE
                        WHERE id = %s
                        RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;
                        """,
                        (s_no, param_name, section, section_order, input_type, unit, formula, display_order, existing_row[0])
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO transport_master_parameters (
                            s_no, param_key, param_name, section, section_order,
                            input_type, unit, formula, display_order, is_system, is_active
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, TRUE)
                        RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;
                        """,
                        (s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order)
                    )
                new_row = cur.fetchone()
                conn.commit()
                col_names = [d[0] for d in cur.description]
                res_dict = dict(zip(col_names, new_row))
                return {
                    "status": "success",
                    "message": f"Created transport parameter '{param_name}' successfully",
                    "parameter": res_dict
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/transport/parameters/{param_id}")
def update_transport_parameter(param_id: int, req: Dict[str, Any]):
    """
    Updates an existing transport parameter.
    """
    try:
        fields = []
        vals = []
        if "s_no" in req:
            fields.append("s_no = %s")
            vals.append(str(req["s_no"]).strip())
        if "param_name" in req:
            fields.append("param_name = %s")
            vals.append(str(req["param_name"]).strip())
        if "section" in req:
            fields.append("section = %s")
            vals.append(str(req["section"]).strip())
        if "section_order" in req:
            fields.append("section_order = %s")
            vals.append(int(req["section_order"]))
        if "input_type" in req:
            fields.append("input_type = %s")
            vals.append(str(req["input_type"]).strip())
        if "unit" in req:
            fields.append("unit = %s")
            vals.append(str(req["unit"]).strip())
        if "formula" in req:
            fields.append("formula = %s")
            vals.append(req["formula"])
        if "display_order" in req:
            fields.append("display_order = %s")
            vals.append(int(req["display_order"]))
        if "is_active" in req:
            fields.append("is_active = %s")
            vals.append(bool(req["is_active"]))

        if not fields:
            return {"status": "success", "message": "No changes requested"}

        vals.append(param_id)
        query = f"UPDATE transport_master_parameters SET {', '.join(fields)} WHERE id = %s RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;"
        row = db.execute_query(query, tuple(vals), fetch_all=False)
        if not row:
            raise HTTPException(status_code=404, detail="Transport parameter not found")
        return {
            "status": "success",
            "message": "Transport parameter updated successfully",
            "parameter": row
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/transport/parameters/{param_id}")
def delete_transport_parameter(param_id: int):
    """
    Soft-deletes a transport parameter and records a permanent deletion tombstone.
    """
    try:
        param = db.execute_query("SELECT id, param_key, param_name, is_system FROM transport_master_parameters WHERE id = %s;", (param_id,), fetch_all=False)
        if not param:
            raise HTTPException(status_code=404, detail="Transport parameter not found")

        pkey = param.get("param_key")
        db.execute_commit("UPDATE transport_master_parameters SET is_active = FALSE WHERE id = %s;", (param_id,))
        if pkey:
            db.execute_commit("""
                INSERT INTO deleted_master_parameters (module, param_key)
                VALUES ('transport', %s)
                ON CONFLICT (module, param_key) DO NOTHING;
            """, (pkey,))
        return {"status": "success", "message": f"Transport parameter '{param.get('param_name')}' removed successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/transport/parameters/reorder")
def reorder_transport_parameters(req: ReorderParametersRequest):
    """
    Updates the display order of transport parameters following a drag-and-drop or move step event.
    """
    try:
        if not req.parameter_ids:
            return {"status": "success", "message": "No parameters provided"}
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for order, pid in enumerate(req.parameter_ids, start=1):
                    cur.execute("UPDATE transport_master_parameters SET display_order = %s WHERE id = %s;", (order, pid))
                conn.commit()
                return {"status": "success", "message": "Transport parameters reordered successfully in database"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------
# CCTV MASTER PARAMETERS CRUD ENDPOINTS
# -------------------------------------------------------------
@app.get("/api/cctv/parameters")
def get_cctv_parameters():
    """
    Returns active CCTV master parameters grouped into sections.
    """
    try:
        rows = db.execute_query("""
            SELECT id, s_no, param_key, param_name, section, section_order,
                   input_type, unit, formula, display_order, is_system, is_active
            FROM cctv_master_parameters
            WHERE is_active = TRUE
            ORDER BY display_order ASC, section_order ASC, id ASC;
        """)
        return [dict(r) for r in rows]
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cctv/parameters")
def create_cctv_parameter(req: Dict[str, Any]):
    """
    Creates or updates a CCTV parameter row in Master Data.
    """
    try:
        param_name = str(req.get("param_name", "")).strip()
        if not param_name:
            raise HTTPException(status_code=400, detail="Parameter name is required")

        param_key = str(req.get("param_key", "")).strip().lower()
        if not param_key:
            param_key = re.sub(r"[^a-z0-9_]+", "_", param_name.lower()).strip("_")

        s_no = str(req.get("s_no", "")).strip()
        section = str(req.get("section", "General")).strip()
        section_order = int(req.get("section_order", 1))
        input_type = str(req.get("input_type", "number")).strip().lower()
        unit = str(req.get("unit", "")).strip()
        formula = req.get("formula")
        display_order = int(req.get("display_order", 999))

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM cctv_master_parameters WHERE param_key = %s;", (param_key,))
                existing = cur.fetchone()
                if existing:
                    cur.execute("""
                        UPDATE cctv_master_parameters
                        SET s_no = %s, param_name = %s, section = %s, section_order = %s,
                            input_type = %s, unit = %s, formula = %s, display_order = %s, is_active = TRUE
                        WHERE id = %s
                        RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;
                    """, (s_no, param_name, section, section_order, input_type, unit, formula, display_order, existing[0]))
                else:
                    cur.execute("""
                        INSERT INTO cctv_master_parameters (
                            s_no, param_key, param_name, section, section_order,
                            input_type, unit, formula, display_order, is_system, is_active
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, FALSE, TRUE)
                        RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;
                    """, (s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order))
                row = cur.fetchone()
                conn.commit()
                return {
                    "status": "success",
                    "message": "CCTV parameter saved successfully",
                    "data": {
                        "id": row[0],
                        "s_no": row[1],
                        "param_key": row[2],
                        "param_name": row[3],
                        "section": row[4],
                        "section_order": row[5],
                        "input_type": row[6],
                        "unit": row[7],
                        "formula": row[8],
                        "display_order": row[9],
                        "is_system": row[10],
                        "is_active": row[11]
                    }
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.put("/api/cctv/parameters/{param_id}")
def update_cctv_parameter(param_id: int, req: Dict[str, Any]):
    try:
        fields = []
        vals = []
        for k in ["s_no", "param_name", "section", "section_order", "input_type", "unit", "formula", "display_order"]:
            if k in req:
                fields.append(f"{k} = %s")
                vals.append(req[k])
        if not fields:
            return {"status": "success", "message": "No changes requested"}
        vals.append(param_id)
        query = f"UPDATE cctv_master_parameters SET {', '.join(fields)} WHERE id = %s RETURNING id, s_no, param_key, param_name, section, section_order, input_type, unit, formula, display_order, is_system, is_active;"
        row = db.execute_query(query, tuple(vals), fetch_all=False)
        if not row:
            raise HTTPException(status_code=404, detail="CCTV parameter not found")
        return {"status": "success", "message": "CCTV parameter updated successfully", "data": dict(row)}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.delete("/api/cctv/parameters/{param_id}")
def delete_cctv_parameter(param_id: int):
    try:
        param = db.execute_query("SELECT id, param_key FROM cctv_master_parameters WHERE id = %s;", (param_id,), fetch_all=False)
        if not param:
            raise HTTPException(status_code=404, detail="CCTV parameter not found")
        db.execute_commit("UPDATE cctv_master_parameters SET is_active = FALSE WHERE id = %s;", (param_id,))
        return {"status": "success", "message": "CCTV parameter deactivated successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/cctv/parameters/reorder")
def reorder_cctv_parameters(req: ReorderParametersRequest):
    try:
        if not req.parameter_ids:
            return {"status": "success", "message": "No parameters provided"}
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for order, pid in enumerate(req.parameter_ids, start=1):
                    cur.execute("UPDATE cctv_master_parameters SET display_order = %s WHERE id = %s;", (order, pid))
                conn.commit()
                return {"status": "success", "message": "CCTV parameters reordered successfully"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------
# CCTV MONTHLY ENTRIES CRUD ENDPOINTS
# -------------------------------------------------------------
def _unpack_row_with_custom_metrics(row: Dict[str, Any]) -> Dict[str, Any]:
    clean = {
        k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
        for k, v in row.items()
    }
    c_metrics = row.get("custom_metrics") or {}
    if isinstance(c_metrics, str):
        try:
            c_metrics = json.loads(c_metrics)
        except Exception:
            c_metrics = {}
    if isinstance(c_metrics, dict):
        for ck, cv in c_metrics.items():
            if ck not in clean:
                clean[ck] = cv
    return clean


@app.get("/api/cctv/entries")
def get_cctv_entries(period_id: Optional[int] = None):
    try:
        if period_id is not None:
            row = db.execute_query("SELECT * FROM cctv_monthly_entries WHERE period_id = %s;", (period_id,), fetch_all=False)
            clean = _unpack_row_with_custom_metrics(row) if row else {}
            return {"status": "success", "period_id": period_id, "data": clean}

        rows = db.execute_query("SELECT * FROM cctv_monthly_entries ORDER BY period_id ASC;")
        res = [_unpack_row_with_custom_metrics(r) for r in rows]
        return {"status": "success", "data": res}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cctv/entries")
def save_cctv_entry(req: Dict[str, Any]):
    """
    Saves / updates monthly entry for CCTV with auto-calculated formulas.
    """
    try:
        period_id = int(req.get("period_id"))
        if not period_id:
            raise HTTPException(status_code=400, detail="period_id is required")

        def _n(key, default=0):
            val = req.get(key)
            if val is None or val == "":
                return default
            try:
                return float(val)
            except Exception:
                return default

        # 1. Projects
        p_comp = int(_n("projects_completed", 0))
        p_prog = int(_n("projects_in_progress", 0))
        p_tot = p_comp + p_prog

        # 2. Complaints
        c_cctv = int(_n("complaints_cctv", 0))
        c_bio = int(_n("complaints_biometric", 0))
        c_flap = int(_n("complaints_flapbarrier", 0))
        c_tot = c_cctv + c_bio + c_flap
        c_rep = int(_n("repeated_complaints", 0))
        c_time = round(_n("time_taken_complaints_hrs", 0.0), 2)
        c_tat = round(_n("tat_complaints_hrs"), 2) if req.get("tat_complaints_hrs") is not None else (round(c_time / c_tot, 2) if c_tot > 0 else 0.0)

        # 3. Service Requests
        s_cctv = int(_n("service_cctv", 0))
        s_bio = int(_n("service_biometric", 0))
        s_flap = int(_n("service_flapbarrier", 0))
        s_tot = s_cctv + s_bio + s_flap
        s_rep = int(_n("repeated_work", 0))
        s_time = round(_n("time_taken_service_hrs", 0.0), 2)
        s_tat = round(_n("tat_service_hrs"), 2) if req.get("tat_service_hrs") is not None else (round(s_time / s_tot, 2) if s_tot > 0 else 0.0)

        # 4. PPM
        ppm = int(_n("ppm_count", 0))

        # 5. Quality Issues
        q_rec = int(_n("quality_issues_received", 0))
        q_cls = int(_n("quality_issues_closed", 0))
        q_opn = int(_n("quality_issues_open")) if req.get("quality_issues_open") is not None else max(0, q_rec - q_cls)

        # 6. Expenses
        mat_exp = round(_n("material_expenses", 0.0), 2)
        lab_exp = round(_n("labour_expenses", 0.0), 2)
        tot_exp = round(mat_exp + lab_exp, 2)

        # 7. Budget Tracking
        app_bud = round(_n("approved_budget", 0.0), 2)
        cum_spent = round(_n("cumulative_budget_spent", tot_exp), 2)
        bal = round(app_bud - cum_spent, 2)

        remarks = str(req.get("remarks") or "")
        custom_metrics = req.get("custom_metrics") or {}
        if not isinstance(custom_metrics, dict):
            custom_metrics = {}
        else:
            custom_metrics = dict(custom_metrics)
        for k, v in req.items():
            if isinstance(k, str) and (k.startswith("remark_") or k.startswith("param_") or k.startswith("custom_")):
                custom_metrics[k] = v

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO cctv_monthly_entries (
                        period_id,
                        projects_completed, projects_in_progress, projects_total,
                        complaints_cctv, complaints_biometric, complaints_flapbarrier, complaints_total,
                        repeated_complaints, time_taken_complaints_hrs, tat_complaints_hrs,
                        service_cctv, service_biometric, service_flapbarrier, service_total,
                        repeated_work, time_taken_service_hrs, tat_service_hrs,
                        ppm_count,
                        quality_issues_received, quality_issues_closed, quality_issues_open,
                        material_expenses, labour_expenses, total_expenses,
                        approved_budget, cumulative_budget_spent, balance,
                        remarks, custom_metrics, updated_at
                    ) VALUES (
                        %s,
                        %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, CURRENT_TIMESTAMP
                    ) ON CONFLICT (period_id) DO UPDATE SET
                        projects_completed = EXCLUDED.projects_completed,
                        projects_in_progress = EXCLUDED.projects_in_progress,
                        projects_total = EXCLUDED.projects_total,
                        complaints_cctv = EXCLUDED.complaints_cctv,
                        complaints_biometric = EXCLUDED.complaints_biometric,
                        complaints_flapbarrier = EXCLUDED.complaints_flapbarrier,
                        complaints_total = EXCLUDED.complaints_total,
                        repeated_complaints = EXCLUDED.repeated_complaints,
                        time_taken_complaints_hrs = EXCLUDED.time_taken_complaints_hrs,
                        tat_complaints_hrs = EXCLUDED.tat_complaints_hrs,
                        service_cctv = EXCLUDED.service_cctv,
                        service_biometric = EXCLUDED.service_biometric,
                        service_flapbarrier = EXCLUDED.service_flapbarrier,
                        service_total = EXCLUDED.service_total,
                        repeated_work = EXCLUDED.repeated_work,
                        time_taken_service_hrs = EXCLUDED.time_taken_service_hrs,
                        tat_service_hrs = EXCLUDED.tat_service_hrs,
                        ppm_count = EXCLUDED.ppm_count,
                        quality_issues_received = EXCLUDED.quality_issues_received,
                        quality_issues_closed = EXCLUDED.quality_issues_closed,
                        quality_issues_open = EXCLUDED.quality_issues_open,
                        material_expenses = EXCLUDED.material_expenses,
                        labour_expenses = EXCLUDED.labour_expenses,
                        total_expenses = EXCLUDED.total_expenses,
                        approved_budget = EXCLUDED.approved_budget,
                        cumulative_budget_spent = EXCLUDED.cumulative_budget_spent,
                        balance = EXCLUDED.balance,
                        remarks = EXCLUDED.remarks,
                        custom_metrics = EXCLUDED.custom_metrics,
                        updated_at = CURRENT_TIMESTAMP;
                """, (
                    period_id,
                    p_comp, p_prog, p_tot,
                    c_cctv, c_bio, c_flap, c_tot,
                    c_rep, c_time, c_tat,
                    s_cctv, s_bio, s_flap, s_tot,
                    s_rep, s_time, s_tat,
                    ppm,
                    q_rec, q_cls, q_opn,
                    mat_exp, lab_exp, tot_exp,
                    app_bud, cum_spent, bal,
                    remarks, json.dumps(custom_metrics)
                ))
                conn.commit()

                row = db.execute_query(
                    "SELECT * FROM cctv_monthly_entries WHERE period_id = %s;",
                    (period_id,),
                    fetch_all=False
                )
                clean = _unpack_row_with_custom_metrics(row) if row else {}
                return {
                    "status": "success",
                    "message": f"CCTV monthly entry saved successfully for period {period_id}",
                    "period_id": period_id,
                    "data": clean
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))





# -------------------------------------------------------------
# CENSUS COMPUTATION & UPSERT HELPERS
# -------------------------------------------------------------

def _clean_num(val, default=0.0):
    if val is None or val == "":
        return default
    if isinstance(val, (int, float)):
        return val
    try:
        s = str(val).replace(",", "").replace("%", "").strip()
        return float(s) if "." in s else int(s)
    except Exception:
        return default


def compute_and_upsert_hostel_census(cur, period_id: int, hc: Dict[str, Any]):
    bc_b = int(_clean_num(hc.get("bed_capacity_boys"), 2223))
    bc_g = int(_clean_num(hc.get("bed_capacity_girls"), 896))
    bc_tot = bc_b + bc_g

    st_b = int(_clean_num(hc.get("students_boys"), 2075))
    st_g = int(_clean_num(hc.get("students_girls"), 768))
    st_tot = st_b + st_g

    sf_b = int(_clean_num(hc.get("staff_boys"), 72))
    sf_g = int(_clean_num(hc.get("staff_girls"), 59))
    sf_tot = sf_b + sf_g

    occ_b = st_b + sf_b
    occ_g = st_g + sf_g
    occ_tot = occ_b + occ_g

    vac_b = bc_b - occ_b
    vac_g = bc_g - occ_g
    vac_tot = vac_b + vac_g

    vac_coll_b = int(_clean_num(hc.get("vacant_college_boys"), vac_b - 41))
    vac_coll_g = int(_clean_num(hc.get("vacant_college_girls"), vac_g))
    vac_coll_tot = vac_coll_b + vac_coll_g

    vac_sp_b = int(_clean_num(hc.get("vacant_sports_boys"), 0))
    vac_sp_g = int(_clean_num(hc.get("vacant_sports_girls"), 0))
    vac_sp_tot = vac_sp_b + vac_sp_g

    vac_sc_b = int(_clean_num(hc.get("vacant_school_boys"), 0))
    vac_sc_g = int(_clean_num(hc.get("vacant_school_girls"), 0))
    vac_sc_tot = vac_sc_b + vac_sc_g

    occ_pct_b = round((occ_b / bc_b * 100), 2) if bc_b > 0 else 0.0
    occ_pct_g = round((occ_g / bc_g * 100), 2) if bc_g > 0 else 0.0
    occ_pct = round((occ_tot / bc_tot * 100), 2) if bc_tot > 0 else 0.0

    vac_pct_b = round((vac_b / bc_b * 100), 2) if bc_b > 0 else 0.0
    vac_pct_g = round((vac_g / bc_g * 100), 2) if bc_g > 0 else 0.0
    vac_pct = round((vac_tot / bc_tot * 100), 2) if bc_tot > 0 else 0.0

    raw_new_adm = hc.get("new_admissions")
    new_adm = int(_clean_num(raw_new_adm, 0)) if raw_new_adm not in (None, "") else None
    st_vacated = int(_clean_num(hc.get("students_vacated"), 0))

    t_rec = int(_clean_num(hc.get("tickets_received"), 0))
    t_cls = int(_clean_num(hc.get("tickets_closed"), 0))
    t_opn = max(0, t_rec - t_cls)

    tot_hrs = float(_clean_num(hc.get("total_hours_close"), 0.0))
    tat_hrs = float(_clean_num(hc.get("tat_hours"), 62.29))

    q_rec = int(_clean_num(hc.get("quality_issues_received"), 0))
    q_cls = int(_clean_num(hc.get("quality_issues_closed"), 0))
    q_opn = max(0, q_rec - q_cls)
    q_open = q_opn

    incidents = int(_clean_num(hc.get("incidents_count"), 0))

    p_units = int(_clean_num(hc.get("power_units"), 0))
    p_cost = float(_clean_num(hc.get("power_cost"), 0.0))
    w_pur = float(_clean_num(hc.get("water_purchase_cost"), 0.0))
    maint_exp = float(_clean_num(hc.get("maintenance_expenses"), 119394.0))
    exp_occ = float(_clean_num(hc.get("expenses_occurred"), 9349172.0))

    app_bud = float(_clean_num(hc.get("approved_budget"), 142010789.0))
    cum_bud = float(_clean_num(hc.get("cumulative_budget_spent"), 0.0))
    bal = app_bud - cum_bud

    inc_demand = float(_clean_num(hc.get("income_demand"), 0.0))
    inc_paid = float(_clean_num(hc.get("income_paid"), 0.0))
    raw_inc_unpaid = hc.get("income_unpaid")
    if raw_inc_unpaid is None or str(raw_inc_unpaid).strip() == "":
        inc_unpaid = max(0.0, round(inc_demand - inc_paid, 2))
    else:
        inc_unpaid = float(_clean_num(raw_inc_unpaid, max(0.0, inc_demand - inc_paid)))
    raw_income_as_of_date = hc.get("income_as_of_date")
    try:
        income_as_of_date = date.fromisoformat(str(raw_income_as_of_date)[:10]) if raw_income_as_of_date else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Income as-of date must be a valid date")
    income_period_type = str(hc.get("income_period_type") or "").strip() or None
    if income_period_type not in (None, "annual", "half_year"):
        raise HTTPException(status_code=400, detail="Income period must be annual or half_year")
    if any((inc_demand, inc_paid, inc_unpaid)):
        if not income_as_of_date:
            raise HTTPException(status_code=400, detail="Income as-of date is required when income values are entered")
        if not income_period_type:
            raise HTTPException(status_code=400, detail="Income period must be annual or half_year")

    nw_ltr = int(_clean_num(hc.get("normal_water_litres"), 0))
    nw_cost = float(_clean_num(hc.get("normal_water_cost"), 0.0))
    dw_ltr = int(_clean_num(hc.get("drinking_water_litres"), 0))
    dw_cost = float(_clean_num(hc.get("drinking_water_cost"), 0.0))

    sq_ft = float(_clean_num(hc.get("sq_feet"), 231701.0))
    per_st_mo = round(exp_occ / occ_tot, 2) if occ_tot > 0 else (round(exp_occ / st_tot, 2) if st_tot > 0 else 0.0)
    per_st_day = round(per_st_mo / 30.0, 2)
    sq_ft_occ = round(sq_ft / occ_tot, 2) if occ_tot > 0 else (round(sq_ft / st_tot, 2) if st_tot > 0 else 0.0)

    nw_st_ltr = round(nw_ltr / st_tot, 2) if st_tot > 0 else float(_clean_num(hc.get("normal_water_student_ltrs"), 0.0))
    nw_st_cost = round(nw_cost / st_tot, 2) if st_tot > 0 else float(_clean_num(hc.get("normal_water_student_cost"), 88.0))

    p_sqft = round(p_cost / sq_ft, 2) if sq_ft > 0 else 0.0
    p_occ_u = round(p_units / occ_tot, 2) if occ_tot > 0 else 0.0
    p_occ_c = round(p_cost / occ_tot, 2) if occ_tot > 0 else 0.0

    nw_day_ltr = round(nw_ltr / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0
    nw_day_c = round(nw_cost / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0

    dw_day_ltr = round(dw_ltr / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0
    dw_day_c = round(dw_cost / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0

    remarks = str(hc.get("remarks") or "")

    # Serialize custom metrics and budget heads
    custom_metrics_dict = {}
    if isinstance(hc.get("custom_metrics"), dict):
        custom_metrics_dict.update(hc["custom_metrics"])
    for k, v in hc.items():
        if k.startswith("budget_") or k.startswith("sanctioned_") or k.startswith("limit_") or k.startswith("param_") or k.startswith("custom_") or k.startswith("remark_"):
            custom_metrics_dict[k] = v
    custom_metrics_json = json.dumps(custom_metrics_dict)

    hc_sql = """
    INSERT INTO hostel_census_entries (
        period_id, bed_capacity_boys, bed_capacity_girls, bed_capacity_total,
        students_boys, students_girls, students_total,
        staff_boys, staff_girls, staff_total,
        total_occupied_boys, total_occupied_girls, total_occupied,
        vacant_boys, vacant_girls, vacant_total,
        vacant_college_boys, vacant_college_girls, vacant_college,
        vacant_sports_boys, vacant_sports_girls, vacant_sports_total,
        vacant_school_boys, vacant_school_girls, vacant_school_total,
        occupied_pct_boys, occupied_pct_girls, occupied_pct,
        vacant_pct_boys, vacant_pct_girls, vacant_pct,
        new_admissions, students_vacated,
        tickets_received, tickets_closed, tickets_open, total_hours_close, tat_hours,
        quality_issues_received, quality_issues_closed, quality_issues_open, incidents_count,
        power_units, power_cost, water_purchase_cost,
        maintenance_expenses, expenses_occurred,
        approved_budget, cumulative_budget_spent, balance,
        income_demand, income_paid, income_unpaid, income_as_of_date, income_period_type,
        normal_water_litres, normal_water_cost,
        drinking_water_litres, drinking_water_cost,
        sq_feet, per_student_cost_month, per_student_cost_day,
        sq_feet_per_occupant, normal_water_student_ltrs, normal_water_student_cost,
        power_cost_sqft, units_per_occupant, power_cost_occupant,
        normal_water_ltr_day, normal_water_cost_day,
        drinking_water_ltr_day, drinking_water_cost_day,
        remarks, custom_metrics
    ) VALUES (
        %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s,
        %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s,
        %s, %s
    )
    ON CONFLICT (period_id) DO UPDATE SET
        bed_capacity_boys = EXCLUDED.bed_capacity_boys,
        bed_capacity_girls = EXCLUDED.bed_capacity_girls,
        bed_capacity_total = EXCLUDED.bed_capacity_total,
        students_boys = EXCLUDED.students_boys,
        students_girls = EXCLUDED.students_girls,
        students_total = EXCLUDED.students_total,
        staff_boys = EXCLUDED.staff_boys,
        staff_girls = EXCLUDED.staff_girls,
        staff_total = EXCLUDED.staff_total,
        total_occupied_boys = EXCLUDED.total_occupied_boys,
        total_occupied_girls = EXCLUDED.total_occupied_girls,
        total_occupied = EXCLUDED.total_occupied,
        vacant_boys = EXCLUDED.vacant_boys,
        vacant_girls = EXCLUDED.vacant_girls,
        vacant_total = EXCLUDED.vacant_total,
        vacant_college_boys = EXCLUDED.vacant_college_boys,
        vacant_college_girls = EXCLUDED.vacant_college_girls,
        vacant_college = EXCLUDED.vacant_college,
        vacant_sports_boys = EXCLUDED.vacant_sports_boys,
        vacant_sports_girls = EXCLUDED.vacant_sports_girls,
        vacant_sports_total = EXCLUDED.vacant_sports_total,
        vacant_school_boys = EXCLUDED.vacant_school_boys,
        vacant_school_girls = EXCLUDED.vacant_school_girls,
        vacant_school_total = EXCLUDED.vacant_school_total,
        occupied_pct_boys = EXCLUDED.occupied_pct_boys,
        occupied_pct_girls = EXCLUDED.occupied_pct_girls,
        occupied_pct = EXCLUDED.occupied_pct,
        vacant_pct_boys = EXCLUDED.vacant_pct_boys,
        vacant_pct_girls = EXCLUDED.vacant_pct_girls,
        vacant_pct = EXCLUDED.vacant_pct,
        new_admissions = EXCLUDED.new_admissions,
        students_vacated = EXCLUDED.students_vacated,
        tickets_received = EXCLUDED.tickets_received,
        tickets_closed = EXCLUDED.tickets_closed,
        tickets_open = EXCLUDED.tickets_open,
        total_hours_close = EXCLUDED.total_hours_close,
        tat_hours = EXCLUDED.tat_hours,
        quality_issues_received = EXCLUDED.quality_issues_received,
        quality_issues_closed = EXCLUDED.quality_issues_closed,
        quality_issues_open = EXCLUDED.quality_issues_open,
        incidents_count = EXCLUDED.incidents_count,
        power_units = EXCLUDED.power_units,
        power_cost = EXCLUDED.power_cost,
        water_purchase_cost = EXCLUDED.water_purchase_cost,
        maintenance_expenses = EXCLUDED.maintenance_expenses,
        expenses_occurred = EXCLUDED.expenses_occurred,
        approved_budget = EXCLUDED.approved_budget,
        cumulative_budget_spent = EXCLUDED.cumulative_budget_spent,
        balance = EXCLUDED.balance,
        income_demand = EXCLUDED.income_demand,
        income_paid = EXCLUDED.income_paid,
        income_unpaid = EXCLUDED.income_unpaid,
        income_as_of_date = COALESCE(EXCLUDED.income_as_of_date, hostel_census_entries.income_as_of_date),
        income_period_type = COALESCE(EXCLUDED.income_period_type, hostel_census_entries.income_period_type),
        normal_water_litres = EXCLUDED.normal_water_litres,
        normal_water_cost = EXCLUDED.normal_water_cost,
        drinking_water_litres = EXCLUDED.drinking_water_litres,
        drinking_water_cost = EXCLUDED.drinking_water_cost,
        sq_feet = EXCLUDED.sq_feet,
        per_student_cost_month = EXCLUDED.per_student_cost_month,
        per_student_cost_day = EXCLUDED.per_student_cost_day,
        sq_feet_per_occupant = EXCLUDED.sq_feet_per_occupant,
        normal_water_student_ltrs = EXCLUDED.normal_water_student_ltrs,
        normal_water_student_cost = EXCLUDED.normal_water_student_cost,
        power_cost_sqft = EXCLUDED.power_cost_sqft,
        units_per_occupant = EXCLUDED.units_per_occupant,
        power_cost_occupant = EXCLUDED.power_cost_occupant,
        normal_water_ltr_day = EXCLUDED.normal_water_ltr_day,
        normal_water_cost_day = EXCLUDED.normal_water_cost_day,
        drinking_water_ltr_day = EXCLUDED.drinking_water_ltr_day,
        drinking_water_cost_day = EXCLUDED.drinking_water_cost_day,
        remarks = EXCLUDED.remarks,
        custom_metrics = CASE WHEN EXCLUDED.custom_metrics IS NOT NULL AND EXCLUDED.custom_metrics::text != '{}' THEN EXCLUDED.custom_metrics ELSE hostel_census_entries.custom_metrics END;
    """
    cur.execute(hc_sql, (
        period_id, bc_b, bc_g, bc_tot,
        st_b, st_g, st_tot,
        sf_b, sf_g, sf_tot,
        occ_b, occ_g, occ_tot,
        vac_b, vac_g, vac_tot,
        vac_coll_b, vac_coll_g, vac_coll_tot,
        vac_sp_b, vac_sp_g, vac_sp_tot,
        vac_sc_b, vac_sc_g, vac_sc_tot,
        occ_pct_b, occ_pct_g, occ_pct,
        vac_pct_b, vac_pct_g, vac_pct,
        new_adm, st_vacated,
        t_rec, t_cls, t_opn, tot_hrs, tat_hrs,
        q_rec, q_cls, q_opn, incidents,
        p_units, p_cost, w_pur,
        maint_exp, exp_occ,
        app_bud, cum_bud, bal,
        round(inc_demand, 2), round(inc_paid, 2), round(inc_unpaid, 2), income_as_of_date, income_period_type,
        nw_ltr, nw_cost,
        dw_ltr, dw_cost,
        sq_ft, per_st_mo, per_st_day,
        sq_ft_occ, nw_st_ltr, nw_st_cost,
        p_sqft, p_occ_u, p_occ_c,
        nw_day_ltr, nw_day_c,
        dw_day_ltr, dw_day_c,
        remarks, custom_metrics_json
    ))



def compute_and_upsert_transport_census(cur, period_id: int, tc: Dict[str, Any], branch: str = "Common"):
    b_val = branch or "Common"
    cur.execute("SELECT * FROM transport_census_entries WHERE period_id = %s AND branch = %s;", (period_id, b_val))
    existing_row = cur.fetchone()
    existing = {}
    if existing_row:
        if isinstance(existing_row, dict):
            existing = existing_row
        elif hasattr(cur, 'description') and cur.description:
            col_names = [desc[0] for desc in cur.description]
            existing = dict(zip(col_names, existing_row))

    def get_f(key, fallback):
        if key in tc and tc[key] is not None and tc[key] != "":
            return tc[key]
        if key in existing and existing[key] is not None:
            return existing[key]
        return fallback

    tc_cm = tc.get("custom_metrics") if isinstance(tc.get("custom_metrics"), dict) else {}

    def _tc_val(*keys):
        for k in keys:
            if k in tc and tc[k] is not None and str(tc[k]).strip() != "":
                return tc[k]
        for k in keys:
            if k in tc_cm and tc_cm[k] is not None and str(tc_cm[k]).strip() != "":
                return tc_cm[k]
        return None

    vehicles_count = str(get_f("vehicles_count", "18+1"))
    raw_sc = _tc_val("students_count_income", "students_count_fee", "students_count")
    existing_sc = int(_clean_num(existing.get("students_count"), 0))
    students_count = int(_clean_num(raw_sc, 0)) if raw_sc is not None else existing_sc
    raw_sf = _tc_val("staff_count_income", "staff_count")
    existing_sf = int(_clean_num(existing.get("staff_count"), 0))
    staff_count = int(_clean_num(raw_sf, 0)) if raw_sf is not None else existing_sf
    raw_pass = tc.get("passengers_count") if ("passengers_count" in tc and tc["passengers_count"] not in (None, "")) else None
    existing_pass = int(_clean_num(existing.get("passengers_count"), 0))
    if raw_pass is not None:
        passengers_count = int(_clean_num(raw_pass, 0))
        if (raw_sc is not None or raw_sf is not None) and passengers_count == existing_pass and (students_count + staff_count) != passengers_count and ((students_count + staff_count) > 0 or existing_pass == (existing_sc + existing_sf)):
            passengers_count = students_count + staff_count
    elif (raw_sc is not None or raw_sf is not None) and ((students_count + staff_count) > 0 or existing_pass == (existing_sc + existing_sf)):
        passengers_count = students_count + staff_count
    else:
        passengers_count = existing_pass if existing_pass > 0 else (students_count + staff_count)

    approved_kms = float(_clean_num(get_f("approved_kms", 26691.0)))
    actual_kms = float(_clean_num(get_f("actual_kms", 25777.0)))
    additional_kms = float(_clean_num(get_f("additional_kms", 2481.0)))
    excess_kms_rps = float(_clean_num(get_f("excess_kms_rps", 0.0)))
    excess_km_billed_rps = float(_clean_num(get_f("excess_km_billed_rps", 0.0)))

    fuel_expenses = float(_clean_num(get_f("fuel_expenses", 487375.0)))
    diesel_litres = float(_clean_num(get_f("diesel_litres", 5184.84)))
    fc_cost = float(_clean_num(get_f("fc_cost", 0.0)))
    statutory_cost = float(_clean_num(get_f("statutory_cost", 0.0)))
    repair_maintenance_cost = float(_clean_num(get_f("repair_maintenance_cost", 0.0)))
    other_cost = float(_clean_num(get_f("other_cost", 0.0)))
    cctv_replacement = float(_clean_num(get_f("cctv_replacement", 0.0)))
    employee_cost = float(_clean_num(get_f("employee_cost", 0.0)))
    parking_fastag = float(_clean_num(get_f("parking_fastag", 0.0)))
    emi_cost = float(_clean_num(get_f("emi_cost", 0.0)))

    # Row 16: Total Expenses = SUM(fuel + fc + statutory + repair + other + cctv + employee + parking + emi)
    total_expenses = (fuel_expenses + fc_cost + statutory_cost + repair_maintenance_cost + 
                      other_cost + cctv_replacement + employee_cost + parking_fastag + emi_cost)

    fee_demand = float(_clean_num(get_f("fee_demand", 0.0)))
    fee_discount = float(_clean_num(get_f("fee_discount", 0.0)))
    fee_collected = float(_clean_num(get_f("fee_collected", 0.0)))
    fee_unpaid = max(0.0, fee_demand - fee_discount - fee_collected)

    rps_monthly_billing = float(_clean_num(get_f("rps_monthly_billing", 0.0)))
    staff_travel_deduction = float(_clean_num(get_f("staff_travel_deduction", 0.0)))
    additional_kms_billed_rps = float(_clean_num(get_f("additional_kms_billed_rps", 0.0)))
    additional_kms_others_billing = float(_clean_num(get_f("additional_kms_others_billing", 0.0)))
    cab_billing = float(_clean_num(get_f("cab_billing", 0.0)))

    cumulative_income = (fee_collected + rps_monthly_billing + staff_travel_deduction + 
                         additional_kms_billed_rps + additional_kms_others_billing + cab_billing)

    branch_default_budget = {
        "University": 40330187.0,
        "RPS": 14107491.0,
        "KPM": 4000000.0,
        "Common": 5552143.0,
    }.get(b_val, 4000000.0)
    approved_budget = float(_clean_num(get_f("approved_budget", branch_default_budget)))
    cumulative_budget_spent = float(_clean_num(get_f("cumulative_budget_spent", 0.0)))
    if cumulative_budget_spent == 0.0 and total_expenses > 0.0:
        cumulative_budget_spent = total_expenses
    balance = approved_budget - cumulative_budget_spent

    service_tickets_raised = int(_clean_num(get_f("service_tickets_raised", 38)))
    service_tickets_closed = int(_clean_num(get_f("service_tickets_closed", 38)))
    service_tickets_open = max(0, service_tickets_raised - service_tickets_closed)

    quality_issues_received = int(_clean_num(get_f("quality_issues_received", 0)))
    quality_issues_closed = int(_clean_num(get_f("quality_issues_closed", 0)))
    quality_issues_open = max(0, quality_issues_received - quality_issues_closed)

    statutory_compliance = int(_clean_num(get_f("statutory_compliance", 1)))
    incidents_count = int(_clean_num(get_f("incidents_count", 1)))

    per_student_cost_expenses = round(total_expenses / students_count, 2) if students_count > 0 else (round(total_expenses / passengers_count, 2) if passengers_count > 0 else 0.0)
    per_student_fee_year = round(fee_demand / students_count, 2) if students_count > 0 else 0.0
    demand_per_km_day = round(fee_demand / (actual_kms * 30), 2) if actual_kms > 0 else 0.0
    km_per_veh_day = round(actual_kms / (19.0 * 30.0), 2)
    fuel_cost_per_km = round(fuel_expenses / actual_kms, 2) if actual_kms > 0 else 0.0
    diesel_per_100km = round((diesel_litres / actual_kms) * 100.0, 2) if actual_kms > 0 else 0.0

    remarks = str(tc.get("remarks") if "remarks" in tc else existing.get("remarks", ""))

    existing_custom = existing.get("custom_metrics") or {}
    if isinstance(existing_custom, str):
        try:
            existing_custom = json.loads(existing_custom)
        except Exception:
            existing_custom = {}
    if not isinstance(existing_custom, dict):
        existing_custom = {}
    custom_metrics_dict = dict(existing_custom)
    if isinstance(tc.get("custom_metrics"), dict):
        custom_metrics_dict.update(tc["custom_metrics"])
    transport_cm_keys = (
        "students_count_income", "students_count_fee", "staff_count_income",
        "demand_fee", "fee_discount", "paid_fee", "unpaid_fee",
        "bus_income_received", "bus_income_receivables", "bus_income_total",
        "income_vs_expenses", "fleet_students_capacity", "fleet_students_count",
        "staff_count_transport", "total_passengers",
        "toll_charges", "fc_expenses", "permits_expenses", "other_expenses", "spare_parts", "body_works"
    )
    for k, v in tc.items():
        if isinstance(k, str) and (k.startswith("remark_") or k.startswith("param_") or k.startswith("custom_") or k in transport_cm_keys):
            custom_metrics_dict[k] = v
    if students_count > 0 or raw_sc is not None or "students_count_income" in custom_metrics_dict or "students_count_fee" in custom_metrics_dict:
        custom_metrics_dict["students_count_income"] = str(students_count)
        custom_metrics_dict["students_count_fee"] = str(students_count)
    if staff_count > 0 or raw_sf is not None or "staff_count_income" in custom_metrics_dict:
        custom_metrics_dict["staff_count_income"] = str(staff_count)
    custom_metrics_json = json.dumps(custom_metrics_dict)

    tc_sql = """
    INSERT INTO transport_census_entries (
        period_id, branch, vehicles_count, passengers_count, students_count, staff_count,
        approved_kms, actual_kms, additional_kms, excess_kms_rps, excess_km_billed_rps,
        fuel_expenses, diesel_litres, fc_cost, statutory_cost,
        repair_maintenance_cost, other_cost, cctv_replacement, employee_cost, parking_fastag, emi_cost, total_expenses,
        fee_demand, fee_discount, fee_collected, fee_unpaid,
        rps_monthly_billing, staff_travel_deduction, additional_kms_billed_rps, additional_kms_others_billing, cab_billing, cumulative_income,
        approved_budget, cumulative_budget_spent, balance,
        service_tickets_raised, service_tickets_closed, service_tickets_open,
        quality_issues_received, quality_issues_closed, quality_issues_open,
        statutory_compliance, incidents_count,
        per_student_cost_expenses, per_student_fee_year, demand_per_km_day, km_per_veh_day,
        fuel_cost_per_km, diesel_per_100km, remarks, custom_metrics
    ) VALUES (
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s
    )
    ON CONFLICT (period_id, branch) DO UPDATE SET
        vehicles_count = EXCLUDED.vehicles_count,
        passengers_count = EXCLUDED.passengers_count,
        students_count = EXCLUDED.students_count,
        staff_count = EXCLUDED.staff_count,
        approved_kms = EXCLUDED.approved_kms,
        actual_kms = EXCLUDED.actual_kms,
        additional_kms = EXCLUDED.additional_kms,
        excess_kms_rps = EXCLUDED.excess_kms_rps,
        excess_km_billed_rps = EXCLUDED.excess_km_billed_rps,
        fuel_expenses = EXCLUDED.fuel_expenses,
        diesel_litres = EXCLUDED.diesel_litres,
        fc_cost = EXCLUDED.fc_cost,
        statutory_cost = EXCLUDED.statutory_cost,
        repair_maintenance_cost = EXCLUDED.repair_maintenance_cost,
        other_cost = EXCLUDED.other_cost,
        cctv_replacement = EXCLUDED.cctv_replacement,
        employee_cost = EXCLUDED.employee_cost,
        parking_fastag = EXCLUDED.parking_fastag,
        emi_cost = EXCLUDED.emi_cost,
        total_expenses = EXCLUDED.total_expenses,
        fee_demand = EXCLUDED.fee_demand,
        fee_discount = EXCLUDED.fee_discount,
        fee_collected = EXCLUDED.fee_collected,
        fee_unpaid = EXCLUDED.fee_unpaid,
        rps_monthly_billing = EXCLUDED.rps_monthly_billing,
        staff_travel_deduction = EXCLUDED.staff_travel_deduction,
        additional_kms_billed_rps = EXCLUDED.additional_kms_billed_rps,
        additional_kms_others_billing = EXCLUDED.additional_kms_others_billing,
        cab_billing = EXCLUDED.cab_billing,
        cumulative_income = EXCLUDED.cumulative_income,
        approved_budget = EXCLUDED.approved_budget,
        cumulative_budget_spent = EXCLUDED.cumulative_budget_spent,
        balance = EXCLUDED.balance,
        service_tickets_raised = EXCLUDED.service_tickets_raised,
        service_tickets_closed = EXCLUDED.service_tickets_closed,
        service_tickets_open = EXCLUDED.service_tickets_open,
        quality_issues_received = EXCLUDED.quality_issues_received,
        quality_issues_closed = EXCLUDED.quality_issues_closed,
        quality_issues_open = EXCLUDED.quality_issues_open,
        statutory_compliance = EXCLUDED.statutory_compliance,
        incidents_count = EXCLUDED.incidents_count,
        per_student_cost_expenses = EXCLUDED.per_student_cost_expenses,
        per_student_fee_year = EXCLUDED.per_student_fee_year,
        demand_per_km_day = EXCLUDED.demand_per_km_day,
        km_per_veh_day = EXCLUDED.km_per_veh_day,
        fuel_cost_per_km = EXCLUDED.fuel_cost_per_km,
        diesel_per_100km = EXCLUDED.diesel_per_100km,
        remarks = EXCLUDED.remarks,
        custom_metrics = CASE WHEN EXCLUDED.custom_metrics IS NOT NULL AND EXCLUDED.custom_metrics::text != '{}' THEN EXCLUDED.custom_metrics ELSE transport_census_entries.custom_metrics END;
    """
    cur.execute(tc_sql, (
        period_id, b_val, vehicles_count, passengers_count, students_count, staff_count,
        approved_kms, actual_kms, additional_kms, excess_kms_rps, excess_km_billed_rps,
        fuel_expenses, diesel_litres, fc_cost, statutory_cost,
        repair_maintenance_cost, other_cost, cctv_replacement, employee_cost, parking_fastag, emi_cost, total_expenses,
        fee_demand, fee_discount, fee_collected, fee_unpaid,
        rps_monthly_billing, staff_travel_deduction, additional_kms_billed_rps, additional_kms_others_billing, cab_billing, cumulative_income,
        approved_budget, cumulative_budget_spent, balance,
        service_tickets_raised, service_tickets_closed, service_tickets_open,
        quality_issues_received, quality_issues_closed, quality_issues_open,
        statutory_compliance, incidents_count,
        per_student_cost_expenses, per_student_fee_year, demand_per_km_day, km_per_veh_day,
        fuel_cost_per_km, diesel_per_100km, remarks, custom_metrics_json
    ))
    sync_fleet_census(cur, period_id, b_val)



# -------------------------------------------------------------
# CENSUS COMPUTATION & UPSERT HELPERS
# -------------------------------------------------------------

def _clean_num(val, default=0.0):
    if val is None or val == "":
        return default
    if isinstance(val, (int, float)):
        return val
    try:
        s = str(val).replace(",", "").replace("%", "").strip()
        return float(s) if "." in s else int(s)
    except Exception:
        return default


def compute_and_upsert_hostel_census(cur, period_id: int, hc: Dict[str, Any]):
    bc_b = int(_clean_num(hc.get("bed_capacity_boys"), 2223))
    bc_g = int(_clean_num(hc.get("bed_capacity_girls"), 896))
    bc_tot = bc_b + bc_g

    st_b = int(_clean_num(hc.get("students_boys"), 2075))
    st_g = int(_clean_num(hc.get("students_girls"), 768))
    st_tot = st_b + st_g

    sf_b = int(_clean_num(hc.get("staff_boys"), 72))
    sf_g = int(_clean_num(hc.get("staff_girls"), 59))
    sf_tot = sf_b + sf_g

    occ_b = st_b + sf_b
    occ_g = st_g + sf_g
    occ_tot = occ_b + occ_g

    vac_b = bc_b - occ_b
    vac_g = bc_g - occ_g
    vac_tot = vac_b + vac_g

    vac_coll_b = int(_clean_num(hc.get("vacant_college_boys"), vac_b - 41))
    vac_coll_g = int(_clean_num(hc.get("vacant_college_girls"), vac_g))
    vac_coll_tot = vac_coll_b + vac_coll_g

    vac_sp_b = int(_clean_num(hc.get("vacant_sports_boys"), 0))
    vac_sp_g = int(_clean_num(hc.get("vacant_sports_girls"), 0))
    vac_sp_tot = vac_sp_b + vac_sp_g

    vac_sc_b = int(_clean_num(hc.get("vacant_school_boys"), 0))
    vac_sc_g = int(_clean_num(hc.get("vacant_school_girls"), 0))
    vac_sc_tot = vac_sc_b + vac_sc_g

    occ_pct_b = round((occ_b / bc_b * 100), 2) if bc_b > 0 else 0.0
    occ_pct_g = round((occ_g / bc_g * 100), 2) if bc_g > 0 else 0.0
    occ_pct = round((occ_tot / bc_tot * 100), 2) if bc_tot > 0 else 0.0

    vac_pct_b = round((vac_b / bc_b * 100), 2) if bc_b > 0 else 0.0
    vac_pct_g = round((vac_g / bc_g * 100), 2) if bc_g > 0 else 0.0
    vac_pct = round((vac_tot / bc_tot * 100), 2) if bc_tot > 0 else 0.0

    raw_new_adm = hc.get("new_admissions")
    new_adm = int(_clean_num(raw_new_adm, 0)) if raw_new_adm not in (None, "") else None
    st_vacated = int(_clean_num(hc.get("students_vacated"), 0))

    t_rec = int(_clean_num(hc.get("tickets_received"), 0))
    t_cls = int(_clean_num(hc.get("tickets_closed"), 0))
    t_opn = max(0, t_rec - t_cls)

    tot_hrs = float(_clean_num(hc.get("total_hours_close"), 0.0))
    tat_hrs = float(_clean_num(hc.get("tat_hours"), 62.29))

    q_rec = int(_clean_num(hc.get("quality_issues_received"), 0))
    q_cls = int(_clean_num(hc.get("quality_issues_closed"), 0))
    q_opn = max(0, q_rec - q_cls)
    q_open = q_opn

    incidents = int(_clean_num(hc.get("incidents_count"), 0))

    p_units = int(_clean_num(hc.get("power_units"), 0))
    p_cost = float(_clean_num(hc.get("power_cost"), 0.0))
    w_pur = float(_clean_num(hc.get("water_purchase_cost"), 0.0))
    maint_exp = float(_clean_num(hc.get("maintenance_expenses"), 119394.0))
    exp_occ = float(_clean_num(hc.get("expenses_occurred"), 9349172.0))

    app_bud = float(_clean_num(hc.get("approved_budget"), 142010789.0))
    cum_bud = float(_clean_num(hc.get("cumulative_budget_spent"), 0.0))
    bal = app_bud - cum_bud

    inc_demand = float(_clean_num(hc.get("income_demand"), 0.0))
    inc_paid = float(_clean_num(hc.get("income_paid"), 0.0))
    raw_inc_unpaid = hc.get("income_unpaid")
    if raw_inc_unpaid is None or str(raw_inc_unpaid).strip() == "":
        inc_unpaid = max(0.0, round(inc_demand - inc_paid, 2))
    else:
        inc_unpaid = float(_clean_num(raw_inc_unpaid, max(0.0, inc_demand - inc_paid)))

    raw_income_as_of_date = hc.get("income_as_of_date")
    try:
        income_as_of_date = date.fromisoformat(str(raw_income_as_of_date)[:10]) if raw_income_as_of_date else None
    except ValueError:
        raise HTTPException(status_code=400, detail="Income as-of date must be a valid date")
    income_period_type = str(hc.get("income_period_type") or "").strip() or None
    if income_period_type not in (None, "annual", "half_year"):
        raise HTTPException(status_code=400, detail="Income period must be annual or half_year")
    if any((inc_demand, inc_paid, inc_unpaid)):
        if not income_as_of_date:
            raise HTTPException(status_code=400, detail="Income as-of date is required when income values are entered")
        if not income_period_type:
            raise HTTPException(status_code=400, detail="Income period must be annual or half_year")

    nw_ltr = int(_clean_num(hc.get("normal_water_litres"), 0))
    nw_cost = float(_clean_num(hc.get("normal_water_cost"), 0.0))
    dw_ltr = int(_clean_num(hc.get("drinking_water_litres"), 0))
    dw_cost = float(_clean_num(hc.get("drinking_water_cost"), 0.0))

    sq_ft = float(_clean_num(hc.get("sq_feet"), 231701.0))
    per_st_mo = round(exp_occ / occ_tot, 2) if occ_tot > 0 else (round(exp_occ / st_tot, 2) if st_tot > 0 else 0.0)
    per_st_day = round(per_st_mo / 30.0, 2)
    sq_ft_occ = round(sq_ft / occ_tot, 2) if occ_tot > 0 else (round(sq_ft / st_tot, 2) if st_tot > 0 else 0.0)

    nw_st_ltr = round(nw_ltr / st_tot, 2) if st_tot > 0 else float(_clean_num(hc.get("normal_water_student_ltrs"), 0.0))
    nw_st_cost = round(nw_cost / st_tot, 2) if st_tot > 0 else float(_clean_num(hc.get("normal_water_student_cost"), 88.0))

    p_sqft = round(p_cost / sq_ft, 2) if sq_ft > 0 else 0.0
    p_occ_u = round(p_units / occ_tot, 2) if occ_tot > 0 else 0.0
    p_occ_c = round(p_cost / occ_tot, 2) if occ_tot > 0 else 0.0

    nw_day_ltr = round(nw_ltr / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0
    nw_day_c = round(nw_cost / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0

    dw_day_ltr = round(dw_ltr / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0
    dw_day_c = round(dw_cost / occ_tot / 30.0, 2) if occ_tot > 0 else 0.0

    remarks = str(hc.get("remarks") or "")

    # Serialize custom metrics and budget heads
    custom_metrics_dict = {}
    if isinstance(hc.get("custom_metrics"), dict):
        custom_metrics_dict.update(hc["custom_metrics"])
    for k, v in hc.items():
        if k.startswith("budget_") or k.startswith("sanctioned_") or k.startswith("limit_") or k.startswith("param_") or k.startswith("custom_") or k.startswith("remark_"):
            custom_metrics_dict[k] = v
    custom_metrics_json = json.dumps(custom_metrics_dict)

    hc_sql = """
    INSERT INTO hostel_census_entries (
        period_id, bed_capacity_boys, bed_capacity_girls, bed_capacity_total,
        students_boys, students_girls, students_total,
        staff_boys, staff_girls, staff_total,
        total_occupied_boys, total_occupied_girls, total_occupied,
        vacant_boys, vacant_girls, vacant_total,
        vacant_college_boys, vacant_college_girls, vacant_college,
        vacant_sports_boys, vacant_sports_girls, vacant_sports_total,
        vacant_school_boys, vacant_school_girls, vacant_school_total,
        occupied_pct_boys, occupied_pct_girls, occupied_pct,
        vacant_pct_boys, vacant_pct_girls, vacant_pct,
        new_admissions, students_vacated,
        tickets_received, tickets_closed, tickets_open, total_hours_close, tat_hours,
        quality_issues_received, quality_issues_closed, quality_issues_open, incidents_count,
        power_units, power_cost, water_purchase_cost,
        maintenance_expenses, expenses_occurred,
        approved_budget, cumulative_budget_spent, balance,
        income_demand, income_paid, income_unpaid, income_as_of_date, income_period_type,
        normal_water_litres, normal_water_cost,
        drinking_water_litres, drinking_water_cost,
        sq_feet, per_student_cost_month, per_student_cost_day,
        sq_feet_per_occupant, normal_water_student_ltrs, normal_water_student_cost,
        power_cost_sqft, units_per_occupant, power_cost_occupant,
        normal_water_ltr_day, normal_water_cost_day,
        drinking_water_ltr_day, drinking_water_cost_day,
        remarks, custom_metrics
    ) VALUES (
        %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s,
        %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s,
        %s, %s
    )
    ON CONFLICT (period_id) DO UPDATE SET
        bed_capacity_boys = EXCLUDED.bed_capacity_boys,
        bed_capacity_girls = EXCLUDED.bed_capacity_girls,
        bed_capacity_total = EXCLUDED.bed_capacity_total,
        students_boys = EXCLUDED.students_boys,
        students_girls = EXCLUDED.students_girls,
        students_total = EXCLUDED.students_total,
        staff_boys = EXCLUDED.staff_boys,
        staff_girls = EXCLUDED.staff_girls,
        staff_total = EXCLUDED.staff_total,
        total_occupied_boys = EXCLUDED.total_occupied_boys,
        total_occupied_girls = EXCLUDED.total_occupied_girls,
        total_occupied = EXCLUDED.total_occupied,
        vacant_boys = EXCLUDED.vacant_boys,
        vacant_girls = EXCLUDED.vacant_girls,
        vacant_total = EXCLUDED.vacant_total,
        vacant_college_boys = EXCLUDED.vacant_college_boys,
        vacant_college_girls = EXCLUDED.vacant_college_girls,
        vacant_college = EXCLUDED.vacant_college,
        vacant_sports_boys = EXCLUDED.vacant_sports_boys,
        vacant_sports_girls = EXCLUDED.vacant_sports_girls,
        vacant_sports_total = EXCLUDED.vacant_sports_total,
        vacant_school_boys = EXCLUDED.vacant_school_boys,
        vacant_school_girls = EXCLUDED.vacant_school_girls,
        vacant_school_total = EXCLUDED.vacant_school_total,
        occupied_pct_boys = EXCLUDED.occupied_pct_boys,
        occupied_pct_girls = EXCLUDED.occupied_pct_girls,
        occupied_pct = EXCLUDED.occupied_pct,
        vacant_pct_boys = EXCLUDED.vacant_pct_boys,
        vacant_pct_girls = EXCLUDED.vacant_pct_girls,
        vacant_pct = EXCLUDED.vacant_pct,
        new_admissions = EXCLUDED.new_admissions,
        students_vacated = EXCLUDED.students_vacated,
        tickets_received = EXCLUDED.tickets_received,
        tickets_closed = EXCLUDED.tickets_closed,
        tickets_open = EXCLUDED.tickets_open,
        total_hours_close = EXCLUDED.total_hours_close,
        tat_hours = EXCLUDED.tat_hours,
        quality_issues_received = EXCLUDED.quality_issues_received,
        quality_issues_closed = EXCLUDED.quality_issues_closed,
        quality_issues_open = EXCLUDED.quality_issues_open,
        incidents_count = EXCLUDED.incidents_count,
        power_units = EXCLUDED.power_units,
        power_cost = EXCLUDED.power_cost,
        water_purchase_cost = EXCLUDED.water_purchase_cost,
        maintenance_expenses = EXCLUDED.maintenance_expenses,
        expenses_occurred = EXCLUDED.expenses_occurred,
        approved_budget = EXCLUDED.approved_budget,
        cumulative_budget_spent = EXCLUDED.cumulative_budget_spent,
        balance = EXCLUDED.balance,
        income_demand = EXCLUDED.income_demand,
        income_paid = EXCLUDED.income_paid,
        income_unpaid = EXCLUDED.income_unpaid,
        income_as_of_date = COALESCE(EXCLUDED.income_as_of_date, hostel_census_entries.income_as_of_date),
        income_period_type = COALESCE(EXCLUDED.income_period_type, hostel_census_entries.income_period_type),
        normal_water_litres = EXCLUDED.normal_water_litres,
        normal_water_cost = EXCLUDED.normal_water_cost,
        drinking_water_litres = EXCLUDED.drinking_water_litres,
        drinking_water_cost = EXCLUDED.drinking_water_cost,
        sq_feet = EXCLUDED.sq_feet,
        per_student_cost_month = EXCLUDED.per_student_cost_month,
        per_student_cost_day = EXCLUDED.per_student_cost_day,
        sq_feet_per_occupant = EXCLUDED.sq_feet_per_occupant,
        normal_water_student_ltrs = EXCLUDED.normal_water_student_ltrs,
        normal_water_student_cost = EXCLUDED.normal_water_student_cost,
        power_cost_sqft = EXCLUDED.power_cost_sqft,
        units_per_occupant = EXCLUDED.units_per_occupant,
        power_cost_occupant = EXCLUDED.power_cost_occupant,
        normal_water_ltr_day = EXCLUDED.normal_water_ltr_day,
        normal_water_cost_day = EXCLUDED.normal_water_cost_day,
        drinking_water_ltr_day = EXCLUDED.drinking_water_ltr_day,
        drinking_water_cost_day = EXCLUDED.drinking_water_cost_day,
        remarks = EXCLUDED.remarks,
        custom_metrics = CASE WHEN EXCLUDED.custom_metrics IS NOT NULL AND EXCLUDED.custom_metrics::text != '{}' THEN EXCLUDED.custom_metrics ELSE hostel_census_entries.custom_metrics END;
    """
    cur.execute(hc_sql, (
        period_id, bc_b, bc_g, bc_tot,
        st_b, st_g, st_tot,
        sf_b, sf_g, sf_tot,
        occ_b, occ_g, occ_tot,
        vac_b, vac_g, vac_tot,
        vac_coll_b, vac_coll_g, vac_coll_tot,
        vac_sp_b, vac_sp_g, vac_sp_tot,
        vac_sc_b, vac_sc_g, vac_sc_tot,
        occ_pct_b, occ_pct_g, occ_pct,
        vac_pct_b, vac_pct_g, vac_pct,
        new_adm, st_vacated,
        t_rec, t_cls, t_opn, tot_hrs, tat_hrs,
        q_rec, q_cls, q_opn, incidents,
        p_units, p_cost, w_pur,
        maint_exp, exp_occ,
        app_bud, cum_bud, bal,
        round(inc_demand, 2), round(inc_paid, 2), round(inc_unpaid, 2), income_as_of_date, income_period_type,
        nw_ltr, nw_cost,
        dw_ltr, dw_cost,
        sq_ft, per_st_mo, per_st_day,
        sq_ft_occ, nw_st_ltr, nw_st_cost,
        p_sqft, p_occ_u, p_occ_c,
        nw_day_ltr, nw_day_c,
        dw_day_ltr, dw_day_c,
        remarks, custom_metrics_json
    ))



def compute_and_upsert_transport_census(cur, period_id: int, tc: Dict[str, Any], branch: str = "Common"):
    b_val = branch or "Common"
    cur.execute("SELECT * FROM transport_census_entries WHERE period_id = %s AND branch = %s;", (period_id, b_val))
    existing_row = cur.fetchone()
    existing = {}
    if existing_row:
        if isinstance(existing_row, dict):
            existing = existing_row
        elif hasattr(cur, 'description') and cur.description:
            col_names = [desc[0] for desc in cur.description]
            existing = dict(zip(col_names, existing_row))

    def get_f(key, fallback):
        if key in tc and tc[key] is not None and tc[key] != "":
            return tc[key]
        if key in existing and existing[key] is not None:
            return existing[key]
        return fallback

    tc_cm = tc.get("custom_metrics") if isinstance(tc.get("custom_metrics"), dict) else {}

    def _tc_val(*keys):
        for k in keys:
            if k in tc and tc[k] is not None and str(tc[k]).strip() != "":
                return tc[k]
        for k in keys:
            if k in tc_cm and tc_cm[k] is not None and str(tc_cm[k]).strip() != "":
                return tc_cm[k]
        return None

    vehicles_count = str(get_f("vehicles_count", "18+1"))
    raw_sc = _tc_val("students_count_income", "students_count_fee", "students_count")
    existing_sc = int(_clean_num(existing.get("students_count"), 0))
    students_count = int(_clean_num(raw_sc, 0)) if raw_sc is not None else existing_sc
    raw_sf = _tc_val("staff_count_income", "staff_count")
    existing_sf = int(_clean_num(existing.get("staff_count"), 0))
    staff_count = int(_clean_num(raw_sf, 0)) if raw_sf is not None else existing_sf
    raw_pass = tc.get("passengers_count") if ("passengers_count" in tc and tc["passengers_count"] not in (None, "")) else None
    existing_pass = int(_clean_num(existing.get("passengers_count"), 0))
    if raw_pass is not None:
        passengers_count = int(_clean_num(raw_pass, 0))
        if (raw_sc is not None or raw_sf is not None) and passengers_count == existing_pass and (students_count + staff_count) != passengers_count and ((students_count + staff_count) > 0 or existing_pass == (existing_sc + existing_sf)):
            passengers_count = students_count + staff_count
    elif (raw_sc is not None or raw_sf is not None) and ((students_count + staff_count) > 0 or existing_pass == (existing_sc + existing_sf)):
        passengers_count = students_count + staff_count
    else:
        passengers_count = existing_pass if existing_pass > 0 else (students_count + staff_count)

    approved_kms = float(_clean_num(get_f("approved_kms", 26691.0)))
    actual_kms = float(_clean_num(get_f("actual_kms", 25777.0)))
    additional_kms = float(_clean_num(get_f("additional_kms", 2481.0)))
    excess_kms_rps = float(_clean_num(get_f("excess_kms_rps", 0.0)))
    excess_km_billed_rps = float(_clean_num(get_f("excess_km_billed_rps", 0.0)))

    fuel_expenses = float(_clean_num(get_f("fuel_expenses", 487375.0)))
    diesel_litres = float(_clean_num(get_f("diesel_litres", 5184.84)))
    fc_cost = float(_clean_num(get_f("fc_cost", 0.0)))
    statutory_cost = float(_clean_num(get_f("statutory_cost", 0.0)))
    repair_maintenance_cost = float(_clean_num(get_f("repair_maintenance_cost", 0.0)))
    other_cost = float(_clean_num(get_f("other_cost", 0.0)))
    cctv_replacement = float(_clean_num(get_f("cctv_replacement", 0.0)))
    employee_cost = float(_clean_num(get_f("employee_cost", 0.0)))
    parking_fastag = float(_clean_num(get_f("parking_fastag", 0.0)))
    emi_cost = float(_clean_num(get_f("emi_cost", 0.0)))

    # Row 16: Total Expenses = SUM(fuel + fc + statutory + repair + other + cctv + employee + parking + emi)
    total_expenses = (fuel_expenses + fc_cost + statutory_cost + repair_maintenance_cost + 
                      other_cost + cctv_replacement + employee_cost + parking_fastag + emi_cost)

    fee_demand = float(_clean_num(get_f("fee_demand", 0.0)))
    fee_discount = float(_clean_num(get_f("fee_discount", 0.0)))
    fee_collected = float(_clean_num(get_f("fee_collected", 0.0)))
    fee_unpaid = max(0.0, fee_demand - fee_discount - fee_collected)

    rps_monthly_billing = float(_clean_num(get_f("rps_monthly_billing", 0.0)))
    staff_travel_deduction = float(_clean_num(get_f("staff_travel_deduction", 0.0)))
    additional_kms_billed_rps = float(_clean_num(get_f("additional_kms_billed_rps", 0.0)))
    additional_kms_others_billing = float(_clean_num(get_f("additional_kms_others_billing", 0.0)))
    cab_billing = float(_clean_num(get_f("cab_billing", 0.0)))

    cumulative_income = (fee_collected + rps_monthly_billing + staff_travel_deduction + 
                         additional_kms_billed_rps + additional_kms_others_billing + cab_billing)

    branch_default_budget = {
        "University": 40330187.0,
        "RPS": 14107491.0,
        "KPM": 4000000.0,
        "Common": 5552143.0,
    }.get(b_val, 4000000.0)
    approved_budget = float(_clean_num(get_f("approved_budget", branch_default_budget)))
    cumulative_budget_spent = float(_clean_num(get_f("cumulative_budget_spent", 0.0)))
    if cumulative_budget_spent == 0.0 and total_expenses > 0.0:
        cumulative_budget_spent = total_expenses
    balance = approved_budget - cumulative_budget_spent

    service_tickets_raised = int(_clean_num(get_f("service_tickets_raised", 38)))
    service_tickets_closed = int(_clean_num(get_f("service_tickets_closed", 38)))
    service_tickets_open = max(0, service_tickets_raised - service_tickets_closed)

    quality_issues_received = int(_clean_num(get_f("quality_issues_received", 0)))
    quality_issues_closed = int(_clean_num(get_f("quality_issues_closed", 0)))
    quality_issues_open = max(0, quality_issues_received - quality_issues_closed)

    statutory_compliance = int(_clean_num(get_f("statutory_compliance", 1)))
    incidents_count = int(_clean_num(get_f("incidents_count", 1)))

    per_student_cost_expenses = round(total_expenses / students_count, 2) if students_count > 0 else (round(total_expenses / passengers_count, 2) if passengers_count > 0 else 0.0)
    per_student_fee_year = round(fee_demand / students_count, 2) if students_count > 0 else 0.0
    demand_per_km_day = round(fee_demand / (actual_kms * 30), 2) if actual_kms > 0 else 0.0
    km_per_veh_day = round(actual_kms / (19.0 * 30.0), 2)
    fuel_cost_per_km = round(fuel_expenses / actual_kms, 2) if actual_kms > 0 else 0.0
    diesel_per_100km = round((diesel_litres / actual_kms) * 100.0, 2) if actual_kms > 0 else 0.0

    remarks = str(tc.get("remarks") if "remarks" in tc else existing.get("remarks", ""))

    existing_custom = existing.get("custom_metrics") or {}
    if isinstance(existing_custom, str):
        try:
            existing_custom = json.loads(existing_custom)
        except Exception:
            existing_custom = {}
    if not isinstance(existing_custom, dict):
        existing_custom = {}
    custom_metrics_dict = dict(existing_custom)
    if isinstance(tc.get("custom_metrics"), dict):
        custom_metrics_dict.update(tc["custom_metrics"])
    transport_cm_keys = (
        "students_count_income", "students_count_fee", "staff_count_income",
        "demand_fee", "fee_discount", "paid_fee", "unpaid_fee",
        "bus_income_received", "bus_income_receivables", "bus_income_total",
        "income_vs_expenses", "fleet_students_capacity", "fleet_students_count",
        "staff_count_transport", "total_passengers",
        "toll_charges", "fc_expenses", "permits_expenses", "other_expenses", "spare_parts", "body_works"
    )
    for k, v in tc.items():
        if isinstance(k, str) and (k.startswith("remark_") or k.startswith("param_") or k.startswith("custom_") or k in transport_cm_keys):
            custom_metrics_dict[k] = v
    if students_count > 0 or raw_sc is not None or "students_count_income" in custom_metrics_dict or "students_count_fee" in custom_metrics_dict:
        custom_metrics_dict["students_count_income"] = str(students_count)
        custom_metrics_dict["students_count_fee"] = str(students_count)
    if staff_count > 0 or raw_sf is not None or "staff_count_income" in custom_metrics_dict:
        custom_metrics_dict["staff_count_income"] = str(staff_count)
    custom_metrics_json = json.dumps(custom_metrics_dict)

    tc_sql = """
    INSERT INTO transport_census_entries (
        period_id, branch, vehicles_count, passengers_count, students_count, staff_count,
        approved_kms, actual_kms, additional_kms, excess_kms_rps, excess_km_billed_rps,
        fuel_expenses, diesel_litres, fc_cost, statutory_cost,
        repair_maintenance_cost, other_cost, cctv_replacement, employee_cost, parking_fastag, emi_cost, total_expenses,
        fee_demand, fee_discount, fee_collected, fee_unpaid,
        rps_monthly_billing, staff_travel_deduction, additional_kms_billed_rps, additional_kms_others_billing, cab_billing, cumulative_income,
        approved_budget, cumulative_budget_spent, balance,
        service_tickets_raised, service_tickets_closed, service_tickets_open,
        quality_issues_received, quality_issues_closed, quality_issues_open,
        statutory_compliance, incidents_count,
        per_student_cost_expenses, per_student_fee_year, demand_per_km_day, km_per_veh_day,
        fuel_cost_per_km, diesel_per_100km, remarks, custom_metrics
    ) VALUES (
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s, %s,
        %s, %s,
        %s, %s, %s, %s,
        %s, %s, %s, %s
    )
    ON CONFLICT (period_id, branch) DO UPDATE SET
        vehicles_count = EXCLUDED.vehicles_count,
        passengers_count = EXCLUDED.passengers_count,
        students_count = EXCLUDED.students_count,
        staff_count = EXCLUDED.staff_count,
        approved_kms = EXCLUDED.approved_kms,
        actual_kms = EXCLUDED.actual_kms,
        additional_kms = EXCLUDED.additional_kms,
        excess_kms_rps = EXCLUDED.excess_kms_rps,
        excess_km_billed_rps = EXCLUDED.excess_km_billed_rps,
        fuel_expenses = EXCLUDED.fuel_expenses,
        diesel_litres = EXCLUDED.diesel_litres,
        fc_cost = EXCLUDED.fc_cost,
        statutory_cost = EXCLUDED.statutory_cost,
        repair_maintenance_cost = EXCLUDED.repair_maintenance_cost,
        other_cost = EXCLUDED.other_cost,
        cctv_replacement = EXCLUDED.cctv_replacement,
        employee_cost = EXCLUDED.employee_cost,
        parking_fastag = EXCLUDED.parking_fastag,
        emi_cost = EXCLUDED.emi_cost,
        total_expenses = EXCLUDED.total_expenses,
        fee_demand = EXCLUDED.fee_demand,
        fee_discount = EXCLUDED.fee_discount,
        fee_collected = EXCLUDED.fee_collected,
        fee_unpaid = EXCLUDED.fee_unpaid,
        rps_monthly_billing = EXCLUDED.rps_monthly_billing,
        staff_travel_deduction = EXCLUDED.staff_travel_deduction,
        additional_kms_billed_rps = EXCLUDED.additional_kms_billed_rps,
        additional_kms_others_billing = EXCLUDED.additional_kms_others_billing,
        cab_billing = EXCLUDED.cab_billing,
        cumulative_income = EXCLUDED.cumulative_income,
        approved_budget = EXCLUDED.approved_budget,
        cumulative_budget_spent = EXCLUDED.cumulative_budget_spent,
        balance = EXCLUDED.balance,
        service_tickets_raised = EXCLUDED.service_tickets_raised,
        service_tickets_closed = EXCLUDED.service_tickets_closed,
        service_tickets_open = EXCLUDED.service_tickets_open,
        quality_issues_received = EXCLUDED.quality_issues_received,
        quality_issues_closed = EXCLUDED.quality_issues_closed,
        quality_issues_open = EXCLUDED.quality_issues_open,
        statutory_compliance = EXCLUDED.statutory_compliance,
        incidents_count = EXCLUDED.incidents_count,
        per_student_cost_expenses = EXCLUDED.per_student_cost_expenses,
        per_student_fee_year = EXCLUDED.per_student_fee_year,
        demand_per_km_day = EXCLUDED.demand_per_km_day,
        km_per_veh_day = EXCLUDED.km_per_veh_day,
        fuel_cost_per_km = EXCLUDED.fuel_cost_per_km,
        diesel_per_100km = EXCLUDED.diesel_per_100km,
        remarks = EXCLUDED.remarks,
        custom_metrics = CASE WHEN EXCLUDED.custom_metrics IS NOT NULL AND EXCLUDED.custom_metrics::text != '{}' THEN EXCLUDED.custom_metrics ELSE transport_census_entries.custom_metrics END;
    """
    cur.execute(tc_sql, (
        period_id, b_val, vehicles_count, passengers_count, students_count, staff_count,
        approved_kms, actual_kms, additional_kms, excess_kms_rps, excess_km_billed_rps,
        fuel_expenses, diesel_litres, fc_cost, statutory_cost,
        repair_maintenance_cost, other_cost, cctv_replacement, employee_cost, parking_fastag, emi_cost, total_expenses,
        fee_demand, fee_discount, fee_collected, fee_unpaid,
        rps_monthly_billing, staff_travel_deduction, additional_kms_billed_rps, additional_kms_others_billing, cab_billing, cumulative_income,
        approved_budget, cumulative_budget_spent, balance,
        service_tickets_raised, service_tickets_closed, service_tickets_open,
        quality_issues_received, quality_issues_closed, quality_issues_open,
        statutory_compliance, incidents_count,
        per_student_cost_expenses, per_student_fee_year, demand_per_km_day, km_per_veh_day,
        fuel_cost_per_km, diesel_per_100km, remarks, custom_metrics_json
    ))
    sync_fleet_census(cur, period_id, b_val)


@app.post("/api/workstation/batch-save")
@app.post("/api/batch-entry")
def batch_save_workstation_data(req: BatchSaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                if req.operating_days is not None:
                    cur.execute("UPDATE billing_periods SET operating_days = %s WHERE id = %s", (req.operating_days, req.period_id))
                
                mod = req.module or "food"
                branch = req.branch or "Common"
                for item in req.entries:
                    upsert_sql = """
                    INSERT INTO monthly_expense_entries (module, period_id, cost_head_id, vendor_id, amount, remarks, branch, updated_at)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (module, period_id, cost_head_id, branch)
                    DO UPDATE SET
                        amount = EXCLUDED.amount,
                        vendor_id = EXCLUDED.vendor_id,
                        remarks = EXCLUDED.remarks,
                        updated_at = CURRENT_TIMESTAMP;
                    """
                    cur.execute(upsert_sql, (mod, req.period_id, item.cost_head_id, item.vendor_id, item.amount, item.remarks, branch))
                    if mod == "transport":
                        sync_fleet_expenses(cur, req.period_id, branch)

                # Update Hostel Census & Operational Metrics
                if req.hostel_census:
                    compute_and_upsert_hostel_census(cur, req.period_id, req.hostel_census)

                # Update Transport Census & Fleet Metrics
                if req.transport_census:
                    is_multi_branch = isinstance(req.transport_census, dict) and any(b in req.transport_census for b in ["Common", "RPS", "KPM", "University"])
                    if is_multi_branch:
                        for b_name in ["Common", "RPS", "KPM", "University"]:
                            b_data = req.transport_census.get(b_name)
                            if isinstance(b_data, dict) and b_data:
                                compute_and_upsert_transport_census(cur, req.period_id, b_data, branch=b_name)
                    else:
                        tc_branch = req.transport_census.get("branch") if isinstance(req.transport_census, dict) else branch
                        compute_and_upsert_transport_census(cur, req.period_id, req.transport_census, branch=tc_branch or branch)

                # Update any edited Cost Head descriptions / names
                if req.updated_cost_heads:
                    for ch in req.updated_cost_heads:
                        if ch.get("id") and ch.get("name"):
                            cur.execute("UPDATE cost_heads SET name = %s WHERE id = %s", (ch["name"].strip(), ch["id"]))

                # Update any edited Category names
                if req.updated_categories:
                    for cat in req.updated_categories:
                        if cat.get("id") and cat.get("name"):
                            cur.execute("UPDATE expense_categories SET name = %s WHERE id = %s", (cat["name"].strip(), cat["id"]))

                conn.commit()
                return {"status": "success", "message": f"Successfully committed batch for period ID {req.period_id}"}
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/workstation/spreadsheet-save")
def spreadsheet_save_all(req: SpreadsheetSaveRequest):
    """
    Saves multi-month spreadsheet data, inline line item text edits, category renames,
    added rows and period entries in a single atomic transaction.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                mod = req.module or "food"
                branch = req.branch or "Common"

                # 1. Update edited Cost Head names/descriptions
                if req.updated_cost_heads:
                    for ch in req.updated_cost_heads:
                        if ch.get("id") and ch.get("name"):
                            cur.execute("UPDATE cost_heads SET name = %s WHERE id = %s", (ch["name"].strip(), ch["id"]))

                # 2. Update edited Category names
                if req.updated_categories:
                    for cat in req.updated_categories:
                        if cat.get("id") and cat.get("name"):
                            cur.execute("UPDATE expense_categories SET name = %s WHERE id = %s", (cat["name"].strip(), cat["id"]))

                # 3. Insert newly added cost heads
                created_cost_heads = {}
                if req.new_cost_heads:
                    for nch in req.new_cost_heads:
                        cat_id = nch.get("category_id")
                        name = (nch.get("name") or "").strip()
                        temp_id = str(nch.get("temp_id") or "")
                        if cat_id and name:
                            clean_code = "CH_" + re.sub(r'[^a-zA-Z0-9]+', '_', name).strip('_').upper()[:16]
                            cur.execute("""
                                INSERT INTO cost_heads (category_id, name, code, is_active, display_order)
                                VALUES (%s, %s, %s, true, 99)
                                RETURNING id;
                            """, (cat_id, name, clean_code))
                            new_row = cur.fetchone()
                            if new_row:
                                created_cost_heads[temp_id] = new_row[0]

                # 4. Save multi-period entries
                if req.entries_by_period:
                    for p_id_str, items in req.entries_by_period.items():
                        try:
                            p_id = int(p_id_str)
                            for it in items:
                                ch_id = it.get("cost_head_id")
                                if str(ch_id) in created_cost_heads:
                                    ch_id = created_cost_heads[str(ch_id)]
                                if ch_id is not None:
                                    amt = float(it.get("amount") or 0.0)
                                    remarks = str(it.get("remarks") or "")
                                    item_branch = it.get("branch") or branch
                                    cur.execute("""
                                        INSERT INTO monthly_expense_entries (module, period_id, cost_head_id, amount, remarks, branch, updated_at)
                                        VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                                        ON CONFLICT (module, period_id, cost_head_id, branch)
                                        DO UPDATE SET
                                            amount = EXCLUDED.amount,
                                            remarks = EXCLUDED.remarks,
                                            updated_at = CURRENT_TIMESTAMP;
                                    """, (mod, p_id, ch_id, amt, remarks, item_branch))
                        except (ValueError, TypeError):
                            continue

                # 6. Save multi-period hostel census (for hostel module)
                if req.hostel_census_by_period:
                    for p_id_str, hc_data in req.hostel_census_by_period.items():
                        try:
                            p_id = int(p_id_str)
                            if hc_data:
                                compute_and_upsert_hostel_census(cur, p_id, hc_data)
                        except Exception as h_err:
                            print(f"[Hostel Census Save Notice] period {p_id_str}: {h_err}")

                # 7. Save multi-period transport census (for transport module)
                if req.transport_census_by_period:
                    for p_id_str, tc_data in req.transport_census_by_period.items():
                        try:
                            p_id = int(p_id_str)
                            if tc_data:
                                tc_branch = tc_data.get("branch") or branch
                                compute_and_upsert_transport_census(cur, p_id, tc_data, branch=tc_branch)
                        except Exception as t_err:
                            print(f"[Transport Census Save Notice] period {p_id_str}: {t_err}")

                conn.commit()
                return {
                    "status": "success",
                    "message": "All spreadsheet rows, text edits, formulas and monthly entries saved to database successfully!",
                    "created_cost_heads": created_cost_heads
                }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/hostel-census/{period_id}")
def save_hostel_census_direct(period_id: int, req: Dict[str, Any]):
    """
    Direct endpoint to calculate and save hostel census & operational metrics for a specific period.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                compute_and_upsert_hostel_census(cur, period_id, req)
                conn.commit()
                row = db.execute_query(
                    "SELECT * FROM hostel_census_entries WHERE period_id = %s;",
                    (period_id,),
                    fetch_all=False
                )
                clean_row = {}
                if row:
                    clean_row = {
                        k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                        for k, v in row.items()
                    }
                return {
                    "status": "success",
                    "message": f"Hostel census parameters & formulas saved successfully for period {period_id}",
                    "period_id": period_id,
                    "data": clean_row
                }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/hostel-census-bulk")
def save_hostel_census_bulk(req: Dict[str, Any]):
    """
    Bulk endpoint to save multiple periods in the multi-month hostel ledger in one transaction.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                months_data = req.get("months") or req
                updated_periods = []
                for p_id_str, data in months_data.items():
                    try:
                        p_id = int(p_id_str)
                        if isinstance(data, dict):
                            compute_and_upsert_hostel_census(cur, p_id, data)
                            updated_periods.append(p_id)
                    except (ValueError, TypeError):
                        continue
                conn.commit()
                return {
                    "status": "success",
                    "message": f"Saved {len(updated_periods)} hostel operational month(s) successfully",
                    "updated_periods": updated_periods
                }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



def _build_hostel_daily_occupancy_payload():
    inst_rows = db.execute_query(
        "SELECT id, s_no, institute, boys, girls, remarks, updated_date, updated_at FROM hostel_daily_institute_occupancy ORDER BY s_no, id;",
        fetch_all=True
    ) or []
    bed_rows = db.execute_query(
        "SELECT id, s_no, metric_key, metric_label, boys, girls, remarks, updated_date, updated_at FROM hostel_daily_bed_summary ORDER BY s_no, id;",
        fetch_all=True
    ) or []

    total_boys = sum(int(r.get("boys") or 0) for r in inst_rows)
    total_girls = sum(int(r.get("girls") or 0) for r in inst_rows)
    grand_total = total_boys + total_girls

    institutes = []
    for idx, r in enumerate(inst_rows, start=1):
        b = int(r.get("boys") or 0)
        g = int(r.get("girls") or 0)
        t = b + g
        pct = round((t / grand_total) * 100) if grand_total > 0 else 0
        institutes.append({
            "id": r.get("id"),
            "s_no": int(r.get("s_no") or idx),
            "institute": r.get("institute") or "",
            "boys": b,
            "girls": g,
            "total": t,
            "pct": pct,
            "remarks": str(r.get("remarks") or ""),
            "updated_date": str(r.get("updated_date") or ""),
            "updated_at": str(r.get("updated_at") or ""),
        })

    bed_map = {}
    bed_summary = []
    for idx, r in enumerate(bed_rows, start=1):
        b = int(r.get("boys") or 0)
        g = int(r.get("girls") or 0)
        key = r.get("metric_key") or ""
        bed_map[key] = {"boys": b, "girls": g, "total": b + g}
        bed_summary.append({
            "id": r.get("id"),
            "s_no": int(r.get("s_no") or idx),
            "metric_key": key,
            "metric_label": r.get("metric_label") or key,
            "boys": b,
            "girls": g,
            "total": b + g,
            "remarks": str(r.get("remarks") or ""),
            "updated_date": str(r.get("updated_date") or ""),
            "updated_at": str(r.get("updated_at") or ""),
        })

    bc_boys = (bed_map.get("college_bc", {}).get("boys", 0)
               + bed_map.get("college_sports_bc", {}).get("boys", 0)
               + bed_map.get("school_students_bc", {}).get("boys", 0))
    bc_girls = (bed_map.get("college_bc", {}).get("girls", 0)
                + bed_map.get("college_sports_bc", {}).get("girls", 0)
                + bed_map.get("school_students_bc", {}).get("girls", 0))
    occ_boys = (bed_map.get("college_students_occ", {}).get("boys", 0)
                + bed_map.get("staff_occ", {}).get("boys", 0)
                + bed_map.get("college_sports_occ", {}).get("boys", 0)
                + bed_map.get("kpm_hostel_staff_occ", {}).get("boys", 0)
                + bed_map.get("school_students_occ", {}).get("boys", 0))
    occ_girls = (bed_map.get("college_students_occ", {}).get("girls", 0)
                 + bed_map.get("staff_occ", {}).get("girls", 0)
                 + bed_map.get("college_sports_occ", {}).get("girls", 0)
                 + bed_map.get("kpm_hostel_staff_occ", {}).get("girls", 0)
                 + bed_map.get("school_students_occ", {}).get("girls", 0))

    latest_date = ""
    latest_at = ""
    for r in inst_rows + bed_rows:
        d = str(r.get("updated_date") or "")
        a = str(r.get("updated_at") or "")
        if d > latest_date:
            latest_date = d
        if a > latest_at:
            latest_at = a

    return {
        "institutes": institutes,
        "institutes_totals": {"boys": total_boys, "girls": total_girls, "total": grand_total},
        "bed_summary": bed_summary,
        "summary_totals": {
            "bed_capacity": {"boys": bc_boys, "girls": bc_girls, "total": bc_boys + bc_girls},
            "occ_total": {"boys": occ_boys, "girls": occ_girls, "total": occ_boys + occ_girls},
            "vacant": {
                "boys": bc_boys - occ_boys,
                "girls": bc_girls - occ_girls,
                "total": (bc_boys + bc_girls) - (occ_boys + occ_girls),
            },
        },
        "updated_date": latest_date or str(date.today()),
        "updated_at": latest_at,
    }


@app.get("/api/hostel/daily-occupancy")
def get_hostel_daily_occupancy():
    """
    Returns the daily (non-month-scoped) Institute Wise Occupied and Bed Capacity/Occupancy summary.
    """
    try:
        return _build_hostel_daily_occupancy_payload()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/hostel/daily-occupancy")
def save_hostel_daily_occupancy(req: Dict[str, Any]):
    """
    Saves daily (non-month-scoped) Institute Wise Occupied and Bed Capacity/Occupancy summary.
    """
    try:
        institutes = req.get("institutes") or []
        bed_summary = req.get("bed_summary") or []
        updated_date = str(req.get("updated_date") or date.today())

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                if isinstance(institutes, list):
                    cur.execute("DELETE FROM hostel_daily_institute_occupancy;")
                    for idx, item in enumerate(institutes, start=1):
                        inst_name = str(item.get("institute") or "").strip()
                        if not inst_name:
                            continue
                        boys = int(float(item.get("boys") or 0))
                        girls = int(float(item.get("girls") or 0))
                        s_no = int(item.get("s_no") or idx)
                        item_remarks = str(item.get("remarks") or "").strip()
                        cur.execute(
                            """
                            INSERT INTO hostel_daily_institute_occupancy (s_no, institute, boys, girls, remarks, updated_date, updated_at)
                            VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (institute) DO UPDATE SET
                                s_no = EXCLUDED.s_no,
                                boys = EXCLUDED.boys,
                                girls = EXCLUDED.girls,
                                remarks = EXCLUDED.remarks,
                                updated_date = EXCLUDED.updated_date,
                                updated_at = CURRENT_TIMESTAMP;
                            """,
                            (s_no, inst_name, boys, girls, item_remarks, updated_date),
                        )

                if isinstance(bed_summary, list) and len(bed_summary) > 0:
                    for idx, item in enumerate(bed_summary, start=1):
                        m_key = str(item.get("metric_key") or "").strip()
                        m_label = str(item.get("metric_label") or m_key).strip()
                        if not m_key:
                            continue
                        boys = int(float(item.get("boys") or 0))
                        girls = int(float(item.get("girls") or 0))
                        s_no = int(item.get("s_no") or idx)
                        item_remarks = str(item.get("remarks") or "").strip()
                        cur.execute(
                            """
                            INSERT INTO hostel_daily_bed_summary (s_no, metric_key, metric_label, boys, girls, remarks, updated_date, updated_at)
                            VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (metric_key) DO UPDATE SET
                                s_no = EXCLUDED.s_no,
                                metric_label = EXCLUDED.metric_label,
                                boys = EXCLUDED.boys,
                                girls = EXCLUDED.girls,
                                remarks = EXCLUDED.remarks,
                                updated_date = EXCLUDED.updated_date,
                                updated_at = CURRENT_TIMESTAMP;
                            """,
                            (s_no, m_key, m_label, boys, girls, item_remarks, updated_date),
                        )
                conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)

        payload = _build_hostel_daily_occupancy_payload()
        payload["status"] = "success"
        payload["message"] = "Daily Institute Wise Occupied & Bed Summary saved successfully"
        return payload
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/hostel/budget-tracking")
def get_hostel_budget_tracking():
    """
    Returns the official 9-head Hostel Budget Tracking Summary directly from PostgreSQL.
    Includes self-healing schema sync and graceful fallback to ensure it never throws 500.
    """
    months = [
        "sep_25_actual", "oct_26_actual", "nov_26_actual", "dec_26_actual",
        "jan_27_actual", "feb_27_actual", "mar_27_actual", "apr_27_actual",
        "may_27_actual", "jun_27_actual", "jul_27_actual", "aug_27_actual",
        "sep_27_actual"
    ]
    canonical_heads = [
        {"s_no": 1, "budget_head": "Rent", "sanctioned_amount": 84762516.0, "month_limit": 10595314.5, "oct_26_actual": 8725551.0},
        {"s_no": 2, "budget_head": "Printing & Stationary Expenses", "sanctioned_amount": 15000.0, "month_limit": 1875.0, "oct_26_actual": 0.0},
        {"s_no": 3, "budget_head": "Rates & Taxes", "sanctioned_amount": 731612.0, "month_limit": 91451.5, "oct_26_actual": 0.0},
        {"s_no": 4, "budget_head": "Employee Cost", "sanctioned_amount": 15402907.0, "month_limit": 1925363.38, "oct_26_actual": 846146.0},
        {"s_no": 5, "budget_head": "Hostel Management Services", "sanctioned_amount": 30490064.0, "month_limit": 3811258.0, "oct_26_actual": 2281856.0},
        {"s_no": 6, "budget_head": "Utility", "sanctioned_amount": 32893042.0, "month_limit": 4111630.25, "oct_26_actual": 9424.0},
        {"s_no": 7, "budget_head": "Laundry Expenses", "sanctioned_amount": 11728517.0, "month_limit": 1466064.63, "oct_26_actual": 1075076.0},
        {"s_no": 8, "budget_head": "Repairs and Maintenance", "sanctioned_amount": 5425960.0, "month_limit": 678245.0, "oct_26_actual": 485064.0},
        {"s_no": 9, "budget_head": "Events", "sanctioned_amount": 4000000.0, "month_limit": 500000.0, "oct_26_actual": 0.0}
    ]
    try:
        try:
            rows = db.execute_query("SELECT * FROM hostel_budget_tracking ORDER BY s_no ASC")
        except Exception as q_err:
            print(f"[Hostel Budget Query Notice] {q_err}. Attempting self-healing schema creation...")
            try:
                ensure_schema_compatibility()
                rows = db.execute_query("SELECT * FROM hostel_budget_tracking ORDER BY s_no ASC")
            except Exception as retry_err:
                print(f"[Hostel Budget Retry Notice] {retry_err}")
                rows = []

        if not rows:
            data = []
            for h in canonical_heads:
                row_dict = {m: 0.0 for m in months}
                row_dict.update(h)
                data.append(row_dict)
        else:
            data = []
            for r in rows:
                data.append({
                    k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                    for k, v in r.items()
                })

        monthly_totals = {
            m: sum(float(r.get(m) or 0) for r in data)
            for m in months
        }

        return {
            "status": "success",
            "items": data,
            "total_sanctioned": sum(float(r.get("sanctioned_amount") or 0) for r in data),
            "total_month_limit": sum(float(r.get("month_limit") or 0) for r in data),
            "monthly_totals": monthly_totals,
            "total_oct_26_actual": monthly_totals.get("oct_26_actual", 0.0),
            "total_nov_26_actual": monthly_totals.get("nov_26_actual", 0.0)
        }
    except Exception as e:
        print(f"[get_hostel_budget_tracking Fallback] {e}")
        fallback_data = []
        for h in canonical_heads:
            row_dict = {m: 0.0 for m in months}
            row_dict.update(h)
            fallback_data.append(row_dict)
        return {
            "status": "success",
            "items": fallback_data,
            "total_sanctioned": 185449618.0,
            "total_month_limit": 23181202.0,
            "monthly_totals": {"oct_26_actual": 13423117.0},
            "total_oct_26_actual": 13423117.0,
            "total_nov_26_actual": 0.0
        }

@app.get("/api/transport/branches")
def get_transport_branches():
    """
    Returns available operating transport branches / fleets.
    """
    return {
        "branches": [
            {"id": "all", "code": "all", "label": "All Branches (Consolidated)", "description": "Consolidated fleet metrics across all institutions", "icon": "🏢"},
            {"id": "RPS", "code": "RPS", "label": "RPS Branch", "description": "Rathinam Public School Fleet", "icon": "🏫"},
            {"id": "KPM", "code": "KPM", "label": "KPM Branch", "description": "KPM Matriculation Fleet", "icon": "🏫"},
            {"id": "Common", "code": "Common", "label": "Common", "description": "Central Campus Shared Fleet", "icon": "🚌"},
            {"id": "University", "code": "University", "label": "University Fleet", "description": "Rathinam University Main Fleet", "icon": "🎓"},
        ]
    }

def _transport_budget_canonical_rank(branch: Optional[str], param_name: Optional[str], is_total: bool = False) -> int:
    b = str(branch or "").strip().lower()
    p = str(param_name or "").strip().lower()
    if is_total or p == "total expenses":
        return 9 if b == "university" else 7
    if "emi" in p:
        return 10 if b == "university" else 8
    if "fuel" in p:
        return 1
    if p.startswith("fc") or " fc " in p:
        return 2
    if "statutory" in p:
        return 3
    if "repair" in p or "maintenance" in p:
        return 4
    if b == "university":
        if "cctv" in p:
            return 5
        if "parking" in p or "fastag" in p:
            return 6
        if "employee" in p or "driver" in p:
            return 7
        if "other" in p:
            return 8
    else:
        if "other" in p:
            return 5
        if "employee" in p or "driver" in p:
            return 6
    return 50


@app.get("/api/transport/budget-tracking")
def get_transport_budget_tracking(branch: Optional[str] = None):
    """
    Returns the official Sanctioned Budget Parameters & Allocation per operating fleet branch directly from PostgreSQL.
    """
    try:
        sql = "SELECT * FROM transport_budget_tracking"
        params = []
        if branch and branch != "all":
            sql += " WHERE branch = %s"
            params.append(branch)
        sql += " ORDER BY branch, display_order ASC, id ASC;"
        
        rows = db.execute_query(sql, tuple(params) if params else None)
        
        budgets = {}
        for r in rows:
            b = r.get("branch")
            if b not in budgets:
                budgets[b] = {
                    "branch": b,
                    "sanctioned": 0.0,
                    "lineItems": []
                }
            item = {
                "id": r.get("id"),
                "param": r.get("param_name"),
                "amount": float(r.get("sanctioned_amount") or 0.0),
                "order": r.get("display_order"),
                "color": r.get("color"),
                "bg": r.get("bg"),
                "isTotal": bool(r.get("is_total")),
                "isBlank": bool(r.get("is_blank"))
            }
            budgets[b]["lineItems"].append(item)
            if item["isTotal"]:
                budgets[b]["sanctioned"] = item["amount"]
            elif "emi" in str(item["param"] or "").lower():
                budgets[b]["emiSanctioned"] = budgets[b].get("emiSanctioned", 0.0) + item["amount"]
        for b_key, b_obj in budgets.items():
            b_obj["lineItems"].sort(key=lambda it: (_transport_budget_canonical_rank(b_key, it.get("param"), it.get("isTotal")), int(it.get("order") or 999), int(it.get("id") or 0)))
                
        return {
            "status": "success",
            "budgets": budgets,
            "branch": branch
        }
    except Exception as e:
        print(f"[get_transport_budget_tracking Error] {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/transport/budget-tracking")
def update_transport_budget_tracking(req: Dict[str, Any]):
    """
    Updates the Sanctioned Budget parameter amounts for a specific branch or bulk branches.
    Auto-computes Total Expenses, updates both transport_budget_tracking and dedicated per-fleet
    tables (transport_budget_rps, transport_budget_kpm, transport_budget_common, transport_budget_university),
    and syncs approved_budget and balance to transport_census_entries.
    """
    conn = db.get_db_connection()
    try:
        with conn.cursor() as cur:
            all_budgets = req.get("budgets")
            if all_budgets and isinstance(all_budgets, dict):
                # Bulk update across multiple or all branches
                updated_branches = {}
                for b_name, b_info in all_budgets.items():
                    if isinstance(b_info, list):
                        items = b_info
                    elif isinstance(b_info, dict):
                        items = b_info if isinstance(b_info, list) else (b_info.get("lineItems") or b_info.get("line_items") or [])
                    else:
                        items = []
                    if not items:
                        continue
                    persisted_items = [
                        it for it in items
                        if str(it.get("param") or it.get("param_name") or "").strip().lower() != "total emi"
                        and not (it.get("isEmiTotal") or it.get("is_emi_total"))
                    ]
                    c_total = sum(
                        float(_clean_num(it.get("amount", 0.0)))
                        for it in persisted_items
                        if not (it.get("isTotal") or it.get("is_total"))
                        and "emi" not in str(it.get("param") or it.get("param_name") or "").lower()
                    )
                    
                    # Update consolidated table
                    for it in persisted_items:
                        p_name = it.get("param") or it.get("param_name")
                        is_tot = bool(it.get("isTotal") or it.get("is_total"))
                        is_blk = False if str(p_name or "").strip().upper() == "EMI" else bool(it.get("isBlank") or it.get("is_blank"))
                        amt = c_total if is_tot else float(_clean_num(it.get("amount", 0.0)))
                        cur.execute("""
                            INSERT INTO transport_budget_tracking (
                                branch, param_name, sanctioned_amount, display_order, color, bg, is_total, is_blank, updated_at
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (branch, param_name) DO UPDATE SET
                                sanctioned_amount = EXCLUDED.sanctioned_amount,
                                is_blank = EXCLUDED.is_blank,
                                color = COALESCE(EXCLUDED.color, transport_budget_tracking.color),
                                bg = COALESCE(EXCLUDED.bg, transport_budget_tracking.bg),
                                updated_at = CURRENT_TIMESTAMP;
                        """, (
                            b_name, p_name, amt,
                            int(it.get("order") or it.get("display_order") or 1),
                            it.get("color") or "#3b82f6", it.get("bg") or "#eff6ff", is_tot, is_blk
                        ))
                    
                    # Update dedicated per-fleet table
                    ded_tbl = f"transport_budget_{b_name.lower()}"
                    try:
                        for it in persisted_items:
                            p_name = it.get("param") or it.get("param_name")
                            is_tot = bool(it.get("isTotal") or it.get("is_total"))
                            is_blk = False if str(p_name or "").strip().upper() == "EMI" else bool(it.get("isBlank") or it.get("is_blank"))
                            amt = c_total if is_tot else float(_clean_num(it.get("amount", 0.0)))
                            cur.execute(f"""
                                INSERT INTO {ded_tbl} (
                                    param_name, sanctioned_amount, display_order, color, bg, is_total, is_blank, updated_at
                                ) VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                                ON CONFLICT (param_name) DO UPDATE SET
                                    sanctioned_amount = EXCLUDED.sanctioned_amount,
                                    is_blank = EXCLUDED.is_blank,
                                    color = COALESCE(EXCLUDED.color, {ded_tbl}.color),
                                    bg = COALESCE(EXCLUDED.bg, {ded_tbl}.bg),
                                    updated_at = CURRENT_TIMESTAMP;
                            """, (
                                p_name, amt,
                                int(it.get("order") or it.get("display_order") or 1),
                                it.get("color") or "#3b82f6", it.get("bg") or "#eff6ff", is_tot, is_blk
                            ))
                    except Exception as de:
                        print(f"[{ded_tbl} bulk sync notice] {de}")
                    
                    # Update transport_census_entries
                    cur.execute("""
                        UPDATE transport_census_entries
                        SET approved_budget = %s,
                            balance = %s - cumulative_budget_spent
                        WHERE branch = %s;
                    """, (c_total, c_total, b_name))
                    updated_branches[b_name] = c_total
                
                conn.commit()
                return {
                    "status": "success",
                    "message": f"Successfully updated and saved all fleet budget tables: {list(updated_branches.keys())}",
                    "updated_branches": updated_branches
                }

            # Single branch update
            branch = req.get("branch")
            line_items = req.get("lineItems") or req.get("line_items") or []
            
            if not branch or branch == "all":
                raise HTTPException(status_code=400, detail="Specific branch required (University, RPS, KPM, Common)")
            
            if not line_items:
                raise HTTPException(status_code=400, detail="lineItems list is required")
                
            persisted_line_items = [
                item for item in line_items
                if str(item.get("param") or item.get("param_name") or "").strip().lower() != "total emi"
                and not (item.get("isEmiTotal") or item.get("is_emi_total"))
            ]

            # 1. Calculate new non-EMI Total Expenses (EMI stays separate from operational expenses)
            computed_total = 0.0
            for item in persisted_line_items:
                p_name = item.get("param") or item.get("param_name")
                is_total = bool(item.get("isTotal") or item.get("is_total"))
                is_emi = not is_total and "emi" in str(p_name or "").lower()
                if not is_total and not is_emi:
                    amt = float(_clean_num(item.get("amount", 0.0)))
                    computed_total += amt
            
            # 2. Update each line item in consolidated transport_budget_tracking
            for item in persisted_line_items:
                p_name = item.get("param") or item.get("param_name")
                is_total = bool(item.get("isTotal") or item.get("is_total"))
                is_blank = False if str(p_name or "").strip().upper() == "EMI" else bool(item.get("isBlank") or item.get("is_blank"))
                amt = computed_total if is_total else float(_clean_num(item.get("amount", 0.0)))
                    
                cur.execute("""
                    INSERT INTO transport_budget_tracking (
                        branch, param_name, sanctioned_amount, display_order, color, bg, is_total, is_blank, updated_at
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (branch, param_name) DO UPDATE SET
                        sanctioned_amount = EXCLUDED.sanctioned_amount,
                        is_blank = EXCLUDED.is_blank,
                        color = COALESCE(EXCLUDED.color, transport_budget_tracking.color),
                        bg = COALESCE(EXCLUDED.bg, transport_budget_tracking.bg),
                        updated_at = CURRENT_TIMESTAMP;
                """, (
                    branch,
                    p_name,
                    amt,
                    int(item.get("order") or item.get("display_order") or 1),
                    item.get("color") or "#3b82f6",
                    item.get("bg") or "#eff6ff",
                    is_total,
                    is_blank
                ))
            
            # 2b. Update dedicated per-fleet table: transport_budget_<branch>
            dedicated_tbl = f"transport_budget_{branch.lower()}"
            try:
                for item in persisted_line_items:
                    p_name = item.get("param") or item.get("param_name")
                    is_total = bool(item.get("isTotal") or item.get("is_total"))
                    is_blank = False if str(p_name or "").strip().upper() == "EMI" else bool(item.get("isBlank") or item.get("is_blank"))
                    amt = computed_total if is_total else float(_clean_num(item.get("amount", 0.0)))
                    cur.execute(f"""
                        INSERT INTO {dedicated_tbl} (
                            param_name, sanctioned_amount, display_order, color, bg, is_total, is_blank, updated_at
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (param_name) DO UPDATE SET
                            sanctioned_amount = EXCLUDED.sanctioned_amount,
                            is_blank = EXCLUDED.is_blank,
                            color = COALESCE(EXCLUDED.color, {dedicated_tbl}.color),
                            bg = COALESCE(EXCLUDED.bg, {dedicated_tbl}.bg),
                            updated_at = CURRENT_TIMESTAMP;
                    """, (
                        p_name,
                        amt,
                        int(item.get("order") or item.get("display_order") or 1),
                        item.get("color") or "#3b82f6",
                        item.get("bg") or "#eff6ff",
                        is_total,
                        is_blank
                    ))
            except Exception as de:
                print(f"[{dedicated_tbl} sync notice] {de}")

            # 3. Synchronize new approved_budget to transport_census_entries for this branch
            cur.execute("""
                UPDATE transport_census_entries
                SET approved_budget = %s,
                    balance = %s - cumulative_budget_spent
                WHERE branch = %s;
            """, (computed_total, computed_total, branch))
            
            conn.commit()
            
            return {
                "status": "success",
                "message": f"Successfully updated and locked budget in dedicated table {dedicated_tbl} and transport_budget_tracking (New Sanctioned Total: ₹{computed_total:,.2f})",
                "branch": branch,
                "sanctioned": computed_total,
                "table_name": dedicated_tbl
            }
    except Exception as e:
        try:
            conn.rollback()
        except Exception:
            pass
        print(f"[update_transport_budget_tracking Error] {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        db.release_db_connection(conn)

@app.get("/api/transport/budget/{branch_name}")
def get_dedicated_branch_budget_table(branch_name: str):
    """
    Returns the budget parameters directly from the dedicated per-fleet table
    (transport_budget_rps, transport_budget_kpm, transport_budget_common, transport_budget_university).
    """
    clean_b = branch_name.lower().strip()
    table_name = f"transport_budget_{clean_b}"
    try:
        rows = db.execute_query(f"SELECT * FROM {table_name} ORDER BY display_order ASC;")
        items = []
        sanctioned_total = 0.0
        emi_sanctioned = 0.0
        for r in rows:
            p_name = str(r.get("param_name") or "").strip()
            p_low = p_name.lower()
            if p_low == "total emi":
                continue
            is_emi = "emi" in p_low and not bool(r.get("is_total"))
            it = {
                "id": r.get("id"),
                "param": p_name,
                "amount": float(r.get("sanctioned_amount") or 0.0),
                "order": r.get("display_order"),
                "color": r.get("color"),
                "bg": r.get("bg"),
                "isTotal": bool(r.get("is_total")),
                "isBlank": False if is_emi else bool(r.get("is_blank"))
            }
            items.append(it)
            if is_emi:
                emi_sanctioned += it["amount"]
            elif not it["isTotal"]:
                sanctioned_total += it["amount"]

        for it in items:
            if it["isTotal"]:
                it["amount"] = sanctioned_total

        return {
            "status": "success",
            "branch": branch_name,
            "table_name": table_name,
            "sanctioned": sanctioned_total,
            "emiSanctioned": emi_sanctioned,
            "lineItems": items
        }
    except Exception as e:
        raise HTTPException(status_code=404, detail=f"Table {table_name} not found or query error: {str(e)}")

FLEET_KEY_MAP = {
    "kpm": "kpm",
    "kpm branch": "kpm",
    "rps": "rps",
    "rps branch": "rps",
    "university": "university",
    "university fleet": "university",
    "common": "common",
}


def get_fleet_table(prefix: str, branch: Optional[str]) -> Optional[str]:
    key = FLEET_KEY_MAP.get((branch or "").strip().lower())
    return f"{prefix}_{key}" if key else None


def sync_fleet_census(cur, period_id: int, branch: Optional[str]):
    tbl = get_fleet_table("transport_census", branch)
    if tbl:
        cur.execute(f"DELETE FROM {tbl} WHERE period_id = %s;", (period_id,))
        cur.execute(
            f"INSERT INTO {tbl} SELECT * FROM transport_census_entries WHERE period_id = %s AND LOWER(branch) = LOWER(%s);",
            (period_id, branch or "Common")
        )


def sync_fleet_vehicles(cur, period_id: int, branch: Optional[str]):
    tbl = get_fleet_table("transport_vehicles", branch)
    if tbl:
        cur.execute(f"DELETE FROM {tbl} WHERE period_id = %s;", (period_id,))
        cur.execute(
            f"INSERT INTO {tbl} SELECT * FROM transport_vehicle_entries WHERE period_id = %s AND LOWER(branch) = LOWER(%s);",
            (period_id, branch or "Common")
        )


def _norm_vehicle_key(vehicle_no: Optional[str]) -> str:
    return "".join(str(vehicle_no or "").strip().upper().split())


def _clone_transport_vehicles_to_period(cur, source_period_id: int, target_period_id: int, branch: str) -> int:
    """Clones a branch's full vehicle roster (zeroed monthly metrics) and syncs per-fleet vehicle & census tables."""
    cur.execute(
        """
        INSERT INTO transport_vehicle_entries (
            period_id, branch, vehicle_no, make, model, route, display_order, remarks,
            fuel_expenses, fc_cost, statutory_cost, repair_maintenance, parking_fastag,
            cctv_replacement, employee_cost, other_cost, total_expenses, diesel_litres, km_run, mileage
        )
        SELECT %s, %s, vehicle_no, make, model, COALESCE(route, ''), display_order, remarks,
            0.0, 0.0, 0.0, 0.0, 0.0,
            0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0
        FROM transport_vehicle_entries
        WHERE period_id = %s AND LOWER(branch) = LOWER(%s)
        ORDER BY display_order, id
        ON CONFLICT DO NOTHING;
        """,
        (target_period_id, branch, source_period_id, branch),
    )
    sync_fleet_vehicles(cur, target_period_id, branch)
    cur.execute(
        "SELECT COUNT(*) FROM transport_vehicle_entries WHERE period_id = %s AND LOWER(branch) = LOWER(%s);",
        (target_period_id, branch),
    )
    row = cur.fetchone()
    cnt = int(row[0] or 0) if row else 0
    if cnt > 0:
        cur.execute(
            """
            UPDATE transport_census_entries
            SET vehicles_count = %s
            WHERE period_id = %s AND LOWER(branch) = LOWER(%s);
            """,
            (f"{cnt} Buses", target_period_id, branch),
        )
        sync_fleet_census(cur, target_period_id, branch)
    return cnt


def sync_fleet_expenses(cur, period_id: int, branch: Optional[str]):
    tbl = get_fleet_table("transport_expenses", branch)
    if tbl:
        cur.execute(f"DELETE FROM {tbl} WHERE period_id = %s;", (period_id,))
        cur.execute(
            f"""
            INSERT INTO {tbl}
            SELECT id, period_id, cost_head_id, vendor_id, amount, status::text, remarks, recorded_by, audited_at, created_at, updated_at, module, branch
            FROM transport_expense_entries WHERE period_id = %s AND LOWER(branch) = LOWER(%s);
            """,
            (period_id, branch or "Common")
        )


@app.post("/api/transport/sync-fleet-tables")
def trigger_sync_transport_fleet_tables():
    """
    Filters all existing Transport data by fleet (KPM, RPS, University, Common) and
    updates all 16 dedicated per-fleet tables (budget, census, vehicles, expenses).
    """
    try:
        summary = migrate.sync_all_transport_fleet_tables()
        return {"status": "success", "message": "All 16 per-fleet Transport tables synced.", "summary": summary}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/transport/expenses/{fleet_name}")
def get_fleet_expenses(fleet_name: str, period_id: Optional[int] = None):
    """Returns expense entries from the dedicated per-fleet table (transport_expenses_{fleet})."""
    tbl = get_fleet_table("transport_expenses", fleet_name)
    if not tbl:
        raise HTTPException(status_code=400, detail=f"Unknown fleet: {fleet_name}")
    if period_id is not None:
        rows = db.execute_query(f"SELECT * FROM {tbl} WHERE period_id = %s ORDER BY id;", (period_id,))
    else:
        rows = db.execute_query(f"SELECT * FROM {tbl} ORDER BY period_id, id;")
    return {"status": "success", "fleet": fleet_name, "table": tbl, "data": rows}


@app.get("/api/transport/fleet/{fleet_name}/tables")
def get_fleet_all_tables(fleet_name: str, period_id: Optional[int] = None):
    """Returns all 4 dedicated tables (budget, census, vehicles, expenses) for a fleet."""
    key = FLEET_KEY_MAP.get((fleet_name or "").strip().lower())
    if not key:
        raise HTTPException(status_code=400, detail=f"Unknown fleet: {fleet_name}")
    budget_rows = db.execute_query(f"SELECT * FROM transport_budget_{key} ORDER BY display_order, id;")
    if period_id is not None:
        census_rows = db.execute_query(f"SELECT * FROM transport_census_{key} WHERE period_id = %s;", (period_id,))
        vehicle_rows = db.execute_query(f"SELECT * FROM transport_vehicles_{key} WHERE period_id = %s ORDER BY display_order, id;", (period_id,))
        expense_rows = db.execute_query(f"SELECT * FROM transport_expenses_{key} WHERE period_id = %s ORDER BY id;", (period_id,))
    else:
        census_rows = db.execute_query(f"SELECT * FROM transport_census_{key} ORDER BY period_id;")
        vehicle_rows = db.execute_query(f"SELECT * FROM transport_vehicles_{key} ORDER BY period_id, display_order, id;")
        expense_rows = db.execute_query(f"SELECT * FROM transport_expenses_{key} ORDER BY period_id, id;")
    return {
        "status": "success",
        "fleet": key,
        "tables": {
            f"transport_budget_{key}": budget_rows,
            f"transport_census_{key}": census_rows,
            f"transport_vehicles_{key}": vehicle_rows,
            f"transport_expenses_{key}": expense_rows,
        },
    }


@app.get("/api/transport-census/{period_id}")
def get_transport_census_direct(period_id: int, branch: Optional[str] = "Common"):
    """
    Returns the transport census entries & operational metrics for a specific period and branch
    from the branch's dedicated transport_census_{fleet} table (or transport_census_entries).
    """
    try:
        b_val = branch or "Common"
        fleet_tbl = get_fleet_table("transport_census", b_val)
        if fleet_tbl:
            row = db.execute_query(
                f"SELECT * FROM {fleet_tbl} WHERE period_id = %s;",
                (period_id,),
                fetch_all=False
            )
        else:
            row = db.execute_query(
                "SELECT * FROM transport_census_entries WHERE period_id = %s AND branch = %s;",
                (period_id, b_val),
                fetch_all=False
            )
        if not row:
            return {}
        clean = {
            k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
            for k, v in row.items()
        }
        c_metrics = row.get("custom_metrics") or {}
        if isinstance(c_metrics, str):
            try:
                c_metrics = json.loads(c_metrics)
            except Exception:
                c_metrics = {}
        if isinstance(c_metrics, dict):
            for ck, cv in c_metrics.items():
                if ck not in clean:
                    clean[ck] = cv
        return clean
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/transport-census/{period_id}")
def save_transport_census_direct(period_id: int, req: Dict[str, Any]):
    """
    Direct endpoint to calculate and save transport census & fleet operational metrics for a specific period.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                branch = req.get("branch") or "Common"
                compute_and_upsert_transport_census(cur, period_id, req, branch=branch)
                conn.commit()
                row = db.execute_query(
                    "SELECT * FROM transport_census_entries WHERE period_id = %s AND branch = %s;",
                    (period_id, branch),
                    fetch_all=False
                )
                clean_row = {}
                if row:
                    clean_row = {
                        k: (float(v) if isinstance(v, (int, float, Decimal)) and not isinstance(v, bool) else v)
                        for k, v in row.items()
                    }
                return {
                    "status": "success",
                    "message": f"Transport fleet parameters & formulas saved successfully for period {period_id} ({branch})",
                    "period_id": period_id,
                    "branch": branch,
                    "data": clean_row
                }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/transport-census-bulk")
def save_transport_census_bulk(req: Dict[str, Any]):
    """
    Bulk endpoint to save multiple periods in the transport fleet ledger in one transaction.
    """
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                branch = req.get("branch") or "Common"
                months_data = req.get("months") or req
                updated_periods = []
                for p_id_str, data in months_data.items():
                    if p_id_str == "branch":
                        continue
                    try:
                        p_id = int(p_id_str)
                        if isinstance(data, dict):
                            m_branch = data.get("branch") or branch
                            compute_and_upsert_transport_census(cur, p_id, data, branch=m_branch)
                            updated_periods.append(p_id)
                    except (ValueError, TypeError):
                        continue
                conn.commit()
                return {
                    "status": "success",
                    "message": f"Saved {len(updated_periods)} transport fleet month(s) successfully for branch {branch}",
                    "branch": branch,
                    "updated_periods": updated_periods
                }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------
# TRANSPORT VEHICLE-WISE FLEET EXPENSES & MILEAGE LEDGER API
# -------------------------------------------------------------

@app.get("/api/transport/vehicles")
def get_transport_vehicles(period_id: Optional[str] = None, branch: Optional[str] = "Common"):
    """
    Returns vehicle-wise fleet expense records, diesel consumption, KM run, and mileage
    for a given transport billing period (or 'all' periods consolidated) and branch.
    """
    try:
        b_filter = (branch or "Common").strip()
        is_all_periods = str(period_id).lower() == "all"

        if is_all_periods:
            if b_filter == "all":
                rows = db.execute_query(
                    """
                    SELECT 'all' AS period_id, tve.branch,
                           MAX(tve.vehicle_no) AS vehicle_no,
                           MAX(tve.make) AS make,
                           MAX(tve.model) AS model,
                           MAX(NULLIF(TRIM(COALESCE(tve.route, '')), '')) AS route,
                           SUM(tve.fuel_expenses) AS fuel_expenses,
                           SUM(tve.fc_cost) AS fc_cost,
                           SUM(tve.statutory_cost) AS statutory_cost,
                           SUM(tve.repair_maintenance) AS repair_maintenance,
                           SUM(tve.parking_fastag) AS parking_fastag,
                           SUM(tve.cctv_replacement) AS cctv_replacement,
                           SUM(tve.employee_cost) AS employee_cost,
                           SUM(tve.other_cost) AS other_cost,
                           SUM(tve.emi_cost) AS emi_cost,
                           SUM(tve.total_expenses) AS total_expenses,
                           SUM(tve.diesel_litres) AS diesel_litres,
                           SUM(tve.km_run) AS km_run,
                           MIN(tve.display_order) AS display_order
                    FROM transport_vehicle_entries tve
                    GROUP BY tve.branch, REGEXP_REPLACE(UPPER(REPLACE(TRIM(tve.vehicle_no), ' ', '')), 'AC$', '')
                    ORDER BY tve.branch, MIN(tve.display_order), MAX(tve.vehicle_no);
                    """
                )
            else:
                veh_tbl = get_fleet_table("transport_vehicles", b_filter) or "transport_vehicle_entries"
                rows = db.execute_query(
                    f"""
                    SELECT 'all' AS period_id, tve.branch,
                           MAX(tve.vehicle_no) AS vehicle_no,
                           MAX(tve.make) AS make,
                           MAX(tve.model) AS model,
                           MAX(NULLIF(TRIM(COALESCE(tve.route, '')), '')) AS route,
                           SUM(tve.fuel_expenses) AS fuel_expenses,
                           SUM(tve.fc_cost) AS fc_cost,
                           SUM(tve.statutory_cost) AS statutory_cost,
                           SUM(tve.repair_maintenance) AS repair_maintenance,
                           SUM(tve.parking_fastag) AS parking_fastag,
                           SUM(tve.cctv_replacement) AS cctv_replacement,
                           SUM(tve.employee_cost) AS employee_cost,
                           SUM(tve.other_cost) AS other_cost,
                           SUM(tve.emi_cost) AS emi_cost,
                           SUM(tve.total_expenses) AS total_expenses,
                           SUM(tve.diesel_litres) AS diesel_litres,
                           SUM(tve.km_run) AS km_run,
                           MIN(tve.display_order) AS display_order
                    FROM {veh_tbl} tve
                    WHERE LOWER(tve.branch) = LOWER(%s)
                    GROUP BY tve.branch, REGEXP_REPLACE(UPPER(REPLACE(TRIM(tve.vehicle_no), ' ', '')), 'AC$', '')
                    ORDER BY MIN(tve.display_order), MAX(tve.vehicle_no);
                    """,
                    (b_filter,)
                )

            clean_rows = []
            for r in rows:
                clean_item = {}
                for k, v in r.items():
                    if isinstance(v, Decimal):
                        clean_item[k] = float(v)
                    else:
                        clean_item[k] = v
                clean_item["id"] = f"agg-{clean_item['branch']}-{clean_item['vehicle_no']}"
                km = clean_item.get("km_run", 0) or 0
                diesel = clean_item.get("diesel_litres", 0) or 0
                clean_item["mileage"] = round(km / diesel, 2) if diesel > 0 else 0.0
                clean_rows.append(clean_item)

            tot_fuel = sum(r.get("fuel_expenses", 0) for r in clean_rows)
            tot_fc = sum(r.get("fc_cost", 0) for r in clean_rows)
            tot_stat = sum(r.get("statutory_cost", 0) for r in clean_rows)
            tot_rep = sum(r.get("repair_maintenance", 0) for r in clean_rows)
            tot_park = sum(r.get("parking_fastag", 0) for r in clean_rows)
            tot_cctv = sum(r.get("cctv_replacement", 0) for r in clean_rows)
            tot_emp = sum(r.get("employee_cost", 0) for r in clean_rows)
            tot_oth = sum(r.get("other_cost", 0) for r in clean_rows)
            tot_emi = sum(r.get("emi_cost", 0) for r in clean_rows)
            tot_exp = sum(r.get("total_expenses", 0) for r in clean_rows)
            tot_diesel = sum(r.get("diesel_litres", 0) for r in clean_rows)
            tot_km = sum(r.get("km_run", 0) for r in clean_rows)
            avg_mileage = round(tot_km / tot_diesel, 2) if tot_diesel > 0 else 0.0

            summary = {
                "bus_count": len(clean_rows),
                "fuel_expenses": tot_fuel,
                "fc_cost": tot_fc,
                "statutory_cost": tot_stat,
                "repair_maintenance": tot_rep,
                "parking_fastag": tot_park,
                "cctv_replacement": tot_cctv,
                "employee_cost": tot_emp,
                "other_cost": tot_oth,
                "emi_cost": tot_emi,
                "total_expenses": tot_exp,
                "diesel_litres": tot_diesel,
                "km_run": tot_km,
                "mileage": avg_mileage
            }

            # Populate live branch_summaries across all periods (bus_count from latest period per branch)
            bs_rows = db.execute_query(
                """
                SELECT branch,
                       COALESCE(SUM(total_expenses), 0) AS total_expenses,
                       COALESCE(SUM(diesel_litres), 0) AS diesel_litres,
                       COALESCE(SUM(km_run), 0) AS km_run
                FROM transport_vehicle_entries
                GROUP BY branch;
                """
            )
            latest_counts_rows = db.execute_query(
                """
                SELECT DISTINCT ON (tve.branch) tve.branch, COUNT(*) AS bus_count
                FROM transport_vehicle_entries tve
                JOIN billing_periods bp ON bp.id = tve.period_id
                GROUP BY tve.branch, tve.period_id, bp.start_date, bp.period_code
                ORDER BY tve.branch, bp.start_date DESC, bp.period_code DESC, tve.period_id DESC;
                """
            )
            latest_counts = {r["branch"]: int(r["bus_count"] or 0) for r in latest_counts_rows}
            all_bs = {}
            tot_buses_all = 0
            for br_r in bs_rows:
                b_name = br_r["branch"]
                b_cnt = latest_counts.get(b_name, 0)
                tot_buses_all += b_cnt
                all_bs[b_name] = {
                    "bus_count": b_cnt,
                    "total_expenses": float(br_r["total_expenses"] or 0),
                    "diesel_litres": float(br_r["diesel_litres"] or 0),
                    "km_run": float(br_r["km_run"] or 0)
                }
            all_bs["all"] = {
                "bus_count": tot_buses_all,
                "total_expenses": sum(v["total_expenses"] for v in all_bs.values()),
                "diesel_litres": sum(v["diesel_litres"] for v in all_bs.values()),
                "km_run": sum(v["km_run"] for v in all_bs.values())
            }

            return {
                "status": "success",
                "period_id": "all",
                "branch": b_filter,
                "vehicles": clean_rows,
                "summary": summary,
                "branch_summaries": all_bs
            }

        # Otherwise single period - Smart Resolution
        numeric_period_id = None
        if period_id and str(period_id).isdigit():
            numeric_period_id = int(period_id)

        # Check if the requested period_id actually has entries in transport_vehicle_entries for this branch
        has_entries = False
        if numeric_period_id:
            check_veh = db.execute_query(
                "SELECT 1 FROM transport_vehicle_entries WHERE period_id = %s AND (LOWER(%s) = 'all' OR LOWER(branch) = LOWER(%s)) LIMIT 1;",
                (numeric_period_id, b_filter, b_filter),
                fetch_all=False
            )
            if check_veh:
                has_entries = True
            else:
                # If numeric_period_id is from another module (e.g. Food period), find matching transport period
                p_info = db.execute_query(
                    "SELECT period_label, module FROM billing_periods WHERE id = %s;",
                    (numeric_period_id,),
                    fetch_all=False
                )
                if p_info and p_info.get("module") != "transport" and p_info.get("period_label"):
                    target_lbl = p_info["period_label"]
                    matching_p = db.execute_query(
                        """
                        SELECT bp.id 
                        FROM billing_periods bp
                        JOIN transport_vehicle_entries tve ON tve.period_id = bp.id
                        WHERE bp.period_label = %s AND (LOWER(%s) = 'all' OR LOWER(tve.branch) = LOWER(%s))
                        LIMIT 1;
                        """,
                        (target_lbl, b_filter, b_filter),
                        fetch_all=False
                    )
                    if matching_p:
                        numeric_period_id = matching_p["id"]
                        has_entries = True

        # Only default to latest period with vehicle data when NO explicit period_id was requested
        if numeric_period_id is None:
            latest_with_data = db.execute_query(
                """
                SELECT bp.id 
                FROM billing_periods bp
                JOIN transport_vehicle_entries tve ON tve.period_id = bp.id
                WHERE (LOWER(%s) = 'all' OR LOWER(tve.branch) = LOWER(%s))
                GROUP BY bp.id, bp.start_date
                ORDER BY bp.start_date DESC
                LIMIT 1;
                """,
                (b_filter, b_filter),
                fetch_all=False
            )
            if latest_with_data:
                numeric_period_id = latest_with_data["id"]

        if b_filter == "all":
            rows = db.execute_query(
                """
                SELECT id, period_id, branch, vehicle_no, make, model, COALESCE(route, '') AS route,
                       fuel_expenses, fc_cost, statutory_cost, repair_maintenance, 
                       parking_fastag, cctv_replacement, employee_cost, other_cost, emi_cost, total_expenses, 
                       diesel_litres, km_run, mileage, display_order, remarks, created_at
                FROM transport_vehicle_entries
                WHERE period_id = %s
                ORDER BY branch, display_order, id;
                """,
                (numeric_period_id,)
            )
        else:
            veh_tbl = get_fleet_table("transport_vehicles", b_filter) or "transport_vehicle_entries"
            rows = db.execute_query(
                f"""
                SELECT id, period_id, branch, vehicle_no, make, model, COALESCE(route, '') AS route,
                       fuel_expenses, fc_cost, statutory_cost, repair_maintenance, 
                       parking_fastag, cctv_replacement, employee_cost, other_cost, emi_cost, total_expenses, 
                       diesel_litres, km_run, mileage, display_order, remarks, created_at
                FROM {veh_tbl}
                WHERE period_id = %s AND LOWER(branch) = LOWER(%s)
                ORDER BY display_order, id;
                """,
                (numeric_period_id, b_filter)
            )

        clean_rows = []
        for r in rows:
            clean_item = {}
            for k, v in r.items():
                if isinstance(v, Decimal):
                    clean_item[k] = float(v)
                elif isinstance(v, datetime):
                    clean_item[k] = v.isoformat()
                else:
                    clean_item[k] = v
            clean_rows.append(clean_item)

        # Compute summary for currently active view
        tot_fuel = sum(r.get("fuel_expenses", 0) for r in clean_rows)
        tot_fc = sum(r.get("fc_cost", 0) for r in clean_rows)
        tot_stat = sum(r.get("statutory_cost", 0) for r in clean_rows)
        tot_rep = sum(r.get("repair_maintenance", 0) for r in clean_rows)
        tot_park = sum(r.get("parking_fastag", 0) for r in clean_rows)
        tot_cctv = sum(r.get("cctv_replacement", 0) for r in clean_rows)
        tot_emp = sum(r.get("employee_cost", 0) for r in clean_rows)
        tot_oth = sum(r.get("other_cost", 0) for r in clean_rows)
        tot_emi = sum(r.get("emi_cost", 0) for r in clean_rows)
        tot_exp = sum(r.get("total_expenses", 0) for r in clean_rows)
        tot_diesel = sum(r.get("diesel_litres", 0) for r in clean_rows)
        tot_km = sum(r.get("km_run", 0) for r in clean_rows)
        avg_mileage = round(tot_km / tot_diesel, 2) if tot_diesel > 0 else 0.0

        summary = {
            "bus_count": len(clean_rows),
            "fuel_expenses": tot_fuel,
            "fc_cost": tot_fc,
            "statutory_cost": tot_stat,
            "repair_maintenance": tot_rep,
            "parking_fastag": tot_park,
            "cctv_replacement": tot_cctv,
            "employee_cost": tot_emp,
            "other_cost": tot_oth,
            "emi_cost": tot_emi,
            "total_expenses": tot_exp,
            "diesel_litres": tot_diesel,
            "km_run": tot_km,
            "mileage": avg_mileage
        }

        # Branch summaries for badges
        all_period_rows = db.execute_query(
            "SELECT branch, vehicle_no, total_expenses, diesel_litres, km_run FROM transport_vehicle_entries WHERE period_id = %s;",
            (numeric_period_id,)
        )
        branches = ["Common", "RPS", "KPM", "University"]
        branch_summaries = {}
        all_count = len(all_period_rows)
        all_exp = sum(float(r["total_expenses"] or 0) for r in all_period_rows)
        all_diesel = sum(float(r["diesel_litres"] or 0) for r in all_period_rows)
        all_km = sum(float(r["km_run"] or 0) for r in all_period_rows)
        branch_summaries["all"] = {
            "bus_count": all_count,
            "total_expenses": all_exp,
            "diesel_litres": all_diesel,
            "km_run": all_km,
            "mileage": round(all_km / all_diesel, 2) if all_diesel > 0 else 0.0
        }

        for b in branches:
            b_rows = [r for r in all_period_rows if str(r.get("branch")).lower() == b.lower()]
            b_cnt = len(b_rows)
            b_e = sum(float(r["total_expenses"] or 0) for r in b_rows)
            b_d = sum(float(r["diesel_litres"] or 0) for r in b_rows)
            b_k = sum(float(r["km_run"] or 0) for r in b_rows)
            branch_summaries[b] = {
                "bus_count": b_cnt,
                "total_expenses": b_e,
                "diesel_litres": b_d,
                "km_run": b_k,
                "mileage": round(b_k / b_d, 2) if b_d > 0 else 0.0
            }

        return {
            "status": "success",
            "period_id": numeric_period_id,
            "branch": b_filter,
            "vehicles": clean_rows,
            "summary": summary,
            "branch_summaries": branch_summaries
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/transport/vehicles")
def save_transport_vehicles(req: Dict[str, Any]):
    """
    Saves/updates vehicle ledger rows for a specific branch and period,
    auto-calculates row totals and mileage, and syncs aggregate totals to transport_census_entries.
    """
    try:
        period_id = int(req.get("period_id"))
        branch = (req.get("branch") or "Common").strip()
        vehicles = req.get("vehicles") or []

        if branch == "all":
            raise HTTPException(status_code=400, detail="Cannot save vehicles under 'all' consolidated view. Select a specific branch (RPS, KPM, University, or Common).")

        # Guard: check if period is locked
        check_closed = db.execute_query(
            "SELECT is_closed, period_label, start_date FROM billing_periods WHERE id = %s;",
            (period_id,),
            fetch_all=False
        )
        if check_closed and check_closed.get("is_closed"):
            p_lbl = check_closed.get("period_label") or f"#{period_id}"
            raise HTTPException(status_code=400, detail=f"Billing month {p_lbl} is locked (read-only). Please unlock it before modifying vehicle records.")

        curr_start_date = check_closed.get("start_date") if check_closed else None

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                # 0. Snapshot existing vehicle numbers so newly added buses can propagate to open future months
                cur.execute(
                    "SELECT vehicle_no FROM transport_vehicle_entries WHERE period_id = %s AND LOWER(branch) = LOWER(%s);",
                    (period_id, branch)
                )
                prev_veh_keys = {_norm_vehicle_key(r[0]) for r in cur.fetchall() if r and r[0]}

                # 1. Remove previous entries for this period and branch
                cur.execute(
                    "DELETE FROM transport_vehicle_entries WHERE period_id = %s AND LOWER(branch) = LOWER(%s);",
                    (period_id, branch)
                )

                tot_fuel = 0.0
                tot_fc = 0.0
                tot_stat = 0.0
                tot_rep = 0.0
                tot_park = 0.0
                tot_cctv = 0.0
                tot_emp = 0.0
                tot_oth = 0.0
                tot_emi = 0.0
                tot_diesel = 0.0
                tot_km = 0.0

                ins_sql = """
                INSERT INTO transport_vehicle_entries (
                    period_id, branch, vehicle_no, make, model, route,
                    fuel_expenses, fc_cost, statutory_cost, repair_maintenance, 
                    parking_fastag, cctv_replacement, employee_cost, other_cost, emi_cost, total_expenses, 
                    diesel_litres, km_run, mileage, display_order, remarks
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id;
                """

                saved_ids = []
                added_vehicles = []
                for order, v in enumerate(vehicles):
                    v_no = str(v.get("vehicle_no") or "").strip()
                    if not v_no:
                        v_no = f"BUS-{order + 1:02d}"
                    make = str(v.get("make") or "").strip()
                    model = str(v.get("model") or "").strip()
                    route = str(v.get("route") or "").strip()
                    remarks = str(v.get("remarks") or "").strip()
                    if _norm_vehicle_key(v_no) not in prev_veh_keys:
                        added_vehicles.append((v_no, make, model, route, remarks))

                    fuel = float(_clean_num(v.get("fuel_expenses", 0)))
                    fc = float(_clean_num(v.get("fc_cost", 0)))
                    stat = float(_clean_num(v.get("statutory_cost", 0)))
                    rep = float(_clean_num(v.get("repair_maintenance", 0)))
                    park = float(_clean_num(v.get("parking_fastag", 0)))
                    cctv = float(_clean_num(v.get("cctv_replacement", 0)))
                    emp = float(_clean_num(v.get("employee_cost", 0)))
                    oth = float(_clean_num(v.get("other_cost", 0)))
                    emi = float(_clean_num(v.get("emi_cost", 0)))
                    diesel = float(_clean_num(v.get("diesel_litres", 0)))
                    km = float(_clean_num(v.get("km_run", 0)))

                    row_tot = fuel + fc + stat + rep + park + cctv + emp + oth + emi
                    row_mila = round(km / diesel, 2) if diesel > 0 else 0.0

                    tot_fuel += fuel
                    tot_fc += fc
                    tot_stat += stat
                    tot_rep += rep
                    tot_park += park
                    tot_cctv += cctv
                    tot_emp += emp
                    tot_oth += oth
                    tot_emi += emi
                    tot_diesel += diesel
                    tot_km += km

                    cur.execute(ins_sql, (
                        period_id, branch, v_no, make, model, route,
                        fuel, fc, stat, rep, park, cctv, emp, oth, emi, row_tot,
                        diesel, km, row_mila, order, remarks
                    ))
                    r_id = cur.fetchone()[0]
                    saved_ids.append(r_id)

                # 2. Sync to transport_census_entries
                bus_count = len(vehicles)
                tot_exp = tot_fuel + tot_fc + tot_stat + tot_rep + tot_park + tot_cctv + tot_emp + tot_oth + tot_emi
                census_update = {
                    "vehicles_count": f"{bus_count} Buses" if bus_count > 0 else "0",
                    "fuel_expenses": tot_fuel,
                    "fc_cost": tot_fc,
                    "statutory_cost": tot_stat,
                    "repair_maintenance_cost": tot_rep,
                    "parking_fastag": tot_park,
                    "cctv_replacement": tot_cctv,
                    "employee_cost": tot_emp,
                    "other_cost": tot_oth,
                    "emi_cost": tot_emi,
                    "total_expenses": tot_exp,
                    "diesel_litres": tot_diesel,
                    "actual_kms": tot_km
                }
                compute_and_upsert_transport_census(cur, period_id, census_update, branch=branch)
                sync_fleet_vehicles(cur, period_id, branch)

                # 3. Propagate any newly added bus(es) to later open transport months so new & subsequent months stay in sync
                propagated_periods = []
                if added_vehicles and curr_start_date is not None:
                    cur.execute(
                        """
                        SELECT id, period_label
                        FROM billing_periods
                        WHERE module = 'transport'
                          AND id != %s
                          AND COALESCE(is_closed, false) = false
                          AND start_date > %s
                          AND (branch = 'all' OR branch IS NULL OR LOWER(branch) = LOWER(%s))
                        ORDER BY start_date, id;
                        """,
                        (period_id, curr_start_date, branch),
                    )
                    later_periods = cur.fetchall()
                    for later_pid, later_lbl in later_periods:
                        cur.execute(
                            "SELECT vehicle_no, COALESCE(display_order, 0) FROM transport_vehicle_entries WHERE period_id = %s AND LOWER(branch) = LOWER(%s);",
                            (later_pid, branch),
                        )
                        later_rows = cur.fetchall()
                        later_keys = {_norm_vehicle_key(r[0]) for r in later_rows if r and r[0]}
                        next_order = max((int(r[1] or 0) for r in later_rows), default=-1) + 1
                        inserted_any = False
                        for v_no, make, model, route, remarks in added_vehicles:
                            if _norm_vehicle_key(v_no) in later_keys:
                                continue
                            cur.execute(
                                ins_sql,
                                (
                                    later_pid, branch, v_no, make, model, route,
                                    0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0,
                                    0.0, 0.0, 0.0, next_order, remarks,
                                ),
                            )
                            next_order += 1
                            later_keys.add(_norm_vehicle_key(v_no))
                            inserted_any = True
                        if inserted_any:
                            sync_fleet_vehicles(cur, later_pid, branch)
                            cur.execute(
                                """
                                UPDATE transport_census_entries
                                SET vehicles_count = %s
                                WHERE period_id = %s AND LOWER(branch) = LOWER(%s);
                                """,
                                (f"{len(later_keys)} Buses", later_pid, branch),
                            )
                            sync_fleet_census(cur, later_pid, branch)
                            propagated_periods.append(later_lbl or str(later_pid))

                conn.commit()

                return {
                    "status": "success",
                    "message": f"Saved {bus_count} vehicles for {branch} successfully"
                    + (f" and added new bus(es) to {', '.join(propagated_periods)}" if propagated_periods else ""),
                    "period_id": period_id,
                    "branch": branch,
                    "bus_count": bus_count,
                    "propagated_periods": propagated_periods,
                    "total_expenses": tot_exp,
                    "diesel_litres": tot_diesel,
                    "km_run": tot_km,
                    "average_mileage": round(tot_km / tot_diesel, 2) if tot_diesel > 0 else 0.0
                }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/transport/vehicles/{vehicle_id}")
def delete_transport_vehicle(vehicle_id: int):
    """
    Deletes a single vehicle record and updates transport census totals.
    """
    try:
        veh = db.execute_query(
            "SELECT period_id, branch, vehicle_no FROM transport_vehicle_entries WHERE id = %s;",
            (vehicle_id,),
            fetch_all=False
        )
        if not veh:
            raise HTTPException(status_code=404, detail="Vehicle not found")

        period_id = veh["period_id"]
        branch = veh["branch"]

        # Guard: check if period is locked
        check_closed = db.execute_query(
            "SELECT is_closed, period_label FROM billing_periods WHERE id = %s;",
            (period_id,),
            fetch_all=False
        )
        if check_closed and check_closed.get("is_closed"):
            p_lbl = check_closed.get("period_label") or f"#{period_id}"
            raise HTTPException(status_code=400, detail=f"Billing month {p_lbl} is locked (read-only). Please unlock it before deleting vehicle records.")

        db.execute_commit("DELETE FROM transport_vehicle_entries WHERE id = %s;", (vehicle_id,))
        veh_tbl = get_fleet_table("transport_vehicles", branch)
        if veh_tbl:
            db.execute_commit(f"DELETE FROM {veh_tbl} WHERE id = %s;", (vehicle_id,))

        # Recalculate remaining
        remaining = db.execute_query(
            """
            SELECT count(*) as bus_count, 
                   COALESCE(sum(fuel_expenses), 0) as fuel,
                   COALESCE(sum(fc_cost), 0) as fc,
                   COALESCE(sum(statutory_cost), 0) as stat,
                   COALESCE(sum(repair_maintenance), 0) as rep,
                   COALESCE(sum(cctv_replacement), 0) as cctv,
                   COALESCE(sum(parking_fastag), 0) as park,
                   COALESCE(sum(employee_cost), 0) as emp,
                   COALESCE(sum(other_cost), 0) as oth,
                   COALESCE(sum(emi_cost), 0) as emi,
                   COALESCE(sum(total_expenses), 0) as tot_exp,
                   COALESCE(sum(diesel_litres), 0) as diesel,
                   COALESCE(sum(km_run), 0) as km
            FROM transport_vehicle_entries 
            WHERE period_id = %s AND branch = %s;
            """,
            (period_id, branch),
            fetch_all=False
        )

        b_cnt = int(remaining["bus_count"]) if remaining else 0
        tot_f = float(remaining["fuel"]) if remaining else 0.0
        tot_fc = float(remaining["fc"]) if remaining else 0.0
        tot_st = float(remaining["stat"]) if remaining else 0.0
        tot_rp = float(remaining["rep"]) if remaining else 0.0
        tot_cctv = float(remaining["cctv"]) if remaining else 0.0
        tot_pk = float(remaining["park"]) if remaining else 0.0
        tot_em = float(remaining["emp"]) if remaining else 0.0
        tot_ot = float(remaining["oth"]) if remaining else 0.0
        tot_emi = float(remaining["emi"]) if remaining else 0.0
        tot_ex = float(remaining["tot_exp"]) if remaining else 0.0
        tot_dl = float(remaining["diesel"]) if remaining else 0.0
        tot_km = float(remaining["km"]) if remaining else 0.0

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                census_update = {
                    "vehicles_count": f"{b_cnt} Buses" if b_cnt > 0 else "0",
                    "fuel_expenses": tot_f,
                    "fc_cost": tot_fc,
                    "statutory_cost": tot_st,
                    "repair_maintenance_cost": tot_rp,
                    "cctv_replacement": tot_cctv,
                    "employee_cost": tot_em,
                    "other_cost": tot_ot,
                    "emi_cost": tot_emi,
                    "total_expenses": tot_ex,
                    "diesel_litres": tot_dl,
                    "actual_kms": tot_km,
                    "parking_fastag": tot_pk
                }
                compute_and_upsert_transport_census(cur, period_id, census_update, branch=branch)
                conn.commit()
        finally:
            db.release_db_connection(conn)

        return {
            "status": "success",
            "message": f"Vehicle '{veh.get('vehicle_no')}' deleted successfully",
            "remaining_bus_count": b_cnt
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/workstation/clone")
def clone_period_data(req: ClonePeriodRequest):
    try:
        clone_sql = """
        INSERT INTO monthly_expense_entries (module, period_id, cost_head_id, vendor_id, amount, remarks, status, branch)
        SELECT COALESCE(module, 'food'), %s, cost_head_id, vendor_id, amount, 'Cloned from baseline', 'draft', COALESCE(branch, 'Common')
        FROM monthly_expense_entries
        WHERE period_id = %s
        ON CONFLICT (module, period_id, cost_head_id, branch)
        DO UPDATE SET
            amount = EXCLUDED.amount,
            vendor_id = EXCLUDED.vendor_id,
            remarks = 'Re-cloned from baseline',
            updated_at = CURRENT_TIMESTAMP;
        """
        db.execute_commit(clone_sql, (req.target_period_id, req.source_period_id))

        try:
            clone_hostel_sql = """
            INSERT INTO hostel_census_entries (
                period_id, bed_capacity_boys, bed_capacity_girls, bed_capacity_total,
                students_boys, students_girls, students_total,
                staff_boys, staff_girls, staff_total,
                total_occupied, vacant_total, vacant_college,
                occupied_pct, vacant_pct, new_admissions, students_vacated,
                tickets_received, tickets_closed, tickets_open,
                tat_hours, quality_issues_received, quality_issues_closed, quality_issues_open, incidents_count,
                power_units, power_cost, water_purchase_cost,
                normal_water_litres, normal_water_cost,
                drinking_water_litres, drinking_water_cost,
                sq_feet, approved_budget, cumulative_budget_spent, remarks
            )
            SELECT
                %s, bed_capacity_boys, bed_capacity_girls, bed_capacity_total,
                students_boys, students_girls, students_total,
                staff_boys, staff_girls, staff_total,
                total_occupied, vacant_total, vacant_college,
                occupied_pct, vacant_pct, new_admissions, students_vacated,
                tickets_received, tickets_closed, tickets_open,
                tat_hours, quality_issues_received, quality_issues_closed, quality_issues_open, incidents_count,
                power_units, power_cost, water_purchase_cost,
                normal_water_litres, normal_water_cost,
                drinking_water_litres, drinking_water_cost,
                sq_feet, approved_budget, cumulative_budget_spent, remarks
            FROM hostel_census_entries
            WHERE period_id = %s
            ON CONFLICT (period_id) DO UPDATE SET
                bed_capacity_boys = EXCLUDED.bed_capacity_boys,
                bed_capacity_girls = EXCLUDED.bed_capacity_girls,
                bed_capacity_total = EXCLUDED.bed_capacity_total,
                students_boys = EXCLUDED.students_boys,
                students_girls = EXCLUDED.students_girls,
                students_total = EXCLUDED.students_total,
                staff_boys = EXCLUDED.staff_boys,
                staff_girls = EXCLUDED.staff_girls,
                staff_total = EXCLUDED.staff_total,
                total_occupied = EXCLUDED.total_occupied,
                vacant_total = EXCLUDED.vacant_total,
                vacant_college = EXCLUDED.vacant_college,
                occupied_pct = EXCLUDED.occupied_pct,
                vacant_pct = EXCLUDED.vacant_pct,
                new_admissions = EXCLUDED.new_admissions,
                students_vacated = EXCLUDED.students_vacated,
                tickets_received = EXCLUDED.tickets_received,
                tickets_closed = EXCLUDED.tickets_closed,
                tickets_open = EXCLUDED.tickets_open,
                tat_hours = EXCLUDED.tat_hours,
                quality_issues_received = EXCLUDED.quality_issues_received,
                quality_issues_closed = EXCLUDED.quality_issues_closed,
                quality_issues_open = EXCLUDED.quality_issues_open,
                incidents_count = EXCLUDED.incidents_count,
                power_units = EXCLUDED.power_units,
                power_cost = EXCLUDED.power_cost,
                water_purchase_cost = EXCLUDED.water_purchase_cost,
                normal_water_litres = EXCLUDED.normal_water_litres,
                normal_water_cost = EXCLUDED.normal_water_cost,
                drinking_water_litres = EXCLUDED.drinking_water_litres,
                drinking_water_cost = EXCLUDED.drinking_water_cost,
                sq_feet = EXCLUDED.sq_feet,
                approved_budget = EXCLUDED.approved_budget,
                cumulative_budget_spent = EXCLUDED.cumulative_budget_spent,
                remarks = EXCLUDED.remarks;
            """
            db.execute_commit(clone_hostel_sql, (req.target_period_id, req.source_period_id))
        except Exception as he:
            print(f"[Clone Hostel Census Notice] {he}")

        try:
            clone_transport_sql = """
            INSERT INTO transport_census_entries (
                period_id, vehicles_count, passengers_count, students_count, staff_count,
                approved_kms, actual_kms, additional_kms, excess_kms_rps,
                fuel_expenses, diesel_litres, fc_cost, statutory_cost,
                repair_maintenance_cost, employee_cost, other_cost, total_expenses,
                fee_demand, fee_collected, fee_unpaid,
                service_tickets_raised, service_tickets_closed, service_tickets_open,
                quality_issues_received, quality_issues_closed, quality_issues_open,
                statutory_compliance, incidents_count,
                approved_budget, cumulative_budget_spent, remarks
            )
            SELECT
                %s, vehicles_count, passengers_count, students_count, staff_count,
                approved_kms, actual_kms, additional_kms, excess_kms_rps,
                fuel_expenses, diesel_litres, fc_cost, statutory_cost,
                repair_maintenance_cost, employee_cost, other_cost, total_expenses,
                fee_demand, fee_collected, fee_unpaid,
                service_tickets_raised, service_tickets_closed, service_tickets_open,
                quality_issues_received, quality_issues_closed, quality_issues_open,
                statutory_compliance, incidents_count,
                approved_budget, cumulative_budget_spent, remarks
            FROM transport_census_entries
            WHERE period_id = %s
            ON CONFLICT (period_id) DO UPDATE SET
                vehicles_count = EXCLUDED.vehicles_count,
                passengers_count = EXCLUDED.passengers_count,
                students_count = EXCLUDED.students_count,
                staff_count = EXCLUDED.staff_count,
                approved_kms = EXCLUDED.approved_kms,
                actual_kms = EXCLUDED.actual_kms,
                additional_kms = EXCLUDED.additional_kms,
                excess_kms_rps = EXCLUDED.excess_kms_rps,
                fuel_expenses = EXCLUDED.fuel_expenses,
                diesel_litres = EXCLUDED.diesel_litres,
                fc_cost = EXCLUDED.fc_cost,
                statutory_cost = EXCLUDED.statutory_cost,
                repair_maintenance_cost = EXCLUDED.repair_maintenance_cost,
                employee_cost = EXCLUDED.employee_cost,
                other_cost = EXCLUDED.other_cost,
                total_expenses = EXCLUDED.total_expenses,
                fee_demand = EXCLUDED.fee_demand,
                fee_collected = EXCLUDED.fee_collected,
                fee_unpaid = EXCLUDED.fee_unpaid,
                service_tickets_raised = EXCLUDED.service_tickets_raised,
                service_tickets_closed = EXCLUDED.service_tickets_closed,
                service_tickets_open = EXCLUDED.service_tickets_open,
                quality_issues_received = EXCLUDED.quality_issues_received,
                quality_issues_closed = EXCLUDED.quality_issues_closed,
                quality_issues_open = EXCLUDED.quality_issues_open,
                statutory_compliance = EXCLUDED.statutory_compliance,
                incidents_count = EXCLUDED.incidents_count,
                approved_budget = EXCLUDED.approved_budget,
                cumulative_budget_spent = EXCLUDED.cumulative_budget_spent,
                remarks = EXCLUDED.remarks;
            """
            db.execute_commit(clone_transport_sql, (req.target_period_id, req.source_period_id))
        except Exception as te:
            print(f"[Clone Transport Census Notice] {te}")

        return {"status": "success", "message": f"Cloned entries from period {req.source_period_id} to {req.target_period_id}"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/workstation/lock")
def lock_period(req: LockPeriodRequest):
    try:
        db.execute_commit("UPDATE billing_periods SET is_closed = %s WHERE id = %s", (req.is_closed, req.period_id))
        return {"status": "success", "is_closed": req.is_closed}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _check_audit_period_unlocked(period_id: int):
    rows = db.execute_query("SELECT id, period_label, is_closed FROM billing_periods WHERE id = %s;", (int(period_id),))
    if not rows:
        raise HTTPException(status_code=404, detail="Billing period not found")
    if rows[0]["is_closed"]:
        raise HTTPException(status_code=403, detail=f"{rows[0]['period_label']} is locked. Unlock the month first to edit Audit entries.")
    return rows[0]["period_label"]


def _serialize_audit_rows(rows):
    out = []
    for r in rows:
        item = {}
        for k, v in r.items():
            if isinstance(v, Decimal):
                item[k] = float(v)
            elif isinstance(v, (datetime, date)):
                item[k] = v.isoformat()
            else:
                item[k] = v
        out.append(item)
    return out


def _seed_audit_period_from_master(cur, target_period_id: int):
    migrate.seed_audit_period_from_master(cur, target_period_id)


@app.get("/api/audit/non-academic-report")
def get_audit_non_academic_report(period_id: str = "all"):
    try:
        if str(period_id).lower() == "all":
            rows = db.execute_query("SELECT * FROM audit_non_academic_reports ORDER BY period_id ASC, s_no ASC, id ASC;")
        else:
            rows = db.execute_query("SELECT * FROM audit_non_academic_reports WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (int(period_id),))
        return {"status": "success", "rows": _serialize_audit_rows(rows)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/audit/non-academic-report")
def save_audit_non_academic_report(req: Dict[str, Any]):
    try:
        period_id = req.get("period_id")
        if not period_id:
            raise HTTPException(status_code=400, detail="period_id is required")
        label = _check_audit_period_unlocked(int(period_id))
        items = req.get("rows") or []

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM audit_non_academic_reports WHERE period_id = %s;", (int(period_id),))
                for idx, it in enumerate(items, start=1):
                    dept = str(it.get("department") or "").strip()
                    if not dept:
                        continue
                    score_fields = [
                        "admin_score", "maintenance_support", "equipment_maintenance",
                        "cafeteria", "site_infra", "transport", "security",
                        "restroom", "sick_bay", "library"
                    ]
                    num_vals = []
                    for sf in score_fields:
                        raw = str(it.get(sf) or "").strip()
                        if raw and raw.upper() != "N/A":
                            try:
                                num_vals.append(float(raw))
                            except ValueError:
                                pass
                    calc_total = sum(num_vals) if num_vals else float(it.get("total_score") or 0)
                    raw_max = str(it.get("max_score") if it.get("max_score") is not None else "").strip()
                    max_score_val = None
                    if raw_max:
                        try:
                            parsed_max = float(raw_max)
                            if parsed_max > 0:
                                max_score_val = parsed_max
                        except ValueError:
                            max_score_val = None
                    if max_score_val and calc_total > 0:
                        calc_pct = round((calc_total / max_score_val) * 100.0, 2)
                    elif num_vals:
                        calc_pct = round((calc_total / (len(num_vals) * 100.0)) * 100.0, 2)
                    else:
                        calc_pct = float(it.get("score_pct") or 0)

                    cur.execute(
                        """
                        INSERT INTO audit_non_academic_reports (
                            period_id, s_no, department, auditees,
                            admin_score, maintenance_support, equipment_maintenance,
                            cafeteria, site_infra, transport, security,
                            restroom, sick_bay, library, total_score, max_score, score_pct, remarks, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            int(period_id),
                            int(it.get("s_no") or idx),
                            dept,
                            str(it.get("auditees") or ""),
                            str(it.get("admin_score") or ""),
                            str(it.get("maintenance_support") or ""),
                            str(it.get("equipment_maintenance") or ""),
                            str(it.get("cafeteria") or ""),
                            str(it.get("site_infra") or ""),
                            str(it.get("transport") or ""),
                            str(it.get("security") or ""),
                            str(it.get("restroom") or ""),
                            str(it.get("sick_bay") or ""),
                            str(it.get("library") or ""),
                            calc_total,
                            max_score_val,
                            calc_pct,
                            str(it.get("remarks") or ""),
                        ),
                    )
                conn.commit()
                return {"status": "success", "message": f"Saved Non-Academic Audit Report for {label}"}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.get("/api/audit/non-academic-schedule")
def get_audit_non_academic_schedule(period_id: str = "all"):
    try:
        if str(period_id).lower() == "all":
            rows = db.execute_query("SELECT * FROM audit_non_academic_schedules ORDER BY period_id ASC, s_no ASC, id ASC;")
        else:
            rows = db.execute_query("SELECT * FROM audit_non_academic_schedules WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (int(period_id),))
        return {"status": "success", "rows": _serialize_audit_rows(rows)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/audit/non-academic-schedule")
def save_audit_non_academic_schedule(req: Dict[str, Any]):
    try:
        period_id = req.get("period_id")
        if not period_id:
            raise HTTPException(status_code=400, detail="period_id is required")
        label = _check_audit_period_unlocked(int(period_id))
        items = req.get("rows") or []

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM audit_non_academic_schedules WHERE period_id = %s;", (int(period_id),))
                for idx, it in enumerate(items, start=1):
                    dept = str(it.get("department") or "").strip()
                    if not dept:
                        continue
                    cur.execute(
                        """
                        INSERT INTO audit_non_academic_schedules (
                            period_id, s_no, department, auditees, planned_date,
                            time_slot, auditors, status, remarks, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            int(period_id),
                            int(it.get("s_no") or idx),
                            dept,
                            str(it.get("auditees") or ""),
                            str(it.get("planned_date") or ""),
                            str(it.get("time_slot") or ""),
                            str(it.get("auditors") or ""),
                            str(it.get("status") or ""),
                            str(it.get("remarks") or ""),
                        ),
                    )
                conn.commit()
                return {"status": "success", "message": f"Saved Non-Academic Audit Schedule for {label}"}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.get("/api/audit/nc-tracker")
def get_audit_nc_tracker(period_id: str = "all"):
    try:
        if str(period_id).lower() == "all":
            rows = db.execute_query("SELECT * FROM audit_nc_tracker ORDER BY period_id ASC, s_no ASC, id ASC;")
        else:
            rows = db.execute_query("SELECT * FROM audit_nc_tracker WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (int(period_id),))
        return {"status": "success", "rows": _serialize_audit_rows(rows)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/audit/nc-tracker")
def save_audit_nc_tracker(req: Dict[str, Any]):
    try:
        period_id = req.get("period_id")
        if not period_id:
            raise HTTPException(status_code=400, detail="period_id is required")
        label = _check_audit_period_unlocked(int(period_id))
        items = req.get("rows") or []

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM audit_nc_tracker WHERE period_id = %s;", (int(period_id),))
                for idx, it in enumerate(items, start=1):
                    dept = str(it.get("department") or "").strip()
                    if not dept:
                        continue
                    end_dt_val = str(it.get("closed_date") or it.get("end_date") or "").strip()
                    cur.execute(
                        """
                        INSERT INTO audit_nc_tracker (
                            period_id, s_no, nc_no, department, area, nc_description,
                            severity, root_cause, corrective_action, responsible_person,
                            target_date, closed_date, status, remarks, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            int(period_id),
                            int(it.get("s_no") or idx),
                            str(it.get("nc_no") or ""),
                            dept,
                            str(it.get("area") or ""),
                            str(it.get("nc_description") or ""),
                            str(it.get("severity") or "Low"),
                            str(it.get("root_cause") or ""),
                            str(it.get("corrective_action") or ""),
                            str(it.get("responsible_person") or ""),
                            str(it.get("target_date") or ""),
                            end_dt_val,
                            str(it.get("status") or "Open"),
                            str(it.get("remarks") or ""),
                        ),
                    )
                conn.commit()
                return {"status": "success", "message": f"Saved Non-Conformity Tracker for {label}"}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.get("/api/audit/internal-report")
def get_audit_internal_report(period_id: str = "all"):
    try:
        if str(period_id).lower() == "all":
            rows = db.execute_query("SELECT * FROM audit_internal_reports ORDER BY period_id ASC, s_no ASC, id ASC;")
        else:
            rows = db.execute_query("SELECT * FROM audit_internal_reports WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (int(period_id),))
        return {"status": "success", "rows": _serialize_audit_rows(rows)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/audit/internal-report")
def save_audit_internal_report(req: Dict[str, Any]):
    try:
        period_id = req.get("period_id")
        if not period_id:
            raise HTTPException(status_code=400, detail="period_id is required")
        label = _check_audit_period_unlocked(int(period_id))
        items = req.get("rows") or []

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("DELETE FROM audit_internal_reports WHERE period_id = %s;", (int(period_id),))
                for idx, it in enumerate(items, start=1):
                    dept = str(it.get("department") or "").strip()
                    if not dept:
                        continue
                    cur.execute(
                        """
                        INSERT INTO audit_internal_reports (
                            period_id, cycle_no, criteria, s_no, department,
                            status, total_scores, remarks, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            int(period_id),
                            str(it.get("cycle_no") or req.get("cycle_no") or ""),
                            str(it.get("criteria") or req.get("criteria") or "QMS - 9001:2015"),
                            int(it.get("s_no") or idx),
                            dept,
                            str(it.get("status") or ""),
                            float(it.get("total_scores") or 0.0),
                            str(it.get("remarks") or ""),
                        ),
                    )
                conn.commit()
                return {"status": "success", "message": f"Saved Internal Audit Report for {label}"}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.get("/api/audit/summary")
def get_audit_4topic_summary(period_id: str = "all"):
    try:
        is_all = str(period_id).lower() == "all"
        if is_all:
            na_rep = db.execute_query("SELECT * FROM audit_non_academic_reports ORDER BY period_id ASC, s_no ASC, id ASC;")
            na_sch = db.execute_query("SELECT * FROM audit_non_academic_schedules ORDER BY period_id ASC, s_no ASC, id ASC;")
            nc_trk = db.execute_query("SELECT * FROM audit_nc_tracker ORDER BY period_id ASC, s_no ASC, id ASC;")
            int_rep = db.execute_query("SELECT * FROM audit_internal_reports ORDER BY period_id ASC, s_no ASC, id ASC;")
        else:
            pid = int(period_id)
            na_rep = db.execute_query("SELECT * FROM audit_non_academic_reports WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (pid,))
            na_sch = db.execute_query("SELECT * FROM audit_non_academic_schedules WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (pid,))
            nc_trk = db.execute_query("SELECT * FROM audit_nc_tracker WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (pid,))
            int_rep = db.execute_query("SELECT * FROM audit_internal_reports WHERE period_id = %s ORDER BY s_no ASC, id ASC;", (pid,))
        return {
            "status": "success",
            "non_academic_report": _serialize_audit_rows(na_rep),
            "non_academic_schedule": _serialize_audit_rows(na_sch),
            "nc_tracker": _serialize_audit_rows(nc_trk),
            "internal_report": _serialize_audit_rows(int_rep),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/audit/master-departments")
def get_audit_master_departments(topic: Optional[str] = None):
    try:
        if topic and topic != "all":
            rows = db.execute_query(
                "SELECT * FROM audit_master_departments WHERE topic = %s ORDER BY display_order ASC, s_no ASC, id ASC;",
                (topic,),
            )
        else:
            rows = db.execute_query(
                "SELECT * FROM audit_master_departments ORDER BY topic ASC, display_order ASC, s_no ASC, id ASC;"
            )
        return {"status": "success", "data": _serialize_audit_rows(rows)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/audit/master-departments")
def create_audit_master_department(req: Dict[str, Any]):
    try:
        topic = (req.get("topic") or "internal_report").strip()
        department = (req.get("department") or "").strip()
        if not department:
            raise HTTPException(status_code=400, detail="Department / Function name is required")
        s_no = int(req.get("s_no") or 1)
        default_auditees = (req.get("default_auditees") or "").strip()
        default_criteria = (req.get("default_criteria") or "QMS - 9001:2015").strip()
        default_cycle_no = (req.get("default_cycle_no") or "12").strip()
        display_order = int(req.get("display_order") or s_no)
        row = db.execute_query(
            """
            INSERT INTO audit_master_departments (topic, s_no, department, default_auditees, default_criteria, default_cycle_no, display_order, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, %s, TRUE)
            ON CONFLICT (topic, department) DO UPDATE SET
                s_no = EXCLUDED.s_no,
                default_auditees = EXCLUDED.default_auditees,
                default_criteria = EXCLUDED.default_criteria,
                default_cycle_no = EXCLUDED.default_cycle_no,
                display_order = EXCLUDED.display_order,
                is_active = TRUE
            RETURNING *;
            """,
            (topic, s_no, department, default_auditees, default_criteria, default_cycle_no, display_order),
            fetch_all=False,
        )
        # Propagate newly added master parameter into open Audit months (blank scores & text only)
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT id FROM billing_periods WHERE module = 'audit' AND COALESCE(is_closed, FALSE) = FALSE ORDER BY start_date, id;"
                )
                for (pid,) in cur.fetchall():
                    if topic == "non_academic_report":
                        cur.execute(
                            "SELECT 1 FROM audit_non_academic_reports WHERE period_id = %s AND LOWER(TRIM(department)) = LOWER(%s) LIMIT 1;",
                            (pid, department),
                        )
                        if not cur.fetchone():
                            cur.execute(
                                """
                                INSERT INTO audit_non_academic_reports (
                                    period_id, s_no, department, auditees,
                                    admin_score, maintenance_support, equipment_maintenance, cafeteria,
                                    site_infra, transport, security, restroom, sick_bay, library,
                                    total_score, score_pct, remarks
                                ) VALUES (%s, %s, %s, %s, '', '', '', '', '', '', '', '', '', '', 0, 0, '');
                                """,
                                (pid, s_no, department, default_auditees),
                            )
                    elif topic == "non_academic_schedule":
                        cur.execute(
                            "SELECT 1 FROM audit_non_academic_schedules WHERE period_id = %s AND LOWER(TRIM(department)) = LOWER(%s) LIMIT 1;",
                            (pid, department),
                        )
                        if not cur.fetchone():
                            cur.execute(
                                """
                                INSERT INTO audit_non_academic_schedules (
                                    period_id, s_no, department, auditees, planned_date, time_slot, auditors, status, remarks
                                ) VALUES (%s, %s, %s, %s, '', '', '', '', '');
                                """,
                                (pid, s_no, department, default_auditees),
                            )
                    elif topic == "internal_report":
                        cur.execute(
                            "SELECT 1 FROM audit_internal_reports WHERE period_id = %s AND LOWER(TRIM(department)) = LOWER(%s) LIMIT 1;",
                            (pid, department),
                        )
                        if not cur.fetchone():
                            cur.execute(
                                """
                                INSERT INTO audit_internal_reports (
                                    period_id, cycle_no, criteria, s_no, department, status, total_scores, remarks
                                ) VALUES (%s, %s, %s, %s, %s, '', 0, '');
                                """,
                                (pid, default_cycle_no, default_criteria, s_no, department),
                            )
                    elif topic == "nc_tracker":
                        cur.execute(
                            "SELECT 1 FROM audit_nc_tracker WHERE period_id = %s AND LOWER(TRIM(department)) = LOWER(%s) LIMIT 1;",
                            (pid, department),
                        )
                        if not cur.fetchone():
                            cur.execute("SELECT COUNT(*) FROM audit_nc_tracker WHERE period_id = %s;", (pid,))
                            nc_cnt = cur.fetchone()[0] + 1
                            cur.execute(
                                """
                                INSERT INTO audit_nc_tracker (
                                    period_id, s_no, nc_no, department, area, nc_description, severity,
                                    root_cause, corrective_action, responsible_person, target_date, closed_date, status, remarks
                                ) VALUES (%s, %s, %s, %s, '', '', 'Low', '', '', '', '', '', '', '');
                                """,
                                (pid, s_no, f"NC-{nc_cnt}", department),
                            )
                conn.commit()
        finally:
            db.release_db_connection(conn)
        return {"status": "success", "data": _serialize_audit_rows([row])[0] if row else None}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.put("/api/audit/master-departments/{item_id}")
def update_audit_master_department(item_id: int, req: Dict[str, Any]):
    try:
        row = db.execute_query(
            """
            UPDATE audit_master_departments
            SET topic = COALESCE(%s, topic),
                s_no = COALESCE(%s, s_no),
                department = COALESCE(%s, department),
                default_auditees = COALESCE(%s, default_auditees),
                default_criteria = COALESCE(%s, default_criteria),
                default_cycle_no = COALESCE(%s, default_cycle_no),
                display_order = COALESCE(%s, display_order),
                is_active = COALESCE(%s, is_active)
            WHERE id = %s
            RETURNING *;
            """,
            (
                req.get("topic"),
                req.get("s_no"),
                req.get("department"),
                req.get("default_auditees"),
                req.get("default_criteria"),
                req.get("default_cycle_no"),
                req.get("display_order"),
                req.get("is_active"),
                item_id,
            ),
            fetch_all=False,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Audit master department not found")
        return {"status": "success", "data": _serialize_audit_rows([row])[0]}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.delete("/api/audit/master-departments/{item_id}")
def delete_audit_master_department(item_id: int):
    try:
        db.execute_commit("DELETE FROM audit_master_departments WHERE id = %s;", (item_id,))
        return {"status": "success", "message": "Deleted audit master department"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/audit-flags")
def get_audit_flags():
    return [
        {
            "id": 1,
            "severity": "high",
            "title": "Missing October Water Consumption Entry",
            "category": "FC Maintenance / Utilities",
            "description": "Row 11 (Water Consumption) is unrecorded for Oct'26. September water was ₹2,15,954.70. Omission skews operating expenses downward by ~₹1.80 Lakhs.",
            "recommendation": "Retrieve utility meter invoice from Water Purchase Tracker and update October entry."
        },
        {
            "id": 2,
            "severity": "high",
            "title": "Siri Event Staffing Surge (+139.95%)",
            "category": "Food Labour",
            "description": "Cost expanded from ₹2,29,268 in June to ₹5,50,121.60 in October. Vendor is being used for regular counter shifts rather than ad-hoc event staffing.",
            "recommendation": "Cap contingent vendor headcount and transition core serving staff to in-house contracts to save 25%-35%."
        },
        {
            "id": 3,
            "severity": "medium",
            "title": "Food Vehicle Transport Spike (+138.77%)",
            "category": "FC Maintenance / Logistics",
            "description": "Food logistics vehicle expense doubled from ₹33,940.45 in September to ₹81,039.58 in October.",
            "recommendation": "Audit logbook and garage repair receipts to verify whether this was an unbudgeted overhaul."
        },
        {
            "id": 4,
            "severity": "medium",
            "title": "September Raw Material Peak (+42.33%)",
            "category": "Food Material",
            "description": "Material issued surged from ₹69.50 Lakhs in August to ₹98.92 Lakhs in September following full campus reopening.",
            "recommendation": "Institute recipe yield tracking and daily store-issue audits linked to scanned student tokens."
        }
    ]

# -------------------------------------------------------------
# USER MANAGEMENT (USER CONTROL)
# -------------------------------------------------------------
@app.get("/api/users")
def get_all_users():
    try:
        users = db.execute_query(
            "SELECT id, username, email, full_name, role, department, is_active, created_at, last_login FROM users ORDER BY id ASC"
        )
        return users
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/users")
def create_new_user(req: UserCreate):
    try:
        # Check if username or email exists
        existing = db.execute_query(
            "SELECT id FROM users WHERE username = %s OR email = %s",
            (req.username.strip(), req.email.strip()),
            fetch_all=False
        )
        if existing:
            raise HTTPException(status_code=400, detail="Username or email already exists")

        security.validate_password_strength(req.password)
        pw_hash = bcrypt.hashpw(req.password.encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
        insert_sql = """
        INSERT INTO users (username, email, password_hash, full_name, role, department, is_active, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, true, CURRENT_TIMESTAMP)
        RETURNING id, username, email, full_name, role, department, is_active, created_at;
        """
        user = db.execute_query(
            insert_sql,
            (req.username.strip(), req.email.strip(), pw_hash, req.full_name.strip(), req.role.strip(), req.department.strip()),
            fetch_all=False
        )
        return {"status": "success", "user": user}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/users/{user_id}")
def update_user(user_id: int, req: UserUpdate):
    try:
        user = db.execute_query("SELECT id FROM users WHERE id = %s", (user_id,), fetch_all=False)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        updates = []
        params = []
        if req.full_name is not None:
            updates.append("full_name = %s")
            params.append(req.full_name.strip())
        if req.email is not None:
            updates.append("email = %s")
            params.append(req.email.strip())
        if req.role is not None:
            updates.append("role = %s")
            params.append(req.role.strip())
        if req.department is not None:
            updates.append("department = %s")
            params.append(req.department.strip())
        if req.is_active is not None:
            updates.append("is_active = %s")
            params.append(req.is_active)
        pw_changed = False
        deactivated = (req.is_active is False)
        if req.password is not None and req.password.strip():
            security.validate_password_strength(req.password.strip())
            pw_hash = bcrypt.hashpw(req.password.strip().encode('utf-8'), bcrypt.gensalt()).decode('utf-8')
            updates.append("password_hash = %s")
            params.append(pw_hash)
            pw_changed = True

        if not updates:
            return {"status": "success", "message": "No changes requested"}

        params.append(user_id)
        sql = f"UPDATE users SET {', '.join(updates)} WHERE id = %s;"
        db.execute_commit(sql, tuple(params))
        if pw_changed or deactivated:
            security.revoke_all_user_sessions(user_id)
        return {"status": "success", "message": f"User {user_id} updated successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/users/{user_id}")
def delete_user(user_id: int):
    try:
        if user_id == 1:
            raise HTTPException(status_code=400, detail="Cannot delete default system administrator account (ID 1)")

        user = db.execute_query("SELECT id, username, role FROM users WHERE id = %s", (user_id,), fetch_all=False)
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        if user["role"] == "admin":
            admin_count = db.execute_query("SELECT COUNT(*) AS c FROM users WHERE role = 'admin'", fetch_all=False)
            if admin_count and admin_count["c"] <= 1:
                raise HTTPException(status_code=400, detail="Cannot delete the sole remaining administrator")

        db.execute_commit("DELETE FROM users WHERE id = %s", (user_id,))
        return {"status": "success", "message": f"User {user['username']} deleted successfully"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -------------------------------------------------------------
# PAGE ACCESS CONTROL (PERMISSIONS)
# -------------------------------------------------------------
@app.get("/api/permissions/page-access")
def get_page_access_permissions():
    try:
        perms = db.execute_query("SELECT role, page_id, can_access FROM role_page_permissions ORDER BY role, page_id")
        return perms
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/permissions/page-access")
def save_page_access_permissions(req: PagePermissionsBatch):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for p in req.permissions:
                    # Enforce admin always has access to all pages
                    can_acc = True if p.role == 'admin' else p.can_access
                    cur.execute("""
                    INSERT INTO role_page_permissions (role, page_id, can_access)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (role, page_id)
                    DO UPDATE SET can_access = EXCLUDED.can_access;
                    """, (p.role, p.page_id, can_acc))
                conn.commit()
                return {"status": "success", "message": "Page access permissions updated successfully"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _ensure_user_page_permissions_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS user_page_permissions (
            id SERIAL PRIMARY KEY,
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            page_id VARCHAR(60) NOT NULL,
            can_access BOOLEAN NOT NULL DEFAULT true,
            CONSTRAINT uq_user_page_id UNIQUE (user_id, page_id)
        );
        """
    )


@app.get("/api/permissions/user-access")
def get_user_access_permissions(user_id: Optional[int] = None):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_user_page_permissions_table(cur)
                conn.commit()
        finally:
            db.release_db_connection(conn)
        if user_id is not None:
            perms = db.execute_query(
                "SELECT user_id, page_id, can_access FROM user_page_permissions WHERE user_id = %s ORDER BY page_id",
                (user_id,),
            )
        else:
            perms = db.execute_query(
                "SELECT user_id, page_id, can_access FROM user_page_permissions ORDER BY user_id, page_id"
            )
        return perms
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/permissions/user-access")
def save_user_access_permissions(req: UserPagePermissionsBatch):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_user_page_permissions_table(cur)
                for p in req.permissions:
                    # Root admin account (ID 1) always retains full access to all pages
                    can_acc = True if p.user_id == 1 else p.can_access
                    cur.execute(
                        """
                        INSERT INTO user_page_permissions (user_id, page_id, can_access)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (user_id, page_id)
                        DO UPDATE SET can_access = EXCLUDED.can_access;
                        """,
                        (p.user_id, p.page_id, can_acc),
                    )
                conn.commit()
                return {"status": "success", "message": "User page access permissions updated successfully"}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _ensure_activity_logs_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS system_activity_logs (
            id SERIAL PRIMARY KEY,
            user_id INTEGER,
            username VARCHAR(80) DEFAULT '',
            full_name VARCHAR(120) DEFAULT '',
            role VARCHAR(50) DEFAULT '',
            action VARCHAR(30) NOT NULL,
            page VARCHAR(100) NOT NULL,
            module VARCHAR(50) DEFAULT '',
            method VARCHAR(10) DEFAULT '',
            endpoint VARCHAR(200) DEFAULT '',
            details TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )


def _record_activity_log(
    user_id=None,
    username="",
    full_name="",
    role="",
    action="VIEW",
    page="",
    module="",
    method="GET",
    endpoint="",
    details=""
):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_activity_logs_table(cur)
                cur.execute(
                    """
                    INSERT INTO system_activity_logs (
                        user_id, username, full_name, role, action, page, module, method, endpoint, details
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
                    """,
                    (
                        int(user_id) if str(user_id).isdigit() else None,
                        str(username or "")[:80],
                        str(full_name or "")[:120],
                        str(role or "")[:50],
                        str(action or "VIEW")[:30],
                        str(page or "Portal")[:100],
                        str(module or "")[:50],
                        str(method or "")[:10],
                        str(endpoint or "")[:200],
                        str(details or "")[:500],
                    ),
                )
                conn.commit()
        finally:
            db.release_db_connection(conn)
    except Exception:
        pass


def _infer_log_meta(method: str, path: str):
    p = path.lower()
    action = "DELETE" if method == "DELETE" else ("UPDATE" if method in ("PUT", "PATCH") else "ENTRY")
    if "/lock" in p or "/unlock" in p or "/permissions" in p or "/budget" in p or "/toggle" in p:
        if method != "DELETE":
            action = "UPDATE"

    module = "general"
    page = "Operations"
    if "/matrix" in p or "/entries" in p or "/food" in p or "/workstation" in p:
        module = "food" if "/food" in p else "data_entry"
        page = "Data Entry / Matrix"
    elif "/hostel/daily-occupancy" in p:
        module, page = "hostel", "Hostel — Daily Occupancy"
    elif "/hostel" in p:
        module, page = "hostel", "Hostel — Data Entry / Master"
    elif "/transport/vehicles" in p:
        module, page = "transport", "Transport — Vehicle Wise Ledger"
    elif "/transport/budget" in p:
        module, page = "transport", "Transport — Fleet Budget"
    elif "/transport" in p:
        module, page = "transport", "Transport — Data Entry / Master"
    elif "/audit" in p:
        module, page = "audit", "Audit — 4-Topic Entry / Master"
    elif "/purchase/summary2" in p:
        module, page = "purchase", "Purchase — Summary 2"
    elif "/purchase" in p:
        module, page = "purchase", "Purchase — Summary 1"
    elif "/cctv/camera-status" in p:
        module, page = "cctv", "CCTV — Camera Status & Offline Tracker"
    elif "/cctv" in p:
        module, page = "cctv", "CCTV — Entry / Master"
    elif "/attachments" in p:
        module, page = "attachments", "Attachments & Bills"
    elif "/periods" in p:
        module, page = "master_data", "Master Data — Billing Periods"
    elif "/master" in p or "/cost-heads" in p or "/categories" in p:
        module, page = "master_data", "Master Data Configuration"
    elif "/users" in p:
        module, page = "admin", "Admin — User Control"
    elif "/permissions" in p:
        module, page = "admin", "Admin — Page Control"
    elif "/system" in p:
        module, page = "admin", "Admin — System & Backup"

    details = f"{method} {path}"
    return action, page, module, details


@app.post("/api/users/{user_id}/revoke-sessions")
def admin_revoke_user_sessions(user_id: int):
    revoked = security.revoke_all_user_sessions(user_id)
    return {"status": "success", "revoked_sessions": revoked, "message": f"Revoked {revoked} session(s) for user {user_id}."}


def _log_http_mutation(request: Request, norm_path: str):
    auth_u = getattr(request.state, "auth_user", None) or {}
    uid = auth_u.get("id")
    uname = auth_u.get("username") or ""
    fname = auth_u.get("full_name") or uname or "System User"
    role = auth_u.get("role") or ""
    action, page, module, details = _infer_log_meta(request.method, norm_path)
    _record_activity_log(
        user_id=uid,
        username=uname,
        full_name=fname,
        role=role,
        action=action,
        page=page,
        module=module,
        method=request.method,
        endpoint=norm_path,
        details=f"{details} [IP {security.get_client_ip(request)}]",
    )


@app.post("/api/logs/view")
def record_page_view_log(req: Dict[str, Any], request: Request):
    auth_u = getattr(request.state, "auth_user", None) or {}
    uid = auth_u.get("id")
    uname = auth_u.get("username") or ""
    fname = auth_u.get("full_name") or uname or "User"
    role = auth_u.get("role") or ""
    page = str(req.get("page") or "Portal").strip()
    module = str(req.get("module") or "").strip()
    details = str(req.get("details") or f"Viewed {page}").strip()
    _record_activity_log(
        user_id=uid,
        username=uname,
        full_name=fname,
        role=role,
        action="VIEW",
        page=page,
        module=module,
        method="VIEW",
        endpoint=page,
        details=details,
    )
    return {"status": "success"}


@app.get("/api/logs")
def get_system_activity_logs(
    limit: int = 10,
    offset: int = 0,
    action: Optional[str] = None,
    module: Optional[str] = None,
    user_id: Optional[str] = None,
    search: Optional[str] = None,
):
    try:
        safe_limit = max(10, min(50, int(limit)))
        safe_offset = max(0, int(offset))
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_activity_logs_table(cur)
                conn.commit()
        finally:
            db.release_db_connection(conn)

        clauses = []
        params = []
        if action and action.lower() != "all":
            clauses.append("UPPER(action) = UPPER(%s)")
            params.append(action.strip())
        if module and module.lower() != "all":
            clauses.append("LOWER(module) = LOWER(%s)")
            params.append(module.strip())
        if user_id and user_id.lower() != "all":
            if str(user_id).strip().isdigit():
                clauses.append("user_id = %s")
                params.append(int(user_id))
            else:
                clauses.append("LOWER(username) = LOWER(%s)")
                params.append(user_id.strip())
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append("(username ILIKE %s OR full_name ILIKE %s OR page ILIKE %s OR details ILIKE %s)")
            params.extend([like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        cnt_row = db.execute_query(
            f"SELECT COUNT(*) AS total FROM system_activity_logs {where_sql};",
            tuple(params),
            fetch_all=False,
        )
        total = int(cnt_row["total"]) if cnt_row else 0

        rows = db.execute_query(
            f"""
            SELECT id, user_id, username, full_name, role, action, page, module, method, endpoint, details, created_at
            FROM system_activity_logs
            {where_sql}
            ORDER BY created_at DESC, id DESC
            LIMIT %s OFFSET %s;
            """,
            tuple(params + [safe_limit, safe_offset]),
        )
        out = []
        for r in rows:
            item = dict(r)
            if isinstance(item.get("created_at"), (datetime, date)):
                item["created_at"] = item["created_at"].isoformat()
            out.append(item)

        return {
            "status": "success",
            "logs": out,
            "total": total,
            "limit": safe_limit,
            "offset": safe_offset,
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/system/backup")
def download_database_backup(request: Request):
    security.check_sensitive_rate_limit(security.get_client_ip(request), "db_backup", max_hits=6, window_s=60)
    try:
        sql_dump = system_manager.generate_sql_dump()
        date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
        filename = f"rathinam_erp_backup_{date_str}.sql"
        return Response(
            content=sql_dump,
            media_type="application/sql",
            headers={
                "Content-Disposition": f"attachment; filename={filename}",
                "X-Content-Type-Options": "nosniff",
            }
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to generate database dump: {str(e)}")

@app.post("/api/system/restore")
async def restore_database_backup(request: Request, file: UploadFile = File(...)):
    security.check_sensitive_rate_limit(security.get_client_ip(request), "db_restore", max_hits=3, window_s=300)
    try:
        content_bytes = await file.read()
        security.validate_upload_file(file.filename or "", len(content_bytes), sql_restore=True)
        sql_text = content_bytes.decode("utf-8", errors="replace")

        res = system_manager.restore_sql_dump(sql_text)
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Database restore failed: {str(e)}")

@app.post("/api/system/clear-dummy-data")
def clear_database_dummy_data(req: ClearDataRequest):
    try:
        if req.confirmation_code != "DELETE-DUMMY-DATA":
            raise HTTPException(status_code=400, detail="Invalid confirmation code. You must type DELETE-DUMMY-DATA exactly.")

        res = system_manager.clear_dummy_data()
        return res
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to clear dummy data: {str(e)}")

@app.post("/api/system/seed-default")
def reseed_database_demo_data():
    try:
        res = system_manager.reseed_demo_data()
        return res
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to re-seed data: {str(e)}")


# =========================================================================
# MONTHLY ATTACHMENTS & SUPPORTING DOCUMENTS MANAGEMENT (IMAGE, PDF, PPT, EXCEL, LINKS)
# =========================================================================

def _detect_file_type(filename: str, is_link: bool = False, url: str = "") -> str:
    if is_link:
        u = (url or filename).lower()
        if "sheet" in u or "excel" in u or ".csv" in u:
            return "excel"
        if "slide" in u or "presentation" in u or "ppt" in u:
            return "ppt"
        if "doc" in u or "word" in u:
            return "doc"
        if "drive.google.com" in u or "onedrive" in u or "dropbox" in u:
            return "cloud_drive"
        return "link"
    
    fn = filename.lower()
    if any(fn.endswith(ext) for ext in [".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg", ".bmp"]):
        return "image"
    if any(fn.endswith(ext) for ext in [".mp4", ".webm", ".mov", ".avi", ".mkv", ".m4v"]):
        return "video"
    if any(fn.endswith(ext) for ext in [".mp3", ".wav", ".ogg", ".m4a", ".aac"]):
        return "audio"
    if fn.endswith(".pdf"):
        return "pdf"
    if any(fn.endswith(ext) for ext in [".ppt", ".pptx"]):
        return "ppt"
    if any(fn.endswith(ext) for ext in [".xls", ".xlsx", ".csv"]):
        return "excel"
    if any(fn.endswith(ext) for ext in [".doc", ".docx", ".txt", ".rtf"]):
        return "doc"
    return "other"


@app.get("/api/attachments")
def get_monthly_attachments(module: str = "food", period_id: Optional[int] = None, branch: Optional[str] = None):
    """
    Fetches attachments for a given module and period.
    Also returns a summary map of attachment counts per period.
    """
    try:
        where_clauses = ["module = %s"]
        params = [module]

        if period_id is not None:
            where_clauses.append("period_id = %s")
            params.append(period_id)

        if branch and branch != "all":
            where_clauses.append("(branch = %s OR branch = 'Common' OR branch IS NULL)")
            params.append(branch)

        sql = f"""
            SELECT id, module, period_id, branch, file_name, file_type, file_path, file_size, mime_type, is_link, uploaded_by, COALESCE(topic, '') AS topic, created_at
            FROM monthly_attachments
            WHERE {' AND '.join(where_clauses)}
            ORDER BY created_at DESC;
        """
        rows = db.execute_query(sql, tuple(params))
        attachments = []
        for r in rows:
            attachments.append({
                "id": r["id"],
                "module": r["module"],
                "period_id": r["period_id"],
                "branch": r.get("branch") or "Common",
                "file_name": r["file_name"],
                "file_type": r["file_type"],
                "file_path": r["file_path"],
                "file_size": int(r.get("file_size") or 0),
                "mime_type": r.get("mime_type") or "",
                "is_link": bool(r.get("is_link")),
                "uploaded_by": r.get("uploaded_by") or "User",
                "topic": r.get("topic") or "",
                "created_at": r["created_at"].isoformat() if hasattr(r["created_at"], "isoformat") else str(r["created_at"])
            })

        summary_rows = db.execute_query("""
            SELECT period_id, COUNT(*) AS count
            FROM monthly_attachments
            WHERE module = %s
            GROUP BY period_id;
        """, (module,))
        summary = {str(sr["period_id"]): int(sr["count"]) for sr in summary_rows}

        return {
            "status": "success",
            "module": module,
            "period_id": period_id,
            "total_count": len(attachments),
            "summary": summary,
            "attachments": attachments
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch attachments: {str(e)}")


@app.get("/api/attachments/summary")
def get_monthly_attachments_summary(module: str = "food"):
    """
    Returns attachment counts per period for a given module so the Dashboard and Data Entry can show badges.
    """
    try:
        rows = db.execute_query("""
            SELECT period_id, COUNT(*) AS count
            FROM monthly_attachments
            WHERE module = %s
            GROUP BY period_id;
        """, (module,))
        summary = {str(r["period_id"]): int(r["count"]) for r in rows}
        return {"status": "success", "module": module, "summary": summary}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/attachments/upload")
async def upload_monthly_attachments(
    files: List[UploadFile] = File(...),
    module: str = Form(...),
    period_id: int = Form(...),
    branch: Optional[str] = Form("Common"),
    uploaded_by: Optional[str] = Form("User"),
    topic: Optional[str] = Form("")
):
    """
    Uploads one or more files (image, pdf, ppt, excel, doc) for a specific monthly entry.
    Saves all files inside backend/media/<department>/... named with department and details,
    and records them in PostgreSQL monthly_attachments.
    """
    try:
        mod_slug = _safe_media_slug(module, fallback="general")
        branch_slug = _safe_media_slug(branch, fallback="common")
        topic_value = (topic or "").strip()
        topic_slug = _safe_media_slug(topic_value, fallback="", max_len=30) if topic_value else ""

        period_row = db.execute_query(
            "SELECT period_code FROM billing_periods WHERE id = %s;",
            (period_id,),
            fetch_all=False
        )
        period_code = str(period_row["period_code"]) if period_row and period_row.get("period_code") else f"p{period_id}"
        period_slug = _safe_media_slug(period_code, fallback=f"p{period_id}")

        is_food_dashboard_img = (mod_slug == "food" and topic_value.casefold() == FOOD_DASHBOARD_IMAGE_TOPIC.casefold())
        image_folder = None
        year_folder = None
        month_folder = None
        if is_food_dashboard_img:
            if not period_row:
                raise HTTPException(status_code=404, detail="Billing period not found")
            try:
                period_date = datetime.strptime(str(period_row["period_code"]), "%Y-%m")
            except ValueError:
                raise HTTPException(status_code=400, detail="Billing period must use a YYYY-MM month code")
            year_folder = period_date.strftime("%Y")
            month_folder = period_date.strftime("%B")
            image_folder = os.path.join(media_dir, "food", "images", year_folder, month_folder)

        attach_dir = os.path.join(media_dir, mod_slug, "attachments", period_slug)
        os.makedirs(attach_dir, exist_ok=True)

        created_records = []
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                for file in files:
                    orig_name = file.filename or "attachment"
                    safe_name = re.sub(r'[^a-zA-Z0-9_.-]', '_', orig_name)
                    unique_id = uuid.uuid4().hex[:8]
                    parts = [mod_slug, branch_slug, period_slug]
                    if topic_slug:
                        parts.append(topic_slug)
                    parts.append(unique_id)
                    saved_filename = f"{'_'.join(parts)}_{safe_name}"
                    file_type = _detect_file_type(orig_name, is_link=False)
                    if image_folder and file_type == "image":
                        os.makedirs(image_folder, exist_ok=True)
                        file_dest_path = os.path.join(image_folder, saved_filename)
                        relative_url = f"/media/food/images/{year_folder}/{month_folder}/{saved_filename}"
                    else:
                        file_dest_path = os.path.join(attach_dir, saved_filename)
                        relative_url = f"/media/{mod_slug}/attachments/{period_slug}/{saved_filename}"

                    content = await file.read()
                    file_size = len(content)
                    security.validate_upload_file(orig_name, file_size)
                    with open(file_dest_path, "wb") as f_out:
                        f_out.write(content)

                    mime_type = file.content_type or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"

                    cur.execute("""
                        INSERT INTO monthly_attachments (module, period_id, branch, file_name, file_type, file_path, file_size, mime_type, is_link, uploaded_by, topic)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, false, %s, %s)
                        RETURNING id, created_at;
                    """, (module, period_id, branch or "Common", orig_name, file_type, relative_url, file_size, mime_type, uploaded_by or "User", (topic or "").strip()))
                    inserted = cur.fetchone()
                    conn.commit()

                    created_records.append({
                        "id": inserted[0],
                        "module": module,
                        "period_id": period_id,
                        "branch": branch or "Common",
                        "file_name": orig_name,
                        "file_type": file_type,
                        "file_path": relative_url,
                        "file_size": file_size,
                        "mime_type": mime_type,
                        "is_link": False,
                        "uploaded_by": uploaded_by or "User",
                        "topic": (topic or "").strip(),
                        "created_at": inserted[1].isoformat() if hasattr(inserted[1], "isoformat") else str(inserted[1])
                    })
            return {
                "status": "success",
                "message": f"Successfully uploaded {len(created_records)} file(s)",
                "attachments": created_records
            }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Upload failed: {str(e)}")


class AttachmentLinkRequest(BaseModel):
    module: str
    period_id: int
    branch: Optional[str] = "Common"
    url: str
    title: str
    uploaded_by: Optional[str] = "User"
    topic: Optional[str] = ""


@app.post("/api/attachments/link")
def add_attachment_link(req: AttachmentLinkRequest):
    """
    Attaches an external web link or cloud document (Google Drive, OneDrive, Sheet, etc.) to the monthly entry.
    """
    try:
        url = req.url.strip()
        if not url:
            raise HTTPException(status_code=400, detail="URL cannot be empty")
        if not (url.startswith("http://") or url.startswith("https://")):
            url = "https://" + url

        title = req.title.strip() if req.title and req.title.strip() else url
        file_type = _detect_file_type(title, is_link=True, url=url)

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute("""
                    INSERT INTO monthly_attachments (module, period_id, branch, file_name, file_type, file_path, file_size, mime_type, is_link, uploaded_by, topic)
                    VALUES (%s, %s, %s, %s, %s, %s, 0, 'text/uri-list', true, %s, %s)
                    RETURNING id, created_at;
                """, (req.module, req.period_id, req.branch or "Common", title, file_type, url, req.uploaded_by or "User", (req.topic or "").strip()))
                row = cur.fetchone()
                conn.commit()

                return {
                    "status": "success",
                    "message": "Link attached successfully",
                    "attachment": {
                        "id": row[0],
                        "module": req.module,
                        "period_id": req.period_id,
                        "branch": req.branch or "Common",
                        "file_name": title,
                        "file_type": file_type,
                        "file_path": url,
                        "file_size": 0,
                        "mime_type": "text/uri-list",
                        "is_link": True,
                        "uploaded_by": req.uploaded_by or "User",
                        "topic": (req.topic or "").strip(),
                        "created_at": row[1].isoformat() if hasattr(row[1], "isoformat") else str(row[1])
                    }
                }
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to add link: {str(e)}")


@app.delete("/api/attachments/{attachment_id}")
def delete_attachment(attachment_id: int):
    """
    Deletes an attachment from database and physically removes the file from disk if it was an upload.
    """
    try:
        row = db.execute_query(
            "SELECT id, file_path, is_link FROM monthly_attachments WHERE id = %s;",
            (attachment_id,),
            fetch_all=False
        )
        if not row:
            raise HTTPException(status_code=404, detail="Attachment not found")

        if not row.get("is_link"):
            file_path = row.get("file_path", "")
            local_file = _resolve_uploaded_file_path(file_path)
            if local_file and os.path.exists(local_file):
                try:
                    os.remove(local_file)
                except Exception as fe:
                    print(f"[Attachment Delete Notice] Could not remove physical file {local_file}: {fe}")

        db.execute_commit("DELETE FROM monthly_attachments WHERE id = %s;", (attachment_id,))
        return {"status": "success", "message": "Attachment deleted successfully", "deleted_id": attachment_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete attachment: {str(e)}")


def _resolve_attachment_file(attachment_id: int):
    row = db.execute_query(
        "SELECT id, file_name, file_type, file_path, mime_type, is_link FROM monthly_attachments WHERE id = %s;",
        (attachment_id,),
        fetch_all=False
    )
    if not row:
        raise HTTPException(status_code=404, detail="Attachment not found")
    file_path = row.get("file_path") or ""
    if row.get("is_link"):
        raise HTTPException(status_code=400, detail="Attachment is an external link, not a local file")
    local_file = _resolve_uploaded_file_path(file_path)
    if not local_file:
        raise HTTPException(status_code=400, detail="Attachment is not stored locally")
    if not os.path.exists(local_file):
        raise HTTPException(status_code=404, detail="Physical file not found on server")
    mime_type = row.get("mime_type") or mimetypes.guess_type(row.get("file_name") or os.path.basename(local_file))[0] or "application/octet-stream"
    return row, local_file, mime_type


@app.get("/api/attachments/{attachment_id}/download")
def download_attachment_file(attachment_id: int):
    """
    Serves the exact binary file with Content-Disposition: attachment and original filename,
    routed under /api/ so Vite and reverse proxies never return HTML fallback pages.
    """
    row, local_file, mime_type = _resolve_attachment_file(attachment_id)
    return FileResponse(
        path=local_file,
        filename=row.get("file_name") or os.path.basename(local_file),
        media_type=mime_type,
        content_disposition_type="attachment"
    )


@app.get("/api/attachments/{attachment_id}/view")
def view_attachment_file(attachment_id: int):
    """
    Serves the file inline for in-site media preview (images, PDFs, audio, video).
    """
    row, local_file, mime_type = _resolve_attachment_file(attachment_id)
    return FileResponse(
        path=local_file,
        media_type=mime_type,
        content_disposition_type="inline"
    )


def _extract_pptx_slides(local_file: str):
    """Extracts structured slides from a local .pptx presentation file."""
    import pptx

    prs = pptx.Presentation(local_file)
    slides_data = []

    for idx, slide in enumerate(prs.slides):
        slide_num = idx + 1
        title = ""
        if slide.shapes.title and slide.shapes.title.text:
            title = slide.shapes.title.text.strip()

        text_blocks = []
        tables = []
        has_image = False

        for shape in slide.shapes:
            if shape.has_table:
                tbl = shape.table
                table_matrix = []
                for r in tbl.rows:
                    row_vals = [cell.text.strip() for cell in r.cells]
                    table_matrix.append(row_vals)
                if table_matrix:
                    tables.append(table_matrix)
            elif shape.shape_type == 13:
                has_image = True
            elif shape.has_text_frame and shape != slide.shapes.title:
                for p in shape.text_frame.paragraphs:
                    p_text = p.text.strip()
                    if p_text:
                        text_blocks.append({
                            "text": p_text,
                            "level": p.level or 0
                        })

        notes = ""
        try:
            if slide.has_notes_slide and slide.notes_slide.notes_text_frame:
                notes = slide.notes_slide.notes_text_frame.text.strip()
        except Exception:
            pass

        if not title and text_blocks:
            title = text_blocks[0]["text"]
            text_blocks = text_blocks[1:]
        elif not title:
            title = f"Slide {slide_num}"

        slides_data.append({
            "slide_number": slide_num,
            "title": title,
            "text_blocks": text_blocks,
            "tables": tables,
            "has_image": has_image,
            "notes": notes
        })

    return slides_data


def _build_external_preview_url(raw_url: str) -> Dict[str, Any]:
    """Converts common cloud document/sheet links into embeddable preview URLs where supported."""
    u = (raw_url or "").strip()
    embed_url = u
    provider = "web"

    sheet_match = re.search(r"docs\.google\.com/spreadsheets/d/([a-zA-Z0-9_-]+)", u)
    doc_match = re.search(r"docs\.google\.com/document/d/([a-zA-Z0-9_-]+)", u)
    slide_match = re.search(r"docs\.google\.com/presentation/d/([a-zA-Z0-9_-]+)", u)
    drive_file_match = re.search(r"drive\.google\.com/(?:file/d/|open\?id=)([a-zA-Z0-9_-]+)", u)
    drive_folder_match = re.search(r"drive\.google\.com/drive/(?:u/\d+/)?folders/([a-zA-Z0-9_-]+)", u)

    if sheet_match:
        gid_match = re.search(r"[?#&]gid=(\d+)", u)
        gid_qs = f"&gid={gid_match.group(1)}" if gid_match else ""
        embed_url = f"https://docs.google.com/spreadsheets/d/{sheet_match.group(1)}/preview?rm=minimal{gid_qs}"
        provider = "google_sheets"
    elif doc_match:
        embed_url = f"https://docs.google.com/document/d/{doc_match.group(1)}/preview"
        provider = "google_docs"
    elif slide_match:
        embed_url = f"https://docs.google.com/presentation/d/{slide_match.group(1)}/embed?start=false&loop=false&delayms=3000"
        provider = "google_slides"
    elif drive_file_match:
        embed_url = f"https://drive.google.com/file/d/{drive_file_match.group(1)}/preview"
        provider = "google_drive_file"
    elif drive_folder_match:
        embed_url = f"https://drive.google.com/embeddedfolderview?id={drive_folder_match.group(1)}#list"
        provider = "google_drive_folder"

    return {
        "url": u,
        "embed_url": embed_url,
        "provider": provider,
        "embeddable": True,
    }


def _format_cell_preview_value(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "TRUE" if val else "FALSE"
    if isinstance(val, datetime):
        return val.strftime("%d-%m-%Y %H:%M") if (val.hour or val.minute) else val.strftime("%d-%m-%Y")
    if isinstance(val, date):
        return val.strftime("%d-%m-%Y")
    if isinstance(val, Decimal):
        f = float(val)
        return str(int(f)) if f.is_integer() else f"{f:,.2f}".rstrip("0").rstrip(".")
    if isinstance(val, float):
        if math.isnan(val) or math.isinf(val):
            return ""
        return str(int(val)) if val.is_integer() else f"{round(val, 4)}"
    return str(val)


def _extract_spreadsheet_preview(local_file: str, orig_name: str, max_rows: int = 250, max_cols: int = 35) -> Dict[str, Any]:
    """Extracts tabular sheet previews from .xlsx, .xlsm, or .csv files."""
    lower_name = (orig_name or local_file).lower()

    if lower_name.endswith(".csv"):
        raw_rows = []
        used_encoding = "utf-8-sig"
        for enc in ("utf-8-sig", "utf-8", "latin-1"):
            try:
                with open(local_file, "r", encoding=enc, newline="") as fh:
                    reader = csv.reader(fh)
                    raw_rows = [list(r) for r in reader]
                used_encoding = enc
                break
            except UnicodeDecodeError:
                continue

        max_detected_cols = max((len(r) for r in raw_rows), default=0)
        shown_rows = raw_rows[:max_rows]
        shown_cols = min(max_detected_cols, max_cols)
        normalized_rows = [
            [_format_cell_preview_value(r[c]) if c < len(r) else "" for c in range(shown_cols)]
            for r in shown_rows
        ]
        return {
            "status": "success",
            "preview_kind": "spreadsheet",
            "sheets": [
                {
                    "name": os.path.splitext(orig_name or "Sheet1")[0] or "Sheet1",
                    "total_rows": len(raw_rows),
                    "total_cols": max_detected_cols,
                    "shown_rows": len(normalized_rows),
                    "shown_cols": shown_cols,
                    "truncated": len(raw_rows) > max_rows or max_detected_cols > max_cols,
                    "encoding": used_encoding,
                    "rows": normalized_rows,
                }
            ],
        }

    if lower_name.endswith(".xls") and not lower_name.endswith(".xlsx") and not lower_name.endswith(".xlsm"):
        return {
            "status": "unsupported_format",
            "preview_kind": "unsupported_spreadsheet",
            "message": "Legacy binary .xls files cannot be parsed inline; please save as .xlsx/.csv or download the file.",
            "sheets": [],
        }

    import openpyxl

    wb = openpyxl.load_workbook(local_file, read_only=True, data_only=True)
    try:
        sheets_payload = []
        for sheet_name in wb.sheetnames[:15]:
            ws = wb[sheet_name]
            collected = []
            total_rows = 0
            max_col_seen = 0
            for idx, row_vals in enumerate(ws.iter_rows(values_only=True), start=1):
                total_rows = idx
                row_list = [_format_cell_preview_value(c) for c in row_vals[:max_cols]]
                while row_list and row_list[-1] == "":
                    row_list.pop()
                if row_list:
                    max_col_seen = max(max_col_seen, len(row_list))
                if idx <= max_rows:
                    collected.append(row_list)

            while collected and all(cell == "" for cell in collected[-1]):
                collected.pop()

            shown_cols = max((len(r) for r in collected), default=0)
            padded_rows = [
                r + [""] * max(0, shown_cols - len(r))
                for r in collected
            ]
            sheets_payload.append({
                "name": sheet_name,
                "total_rows": total_rows,
                "total_cols": max(max_col_seen, int(ws.max_column or shown_cols)),
                "shown_rows": len(padded_rows),
                "shown_cols": shown_cols,
                "truncated": total_rows > max_rows or int(ws.max_column or 0) > max_cols,
                "rows": padded_rows,
            })

        return {
            "status": "success",
            "preview_kind": "spreadsheet",
            "sheets": sheets_payload,
        }
    finally:
        wb.close()


def _build_record_preview_payload(row: Dict[str, Any], view_url: str, download_url: str) -> Dict[str, Any]:
    """Builds a unified in-app preview payload for uploaded files and external links."""
    base = {
        "id": row["id"],
        "file_name": row.get("file_name") or "",
        "file_type": row.get("file_type") or "other",
        "is_link": bool(row.get("is_link")),
        "view_url": view_url,
        "download_url": download_url,
    }

    if base["is_link"]:
        link_info = _build_external_preview_url(row.get("file_path") or "")
        return {
            "status": "success",
            "preview_kind": "link",
            **base,
            **link_info,
        }

    file_path = row.get("file_path") or ""
    local_file = _resolve_uploaded_file_path(file_path)
    if not local_file:
        raise HTTPException(status_code=400, detail="File is not stored locally")
    if not os.path.exists(local_file):
        raise HTTPException(status_code=404, detail="Physical file not found on server")

    ftype = base["file_type"]
    if ftype == "excel":
        try:
            sheet_data = _extract_spreadsheet_preview(local_file, base["file_name"])
            return {**base, **sheet_data}
        except Exception as se:
            return {
                "status": "parse_error",
                "preview_kind": "spreadsheet_error",
                "message": f"Could not parse spreadsheet preview: {str(se)}",
                "sheets": [],
                **base,
            }

    if ftype == "ppt":
        if not local_file.lower().endswith(".pptx"):
            return {
                "status": "legacy_format",
                "preview_kind": "ppt",
                "message": "Direct slide extraction supports PPTX format. Download the presentation to view.",
                "total_slides": 0,
                "slides": [],
                **base,
            }
        try:
            slides_data = _extract_pptx_slides(local_file)
            return {
                "status": "success",
                "preview_kind": "ppt",
                "total_slides": len(slides_data),
                "slides": slides_data,
                **base,
            }
        except Exception as pe:
            return {
                "status": "parse_error",
                "preview_kind": "ppt",
                "message": f"Could not parse PPTX slides: {str(pe)}",
                "total_slides": 0,
                "slides": [],
                **base,
            }

    if local_file.lower().endswith((".txt", ".log", ".json", ".md", ".csv")):
        try:
            with open(local_file, "r", encoding="utf-8", errors="replace") as fh:
                snippet = fh.read(120000)
            return {
                "status": "success",
                "preview_kind": "text",
                "text": snippet,
                **base,
            }
        except Exception:
            pass

    return {
        "status": "success",
        "preview_kind": ftype,
        **base,
    }


@app.get("/api/attachments/{attachment_id}/preview")
def preview_monthly_attachment(attachment_id: int):
    """Returns structured in-app preview data (spreadsheet sheets, PPT slides, embed link, or inline media URL)."""
    row = db.execute_query(
        "SELECT id, file_name, file_type, file_path, is_link FROM monthly_attachments WHERE id = %s;",
        (attachment_id,),
        fetch_all=False,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Attachment not found")
    return _build_record_preview_payload(
        row,
        view_url=f"/api/attachments/{attachment_id}/view",
        download_url=f"/api/attachments/{attachment_id}/download",
    )


@app.get("/api/attachments/{attachment_id}/slides")
def get_attachment_presentation_slides(attachment_id: int):
    """
    Extracts slide-by-slide presentation data from a PowerPoint (.pptx) file.
    Returns structured slides with titles, bullet points, text blocks, tables, and notes.
    """
    try:
        row = db.execute_query(
            "SELECT id, file_name, file_type, file_path, is_link FROM monthly_attachments WHERE id = %s;",
            (attachment_id,),
            fetch_all=False
        )
        if not row:
            raise HTTPException(status_code=404, detail="Attachment not found")

        file_path = row.get("file_path", "")
        if row.get("is_link") or not file_path.startswith(("/media/", "/uploads/")):
            return {
                "status": "external_link",
                "attachment_id": attachment_id,
                "file_name": row["file_name"],
                "file_path": file_path,
                "is_link": True,
                "total_slides": 0,
                "slides": []
            }

        local_file = _resolve_uploaded_file_path(file_path)
        if not local_file:
            raise HTTPException(status_code=400, detail="Attachment is not stored locally")

        if not os.path.exists(local_file):
            raise HTTPException(status_code=404, detail="Physical presentation file not found on server")

        if not local_file.lower().endswith(".pptx"):
            return {
                "status": "legacy_format",
                "message": "Direct slide extraction supports PPTX format. You can download the presentation directly.",
                "attachment_id": attachment_id,
                "file_name": row["file_name"],
                "file_path": file_path,
                "total_slides": 0,
                "slides": []
            }

        try:
            slides_data = _extract_pptx_slides(local_file)
            return {
                "status": "success",
                "attachment_id": attachment_id,
                "file_name": row["file_name"],
                "file_path": file_path,
                "total_slides": len(slides_data),
                "slides": slides_data
            }
        except Exception as pe:
            return {
                "status": "parse_error",
                "message": f"Could not parse PPTX slides: {str(pe)}",
                "attachment_id": attachment_id,
                "file_name": row["file_name"],
                "file_path": file_path,
                "total_slides": 0,
                "slides": []
            }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



# ==============================================================================
# MASTER SHEET (FULL FISCAL YEAR & NEXT-YEAR COMMON DOCUMENTS, LINKS & PREVIEW)
# ==============================================================================

def _ensure_default_fiscal_years(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS fiscal_years (
            id SERIAL PRIMARY KEY,
            year_code VARCHAR(20) NOT NULL UNIQUE,
            start_date DATE NOT NULL,
            end_date DATE NOT NULL,
            is_active BOOLEAN NOT NULL DEFAULT true,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        INSERT INTO fiscal_years (year_code, start_date, end_date, is_active)
        VALUES
            ('2026-2027', '2026-06-01', '2027-05-31', true),
            ('2027-2028', '2027-06-01', '2028-05-31', true)
        ON CONFLICT (year_code) DO NOTHING;
        """
    )


def _ensure_master_sheet_table(cur):
    _ensure_default_fiscal_years(cur)
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS master_sheet_attachments (
            id SERIAL PRIMARY KEY,
            module VARCHAR(50) NOT NULL DEFAULT 'food',
            fiscal_year_id INT NULL REFERENCES fiscal_years(id) ON DELETE SET NULL,
            fiscal_year_code VARCHAR(20) NOT NULL DEFAULT '2026-2027',
            title VARCHAR(255) NOT NULL DEFAULT '',
            file_name VARCHAR(255) NOT NULL,
            file_type VARCHAR(50) NOT NULL DEFAULT 'excel',
            file_path TEXT NOT NULL,
            file_size BIGINT DEFAULT 0,
            mime_type VARCHAR(150) DEFAULT '',
            is_link BOOLEAN DEFAULT FALSE,
            notes TEXT DEFAULT '',
            uploaded_by VARCHAR(100) DEFAULT 'User',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_master_sheet_mod_fy
            ON master_sheet_attachments(module, fiscal_year_code, created_at DESC);
        """
    )


class FiscalYearCreateRequest(BaseModel):
    year_code: str
    start_date: Optional[str] = None
    end_date: Optional[str] = None


class MasterSheetLinkRequest(BaseModel):
    module: str = "food"
    fiscal_year_code: str = "2026-2027"
    title: str = ""
    url: str
    notes: Optional[str] = ""
    uploaded_by: Optional[str] = "User"


def _fetch_fiscal_years_list(cur) -> List[Dict[str, Any]]:
    _ensure_default_fiscal_years(cur)
    cur.execute(
        """
        SELECT id, year_code, start_date, end_date, is_active
        FROM fiscal_years
        ORDER BY start_date ASC, year_code ASC, id ASC;
        """
    )
    return [
        {
            "id": r[0],
            "year_code": r[1],
            "start_date": str(r[2]) if r[2] else None,
            "end_date": str(r[3]) if r[3] else None,
            "is_active": bool(r[4]),
        }
        for r in cur.fetchall()
    ]


@app.get("/api/fiscal-years")
def get_fiscal_years():
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                years = _fetch_fiscal_years_list(cur)
                conn.commit()
                return {"status": "success", "years": years}
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/fiscal-years")
def create_fiscal_year(req: FiscalYearCreateRequest):
    code = (req.year_code or "").strip()
    if not code or len(code) > 20:
        raise HTTPException(status_code=400, detail="Valid fiscal year code is required (e.g. 2027-2028).")

    start_d = (req.start_date or "").strip()
    end_d = (req.end_date or "").strip()
    if not start_d or not end_d:
        m = re.match(r"^(\d{4})-(\d{4})$", code)
        if not m:
            raise HTTPException(status_code=400, detail="Provide start_date & end_date, or use YYYY-YYYY format (e.g. 2028-2029).")
        y1, y2 = int(m.group(1)), int(m.group(2))
        start_d = f"{y1:04d}-06-01"
        end_d = f"{y2:04d}-05-31"

    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_default_fiscal_years(cur)
                cur.execute(
                    """
                    INSERT INTO fiscal_years (year_code, start_date, end_date, is_active)
                    VALUES (%s, %s, %s, true)
                    ON CONFLICT (year_code) DO UPDATE SET
                        start_date = EXCLUDED.start_date,
                        end_date = EXCLUDED.end_date,
                        is_active = true
                    RETURNING id, year_code, start_date, end_date, is_active;
                    """,
                    (code, start_d, end_d),
                )
                r = cur.fetchone()
                conn.commit()
                return {
                    "status": "success",
                    "year": {
                        "id": r[0],
                        "year_code": r[1],
                        "start_date": str(r[2]),
                        "end_date": str(r[3]),
                        "is_active": bool(r[4]),
                    },
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



def _resolve_or_create_fiscal_year_id(cur, year_code: str) -> Optional[int]:
    clean_code = (year_code or "2026-2027").strip()[:20]
    _ensure_default_fiscal_years(cur)
    cur.execute("SELECT id FROM fiscal_years WHERE year_code = %s LIMIT 1;", (clean_code,))
    found = cur.fetchone()
    if found:
        return found[0]
    m = re.match(r"^(\d{4})-(\d{4})$", clean_code)
    if m:
        y1, y2 = int(m.group(1)), int(m.group(2))
        cur.execute(
            """
            INSERT INTO fiscal_years (year_code, start_date, end_date, is_active)
            VALUES (%s, %s, %s, true)
            ON CONFLICT (year_code) DO NOTHING
            RETURNING id;
            """,
            (clean_code, f"{y1:04d}-06-01", f"{y2:04d}-05-31"),
        )
        ins = cur.fetchone()
        if ins:
            return ins[0]
        cur.execute("SELECT id FROM fiscal_years WHERE year_code = %s LIMIT 1;", (clean_code,))
        again = cur.fetchone()
        return again[0] if again else None
    return None


@app.get("/api/master-sheets")
def get_master_sheets(module: str = "food", fiscal_year: Optional[str] = None):
    """Fetches yearly/multi-year master sheets (uploads + links) for a module."""
    try:
        mod = (module or "food").strip().lower()
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_master_sheet_table(cur)
                years = _fetch_fiscal_years_list(cur)

                where_parts = ["module = %s"]
                params: List[Any] = [mod]
                fy_clean = (fiscal_year or "").strip()
                if fy_clean and fy_clean.lower() != "all":
                    where_parts.append("fiscal_year_code = %s")
                    params.append(fy_clean)

                cur.execute(
                    f"""
                    SELECT id, module, fiscal_year_id, fiscal_year_code, title, file_name, file_type,
                           file_path, file_size, mime_type, is_link, COALESCE(notes, ''), uploaded_by, created_at
                    FROM master_sheet_attachments
                    WHERE {' AND '.join(where_parts)}
                    ORDER BY created_at DESC, id DESC;
                    """,
                    tuple(params),
                )
                items = [
                    {
                        "id": r[0],
                        "module": r[1],
                        "fiscal_year_id": r[2],
                        "fiscal_year_code": r[3],
                        "title": r[4] or r[5],
                        "file_name": r[5],
                        "file_type": r[6],
                        "file_path": r[7],
                        "file_size": int(r[8] or 0),
                        "mime_type": r[9] or "",
                        "is_link": bool(r[10]),
                        "notes": r[11] or "",
                        "uploaded_by": r[12] or "User",
                        "created_at": r[13].isoformat() if hasattr(r[13], "isoformat") else str(r[13]),
                    }
                    for r in cur.fetchall()
                ]

                cur.execute(
                    """
                    SELECT fiscal_year_code, COUNT(*)
                    FROM master_sheet_attachments
                    WHERE module = %s
                    GROUP BY fiscal_year_code;
                    """,
                    (mod,),
                )
                summary = {str(r[0]): int(r[1]) for r in cur.fetchall()}
                conn.commit()
                return {
                    "status": "success",
                    "module": mod,
                    "fiscal_year": fy_clean or "all",
                    "years": years,
                    "summary": summary,
                    "total_count": len(items),
                    "items": items,
                }
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to fetch master sheets: {str(e)}")


@app.post("/api/master-sheets/upload")
async def upload_master_sheets(
    files: List[UploadFile] = File(...),
    module: str = Form("food"),
    fiscal_year_code: str = Form("2026-2027"),
    title: Optional[str] = Form(""),
    notes: Optional[str] = Form(""),
    uploaded_by: Optional[str] = Form("User"),
):
    mod = (module or "food").strip().lower()
    fy_code = (fiscal_year_code or "2026-2027").strip()[:20]
    safe_fy = _safe_media_slug(fy_code, fallback="2026-2027")
    safe_mod = _safe_media_slug(mod, fallback="food")
    target_dir = os.path.join(media_dir, safe_mod, "master_sheets", safe_fy)
    os.makedirs(target_dir, exist_ok=True)

    try:
        created = []
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_master_sheet_table(cur)
                fy_id = _resolve_or_create_fiscal_year_id(cur, fy_code)
                title_slug = _safe_media_slug(title, fallback="", max_len=36) if (title or "").strip() else ""
                for file in files:
                    orig_name = file.filename or "master_sheet.xlsx"
                    safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "_", orig_name)
                    unique_id = uuid.uuid4().hex[:8]
                    name_parts = [safe_mod, "master_sheet", safe_fy]
                    if title_slug:
                        name_parts.append(title_slug)
                    name_parts.append(unique_id)
                    saved_filename = f"{'_'.join(name_parts)}_{safe_name}"
                    dest_path = os.path.join(target_dir, saved_filename)
                    rel_url = f"/media/{safe_mod}/master_sheets/{safe_fy}/{saved_filename}"

                    content = await file.read()
                    file_size = len(content)
                    security.validate_upload_file(orig_name, file_size)
                    with open(dest_path, "wb") as fh:
                        fh.write(content)

                    ftype = _detect_file_type(orig_name, is_link=False)
                    mime_type = file.content_type or mimetypes.guess_type(orig_name)[0] or "application/octet-stream"
                    clean_title = (title or "").strip()
                    rec_title = clean_title if (len(files) == 1 and clean_title) else (f"{clean_title} — {orig_name}" if clean_title else orig_name)

                    cur.execute(
                        """
                        INSERT INTO master_sheet_attachments (
                            module, fiscal_year_id, fiscal_year_code, title, file_name, file_type,
                            file_path, file_size, mime_type, is_link, notes, uploaded_by
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, false, %s, %s)
                        RETURNING id, created_at;
                        """,
                        (
                            mod, fy_id, fy_code, rec_title, orig_name, ftype,
                            rel_url, file_size, mime_type, (notes or "").strip(), (uploaded_by or "User").strip()
                        ),
                    )
                    ins = cur.fetchone()
                    created.append({
                        "id": ins[0],
                        "module": mod,
                        "fiscal_year_id": fy_id,
                        "fiscal_year_code": fy_code,
                        "title": rec_title,
                        "file_name": orig_name,
                        "file_type": ftype,
                        "file_path": rel_url,
                        "file_size": file_size,
                        "mime_type": mime_type,
                        "is_link": False,
                        "notes": (notes or "").strip(),
                        "uploaded_by": (uploaded_by or "User").strip(),
                        "created_at": ins[1].isoformat() if hasattr(ins[1], "isoformat") else str(ins[1]),
                    })
                conn.commit()
            return {
                "status": "success",
                "message": f"Uploaded {len(created)} master sheet file(s) for FY {fy_code}",
                "items": created,
            }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Master sheet upload failed: {str(e)}")


@app.post("/api/master-sheets/link")
def add_master_sheet_link(req: MasterSheetLinkRequest):
    url = (req.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="URL cannot be empty")
    if not (url.startswith("http://") or url.startswith("https://")):
        url = "https://" + url

    mod = (req.module or "food").strip().lower()
    fy_code = (req.fiscal_year_code or "2026-2027").strip()[:20]
    title = (req.title or "").strip() or url
    ftype = _detect_file_type(title, is_link=True, url=url)

    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_master_sheet_table(cur)
                fy_id = _resolve_or_create_fiscal_year_id(cur, fy_code)
                cur.execute(
                    """
                    INSERT INTO master_sheet_attachments (
                        module, fiscal_year_id, fiscal_year_code, title, file_name, file_type,
                        file_path, file_size, mime_type, is_link, notes, uploaded_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 0, 'text/uri-list', true, %s, %s)
                    RETURNING id, created_at;
                    """,
                    (
                        mod, fy_id, fy_code, title, title, ftype,
                        url, (req.notes or "").strip(), (req.uploaded_by or "User").strip()
                    ),
                )
                row = cur.fetchone()
                conn.commit()
                return {
                    "status": "success",
                    "message": f"Master sheet link added for FY {fy_code}",
                    "item": {
                        "id": row[0],
                        "module": mod,
                        "fiscal_year_id": fy_id,
                        "fiscal_year_code": fy_code,
                        "title": title,
                        "file_name": title,
                        "file_type": ftype,
                        "file_path": url,
                        "file_size": 0,
                        "mime_type": "text/uri-list",
                        "is_link": True,
                        "notes": (req.notes or "").strip(),
                        "uploaded_by": (req.uploaded_by or "User").strip(),
                        "created_at": row[1].isoformat() if hasattr(row[1], "isoformat") else str(row[1]),
                    },
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to attach master sheet link: {str(e)}")


@app.delete("/api/master-sheets/{item_id}")
def delete_master_sheet(item_id: int):
    try:
        row = db.execute_query(
            "SELECT id, file_path, is_link FROM master_sheet_attachments WHERE id = %s;",
            (item_id,),
            fetch_all=False,
        )
        if not row:
            raise HTTPException(status_code=404, detail="Master sheet not found")
        if not row.get("is_link"):
            local_file = _resolve_uploaded_file_path(row.get("file_path") or "")
            if local_file and os.path.exists(local_file):
                try:
                    os.remove(local_file)
                except Exception as fe:
                    print(f"[MasterSheet Delete Notice] Could not remove {local_file}: {fe}")
        db.execute_commit("DELETE FROM master_sheet_attachments WHERE id = %s;", (item_id,))
        return {"status": "success", "message": "Master sheet removed", "deleted_id": item_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to delete master sheet: {str(e)}")


def _resolve_master_sheet_file(item_id: int):
    row = db.execute_query(
        "SELECT id, title, file_name, file_type, file_path, mime_type, is_link FROM master_sheet_attachments WHERE id = %s;",
        (item_id,),
        fetch_all=False,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Master sheet not found")
    if row.get("is_link"):
        raise HTTPException(status_code=400, detail="Master sheet is an external link, not a local file")
    local_file = _resolve_uploaded_file_path(row.get("file_path") or "")
    if not local_file:
        raise HTTPException(status_code=400, detail="Master sheet is not stored locally")
    if not os.path.exists(local_file):
        raise HTTPException(status_code=404, detail="Physical master sheet file not found on server")
    mime_type = row.get("mime_type") or mimetypes.guess_type(row.get("file_name") or os.path.basename(local_file))[0] or "application/octet-stream"
    return row, local_file, mime_type


@app.get("/api/master-sheets/{item_id}/download")
def download_master_sheet(item_id: int):
    row, local_file, mime_type = _resolve_master_sheet_file(item_id)
    return FileResponse(
        path=local_file,
        filename=row.get("file_name") or os.path.basename(local_file),
        media_type=mime_type,
        content_disposition_type="attachment",
    )


@app.get("/api/master-sheets/{item_id}/view")
def view_master_sheet(item_id: int):
    row, local_file, mime_type = _resolve_master_sheet_file(item_id)
    return FileResponse(
        path=local_file,
        media_type=mime_type,
        content_disposition_type="inline",
    )


@app.get("/api/master-sheets/{item_id}/preview")
def preview_master_sheet(item_id: int):
    row = db.execute_query(
        "SELECT id, title, file_name, file_type, file_path, is_link FROM master_sheet_attachments WHERE id = %s;",
        (item_id,),
        fetch_all=False,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Master sheet not found")
    return _build_record_preview_payload(
        row,
        view_url=f"/api/master-sheets/{item_id}/view",
        download_url=f"/api/master-sheets/{item_id}/download",
    )


# ==============================================================================
# PURCHASE OPERATIONS — SUMMARY 1 (MONTHLY ENTRY & LAST MONTH CARRY-OVER)
# ==============================================================================

PURCHASE_SUMMARY1_DEFAULTS = [
    (1, "1", "No. of PR received", "175", "Nos", ""),
    (2, "2", "No. of PR Pending", "1", "Nos", "Clarification"),
    (3, "2", "No. of PR closed", "174", "Nos", ""),
    (4, "3", "No. of PO's released for the month", "188", "Nos", ""),
    (5, "4", "Supply Pending PO", "19", "Nos", ""),
    (6, "5", "Waiting for Approval PO", "0", "Nos", ""),
    (7, "6", "PO released  value for the month INR", "279.13", "INR", ""),
    (8, "7", "Rejection (Quality issue) .......... Nos  and Cost of poor quality in INR ............../-", "0", "INR", ""),
    (9, "8", "Long time pending items (if any delay in delivery)..........", "0", "INR", ""),
]


def _ensure_purchase_tables(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS purchase_summary_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            page_no INT NOT NULL DEFAULT 1,
            team VARCHAR(10) NOT NULL DEFAULT 'A',
            summary_name VARCHAR(80) NOT NULL DEFAULT 'Summary 1',
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            qty_value VARCHAR(80) NOT NULL DEFAULT '',
            uom VARCHAR(40) NOT NULL DEFAULT '',
            remarks TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE purchase_summary_entries ADD COLUMN IF NOT EXISTS team VARCHAR(10) NOT NULL DEFAULT 'A';
        CREATE INDEX IF NOT EXISTS idx_purchase_summary_period
            ON purchase_summary_entries(period_id, page_no, row_order);
        CREATE INDEX IF NOT EXISTS idx_purchase_summary_period_team
            ON purchase_summary_entries(period_id, page_no, team, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary1_team_a (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            page_no INT NOT NULL DEFAULT 1,
            summary_name VARCHAR(80) NOT NULL DEFAULT 'Summary 1',
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            qty_value VARCHAR(80) NOT NULL DEFAULT '',
            uom VARCHAR(40) NOT NULL DEFAULT '',
            remarks TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps1_team_a_period ON purchase_summary1_team_a(period_id, page_no, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary1_team_b (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            page_no INT NOT NULL DEFAULT 1,
            summary_name VARCHAR(80) NOT NULL DEFAULT 'Summary 1',
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            description TEXT NOT NULL DEFAULT '',
            qty_value VARCHAR(80) NOT NULL DEFAULT '',
            uom VARCHAR(40) NOT NULL DEFAULT '',
            remarks TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps1_team_b_period ON purchase_summary1_team_b(period_id, page_no, row_order);
        INSERT INTO purchase_summary1_team_a (period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at)
        SELECT period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at
        FROM purchase_summary_entries WHERE COALESCE(team, 'A') = 'A'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary1_team_a LIMIT 1);
        INSERT INTO purchase_summary1_team_b (period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at)
        SELECT period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at
        FROM purchase_summary_entries WHERE team = 'B'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary1_team_b LIMIT 1);
        """
    )


def _get_purchase_summary1_team_table(team: str) -> str:
    return "purchase_summary1_team_b" if _normalize_purchase_team(team, allow_all=False) == "B" else "purchase_summary1_team_a"


def _get_purchase_summary2_team_table(team: str) -> str:
    return "purchase_summary2_team_b" if _normalize_purchase_team(team, allow_all=False) == "B" else "purchase_summary2_team_a"


def _get_prev_purchase_period(cur, period_id: int):
    cur.execute(
        "SELECT id, start_date FROM billing_periods WHERE id = %s;",
        (period_id,),
    )
    curr = cur.fetchone()
    if not curr:
        return None
    curr_id, curr_start = curr[0], curr[1]
    cur.execute(
        """
        SELECT id, period_code, period_label, start_date
        FROM billing_periods
        WHERE module = 'purchase'
          AND id <> %s
          AND (start_date < %s OR (start_date = %s AND id < %s))
        ORDER BY start_date DESC, id DESC
        LIMIT 1;
        """,
        (curr_id, curr_start, curr_start, curr_id),
    )
    prev = cur.fetchone()
    if not prev:
        return None
    return {
        "id": prev[0],
        "period_code": prev[1],
        "period_label": prev[2],
    }


def _normalize_purchase_team(team: Optional[str], allow_all: bool = True) -> str:
    t = str(team or "all").strip().upper()
    if t in ("A", "TEAM A", "TEAM_A"):
        return "A"
    if t in ("B", "TEAM B", "TEAM_B"):
        return "B"
    return "all" if allow_all else "A"


def _norm_purchase_label(text: Any) -> str:
    return " ".join(str(text or "").strip().lower().split())


_PURCHASE_TEMPLATE_AUTHORS = {"", "team_b_template", "system_seed", "copied_last_month"}


def _purchase_row_numeric(raw: Any) -> float:
    s = str(raw if raw is not None else "").strip().replace(",", "")
    if not s:
        return 0.0
    try:
        return float(s)
    except ValueError:
        return 0.0


def _dedup_purchase_rows(rows: List[Dict[str, Any]], key_field: str, value_field: str) -> List[Dict[str, Any]]:
    """Keep one authoritative row per normalized key, preferring user-saved non-empty values and latest timestamp/id."""
    if not rows:
        return []
    winners: Dict[str, tuple] = {}
    order: List[str] = []
    for idx, r in enumerate(rows):
        norm_key = _norm_purchase_label(r.get(key_field))
        k = norm_key if norm_key else f"__blank_{idx}"
        author = str(r.get("updated_by") or "").strip().lower()
        is_user_saved = 0 if author in _PURCHASE_TEMPLATE_AUTHORS else 1
        raw_val = r.get(value_field)
        has_val = 1 if (
            str(raw_val if raw_val is not None else "").strip() not in ("", "0", "0.0", "0.00")
            or (key_field == "department" and _purchase_row_numeric(r.get("po_count")) != 0)
        ) else 0
        ts = str(r.get("updated_at") or "")
        rid = int(r.get("id") or idx)
        score = (is_user_saved, has_val, ts, rid)
        if k not in winners:
            order.append(k)
            winners[k] = (score, r)
        elif score >= winners[k][0]:
            winners[k] = (score, r)
    return [winners[k][1] for k in order]


def _detect_purchase_unit(rows: List[Dict[str, Any]], value_key: str, desc_filter: Optional[str] = None) -> str:
    """Detect whether PO value fields are entered in INR Rupees (>=1000 scale) or Lakhs."""
    max_val = 0.0
    for r in rows or []:
        if desc_filter and desc_filter not in _norm_purchase_label(r.get("description")):
            continue
        v = abs(_purchase_row_numeric(r.get(value_key)))
        if v > max_val:
            max_val = v
    return "inr" if max_val >= 1000.0 else "lakh"


def _purchase_rows_to_lakhs_if_rupees(rows: List[Dict[str, Any]], value_key: str, desc_filter: Optional[str] = None) -> List[Dict[str, Any]]:
    if not rows or _detect_purchase_unit(rows, value_key, desc_filter=desc_filter) != "inr":
        return rows
    converted = []
    for r in rows:
        item = dict(r)
        if not desc_filter or desc_filter in _norm_purchase_label(r.get("description")):
            raw = str(r.get(value_key) or "").strip().replace(",", "")
            try:
                v = float(raw) if raw else 0.0
                if v != 0:
                    item[value_key] = round(v / 100000.0, 2) if value_key == "po_value_lakh" else str(round(v / 100000.0, 2))
            except ValueError:
                pass
        converted.append(item)
    return converted


def _merge_purchase_summary1_teams(rows_a: List[Dict[str, Any]], rows_b: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows_a = _purchase_rows_to_lakhs_if_rupees(_dedup_purchase_rows(rows_a, "description", "qty_value"), "qty_value", desc_filter="po released value")
    rows_b = _purchase_rows_to_lakhs_if_rupees(_dedup_purchase_rows(rows_b, "description", "qty_value"), "qty_value", desc_filter="po released value")
    if not rows_b:
        return [{**r, "team": "all"} for r in rows_a]
    if not rows_a:
        return [{**r, "team": "all"} for r in rows_b]

    merged = []
    used_b = set()

    def _parse_num(raw):
        s = str(raw or "").strip().replace(",", "")
        if not s:
            return None
        try:
            return float(s)
        except ValueError:
            return None

    for idx, ra in enumerate(rows_a):
        desc_a = _norm_purchase_label(ra.get("description"))
        match_idx = None
        if desc_a:
            for j, rb in enumerate(rows_b):
                if j not in used_b and _norm_purchase_label(rb.get("description")) == desc_a:
                    match_idx = j
                    break
        if match_idx is None and not desc_a and idx < len(rows_b) and idx not in used_b:
            if not _norm_purchase_label(rows_b[idx].get("description")):
                match_idx = idx

        item = dict(ra)
        if match_idx is not None:
            used_b.add(match_idx)
            rb = rows_b[match_idx]
            va = _parse_num(ra.get("qty_value"))
            vb = _parse_num(rb.get("qty_value"))
            if va is not None or vb is not None:
                tot = (va or 0.0) + (vb or 0.0)
                item["qty_value"] = str(int(tot)) if tot.is_integer() else str(round(tot, 2))
            else:
                item["qty_value"] = ra.get("qty_value") or rb.get("qty_value") or ""
            rems = [str(x).strip() for x in (ra.get("remarks"), rb.get("remarks")) if str(x or "").strip()]
            item["remarks"] = " | ".join(dict.fromkeys(rems))
        item["team"] = "all"
        merged.append(item)

    for j, rb in enumerate(rows_b):
        if j not in used_b:
            extra = dict(rb)
            extra["team"] = "all"
            merged.append(extra)
    return merged


def _fetch_purchase_summary_rows(cur, period_id: int, page_no: int = 1, team: str = "all"):
    norm_team = _normalize_purchase_team(team, allow_all=True)
    if norm_team == "all":
        rows_a = _fetch_purchase_summary_rows(cur, period_id, page_no, team="A")
        rows_b = _fetch_purchase_summary_rows(cur, period_id, page_no, team="B")
        return _merge_purchase_summary1_teams(rows_a, rows_b)

    tbl = _get_purchase_summary1_team_table(norm_team)
    cur.execute(
        f"""
        SELECT id, period_id, page_no, %s AS team, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at
        FROM {tbl}
        WHERE period_id = %s AND page_no = %s
        ORDER BY row_order ASC, id ASC;
        """,
        (norm_team, period_id, page_no),
    )
    cols = ["id", "period_id", "page_no", "team", "summary_name", "row_order", "s_no", "description", "qty_value", "uom", "remarks", "updated_by", "updated_at"]
    out = []
    for r in cur.fetchall():
        item = dict(zip(cols, r))
        if item.get("updated_at"):
            item["updated_at"] = item["updated_at"].isoformat()
        out.append(item)
    return _dedup_purchase_rows(out, "description", "qty_value")


def _sync_purchase_summary1_legacy(cur, period_id: int, page_no: int, team: str):
    norm_team = _normalize_purchase_team(team, allow_all=False)
    tbl = _get_purchase_summary1_team_table(norm_team)
    cur.execute(
        "DELETE FROM purchase_summary_entries WHERE period_id = %s AND page_no = %s AND COALESCE(team, 'A') = %s;",
        (period_id, page_no, norm_team),
    )
    cur.execute(
        f"""
        INSERT INTO purchase_summary_entries (
            period_id, page_no, team, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at
        )
        SELECT period_id, page_no, %s, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at, created_at
        FROM {tbl}
        WHERE period_id = %s AND page_no = %s
        ORDER BY row_order ASC, id ASC;
        """,
        (norm_team, period_id, page_no),
    )


def _seed_purchase_period_from_last_month(cur, target_period_id: int, source_period_id: Optional[int] = None, page_no: int = 1, team: str = "A"):
    _ensure_purchase_tables(cur)
    norm_team = _normalize_purchase_team(team, allow_all=False)
    tbl = _get_purchase_summary1_team_table(norm_team)
    cur.execute(
        f"SELECT COUNT(*) FROM {tbl} WHERE period_id = %s AND page_no = %s;",
        (target_period_id, page_no),
    )
    if cur.fetchone()[0] > 0:
        return

    if norm_team == "B" and source_period_id is None:
        src_rows = _fetch_purchase_summary_rows(cur, target_period_id, page_no, team="A")
        if src_rows:
            for idx, sr in enumerate(src_rows, start=1):
                cur.execute(
                    """
                    INSERT INTO purchase_summary1_team_b (
                        period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, '', %s, '', 'team_b_template');
                    """,
                    (target_period_id, page_no, sr.get("summary_name") or "Summary 1", idx, sr.get("s_no") or "", sr.get("description") or "", sr.get("uom") or ""),
                )
        else:
            for r_ord, s_no, desc, _qty_val, uom, _rem in PURCHASE_SUMMARY1_DEFAULTS:
                cur.execute(
                    """
                    INSERT INTO purchase_summary1_team_b (
                        period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by
                    )
                    VALUES (%s, %s, 'Summary 1', %s, %s, %s, '', %s, '', 'system_seed');
                    """,
                    (target_period_id, page_no, r_ord, s_no, desc, uom),
                )
        _sync_purchase_summary1_legacy(cur, target_period_id, page_no, "B")
        return

    src_id = source_period_id
    if not src_id:
        prev = _get_prev_purchase_period(cur, target_period_id)
        if prev:
            src_id = prev["id"]
    if not src_id:
        cur.execute(
            f"""
            SELECT pse.period_id
            FROM {tbl} pse
            JOIN billing_periods bp ON bp.id = pse.period_id
            WHERE pse.page_no = %s AND pse.period_id <> %s
            ORDER BY bp.start_date DESC, pse.period_id DESC
            LIMIT 1;
            """,
            (page_no, target_period_id),
        )
        r = cur.fetchone()
        if r:
            src_id = r[0]

    if src_id:
        src_rows = _fetch_purchase_summary_rows(cur, src_id, page_no, team=norm_team)
        if src_rows:
            for idx, sr in enumerate(src_rows, start=1):
                cur.execute(
                    f"""
                    INSERT INTO {tbl} (
                        period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'copied_last_month');
                    """,
                    (
                        target_period_id,
                        page_no,
                        sr.get("summary_name") or "Summary 1",
                        idx,
                        sr.get("s_no") or "",
                        sr.get("description") or "",
                        str(sr.get("qty_value") if sr.get("qty_value") is not None else ""),
                        sr.get("uom") or "",
                        sr.get("remarks") or "",
                    ),
                )
            _sync_purchase_summary1_legacy(cur, target_period_id, page_no, norm_team)
            return

    for r_ord, s_no, desc, qty_val, uom, rem in PURCHASE_SUMMARY1_DEFAULTS:
        cur.execute(
            f"""
            INSERT INTO {tbl} (
                period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by
            )
            VALUES (%s, %s, 'Summary 1', %s, %s, %s, %s, %s, %s, 'system_seed');
            """,
            (target_period_id, page_no, r_ord, s_no, desc, qty_val if norm_team == "A" else "", uom, rem if norm_team == "A" else ""),
        )
    _sync_purchase_summary1_legacy(cur, target_period_id, page_no, norm_team)


class PurchaseSummaryRowIn(BaseModel):
    s_no: str = ""
    description: str = ""
    qty_value: str = ""
    uom: str = "Nos"
    remarks: str = ""


class PurchaseSummarySaveRequest(BaseModel):
    period_id: int
    page_no: int = 1
    team: str = "A"
    user_id: Optional[int] = None
    summary_name: str = "Summary 1"
    rows: List[PurchaseSummaryRowIn]
    updated_by: Optional[str] = ""


class PurchaseCopyLastMonthRequest(BaseModel):
    period_id: int
    page_no: int = 1
    team: str = "A"
    user_id: Optional[int] = None
    updated_by: Optional[str] = ""


def _check_purchase_team_permission(cur, user_id: Optional[int], team: str):
    if user_id is None or int(user_id) == 1:
        return
    page_id = "purchase_team_b" if _normalize_purchase_team(team, allow_all=False) == "B" else "purchase_team_a"
    cur.execute(
        "SELECT role, username FROM users WHERE id = %s;",
        (int(user_id),),
    )
    u_row = cur.fetchone()
    if not u_row:
        return
    u_role, u_name = str(u_row[0] or "").lower(), str(u_row[1] or "").lower()
    if u_name == "admin":
        return
    _ensure_user_page_permissions_table(cur)
    cur.execute(
        "SELECT can_access FROM user_page_permissions WHERE user_id = %s AND page_id = %s;",
        (int(user_id), page_id),
    )
    up = cur.fetchone()
    if up is not None:
        if not bool(up[0]):
            raise HTTPException(status_code=403, detail=f"Access restricted for Purchase Team {team} ({page_id})")
        return
    if u_role == "admin":
        return
    cur.execute(
        "SELECT can_access FROM role_page_permissions WHERE role = %s AND page_id = %s;",
        (u_role, page_id),
    )
    rp = cur.fetchone()
    if rp is not None and not bool(rp[0]):
        raise HTTPException(status_code=403, detail=f"Access restricted for Purchase Team {team} ({page_id})")


def _build_blank_summary1_template(period_id: int, page_no: int, team: str) -> List[Dict[str, Any]]:
    return [
        {
            "id": None,
            "period_id": period_id,
            "page_no": page_no,
            "team": team,
            "summary_name": "Summary 1",
            "row_order": r_ord,
            "s_no": s_no,
            "description": desc,
            "qty_value": "",
            "uom": uom,
            "remarks": "",
            "updated_by": "",
            "updated_at": None,
            "is_template": True,
        }
        for r_ord, s_no, desc, _qty_val, uom, _rem in PURCHASE_SUMMARY1_DEFAULTS
    ]


@app.get("/api/purchase/summary1")
def get_purchase_summary1(
    period_id: Optional[int] = None,
    page_no: int = 1,
    team: str = "all",
    include_template: bool = False,
    unit: str = "raw",
    user_id: Optional[int] = None,
):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_purchase_tables(cur)
                norm_team = _normalize_purchase_team(team, allow_all=True)
                if user_id is not None and norm_team in ("A", "B"):
                    _check_purchase_team_permission(cur, user_id, norm_team)
                want_lakhs = str(unit or "raw").strip().lower() in ("lakh", "lakhs", "l") or norm_team == "all"
                cur.execute(
                    """
                    SELECT id, period_code, period_label, start_date, end_date, is_closed
                    FROM billing_periods
                    WHERE module = 'purchase'
                    ORDER BY start_date ASC, id ASC;
                    """
                )
                periods = [
                    {
                        "id": r[0],
                        "period_code": r[1],
                        "period_label": r[2],
                        "start_date": str(r[3]) if r[3] else None,
                        "end_date": str(r[4]) if r[4] else None,
                        "is_closed": bool(r[5]),
                    }
                    for r in cur.fetchall()
                ]

                valid_pids = {p["id"] for p in periods}
                target_pid = period_id if (period_id is not None and period_id in valid_pids) else (periods[-1]["id"] if periods else None)

                rows = []
                previous_period = None
                previous_rows = []
                if target_pid is not None:
                    rows = _fetch_purchase_summary_rows(cur, target_pid, page_no, team=norm_team)
                    if not rows and include_template:
                        rows = _build_blank_summary1_template(target_pid, page_no, norm_team)
                    previous_period = _get_prev_purchase_period(cur, target_pid)
                    if previous_period:
                        previous_rows = _fetch_purchase_summary_rows(cur, previous_period["id"], page_no, team=norm_team)

                raw_unit = "lakh" if norm_team == "all" else _detect_purchase_unit(rows, "qty_value", desc_filter="po released value")
                if want_lakhs:
                    rows = _purchase_rows_to_lakhs_if_rupees(rows, "qty_value", desc_filter="po released value")
                    previous_rows = _purchase_rows_to_lakhs_if_rupees(previous_rows, "qty_value", desc_filter="po released value")

                all_rows = {}
                if period_id is None and periods:
                    for p in periods:
                        p_rows = _fetch_purchase_summary_rows(cur, p["id"], page_no, team=norm_team)
                        if want_lakhs:
                            p_rows = _purchase_rows_to_lakhs_if_rupees(p_rows, "qty_value", desc_filter="po released value")
                        all_rows[str(p["id"])] = p_rows

                return {
                    "status": "ok",
                    "period_id": target_pid,
                    "page_no": page_no,
                    "team": norm_team,
                    "value_unit": "lakh" if want_lakhs else raw_unit,
                    "raw_unit": raw_unit,
                    "team_units": {"A": "lakh", "B": "inr"},
                    "summary_name": "Summary 1",
                    "periods": periods,
                    "rows": rows,
                    "previous_period": previous_period,
                    "previous_rows": previous_rows,
                    "all_rows": all_rows,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/purchase/summary1/save")
def save_purchase_summary1(req: PurchaseSummarySaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_purchase_tables(cur)
                norm_team = _normalize_purchase_team(req.team, allow_all=False)
                _check_purchase_team_permission(cur, req.user_id, norm_team)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s AND module = 'purchase';", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Purchase billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                # Deduplicate incoming rows by normalized description (last entry wins)
                dedup_map: Dict[str, Any] = {}
                dedup_order: List[str] = []
                for idx, row in enumerate(req.rows):
                    dk = _norm_purchase_label(row.description) or f"__blank_{idx}"
                    if dk not in dedup_map:
                        dedup_order.append(dk)
                    dedup_map[dk] = row
                unique_rows = [dedup_map[k] for k in dedup_order]

                tbl = _get_purchase_summary1_team_table(norm_team)
                cur.execute(
                    f"DELETE FROM {tbl} WHERE period_id = %s AND page_no = %s;",
                    (req.period_id, req.page_no),
                )
                for idx, row in enumerate(unique_rows, start=1):
                    cur.execute(
                        f"""
                        INSERT INTO {tbl} (
                            period_id, page_no, summary_name, row_order, s_no, description, qty_value, uom, remarks, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            req.period_id,
                            req.page_no,
                            req.summary_name or "Summary 1",
                            idx,
                            (row.s_no or "").strip(),
                            (row.description or "").strip(),
                            str(row.qty_value if row.qty_value is not None else "").strip(),
                            (row.uom or "").strip(),
                            (row.remarks or "").strip(),
                            (req.updated_by or "").strip(),
                        ),
                    )
                _sync_purchase_summary1_legacy(cur, req.period_id, req.page_no, norm_team)
                conn.commit()
                saved = _fetch_purchase_summary_rows(cur, req.period_id, req.page_no, team=norm_team)
                return {"status": "ok", "message": f"Purchase Summary 1 saved to {tbl}", "table": tbl, "rows": saved}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/purchase/summary1/copy-last-month")
def copy_purchase_last_month(req: PurchaseCopyLastMonthRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_purchase_tables(cur)
                norm_team = _normalize_purchase_team(req.team, allow_all=False)
                _check_purchase_team_permission(cur, req.user_id, norm_team)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s AND module = 'purchase';", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Purchase billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                prev = _get_prev_purchase_period(cur, req.period_id)
                if not prev:
                    raise HTTPException(status_code=404, detail="No previous month found to copy from")

                tbl = _get_purchase_summary1_team_table(norm_team)
                cur.execute(
                    f"DELETE FROM {tbl} WHERE period_id = %s AND page_no = %s;",
                    (req.period_id, req.page_no),
                )
                _seed_purchase_period_from_last_month(cur, req.period_id, source_period_id=prev["id"], page_no=req.page_no, team=norm_team)
                conn.commit()
                rows = _fetch_purchase_summary_rows(cur, req.period_id, req.page_no, team=norm_team)
                return {
                    "status": "ok",
                    "message": f"Loaded Team {norm_team} rows from {prev['period_label']}",
                    "previous_period": prev,
                    "rows": rows,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



# ==============================================================================
# PURCHASE OPERATIONS — SUMMARY 2 (PAGE 2: DEPARTMENT-WISE PO COUNT & VALUE)
# ==============================================================================

PURCHASE_SUMMARY2_DEFAULTS = [
    (1, "1", "Accounts Dept", 0, 0.00),
    (2, "2", "Admin", 0, 0.00),
    (3, "3", "Admission", 3, 1.41),
    (4, "4", "AIC RAISE", 16, 6.09),
    (5, "5", "Assam", 0, 0.00),
    (6, "6", "Bangalore Office", 0, 0.00),
    (7, "7", "Campus", 0, 0.00),
    (8, "8", "Chairman Office", 0, 0.00),
    (9, "9", "Control Room", 1, 0.32),
    (10, "10", "Electrical", 0, 0.00),
    (11, "11", "ERP", 0, 0.00),
    (12, "12", "Grand Hall", 0, 0.00),
    (13, "13", "Hostel", 2, 0.32),
    (14, "14", "House Keeping", 0, 0.00),
    (15, "15", "HR Dept", 4, 3.09),
    (16, "16", "ICT CCTV", 0, 0.00),
    (17, "17", "ICT RCAS", 0, 0.00),
    (18, "18", "IT Client Maintenance", 0, 0.00),
    (19, "19", "IT Maintenance", 4, 1.51),
    (20, "20", "IT Clients Project", 0, 0.00),
    (21, "21", "Kitchen", 0, 0.00),
    (22, "22", "KPM SCHOOL", 4, 1.70),
    (23, "23", "Liasoning", 0, 0.00),
    (24, "24", "MAINTENANCE", 0, 0.00),
    (25, "25", "Marketing Dept", 0, 0.00),
    (26, "26", "Pharmacy", 17, 9.22),
    (27, "27", "PHYSIOTHERAPY", 0, 0.00),
    (28, "28", "Rathinam Farm", 0, 0.00),
    (29, "29", "RCAS", 0, 0.00),
    (30, "30", "RGU", 52, 75.77),
    (31, "31", "RPS School", 22, 10.76),
    (32, "32", "RTC", 54, 164.15),
    (33, "33", "SEZ", 0, 0.00),
    (34, "34", "Sports Academy", 4, 0.81),
    (35, "35", "Stores", 0, 0.00),
    (36, "36", "TIPS Campus", 0, 0.00),
    (37, "37", "TIPS DDU", 0, 0.00),
    (38, "38", "Tips Kovilpalayam", 0, 0.00),
    (39, "39", "Transport Dept", 5, 3.97),
    (40, "40", "Wisdom campus", 0, 0.00),
    (41, "41", "ZIA Campus", 0, 0.00),
]


def _ensure_purchase_summary2_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS purchase_summary2_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            team VARCHAR(10) NOT NULL DEFAULT 'A',
            row_order INT NOT NULL DEFAULT 1,
            sl VARCHAR(20) NOT NULL DEFAULT '',
            department VARCHAR(150) NOT NULL DEFAULT '',
            po_count NUMERIC(12, 2) NOT NULL DEFAULT 0,
            po_value_lakh NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE purchase_summary2_entries ADD COLUMN IF NOT EXISTS team VARCHAR(10) NOT NULL DEFAULT 'A';
        CREATE INDEX IF NOT EXISTS idx_purchase_summary2_period
            ON purchase_summary2_entries(period_id, row_order);
        CREATE INDEX IF NOT EXISTS idx_purchase_summary2_period_team
            ON purchase_summary2_entries(period_id, team, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary2_team_a (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            row_order INT NOT NULL DEFAULT 1,
            sl VARCHAR(20) NOT NULL DEFAULT '',
            department VARCHAR(150) NOT NULL DEFAULT '',
            po_count NUMERIC(12, 2) NOT NULL DEFAULT 0,
            po_value_lakh NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps2_team_a_period ON purchase_summary2_team_a(period_id, row_order);
        CREATE TABLE IF NOT EXISTS purchase_summary2_team_b (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            row_order INT NOT NULL DEFAULT 1,
            sl VARCHAR(20) NOT NULL DEFAULT '',
            department VARCHAR(150) NOT NULL DEFAULT '',
            po_count NUMERIC(12, 2) NOT NULL DEFAULT 0,
            po_value_lakh NUMERIC(14, 2) NOT NULL DEFAULT 0.00,
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_ps2_team_b_period ON purchase_summary2_team_b(period_id, row_order);
        INSERT INTO purchase_summary2_team_a (period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at)
        SELECT period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at
        FROM purchase_summary2_entries WHERE COALESCE(team, 'A') = 'A'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary2_team_a LIMIT 1);
        INSERT INTO purchase_summary2_team_b (period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at)
        SELECT period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at
        FROM purchase_summary2_entries WHERE team = 'B'
          AND NOT EXISTS (SELECT 1 FROM purchase_summary2_team_b LIMIT 1);
        """
    )


def _merge_purchase_summary2_teams(rows_a: List[Dict[str, Any]], rows_b: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    rows_a = _purchase_rows_to_lakhs_if_rupees(_dedup_purchase_rows(rows_a, "department", "po_value_lakh"), "po_value_lakh")
    rows_b = _purchase_rows_to_lakhs_if_rupees(_dedup_purchase_rows(rows_b, "department", "po_value_lakh"), "po_value_lakh")
    if not rows_b:
        return [{**r, "team": "all"} for r in rows_a]
    if not rows_a:
        return [{**r, "team": "all"} for r in rows_b]

    merged = []
    used_b = set()
    for idx, ra in enumerate(rows_a):
        dept_a = _norm_purchase_label(ra.get("department"))
        match_idx = None
        if dept_a:
            for j, rb in enumerate(rows_b):
                if j not in used_b and _norm_purchase_label(rb.get("department")) == dept_a:
                    match_idx = j
                    break
        if match_idx is None and not dept_a and idx < len(rows_b) and idx not in used_b:
            if not _norm_purchase_label(rows_b[idx].get("department")):
                match_idx = idx

        item = dict(ra)
        if match_idx is not None:
            used_b.add(match_idx)
            rb = rows_b[match_idx]
            item["po_count"] = round(float(ra.get("po_count") or 0) + float(rb.get("po_count") or 0), 2)
            item["po_value_lakh"] = round(float(ra.get("po_value_lakh") or 0) + float(rb.get("po_value_lakh") or 0), 2)
        item["team"] = "all"
        merged.append(item)

    for j, rb in enumerate(rows_b):
        if j not in used_b:
            extra = dict(rb)
            extra["team"] = "all"
            merged.append(extra)
    return merged


def _fetch_purchase_summary2_rows(cur, period_id: int, team: str = "all"):
    norm_team = _normalize_purchase_team(team, allow_all=True)
    if norm_team == "all":
        rows_a = _fetch_purchase_summary2_rows(cur, period_id, team="A")
        rows_b = _fetch_purchase_summary2_rows(cur, period_id, team="B")
        return _merge_purchase_summary2_teams(rows_a, rows_b)

    tbl = _get_purchase_summary2_team_table(norm_team)
    cur.execute(
        f"""
        SELECT id, period_id, %s AS team, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at
        FROM {tbl}
        WHERE period_id = %s
        ORDER BY row_order ASC, id ASC;
        """,
        (norm_team, period_id),
    )
    cols = ["id", "period_id", "team", "row_order", "sl", "department", "po_count", "po_value_lakh", "updated_by", "updated_at"]
    out = []
    for r in cur.fetchall():
        item = dict(zip(cols, r))
        item["po_count"] = float(item["po_count"] or 0)
        item["po_value_lakh"] = float(item["po_value_lakh"] or 0)
        if item.get("updated_at"):
            item["updated_at"] = item["updated_at"].isoformat()
        out.append(item)
    return _dedup_purchase_rows(out, "department", "po_value_lakh")


def _sync_purchase_summary2_legacy(cur, period_id: int, team: str):
    norm_team = _normalize_purchase_team(team, allow_all=False)
    tbl = _get_purchase_summary2_team_table(norm_team)
    cur.execute(
        "DELETE FROM purchase_summary2_entries WHERE period_id = %s AND COALESCE(team, 'A') = %s;",
        (period_id, norm_team),
    )
    cur.execute(
        f"""
        INSERT INTO purchase_summary2_entries (
            period_id, team, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at
        )
        SELECT period_id, %s, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at, created_at
        FROM {tbl}
        WHERE period_id = %s
        ORDER BY row_order ASC, id ASC;
        """,
        (norm_team, period_id),
    )


def _seed_purchase_summary2_from_last_month(cur, target_period_id: int, source_period_id: Optional[int] = None, team: str = "A"):
    _ensure_purchase_summary2_table(cur)
    norm_team = _normalize_purchase_team(team, allow_all=False)
    tbl = _get_purchase_summary2_team_table(norm_team)
    cur.execute(
        f"SELECT COUNT(*) FROM {tbl} WHERE period_id = %s;",
        (target_period_id,),
    )
    if cur.fetchone()[0] > 0:
        return

    if norm_team == "B" and source_period_id is None:
        src_rows = _fetch_purchase_summary2_rows(cur, target_period_id, team="A")
        if src_rows:
            for idx, sr in enumerate(src_rows, start=1):
                cur.execute(
                    """
                    INSERT INTO purchase_summary2_team_b (
                        period_id, row_order, sl, department, po_count, po_value_lakh, updated_by
                    )
                    VALUES (%s, %s, %s, %s, 0, 0, 'team_b_template');
                    """,
                    (target_period_id, idx, sr.get("sl") or str(idx), sr.get("department") or ""),
                )
        else:
            for r_ord, sl, dept, _po_cnt, _po_val in PURCHASE_SUMMARY2_DEFAULTS:
                cur.execute(
                    """
                    INSERT INTO purchase_summary2_team_b (
                        period_id, row_order, sl, department, po_count, po_value_lakh, updated_by
                    )
                    VALUES (%s, %s, %s, %s, 0, 0, 'system_seed');
                    """,
                    (target_period_id, r_ord, sl, dept),
                )
        _sync_purchase_summary2_legacy(cur, target_period_id, "B")
        return

    src_id = source_period_id
    if not src_id:
        prev = _get_prev_purchase_period(cur, target_period_id)
        if prev:
            src_id = prev["id"]
    if not src_id:
        cur.execute(
            f"""
            SELECT ps2.period_id
            FROM {tbl} ps2
            JOIN billing_periods bp ON bp.id = ps2.period_id
            WHERE ps2.period_id <> %s
            ORDER BY bp.start_date DESC, ps2.period_id DESC
            LIMIT 1;
            """,
            (target_period_id,),
        )
        r = cur.fetchone()
        if r:
            src_id = r[0]

    if src_id:
        src_rows = _fetch_purchase_summary2_rows(cur, src_id, team=norm_team)
        if src_rows:
            for idx, sr in enumerate(src_rows, start=1):
                cur.execute(
                    f"""
                    INSERT INTO {tbl} (
                        period_id, row_order, sl, department, po_count, po_value_lakh, updated_by
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, 'copied_last_month');
                    """,
                    (
                        target_period_id,
                        idx,
                        sr.get("sl") or str(idx),
                        sr.get("department") or "",
                        float(sr.get("po_count") or 0),
                        round(float(sr.get("po_value_lakh") or 0), 2),
                    ),
                )
            _sync_purchase_summary2_legacy(cur, target_period_id, norm_team)
            return

    for r_ord, sl, dept, po_cnt, po_val in PURCHASE_SUMMARY2_DEFAULTS:
        cur.execute(
            f"""
            INSERT INTO {tbl} (
                period_id, row_order, sl, department, po_count, po_value_lakh, updated_by
            )
            VALUES (%s, %s, %s, %s, %s, %s, 'system_seed');
            """,
            (target_period_id, r_ord, sl, dept, po_cnt if norm_team == "A" else 0, po_val if norm_team == "A" else 0),
        )
    _sync_purchase_summary2_legacy(cur, target_period_id, norm_team)


class PurchaseSummary2RowIn(BaseModel):
    sl: str = ""
    department: str = ""
    po_count: float = 0
    po_value_lakh: float = 0.0


class PurchaseSummary2SaveRequest(BaseModel):
    period_id: int
    team: str = "A"
    user_id: Optional[int] = None
    rows: List[PurchaseSummary2RowIn]
    updated_by: Optional[str] = ""


def _build_blank_summary2_template(period_id: int, team: str) -> List[Dict[str, Any]]:
    return [
        {
            "id": None,
            "period_id": period_id,
            "team": team,
            "row_order": r_ord,
            "sl": sl,
            "department": dept,
            "po_count": 0.0,
            "po_value_lakh": 0.0,
            "updated_by": "",
            "updated_at": None,
            "is_template": True,
        }
        for r_ord, sl, dept, _po_cnt, _po_val in PURCHASE_SUMMARY2_DEFAULTS
    ]


@app.get("/api/purchase/summary2")
def get_purchase_summary2(
    period_id: Optional[int] = None,
    team: str = "all",
    include_template: bool = False,
    unit: str = "raw",
    user_id: Optional[int] = None,
):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_purchase_summary2_table(cur)
                norm_team = _normalize_purchase_team(team, allow_all=True)
                if user_id is not None and norm_team in ("A", "B"):
                    _check_purchase_team_permission(cur, user_id, norm_team)
                want_lakhs = str(unit or "raw").strip().lower() in ("lakh", "lakhs", "l") or norm_team == "all"
                cur.execute(
                    """
                    SELECT id, period_code, period_label, start_date, end_date, is_closed
                    FROM billing_periods
                    WHERE module = 'purchase'
                    ORDER BY start_date ASC, id ASC;
                    """
                )
                periods = [
                    {
                        "id": r[0],
                        "period_code": r[1],
                        "period_label": r[2],
                        "start_date": str(r[3]) if r[3] else None,
                        "end_date": str(r[4]) if r[4] else None,
                        "is_closed": bool(r[5]),
                    }
                    for r in cur.fetchall()
                ]

                valid_pids = {p["id"] for p in periods}
                target_pid = period_id if (period_id is not None and period_id in valid_pids) else (periods[-1]["id"] if periods else None)
                rows = []
                previous_period = None
                previous_rows = []
                if target_pid is not None:
                    rows = _fetch_purchase_summary2_rows(cur, target_pid, team=norm_team)
                    if not rows and include_template:
                        rows = _build_blank_summary2_template(target_pid, norm_team)
                    previous_period = _get_prev_purchase_period(cur, target_pid)
                    if previous_period:
                        previous_rows = _fetch_purchase_summary2_rows(cur, previous_period["id"], team=norm_team)

                raw_unit = "lakh" if norm_team == "all" else _detect_purchase_unit(rows, "po_value_lakh")
                if want_lakhs:
                    rows = _purchase_rows_to_lakhs_if_rupees(rows, "po_value_lakh")
                    previous_rows = _purchase_rows_to_lakhs_if_rupees(previous_rows, "po_value_lakh")

                effective_unit = "lakh" if want_lakhs else raw_unit
                total_count = sum(float(r.get("po_count") or 0) for r in rows)
                raw_sum = round(sum(float(r.get("po_value_lakh") or 0) for r in rows), 2)
                total_lakh = raw_sum if effective_unit == "lakh" else round(raw_sum / 100000.0, 2)
                total_inr = raw_sum if effective_unit == "inr" else round(raw_sum * 100000.0, 2)

                all_rows = {}
                if period_id is None and periods:
                    for p in periods:
                        p_rows = _fetch_purchase_summary2_rows(cur, p["id"], team=norm_team)
                        if want_lakhs:
                            p_rows = _purchase_rows_to_lakhs_if_rupees(p_rows, "po_value_lakh")
                        all_rows[str(p["id"])] = p_rows

                return {
                    "status": "ok",
                    "period_id": target_pid,
                    "page_no": 2,
                    "team": norm_team,
                    "value_unit": effective_unit,
                    "raw_unit": raw_unit,
                    "team_units": {"A": "lakh", "B": "inr"},
                    "summary_name": "Summary 2",
                    "periods": periods,
                    "rows": rows,
                    "previous_period": previous_period,
                    "previous_rows": previous_rows,
                    "grand_total": {
                        "po_count": total_count,
                        "po_value_lakh": total_lakh,
                        "po_value_inr": total_inr,
                    },
                    "all_rows": all_rows,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/purchase/summary2/save")
def save_purchase_summary2(req: PurchaseSummary2SaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_purchase_summary2_table(cur)
                norm_team = _normalize_purchase_team(req.team, allow_all=False)
                _check_purchase_team_permission(cur, req.user_id, norm_team)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s AND module = 'purchase';", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Purchase billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                # Deduplicate incoming rows by normalized department (last entry wins)
                dedup_map: Dict[str, Any] = {}
                dedup_order: List[str] = []
                for idx, row in enumerate(req.rows):
                    dk = _norm_purchase_label(row.department) or f"__blank_{idx}"
                    if dk not in dedup_map:
                        dedup_order.append(dk)
                    dedup_map[dk] = row
                unique_rows = [dedup_map[k] for k in dedup_order]

                tbl = _get_purchase_summary2_team_table(norm_team)
                cur.execute(
                    f"DELETE FROM {tbl} WHERE period_id = %s;",
                    (req.period_id,),
                )
                for idx, row in enumerate(unique_rows, start=1):
                    cur.execute(
                        f"""
                        INSERT INTO {tbl} (
                            period_id, row_order, sl, department, po_count, po_value_lakh, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            req.period_id,
                            idx,
                            (row.sl or "").strip(),
                            (row.department or "").strip(),
                            float(row.po_count or 0),
                            round(float(row.po_value_lakh or 0), 2),
                            (req.updated_by or "").strip(),
                        ),
                    )
                _sync_purchase_summary2_legacy(cur, req.period_id, norm_team)
                conn.commit()
                saved = _fetch_purchase_summary2_rows(cur, req.period_id, team=norm_team)
                return {"status": "ok", "message": f"Purchase Summary 2 saved to {tbl}", "table": tbl, "rows": saved}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/purchase/summary2/copy-last-month")
def copy_purchase_summary2_last_month(req: PurchaseCopyLastMonthRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_purchase_summary2_table(cur)
                norm_team = _normalize_purchase_team(req.team, allow_all=False)
                _check_purchase_team_permission(cur, req.user_id, norm_team)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s AND module = 'purchase';", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Purchase billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                prev = _get_prev_purchase_period(cur, req.period_id)
                if not prev:
                    raise HTTPException(status_code=404, detail="No previous month found to copy from")

                tbl = _get_purchase_summary2_team_table(norm_team)
                cur.execute(
                    f"DELETE FROM {tbl} WHERE period_id = %s;",
                    (req.period_id,),
                )
                _seed_purchase_summary2_from_last_month(cur, req.period_id, source_period_id=prev["id"], team=norm_team)
                conn.commit()
                rows = _fetch_purchase_summary2_rows(cur, req.period_id, team=norm_team)
                return {
                    "status": "ok",
                    "message": f"Loaded Team {norm_team} Summary 2 rows from {prev['period_label']}",
                    "previous_period": prev,
                    "rows": rows,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



# ==============================================================================
# CCTV OPERATIONS — CAMERA COUNT & OFFLINE INCIDENT TRACKER (PAGE 2)
# ==============================================================================

CCTV_DEFAULT_CAMERA_LOCATIONS = [
    (1, "Institutions Camera", 1099, 0, "#E67E22"),
    (2, "Solar Cameras", 3, 0, "#2F6FED"),
    (3, "SEZ Daily Camera", 123, 0, "#B78103"),
    (4, "ZIA Camera", 29, 0, "#18A058"),
    (5, "Race Course", 16, 0, "#0FA3A3"),
    (6, "Farm Cameras", 4, 0, "#9333EA"),
]


def _ensure_cctv_camera_tables(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cctv_camera_locations (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            row_order INT NOT NULL DEFAULT 1,
            location_name VARCHAR(120) NOT NULL,
            total_cameras INT NOT NULL DEFAULT 0,
            base_offline INT NOT NULL DEFAULT 0,
            header_color VARCHAR(30) DEFAULT '#14245C',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_cam_loc_period ON cctv_camera_locations(period_id, row_order);

        CREATE TABLE IF NOT EXISTS cctv_camera_incidents (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            location_name VARCHAR(120) NOT NULL,
            offline_from DATE NOT NULL,
            online_back_date DATE NULL,
            offline_count INT NOT NULL DEFAULT 1,
            remark TEXT NOT NULL DEFAULT '',
            status VARCHAR(40) NOT NULL DEFAULT 'Resolved',
            created_by VARCHAR(100) DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_cam_inc_period ON cctv_camera_incidents(period_id, offline_from);

        CREATE TABLE IF NOT EXISTS cctv_camera_holidays (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            holiday_date DATE NOT NULL,
            label VARCHAR(120) NOT NULL DEFAULT 'HOLIDAY',
            UNIQUE (period_id, holiday_date)
        );

        CREATE TABLE IF NOT EXISTS cctv_camera_daily_overrides (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            override_date DATE NOT NULL,
            location_name VARCHAR(120) NOT NULL,
            total_cameras INT NOT NULL DEFAULT 0,
            offline_cameras INT NULL DEFAULT NULL,
            remark TEXT NOT NULL DEFAULT '',
            UNIQUE (period_id, override_date, location_name)
        );
        ALTER TABLE cctv_camera_daily_overrides ADD COLUMN IF NOT EXISTS offline_cameras INT NULL DEFAULT NULL;
        ALTER TABLE cctv_camera_daily_overrides ADD COLUMN IF NOT EXISTS remark TEXT NOT NULL DEFAULT '';
        """
    )


def _seed_cctv_camera_locations(cur, target_period_id: int):
    _ensure_cctv_camera_tables(cur)
    cur.execute("SELECT COUNT(*) FROM cctv_camera_locations WHERE period_id = %s;", (target_period_id,))
    if cur.fetchone()[0] > 0:
        return

    cur.execute(
        """
        SELECT cl.period_id
        FROM cctv_camera_locations cl
        JOIN billing_periods bp ON bp.id = cl.period_id
        WHERE cl.period_id <> %s
        ORDER BY bp.start_date DESC, cl.period_id DESC
        LIMIT 1;
        """,
        (target_period_id,),
    )
    prev = cur.fetchone()
    if prev:
        cur.execute(
            """
            INSERT INTO cctv_camera_locations (period_id, row_order, location_name, total_cameras, base_offline, header_color, updated_by)
            SELECT %s, row_order, location_name, total_cameras, base_offline, header_color, 'copied_last_month'
            FROM cctv_camera_locations
            WHERE period_id = %s
            ORDER BY row_order ASC, id ASC;
            """,
            (target_period_id, prev[0]),
        )
        if cur.rowcount > 0:
            return

    for r_ord, loc_name, tot, base_off, h_col in CCTV_DEFAULT_CAMERA_LOCATIONS:
        cur.execute(
            """
            INSERT INTO cctv_camera_locations (period_id, row_order, location_name, total_cameras, base_offline, header_color, updated_by)
            VALUES (%s, %s, %s, %s, %s, %s, 'system_seed');
            """,
            (target_period_id, r_ord, loc_name, tot, base_off, h_col),
        )


def _build_cctv_daily_matrix(start_date, end_date, locations, incidents, holidays, overrides=None):
    from datetime import timedelta

    holiday_map = {str(h["holiday_date"]): h["label"] for h in holidays}
    override_map = {
        (str(ov["override_date"]), str(ov["location_name"] or "").strip().lower()): ov
        for ov in (overrides or [])
    }
    daily_rows = []
    if not start_date or not end_date:
        return daily_rows

    curr = start_date
    while curr <= end_date:
        d_str = curr.isoformat()
        is_sunday = curr.weekday() == 6
        raw_hol = holiday_map.get(d_str)
        if raw_hol and str(raw_hol).strip().upper() == "WORKING":
            holiday_label = None
        else:
            holiday_label = raw_hol or ("SUNDAY" if is_sunday else None)

        if holiday_label:
            daily_rows.append({
                "date": d_str,
                "is_holiday": True,
                "holiday_label": holiday_label,
                "locations": [],
                "total_status": None,
                "incidents": [],
                "daily_remarks": [],
                "has_daily_override": False,
            })
        else:
            day_locs = []
            day_incidents = []
            day_override_remarks = []
            has_daily_override = False
            tot_all = 0
            on_all = 0
            off_all = 0

            for inc in incidents:
                inc_from = inc["offline_from_date"]
                inc_back = inc["online_back_date_obj"]
                if inc_from <= curr and (inc_back is None or curr < inc_back):
                    day_incidents.append({
                        "location_name": inc["location_name"],
                        "offline_count": inc["offline_count"],
                        "remark": inc["remark"],
                        "status": inc["status"],
                    })

            for loc in locations:
                loc_key = loc["location_name"].strip().lower()
                ov = override_map.get((d_str, loc_key))
                if ov is not None:
                    has_daily_override = True
                t_cam = int(
                    ov["total_cameras"]
                    if (ov is not None and ov.get("total_cameras") is not None)
                    else (loc["total_cameras"] or 0)
                )
                inc_off = sum(
                    int(inc["offline_count"] or 0)
                    for inc in day_incidents
                    if inc["location_name"].strip().lower() == loc_key
                )
                if ov is not None and ov.get("offline_cameras") is not None:
                    off_cnt = min(t_cam, max(0, int(ov["offline_cameras"])))
                else:
                    off_cnt = min(t_cam, int(loc["base_offline"] or 0) + inc_off)
                on_cnt = max(0, t_cam - off_cnt)
                rem_txt = str((ov or {}).get("remark") or "").strip()
                if rem_txt:
                    day_override_remarks.append(f"{loc['location_name']}: {rem_txt}")
                tot_all += t_cam
                on_all += on_cnt
                off_all += off_cnt
                day_locs.append({
                    "location_name": loc["location_name"],
                    "total": t_cam,
                    "online": on_cnt,
                    "offline": off_cnt,
                    "remark": rem_txt,
                    "is_override": bool(ov is not None and ov.get("offline_cameras") is not None),
                })

            daily_rows.append({
                "date": d_str,
                "is_holiday": False,
                "holiday_label": None,
                "locations": day_locs,
                "total_status": {"total": tot_all, "online": on_all, "offline": off_all},
                "incidents": day_incidents,
                "daily_remarks": day_override_remarks,
                "has_daily_override": has_daily_override,
            })
        curr += timedelta(days=1)
    return daily_rows


def _fetch_cctv_camera_payload(cur, target_pid: int):
    _seed_cctv_camera_locations(cur, target_pid)
    cur.execute(
        "SELECT id, period_code, period_label, start_date, end_date, is_closed FROM billing_periods WHERE id = %s;",
        (target_pid,),
    )
    p_row = cur.fetchone()
    if not p_row:
        raise HTTPException(status_code=404, detail="Billing period not found")

    cur.execute(
        """
        SELECT id, location_name, total_cameras, base_offline, header_color
        FROM cctv_camera_locations
        WHERE period_id = %s
        ORDER BY row_order ASC, id ASC;
        """,
        (target_pid,),
    )
    locations = [
        {
            "id": r[0],
            "location_name": r[1],
            "total_cameras": int(r[2] or 0),
            "base_offline": int(r[3] or 0),
            "header_color": r[4] or "#14245C",
        }
        for r in cur.fetchall()
    ]

    cur.execute(
        """
        SELECT id, location_name, offline_from, online_back_date, offline_count, remark, status
        FROM cctv_camera_incidents
        WHERE period_id = %s
        ORDER BY offline_from ASC, id ASC;
        """,
        (target_pid,),
    )
    incidents_raw = cur.fetchall()
    incidents = []
    incidents_calc = []
    for r in incidents_raw:
        off_from = r[2]
        on_back = r[3]
        days_off = ((on_back - off_from).days) if (off_from and on_back and on_back >= off_from) else None
        incidents.append({
            "id": r[0],
            "location_name": r[1],
            "offline_from": off_from.isoformat() if off_from else "",
            "online_back_date": on_back.isoformat() if on_back else "",
            "offline_count": int(r[4] or 1),
            "days_offline": days_off,
            "remark": r[5] or "",
            "status": r[6] or ("Resolved" if on_back else "Still Offline"),
        })
        incidents_calc.append({
            "location_name": r[1],
            "offline_from_date": off_from,
            "online_back_date_obj": on_back,
            "offline_count": int(r[4] or 1),
            "remark": r[5] or "",
            "status": r[6] or ("Resolved" if on_back else "Still Offline"),
        })

    cur.execute(
        "SELECT id, holiday_date, label FROM cctv_camera_holidays WHERE period_id = %s ORDER BY holiday_date ASC;",
        (target_pid,),
    )
    holidays = [
        {"id": r[0], "holiday_date": r[1].isoformat(), "label": r[2]}
        for r in cur.fetchall()
    ]

    cur.execute(
        "SELECT override_date, location_name, total_cameras, offline_cameras, remark FROM cctv_camera_daily_overrides WHERE period_id = %s ORDER BY override_date ASC, id ASC;",
        (target_pid,),
    )
    overrides = [
        {
            "override_date": r[0].isoformat(),
            "location_name": r[1],
            "total_cameras": int(r[2] or 0) if r[2] is not None else None,
            "offline_cameras": int(r[3]) if r[3] is not None else None,
            "remark": r[4] or "",
        }
        for r in cur.fetchall()
    ]

    daily_matrix = _build_cctv_daily_matrix(p_row[3], p_row[4], locations, incidents_calc, holidays, overrides)
    return {
        "period": {
            "id": p_row[0],
            "period_code": p_row[1],
            "period_label": p_row[2],
            "start_date": p_row[3].isoformat() if p_row[3] else None,
            "end_date": p_row[4].isoformat() if p_row[4] else None,
            "is_closed": bool(p_row[5]),
        },
        "locations": locations,
        "incidents": incidents,
        "holidays": holidays,
        "daily_overrides": overrides,
        "daily_matrix": daily_matrix,
    }


class CctvCameraLocationIn(BaseModel):
    location_name: str
    total_cameras: int = 0
    base_offline: int = 0
    header_color: str = "#14245C"


class CctvCameraIncidentIn(BaseModel):
    location_name: str
    offline_from: str
    online_back_date: Optional[str] = None
    offline_count: int = 1
    remark: str = ""
    status: str = "Resolved"


class CctvCameraHolidayIn(BaseModel):
    holiday_date: str
    label: str = "HOLIDAY"


class CctvCameraDailyOverrideIn(BaseModel):
    override_date: str
    location_name: str
    total_cameras: int = 0
    offline_cameras: Optional[int] = None
    remark: str = ""


class CctvCameraDayEntryItemIn(BaseModel):
    location_name: str
    total_cameras: int = 0
    offline_cameras: int = 0
    remark: str = ""


class CctvCameraDayEntrySaveRequest(BaseModel):
    period_id: int
    entry_date: str
    is_holiday: bool = False
    holiday_label: str = "HOLIDAY"
    clear_day_override: bool = False
    entries: List[CctvCameraDayEntryItemIn] = []
    updated_by: Optional[str] = ""


class CctvCameraStatusSaveRequest(BaseModel):
    period_id: int
    locations: List[CctvCameraLocationIn]
    incidents: List[CctvCameraIncidentIn] = []
    holidays: List[CctvCameraHolidayIn] = []
    daily_overrides: Optional[List[CctvCameraDailyOverrideIn]] = None
    updated_by: Optional[str] = ""


@app.get("/api/cctv/camera-status")
def get_cctv_camera_status(period_id: Optional[int] = None):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_camera_tables(cur)
                cur.execute(
                    """
                    SELECT id, period_code, period_label, start_date, end_date, is_closed
                    FROM billing_periods
                    WHERE module = 'cctv'
                    ORDER BY start_date ASC, id ASC;
                    """
                )
                periods = [
                    {
                        "id": r[0],
                        "period_code": r[1],
                        "period_label": r[2],
                        "start_date": str(r[3]) if r[3] else None,
                        "end_date": str(r[4]) if r[4] else None,
                        "is_closed": bool(r[5]),
                    }
                    for r in cur.fetchall()
                ]
                target_pid = periods[-1]["id"] if (period_id is None and periods) else period_id
                if target_pid is None:
                    return {"status": "ok", "periods": periods, "locations": [], "incidents": [], "holidays": [], "daily_matrix": []}
                payload = _fetch_cctv_camera_payload(cur, target_pid)
                cur.execute(
                    """
                    SELECT ci.id, ci.period_id, bp.period_label, ci.location_name, ci.offline_from, ci.online_back_date, ci.offline_count, ci.remark, ci.status
                    FROM cctv_camera_incidents ci
                    JOIN billing_periods bp ON bp.id = ci.period_id
                    WHERE bp.module = 'cctv'
                    ORDER BY ci.offline_from DESC, ci.id DESC;
                    """
                )
                all_incidents = []
                incident_counts_by_period = {}
                for ir in cur.fetchall():
                    pid_str = str(ir[1])
                    incident_counts_by_period[pid_str] = incident_counts_by_period.get(pid_str, 0) + 1
                    off_f, on_b = ir[4], ir[5]
                    days_off = ((on_b - off_f).days) if (off_f and on_b and on_b >= off_f) else None
                    all_incidents.append({
                        "period_label": ir[2],
                        "location_name": ir[3],
                        "offline_from": off_f.isoformat() if off_f else "",
                        "online_back_date": on_b.isoformat() if on_b else "",
                        "offline_count": int(ir[6] or 1),
                        "days_offline": days_off,
                        "remark": ir[7] or "",
                        "status": ir[8] or ("Resolved" if on_b else "Still Offline"),
                    })
                conn.commit()
                return {
                    "status": "ok",
                    "periods": periods,
                    "all_incidents": all_incidents,
                    "incident_counts_by_period": incident_counts_by_period,
                    **payload,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/cctv/camera-status/save")
def save_cctv_camera_status(req: CctvCameraStatusSaveRequest):
    from datetime import date as dt_date

    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_camera_tables(cur)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s;", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                cur.execute("DELETE FROM cctv_camera_locations WHERE period_id = %s;", (req.period_id,))
                for idx, loc in enumerate(req.locations, start=1):
                    name = (loc.location_name or "").strip()
                    if not name:
                        continue
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_locations (period_id, row_order, location_name, total_cameras, base_offline, header_color, updated_by, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (req.period_id, idx, name, int(loc.total_cameras or 0), int(loc.base_offline or 0), loc.header_color or "#14245C", req.updated_by or ""),
                    )

                cur.execute("DELETE FROM cctv_camera_incidents WHERE period_id = %s;", (req.period_id,))
                for inc in req.incidents:
                    loc_name = (inc.location_name or "").strip()
                    off_from_str = (inc.offline_from or "").strip()
                    if not loc_name or not off_from_str:
                        continue
                    off_from_d = dt_date.fromisoformat(off_from_str[:10])
                    on_back_str = (inc.online_back_date or "").strip()
                    on_back_d = dt_date.fromisoformat(on_back_str[:10]) if on_back_str else None
                    st = (inc.status or "").strip() or ("Resolved" if on_back_d else "Still Offline")
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_incidents (period_id, location_name, offline_from, online_back_date, offline_count, remark, status, created_by)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s);
                        """,
                        (req.period_id, loc_name, off_from_d, on_back_d, max(1, int(inc.offline_count or 1)), (inc.remark or "").strip(), st, req.updated_by or ""),
                    )

                cur.execute("DELETE FROM cctv_camera_holidays WHERE period_id = %s;", (req.period_id,))
                for hol in req.holidays:
                    hd_str = (hol.holiday_date or "").strip()
                    if not hd_str:
                        continue
                    hd_d = dt_date.fromisoformat(hd_str[:10])
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_holidays (period_id, holiday_date, label)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (period_id, holiday_date) DO UPDATE SET label = EXCLUDED.label;
                        """,
                        (req.period_id, hd_d, (hol.label or "HOLIDAY").strip().upper()),
                    )

                if req.daily_overrides is not None:
                    cur.execute("DELETE FROM cctv_camera_daily_overrides WHERE period_id = %s;", (req.period_id,))
                    for ov in req.daily_overrides:
                        ov_d_str = (ov.override_date or "").strip()
                        loc_name = (ov.location_name or "").strip()
                        if not ov_d_str or not loc_name:
                            continue
                        ov_d = dt_date.fromisoformat(ov_d_str[:10])
                        cur.execute(
                            """
                            INSERT INTO cctv_camera_daily_overrides (period_id, override_date, location_name, total_cameras, offline_cameras, remark)
                            VALUES (%s, %s, %s, %s, %s, %s)
                            ON CONFLICT (period_id, override_date, location_name)
                            DO UPDATE SET total_cameras = EXCLUDED.total_cameras,
                                          offline_cameras = EXCLUDED.offline_cameras,
                                          remark = EXCLUDED.remark;
                            """,
                            (
                                req.period_id,
                                ov_d,
                                loc_name,
                                max(0, int(ov.total_cameras or 0)),
                                int(ov.offline_cameras) if ov.offline_cameras is not None else None,
                                (ov.remark or "").strip(),
                            ),
                        )

                conn.commit()
                payload = _fetch_cctv_camera_payload(cur, req.period_id)
                return {"status": "ok", "message": "CCTV Camera Status & Offline Tracker saved", **payload}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))



@app.post("/api/cctv/camera-status/daily-entry/save")
def save_cctv_camera_daily_entry(req: CctvCameraDayEntrySaveRequest):
    from datetime import date as dt_date

    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_camera_tables(cur)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s;", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                target_date = dt_date.fromisoformat(req.entry_date.strip()[:10])
                is_sunday = target_date.weekday() == 6

                cur.execute(
                    "DELETE FROM cctv_camera_holidays WHERE period_id = %s AND holiday_date = %s;",
                    (req.period_id, target_date),
                )
                if req.is_holiday:
                    hol_label = (req.holiday_label or ("SUNDAY" if is_sunday else "HOLIDAY")).strip().upper()
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_holidays (period_id, holiday_date, label)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (period_id, holiday_date) DO UPDATE SET label = EXCLUDED.label;
                        """,
                        (req.period_id, target_date, hol_label),
                    )
                elif is_sunday:
                    cur.execute(
                        """
                        INSERT INTO cctv_camera_holidays (period_id, holiday_date, label)
                        VALUES (%s, %s, 'WORKING')
                        ON CONFLICT (period_id, holiday_date) DO UPDATE SET label = 'WORKING';
                        """,
                        (req.period_id, target_date),
                    )

                cur.execute(
                    "DELETE FROM cctv_camera_daily_overrides WHERE period_id = %s AND override_date = %s;",
                    (req.period_id, target_date),
                )

                if not req.is_holiday and not req.clear_day_override:
                    for item in req.entries:
                        loc_name = (item.location_name or "").strip()
                        if not loc_name:
                            continue
                        tot = max(0, int(item.total_cameras or 0))
                        off = min(tot, max(0, int(item.offline_cameras or 0)))
                        cur.execute(
                            """
                            INSERT INTO cctv_camera_daily_overrides (period_id, override_date, location_name, total_cameras, offline_cameras, remark)
                            VALUES (%s, %s, %s, %s, %s, %s)
                            ON CONFLICT (period_id, override_date, location_name)
                            DO UPDATE SET total_cameras = EXCLUDED.total_cameras,
                                          offline_cameras = EXCLUDED.offline_cameras,
                                          remark = EXCLUDED.remark;
                            """,
                            (req.period_id, target_date, loc_name, tot, off, (item.remark or "").strip()),
                        )

                conn.commit()
                payload = _fetch_cctv_camera_payload(cur, req.period_id)
                return {
                    "status": "ok",
                    "message": f"Saved day-by-day camera status for {target_date.isoformat()}",
                    **payload,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

# ==============================================================================
# ASSET AUDIT & VERIFICATION (MASTER DATA, MONTHLY ENTRY & MULTI-CHART DASHBOARD)
# ==============================================================================

ASSET_AUDIT_SECTIONS = [
    {
        "key": "category_summary",
        "title": "Asset Category Summary",
        "subtitle": "Total catalogued campus assets across major categories",
        "col1": "Asset Category",
        "col2": "",
        "value_label": "Total Assets",
        "total_label": "Total Assets",
    },
    {
        "key": "it_office_dept",
        "title": "Department / Company Assets (IT Office)",
        "subtitle": "IT Office company-wise & building asset counts",
        "col1": "Department / Company",
        "col2": "Location",
        "value_label": "Asset Count",
        "total_label": "Total IT Office Assets",
    },
    {
        "key": "main_store_code",
        "title": "Main Store – Asset Code Processing",
        "subtitle": "New purchase asset code generation & covered bill categories",
        "col1": "Particulars",
        "col2": "New Purchase Bills Categories",
        "value_label": "Total Asset Codes Created",
        "total_label": "Total Asset Codes Created",
    },
    {
        "key": "tenant_master_entry",
        "title": "Physical Asset Audited Tenant Master Entry Report",
        "subtitle": "Audited tenant & location physical asset entries",
        "col1": "Location / Department",
        "col2": "",
        "value_label": "Assets Entered",
        "total_label": "Total Assets Entered",
    },
    {
        "key": "sticker_work",
        "title": "Asset Sticker Work – Summary Report",
        "subtitle": "Block & store physical asset sticker tagging completion",
        "col1": "Location / Department",
        "col2": "Work Details",
        "value_label": "Asset Stickers",
        "total_label": "Total Asset Sticker Work Completed",
    },
]

ASSET_AUDIT_SECTION_KEYS = [s["key"] for s in ASSET_AUDIT_SECTIONS]


def _ensure_asset_audit_tables(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS asset_audit_master_items (
            id SERIAL PRIMARY KEY,
            section_key VARCHAR(60) NOT NULL,
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            label_primary VARCHAR(200) NOT NULL DEFAULT '',
            label_secondary VARCHAR(200) NOT NULL DEFAULT '',
            row_kind VARCHAR(40) NOT NULL DEFAULT 'count',
            default_value NUMERIC(14, 2) NOT NULL DEFAULT 0,
            default_text TEXT NOT NULL DEFAULT '',
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_asset_audit_master_sec
            ON asset_audit_master_items(section_key, row_order, id);

        CREATE TABLE IF NOT EXISTS asset_audit_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            section_key VARCHAR(60) NOT NULL,
            row_order INT NOT NULL DEFAULT 1,
            s_no VARCHAR(20) NOT NULL DEFAULT '',
            label_primary VARCHAR(200) NOT NULL DEFAULT '',
            label_secondary VARCHAR(200) NOT NULL DEFAULT '',
            row_kind VARCHAR(40) NOT NULL DEFAULT 'count',
            count_value NUMERIC(14, 2) NOT NULL DEFAULT 0,
            details_text TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_asset_audit_entries_period_sec
            ON asset_audit_entries(period_id, section_key, row_order, id);
        """
    )


def _fetch_asset_audit_periods(cur) -> List[Dict[str, Any]]:
    cur.execute(
        """
        SELECT id, period_code, period_label, start_date, end_date, is_closed
        FROM billing_periods
        WHERE module = 'asset_audit'
        ORDER BY start_date ASC, id ASC;
        """
    )
    return [
        {
            "id": r[0],
            "period_code": r[1],
            "period_label": r[2],
            "start_date": str(r[3]) if r[3] else None,
            "end_date": str(r[4]) if r[4] else None,
            "is_closed": bool(r[5]),
        }
        for r in cur.fetchall()
    ]


def _get_prev_asset_audit_period(cur, period_id: int):
    cur.execute("SELECT id, start_date FROM billing_periods WHERE id = %s AND module = 'asset_audit';", (period_id,))
    curr = cur.fetchone()
    if not curr:
        return None
    curr_id, curr_start = curr[0], curr[1]
    cur.execute(
        """
        SELECT id, period_code, period_label, start_date
        FROM billing_periods
        WHERE module = 'asset_audit'
          AND id <> %s
          AND (start_date < %s OR (start_date = %s AND id < %s))
        ORDER BY start_date DESC, id DESC
        LIMIT 1;
        """,
        (curr_id, curr_start, curr_start, curr_id),
    )
    prev = cur.fetchone()
    if not prev:
        return None
    return {"id": prev[0], "period_code": prev[1], "period_label": prev[2]}


def _fetch_asset_audit_master_rows(cur, section_key: Optional[str] = None, active_only: bool = False) -> List[Dict[str, Any]]:
    where = []
    params: List[Any] = []
    if section_key and section_key != "all":
        where.append("section_key = %s")
        params.append(section_key)
    if active_only:
        where.append("COALESCE(is_active, TRUE) = TRUE")
    where_sql = f"WHERE {' AND '.join(where)}" if where else ""
    cur.execute(
        f"""
        SELECT id, section_key, row_order, s_no, label_primary, label_secondary,
               row_kind, default_value, default_text, COALESCE(is_active, TRUE), updated_at
        FROM asset_audit_master_items
        {where_sql}
        ORDER BY section_key ASC, row_order ASC, id ASC;
        """,
        tuple(params),
    )
    return [
        {
            "id": r[0],
            "section_key": r[1],
            "row_order": r[2],
            "s_no": r[3] or "",
            "label_primary": r[4] or "",
            "label_secondary": r[5] or "",
            "row_kind": r[6] or "count",
            "default_value": float(r[7] or 0),
            "default_text": r[8] or "",
            "is_active": bool(r[9]),
            "updated_at": r[10].isoformat() if hasattr(r[10], "isoformat") else str(r[10]),
        }
        for r in cur.fetchall()
    ]


def _group_asset_audit_rows_by_section(rows: List[Dict[str, Any]]) -> Dict[str, List[Dict[str, Any]]]:
    grouped: Dict[str, List[Dict[str, Any]]] = {k: [] for k in ASSET_AUDIT_SECTION_KEYS}
    for r in rows:
        sec = r.get("section_key")
        if sec not in grouped:
            grouped[sec] = []
        grouped[sec].append(r)
    return grouped


def _fetch_asset_audit_entries_for_period(cur, period_id: int) -> List[Dict[str, Any]]:
    cur.execute(
        """
        SELECT id, period_id, section_key, row_order, s_no, label_primary, label_secondary,
               row_kind, count_value, details_text, updated_by, updated_at
        FROM asset_audit_entries
        WHERE period_id = %s
        ORDER BY section_key ASC, row_order ASC, id ASC;
        """,
        (period_id,),
    )
    return [
        {
            "id": r[0],
            "period_id": r[1],
            "section_key": r[2],
            "row_order": r[3],
            "s_no": r[4] or "",
            "label_primary": r[5] or "",
            "label_secondary": r[6] or "",
            "row_kind": r[7] or "count",
            "count_value": float(r[8] or 0),
            "details_text": r[9] or "",
            "updated_by": r[10] or "",
            "updated_at": r[11].isoformat() if hasattr(r[11], "isoformat") else str(r[11]),
            "is_template": False,
        }
        for r in cur.fetchall()
    ]


def _compute_asset_audit_kpis(grouped: Dict[str, List[Dict[str, Any]]]) -> Dict[str, Any]:
    def sum_sec(key: str, kind_filter: Optional[str] = "count") -> float:
        total = 0.0
        for row in grouped.get(key, []):
            if kind_filter and row.get("row_kind") != kind_filter:
                continue
            total += float(row.get("count_value") or 0)
        return round(total, 2)

    cat_total = sum_sec("category_summary")
    it_total = sum_sec("it_office_dept")
    store_rows = grouped.get("main_store_code", [])
    store_codes = 0.0
    bill_categories = []
    for sr in store_rows:
        if sr.get("row_kind") == "total_codes":
            store_codes += float(sr.get("count_value") or 0)
        elif sr.get("row_kind") == "bill_category":
            bill_categories.append(sr.get("label_primary"))
    if store_codes == 0:
        store_codes = sum_sec("main_store_code", "bill_category")

    tenant_total = sum_sec("tenant_master_entry")
    sticker_total = sum_sec("sticker_work")

    return {
        "total_assets": cat_total,
        "category_count": len(grouped.get("category_summary", [])),
        "it_office_total": it_total,
        "it_office_companies": len(grouped.get("it_office_dept", [])),
        "main_store_codes": round(store_codes, 2),
        "main_store_categories_count": len(bill_categories),
        "tenant_entered_total": tenant_total,
        "tenant_locations_count": len(grouped.get("tenant_master_entry", [])),
        "sticker_work_total": sticker_total,
        "sticker_sites_count": len(grouped.get("sticker_work", [])),
    }


class AssetAuditMasterItemIn(BaseModel):
    section_key: str
    row_order: int = 1
    s_no: str = ""
    label_primary: str
    label_secondary: str = ""
    row_kind: str = "count"
    default_value: float = 0.0
    default_text: str = ""
    is_active: bool = True


class AssetAuditEntryRowIn(BaseModel):
    row_order: Optional[int] = None
    s_no: str = ""
    label_primary: str = ""
    label_secondary: str = ""
    row_kind: str = "count"
    count_value: float = 0.0
    details_text: str = ""


class AssetAuditSaveRequest(BaseModel):
    period_id: int
    section_key: Optional[str] = None
    rows: Optional[List[AssetAuditEntryRowIn]] = None
    entries_by_section: Optional[Dict[str, List[AssetAuditEntryRowIn]]] = None
    updated_by: Optional[str] = ""


class AssetAuditPeriodActionRequest(BaseModel):
    period_id: int
    use_defaults: bool = False
    updated_by: Optional[str] = ""


@app.get("/api/asset-audit/master")
def get_asset_audit_master(section_key: Optional[str] = None):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_tables(cur)
                conn.commit()
                rows = _fetch_asset_audit_master_rows(cur, section_key=section_key, active_only=False)
                all_rows = rows if (not section_key or section_key == "all") else _fetch_asset_audit_master_rows(cur, section_key=None, active_only=False)
                return {
                    "status": "success",
                    "sections": ASSET_AUDIT_SECTIONS,
                    "items": rows,
                    "items_by_section": _group_asset_audit_rows_by_section(all_rows),
                }
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/asset-audit/master")
def create_asset_audit_master(req: AssetAuditMasterItemIn):
    if req.section_key not in ASSET_AUDIT_SECTION_KEYS:
        raise HTTPException(status_code=400, detail=f"Invalid section_key: {req.section_key}")
    if not (req.label_primary or "").strip():
        raise HTTPException(status_code=400, detail="label_primary is required")
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_tables(cur)
                cur.execute(
                    """
                    INSERT INTO asset_audit_master_items (
                        section_key, row_order, s_no, label_primary, label_secondary,
                        row_kind, default_value, default_text, is_active, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    RETURNING id;
                    """,
                    (
                        req.section_key,
                        int(req.row_order or 1),
                        (req.s_no or "").strip(),
                        req.label_primary.strip(),
                        (req.label_secondary or "").strip(),
                        (req.row_kind or "count").strip(),
                        float(req.default_value or 0.0),
                        (req.default_text or "").strip(),
                        bool(req.is_active),
                    ),
                )
                new_id = cur.fetchone()[0]
                conn.commit()
                rows = _fetch_asset_audit_master_rows(cur, section_key=req.section_key)
                return {"status": "success", "id": new_id, "items": rows}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.put("/api/asset-audit/master/{item_id}")
def update_asset_audit_master(item_id: int, req: AssetAuditMasterItemIn):
    if req.section_key not in ASSET_AUDIT_SECTION_KEYS:
        raise HTTPException(status_code=400, detail=f"Invalid section_key: {req.section_key}")
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_tables(cur)
                cur.execute(
                    """
                    UPDATE asset_audit_master_items
                    SET section_key = %s,
                        row_order = %s,
                        s_no = %s,
                        label_primary = %s,
                        label_secondary = %s,
                        row_kind = %s,
                        default_value = %s,
                        default_text = %s,
                        is_active = %s,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = %s
                    RETURNING id;
                    """,
                    (
                        req.section_key,
                        int(req.row_order or 1),
                        (req.s_no or "").strip(),
                        (req.label_primary or "").strip(),
                        (req.label_secondary or "").strip(),
                        (req.row_kind or "count").strip(),
                        float(req.default_value or 0.0),
                        (req.default_text or "").strip(),
                        bool(req.is_active),
                        item_id,
                    ),
                )
                upd = cur.fetchone()
                if not upd:
                    raise HTTPException(status_code=404, detail="Asset Audit master item not found")
                conn.commit()
                return {"status": "success", "id": item_id}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.delete("/api/asset-audit/master/{item_id}")
def delete_asset_audit_master(item_id: int):
    try:
        deleted = db.execute_commit("DELETE FROM asset_audit_master_items WHERE id = %s;", (item_id,))
        if deleted == 0:
            raise HTTPException(status_code=404, detail="Asset Audit master item not found")
        return {"status": "success", "deleted_id": item_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/asset-audit/entries")
def get_asset_audit_entries(period_id: Optional[int] = None, include_template: bool = False):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_tables(cur)
                periods = _fetch_asset_audit_periods(cur)
                valid_pids = {p["id"] for p in periods}
                target_pid = period_id if (period_id is not None and period_id in valid_pids) else (periods[-1]["id"] if periods else None)

                raw_rows: List[Dict[str, Any]] = []
                previous_period = None
                prev_raw_rows: List[Dict[str, Any]] = []

                if target_pid is not None:
                    raw_rows = _fetch_asset_audit_entries_for_period(cur, target_pid)
                    if not raw_rows and include_template:
                        master_rows = _fetch_asset_audit_master_rows(cur, active_only=True)
                        raw_rows = [
                            {
                                "id": None,
                                "period_id": target_pid,
                                "section_key": m["section_key"],
                                "row_order": m["row_order"],
                                "s_no": m["s_no"],
                                "label_primary": m["label_primary"],
                                "label_secondary": m["label_secondary"],
                                "row_kind": m["row_kind"],
                                "count_value": 0.0,
                                "details_text": m["default_text"] if m["row_kind"] == "meta" else "",
                                "updated_by": "",
                                "updated_at": None,
                                "is_template": True,
                            }
                            for m in master_rows
                        ]
                    previous_period = _get_prev_asset_audit_period(cur, target_pid)
                    if previous_period:
                        prev_raw_rows = _fetch_asset_audit_entries_for_period(cur, previous_period["id"])

                entries_by_section = _group_asset_audit_rows_by_section(raw_rows)
                previous_entries_by_section = _group_asset_audit_rows_by_section(prev_raw_rows)

                all_entries_by_period = {}
                if period_id is None and periods:
                    for p in periods:
                        p_rows = _fetch_asset_audit_entries_for_period(cur, p["id"])
                        all_entries_by_period[str(p["id"])] = _group_asset_audit_rows_by_section(p_rows)

                conn.commit()
                return {
                    "status": "success",
                    "period_id": target_pid,
                    "periods": periods,
                    "previous_period": previous_period,
                    "sections": ASSET_AUDIT_SECTIONS,
                    "entries_by_section": entries_by_section,
                    "previous_entries_by_section": previous_entries_by_section,
                    "all_entries_by_period": all_entries_by_period,
                    "has_data": len([r for r in raw_rows if not r.get("is_template")]) > 0,
                    "kpis": _compute_asset_audit_kpis(entries_by_section),
                }
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/asset-audit/entries/save")
def save_asset_audit_entries(req: AssetAuditSaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_tables(cur)
                cur.execute(
                    "SELECT is_closed FROM billing_periods WHERE id = %s AND module = 'asset_audit';",
                    (req.period_id,),
                )
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Asset Audit billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                sections_payload: Dict[str, List[AssetAuditEntryRowIn]] = {}
                if req.entries_by_section:
                    sections_payload = req.entries_by_section
                elif req.section_key and req.rows is not None:
                    sections_payload = {req.section_key: req.rows}
                else:
                    raise HTTPException(status_code=400, detail="entries_by_section or (section_key + rows) is required")

                upd_by = (req.updated_by or "").strip()
                for sec_key, sec_rows in sections_payload.items():
                    if sec_key not in ASSET_AUDIT_SECTION_KEYS:
                        raise HTTPException(status_code=400, detail=f"Invalid section_key: {sec_key}")
                    cur.execute(
                        "DELETE FROM asset_audit_entries WHERE period_id = %s AND section_key = %s;",
                        (req.period_id, sec_key),
                    )
                    for idx, row in enumerate(sec_rows, start=1):
                        cur.execute(
                            """
                            INSERT INTO asset_audit_entries (
                                period_id, section_key, row_order, s_no, label_primary, label_secondary,
                                row_kind, count_value, details_text, updated_by, updated_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                            """,
                            (
                                req.period_id,
                                sec_key,
                                int(row.row_order or idx),
                                (row.s_no or "").strip(),
                                (row.label_primary or "").strip(),
                                (row.label_secondary or "").strip(),
                                (row.row_kind or "count").strip(),
                                float(row.count_value or 0.0),
                                (row.details_text or "").strip(),
                                upd_by,
                            ),
                        )

                conn.commit()
                saved_rows = _fetch_asset_audit_entries_for_period(cur, req.period_id)
                grouped = _group_asset_audit_rows_by_section(saved_rows)
                return {
                    "status": "success",
                    "message": "Asset Audit entries saved successfully.",
                    "entries_by_section": grouped,
                    "kpis": _compute_asset_audit_kpis(grouped),
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/asset-audit/entries/load-master")
def load_asset_audit_entries_from_master(req: AssetAuditPeriodActionRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_tables(cur)
                cur.execute(
                    "SELECT is_closed FROM billing_periods WHERE id = %s AND module = 'asset_audit';",
                    (req.period_id,),
                )
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Asset Audit billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                master_rows = _fetch_asset_audit_master_rows(cur, active_only=True)
                cur.execute("DELETE FROM asset_audit_entries WHERE period_id = %s;", (req.period_id,))
                upd_by = (req.updated_by or "loaded_master").strip()
                for m in master_rows:
                    val = float(m["default_value"] or 0) if req.use_defaults else 0.0
                    txt = m["default_text"] if (req.use_defaults or m["row_kind"] in ("meta", "bill_category")) else ""
                    cur.execute(
                        """
                        INSERT INTO asset_audit_entries (
                            period_id, section_key, row_order, s_no, label_primary, label_secondary,
                            row_kind, count_value, details_text, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            req.period_id,
                            m["section_key"],
                            m["row_order"],
                            m["s_no"],
                            m["label_primary"],
                            m["label_secondary"],
                            m["row_kind"],
                            val,
                            txt,
                            upd_by,
                        ),
                    )
                conn.commit()
                saved_rows = _fetch_asset_audit_entries_for_period(cur, req.period_id)
                grouped = _group_asset_audit_rows_by_section(saved_rows)
                return {
                    "status": "success",
                    "message": "Loaded Asset Audit Master rows into active month.",
                    "entries_by_section": grouped,
                    "kpis": _compute_asset_audit_kpis(grouped),
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/asset-audit/entries/copy-last-month")
def copy_asset_audit_last_month(req: AssetAuditPeriodActionRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_tables(cur)
                cur.execute(
                    "SELECT is_closed FROM billing_periods WHERE id = %s AND module = 'asset_audit';",
                    (req.period_id,),
                )
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Asset Audit billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                prev = _get_prev_asset_audit_period(cur, req.period_id)
                if not prev:
                    raise HTTPException(status_code=404, detail="No previous Asset Audit month found to copy from")

                prev_rows = _fetch_asset_audit_entries_for_period(cur, prev["id"])
                if not prev_rows:
                    raise HTTPException(status_code=404, detail=f"No Asset Audit entries found in {prev['period_label']}")

                cur.execute("DELETE FROM asset_audit_entries WHERE period_id = %s;", (req.period_id,))
                cur.execute(
                    """
                    INSERT INTO asset_audit_entries (
                        period_id, section_key, row_order, s_no, label_primary, label_secondary,
                        row_kind, count_value, details_text, updated_by, updated_at
                    )
                    SELECT %s, section_key, row_order, s_no, label_primary, label_secondary,
                           row_kind, count_value, details_text, %s, CURRENT_TIMESTAMP
                    FROM asset_audit_entries
                    WHERE period_id = %s
                    ORDER BY section_key, row_order ASC, id ASC;
                    """,
                    (req.period_id, (req.updated_by or "copied_last_month").strip(), prev["id"]),
                )
                conn.commit()
                saved_rows = _fetch_asset_audit_entries_for_period(cur, req.period_id)
                grouped = _group_asset_audit_rows_by_section(saved_rows)
                return {
                    "status": "success",
                    "message": f"Copied Asset Audit entries from {prev['period_label']}",
                    "previous_period": prev,
                    "entries_by_section": grouped,
                    "kpis": _compute_asset_audit_kpis(grouped),
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==============================================================================
# ASSET AUDIT POINT OBSERVATION TRACKER (MAIL COMMUNICATION LOG)
# ==============================================================================

def _ensure_asset_audit_observations_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS asset_audit_observations (
            id SERIAL PRIMARY KEY,
            s_no INT NOT NULL DEFAULT 1,
            institution VARCHAR(200) NOT NULL DEFAULT '',
            floor_room VARCHAR(220) NOT NULL DEFAULT '',
            issue_type TEXT NOT NULL DEFAULT '',
            issue_category VARCHAR(80) NOT NULL DEFAULT 'Asset Transfer',
            mail_date VARCHAR(40) NOT NULL DEFAULT '',
            mail_date_iso DATE,
            actions_taken TEXT NOT NULL DEFAULT '',
            status VARCHAR(40) NOT NULL DEFAULT 'Communicated',
            updated_by VARCHAR(100) NOT NULL DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_asset_audit_obs_date
            ON asset_audit_observations(mail_date_iso, s_no, id);
        """
    )


def _classify_asset_observation(issue_type: str) -> str:
    txt = (issue_type or "").strip().lower()
    if "tear" in txt or "sticker" in txt:
        return "Sticker Tearing"
    if "service" in txt or "fire extinguisher" in txt:
        return "Service / Maintenance Transfer"
    if "not informed" in txt or "without" in txt or "phone information" in txt:
        return "Uninformed Movement"
    return "Asset Transfer"


def _parse_obs_mail_date(raw_val: Optional[str]):
    s = str(raw_val or "").strip()
    if not s:
        return "", None
    m_iso = re.match(r"^(\d{4})-(\d{2})-(\d{2})$", s)
    if m_iso:
        try:
            dt_obj = dt_date(int(m_iso.group(1)), int(m_iso.group(2)), int(m_iso.group(3)))
            return dt_obj.strftime("%d.%m.%Y"), dt_obj
        except ValueError:
            return s, None
    m_dmy = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{4})$", s)
    if m_dmy:
        try:
            dt_obj = dt_date(int(m_dmy.group(3)), int(m_dmy.group(2)), int(m_dmy.group(1)))
            return dt_obj.strftime("%d.%m.%Y"), dt_obj
        except ValueError:
            return s, None
    return s, None


def _build_asset_observations_payload(cur):
    cur.execute(
        """
        SELECT id, s_no, institution, floor_room, issue_type, issue_category,
               mail_date, mail_date_iso, actions_taken, status, updated_by, updated_at
        FROM asset_audit_observations
        ORDER BY s_no ASC, id ASC;
        """
    )
    rows = []
    by_cat: Dict[str, int] = {}
    by_inst: Dict[str, int] = {}
    by_month: Dict[str, Dict[str, Any]] = {}
    by_status: Dict[str, int] = {}
    latest_iso = None
    latest_display = ""

    for r in cur.fetchall():
        dt_iso = r[7].isoformat() if r[7] else None
        if r[7] and (latest_iso is None or r[7] > latest_iso):
            latest_iso = r[7]
            latest_display = r[6] or r[7].strftime("%d.%m.%Y")
        inst = (r[2] or "").strip() or "Unspecified"
        cat = (r[5] or "").strip() or _classify_asset_observation(r[4] or "")
        st = (r[9] or "").strip() or "Communicated"
        rows.append({
            "id": r[0],
            "s_no": r[1],
            "institution": r[2] or "",
            "floor_room": r[3] or "",
            "issue_type": r[4] or "",
            "issue_category": cat,
            "mail_date": r[6] or "",
            "mail_date_iso": dt_iso,
            "actions_taken": r[8] or "",
            "status": st,
            "updated_by": r[10] or "",
            "updated_at": r[11].isoformat() if r[11] and hasattr(r[11], "isoformat") else None,
        })
        by_cat[cat] = by_cat.get(cat, 0) + 1
        by_inst[inst] = by_inst.get(inst, 0) + 1
        by_status[st] = by_status.get(st, 0) + 1
        if r[7]:
            mk = r[7].strftime("%Y-%m")
            mlbl = r[7].strftime("%b'%y")
            if mk not in by_month:
                by_month[mk] = {"month_key": mk, "month_label": mlbl, "count": 0}
            by_month[mk]["count"] += 1

    months_sorted = [by_month[k] for k in sorted(by_month.keys())]
    cats_sorted = [{"label": k, "value": v} for k, v in sorted(by_cat.items(), key=lambda kv: (-kv[1], kv[0]))]
    insts_sorted = [{"label": k, "value": v} for k, v in sorted(by_inst.items(), key=lambda kv: (-kv[1], kv[0]))]
    statuses_sorted = [{"label": k, "value": v} for k, v in sorted(by_status.items(), key=lambda kv: (-kv[1], kv[0]))]

    return {
        "status": "success",
        "rows": rows,
        "summary": {
            "total": len(rows),
            "institutions_count": len(by_inst),
            "months_count": len(months_sorted),
            "latest_mail_date": latest_display,
            "by_category": cats_sorted,
            "by_institution": insts_sorted,
            "by_month": months_sorted,
            "by_status": statuses_sorted,
        },
    }


class AssetAuditObservationRowIn(BaseModel):
    s_no: Optional[int] = None
    institution: str = ""
    floor_room: str = ""
    issue_type: str = ""
    issue_category: str = ""
    mail_date: str = ""
    actions_taken: str = ""
    status: str = "Communicated"


class AssetAuditObservationsSaveRequest(BaseModel):
    rows: List[AssetAuditObservationRowIn] = []
    updated_by: Optional[str] = ""


@app.get("/api/asset-audit/observations")
def get_asset_audit_observations():
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_observations_table(cur)
                conn.commit()
                return _build_asset_observations_payload(cur)
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/asset-audit/observations/save")
def save_asset_audit_observations(req: AssetAuditObservationsSaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_asset_audit_observations_table(cur)
                upd_by = (req.updated_by or "").strip()
                cur.execute("DELETE FROM asset_audit_observations;")
                saved_count = 0
                for idx, row in enumerate(req.rows, start=1):
                    inst = (row.institution or "").strip()
                    issue = (row.issue_type or "").strip()
                    actions = (row.actions_taken or "").strip()
                    if not (inst or issue or actions):
                        continue
                    saved_count += 1
                    fmt_date, iso_date = _parse_obs_mail_date(row.mail_date)
                    cat = (row.issue_category or "").strip() or _classify_asset_observation(issue)
                    st = (row.status or "").strip() or "Communicated"
                    cur.execute(
                        """
                        INSERT INTO asset_audit_observations (
                            s_no, institution, floor_room, issue_type, issue_category,
                            mail_date, mail_date_iso, actions_taken, status, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (
                            int(row.s_no or saved_count),
                            inst,
                            (row.floor_room or "").strip(),
                            issue,
                            cat,
                            fmt_date,
                            iso_date,
                            actions,
                            st,
                            upd_by,
                        ),
                    )
                conn.commit()
                payload = _build_asset_observations_payload(cur)
                payload["message"] = f"Saved {saved_count} observation tracker record(s)."
                return payload
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==============================================================================
# FOOD FEEDBACK SUMMARY & MONTH-BY-MONTH TREND (ENTRY & DASHBOARD)
# ==============================================================================

DEFAULT_FOOD_FEEDBACK_MEALS = ["Breakfast", "Lunch", "Snacks", "Dinner"]


def _ensure_food_feedback_tables(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS food_feedback_summaries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL UNIQUE REFERENCES billing_periods(id) ON DELETE CASCADE,
            half1_title VARCHAR(180) NOT NULL DEFAULT '',
            half2_title VARCHAR(180) NOT NULL DEFAULT '',
            month_content TEXT NOT NULL DEFAULT '',
            half1_content TEXT NOT NULL DEFAULT '',
            half2_content TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_food_feedback_sum_period
            ON food_feedback_summaries(period_id);

        CREATE TABLE IF NOT EXISTS food_feedback_entries (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            half_no SMALLINT NOT NULL DEFAULT 1,
            row_order INT NOT NULL DEFAULT 1,
            meal_type VARCHAR(80) NOT NULL DEFAULT '',
            score NUMERIC(12, 2) NOT NULL DEFAULT 0,
            persons_count INTEGER NOT NULL DEFAULT 0,
            avg_score NUMERIC(12, 6) NOT NULL DEFAULT 0,
            content TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_food_feedback_entries_period_half
            ON food_feedback_entries(period_id, half_no, row_order, id);
        """
    )


def _default_feedback_titles_for_period(p: Dict[str, Any]) -> Dict[str, str]:
    label = str(p.get("period_label") or "").strip()
    short_m = label.split("'")[0].strip() if label else "Month"
    if not short_m:
        short_m = "Month"
    end_d = str(p.get("end_date") or "")
    last_day = end_d.split("-")[2] if len(end_d.split("-")) == 3 else "30"
    suffix = "31th" if last_day == "31" else f"{last_day}th"
    return {
        "half1_title": f"{short_m} 1-15th Food Feedback score",
        "half2_title": f"{short_m} 16-{suffix} Food Feedback score",
    }


def _compute_food_feedback_stats(period: Dict[str, Any], h1_rows: List[Dict[str, Any]], h2_rows: List[Dict[str, Any]], summary_row: Dict[str, Any]) -> Dict[str, Any]:
    def _half_stats(rows: List[Dict[str, Any]]):
        total_score = sum(float(r.get("score") or 0) for r in rows)
        total_persons = sum(int(r.get("persons_count") or 0) for r in rows)
        rated = [float(r.get("avg_score") or 0) for r in rows if float(r.get("avg_score") or 0) > 0 or int(r.get("persons_count") or 0) > 0]
        avg_val = round(sum(rated) / len(rated), 3) if rated else 0.0
        return round(total_score, 2), int(total_persons), avg_val

    h1_score, h1_persons, h1_avg = _half_stats(h1_rows)
    h2_score, h2_persons, h2_avg = _half_stats(h2_rows)
    all_rows = h1_rows + h2_rows
    all_rated = [float(r.get("avg_score") or 0) for r in all_rows if float(r.get("avg_score") or 0) > 0 or int(r.get("persons_count") or 0) > 0]
    overall_avg = round(sum(all_rated) / len(all_rated), 3) if all_rated else 0.0

    meal_buckets: Dict[str, Dict[str, Any]] = {}
    for r in all_rows:
        m_name = str(r.get("meal_type") or "").strip()
        if not m_name:
            continue
        b = meal_buckets.setdefault(m_name, {"scores": [], "score": 0.0, "persons": 0})
        b["score"] += float(r.get("score") or 0)
        b["persons"] += int(r.get("persons_count") or 0)
        av = float(r.get("avg_score") or 0)
        if av > 0 or int(r.get("persons_count") or 0) > 0:
            b["scores"].append(av)

    by_meal: Dict[str, Dict[str, Any]] = {}
    for m_name, b in meal_buckets.items():
        by_meal[m_name] = {
            "avg_score": round(sum(b["scores"]) / len(b["scores"]), 3) if b["scores"] else 0.0,
            "score": round(b["score"], 2),
            "persons": int(b["persons"]),
        }

    has_content = bool(
        (summary_row.get("month_content") or "").strip()
        or (summary_row.get("half1_content") or "").strip()
        or (summary_row.get("half2_content") or "").strip()
    )
    has_rows = any(not r.get("is_template") for r in all_rows)

    return {
        "period_id": period["id"],
        "period_code": period["period_code"],
        "period_label": period["period_label"],
        "is_closed": bool(period.get("is_closed")),
        "half1_score": h1_score,
        "half1_persons": h1_persons,
        "half1_avg": h1_avg,
        "half2_score": h2_score,
        "half2_persons": h2_persons,
        "half2_avg": h2_avg,
        "total_score": round(h1_score + h2_score, 2),
        "total_persons": int(h1_persons + h2_persons),
        "overall_avg": overall_avg,
        "entries_count": len([r for r in all_rows if not r.get("is_template")]),
        "by_meal": by_meal,
        "has_data": bool(has_rows or has_content),
    }


def _fetch_food_feedback_payload(cur, target_period_id: Optional[int] = None, include_template: bool = False) -> Dict[str, Any]:
    _ensure_food_feedback_tables(cur)
    cur.execute(
        """
        SELECT id, period_code, period_label, start_date, end_date, COALESCE(is_closed, FALSE) AS is_closed
        FROM billing_periods
        WHERE module = 'food'
        ORDER BY start_date ASC, id ASC;
        """
    )
    periods = [
        {
            "id": r[0],
            "period_code": r[1],
            "period_label": r[2],
            "start_date": str(r[3]) if r[3] else None,
            "end_date": str(r[4]) if r[4] else None,
            "is_closed": bool(r[5]),
        }
        for r in cur.fetchall()
    ]
    p_ids = [p["id"] for p in periods]

    summaries_by_pid: Dict[int, Dict[str, Any]] = {}
    entries_by_pid_half: Dict[int, Dict[str, List[Dict[str, Any]]]] = {pid: {"1": [], "2": []} for pid in p_ids}

    if p_ids:
        cur.execute(
            """
            SELECT period_id, half1_title, half2_title, month_content, half1_content, half2_content, updated_by, updated_at
            FROM food_feedback_summaries
            WHERE period_id = ANY(%s);
            """,
            (p_ids,),
        )
        for r in cur.fetchall():
            summaries_by_pid[r[0]] = {
                "period_id": r[0],
                "half1_title": r[1] or "",
                "half2_title": r[2] or "",
                "month_content": r[3] or "",
                "half1_content": r[4] or "",
                "half2_content": r[5] or "",
                "updated_by": r[6] or "",
                "updated_at": r[7].isoformat() if hasattr(r[7], "isoformat") else str(r[7]),
            }

        cur.execute(
            """
            SELECT id, period_id, half_no, row_order, meal_type, score, persons_count, avg_score, content, updated_by, updated_at
            FROM food_feedback_entries
            WHERE period_id = ANY(%s)
            ORDER BY period_id ASC, half_no ASC, row_order ASC, id ASC;
            """,
            (p_ids,),
        )
        for r in cur.fetchall():
            h_key = "2" if int(r[2] or 1) == 2 else "1"
            entries_by_pid_half.setdefault(r[1], {"1": [], "2": []})[h_key].append(
                {
                    "id": r[0],
                    "period_id": r[1],
                    "half_no": int(h_key),
                    "row_order": int(r[3] or 1),
                    "meal_type": r[4] or "",
                    "score": float(r[5] or 0),
                    "persons_count": int(r[6] or 0),
                    "avg_score": float(r[7] or 0),
                    "content": r[8] or "",
                    "updated_by": r[9] or "",
                    "updated_at": r[10].isoformat() if hasattr(r[10], "isoformat") else str(r[10]),
                    "is_template": False,
                }
            )

    all_periods_data: Dict[str, Any] = {}
    trend: List[Dict[str, Any]] = []
    enriched_periods: List[Dict[str, Any]] = []

    prev_avg: Optional[float] = None
    for p in periods:
        pid = p["id"]
        def_titles = _default_feedback_titles_for_period(p)
        s_row = summaries_by_pid.get(
            pid,
            {
                "period_id": pid,
                "half1_title": def_titles["half1_title"],
                "half2_title": def_titles["half2_title"],
                "month_content": "",
                "half1_content": "",
                "half2_content": "",
                "updated_by": "",
                "updated_at": None,
            },
        )
        h_map = entries_by_pid_half.get(pid, {"1": [], "2": []})
        stats = _compute_food_feedback_stats(p, h_map["1"], h_map["2"], s_row)

        delta_vs_prev = None
        if stats["has_data"] and stats["overall_avg"] > 0:
            if prev_avg is not None:
                delta_vs_prev = round(stats["overall_avg"] - prev_avg, 3)
            prev_avg = stats["overall_avg"]

        all_periods_data[str(pid)] = {
            "summary": s_row,
            "entries_by_half": h_map,
            "stats": {**stats, "delta_vs_prev": delta_vs_prev},
        }
        enriched_periods.append({**p, **stats, "delta_vs_prev": delta_vs_prev})
        if stats["has_data"]:
            trend.append(
                {
                    **stats,
                    "delta_vs_prev": delta_vs_prev,
                    "half1_title": s_row["half1_title"],
                    "half2_title": s_row["half2_title"],
                    "month_content": s_row["month_content"],
                    "half1_content": s_row["half1_content"],
                    "half2_content": s_row["half2_content"],
                }
            )

    valid_pids = {p["id"] for p in periods}
    if target_period_id is not None and target_period_id in valid_pids:
        resolved_pid = target_period_id
    else:
        with_data = [p["id"] for p in enriched_periods if p["has_data"]]
        resolved_pid = with_data[-1] if with_data else (periods[-1]["id"] if periods else None)

    active_summary = {}
    active_entries = {"1": [], "2": []}
    active_stats = {}
    if resolved_pid is not None and str(resolved_pid) in all_periods_data:
        pdata = all_periods_data[str(resolved_pid)]
        active_summary = dict(pdata["summary"])
        active_entries = {"1": list(pdata["entries_by_half"]["1"]), "2": list(pdata["entries_by_half"]["2"])}
        active_stats = dict(pdata["stats"])
        if include_template and not active_entries["1"] and not active_entries["2"]:
            for half_num in (1, 2):
                active_entries[str(half_num)] = [
                    {
                        "id": None,
                        "period_id": resolved_pid,
                        "half_no": half_num,
                        "row_order": idx,
                        "meal_type": m,
                        "score": 0.0,
                        "persons_count": 0,
                        "avg_score": 0.0,
                        "content": "",
                        "updated_by": "",
                        "updated_at": None,
                        "is_template": True,
                    }
                    for idx, m in enumerate(DEFAULT_FOOD_FEEDBACK_MEALS, start=1)
                ]

    return {
        "status": "success",
        "period_id": resolved_pid,
        "periods": enriched_periods,
        "summary": active_summary,
        "entries_by_half": active_entries,
        "stats": active_stats,
        "trend": trend,
        "all_periods_data": all_periods_data,
        "has_data": bool(active_stats.get("has_data")),
    }


class FoodFeedbackRowIn(BaseModel):
    row_order: Optional[int] = None
    meal_type: str = ""
    score: float = 0.0
    persons_count: int = 0
    avg_score: float = 0.0
    content: str = ""


class FoodFeedbackSaveRequest(BaseModel):
    period_id: int
    half1_title: str = ""
    half2_title: str = ""
    month_content: str = ""
    half1_content: str = ""
    half2_content: str = ""
    entries_by_half: Dict[str, List[FoodFeedbackRowIn]] = {}
    updated_by: Optional[str] = ""


class FoodFeedbackActionRequest(BaseModel):
    period_id: int
    include_content: bool = False
    updated_by: Optional[str] = ""


@app.get("/api/food/feedback")
def get_food_feedback(period_id: Optional[int] = None, include_template: bool = False):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                payload = _fetch_food_feedback_payload(cur, target_period_id=period_id, include_template=include_template)
                conn.commit()
                return payload
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/food/feedback/save")
def save_food_feedback(req: FoodFeedbackSaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_food_feedback_tables(cur)
                cur.execute(
                    "SELECT period_label, COALESCE(is_closed, FALSE) FROM billing_periods WHERE id = %s AND module = 'food';",
                    (req.period_id,),
                )
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Food billing period not found")
                if pr[1]:
                    raise HTTPException(status_code=403, detail=f"{pr[0]} is locked. Unlock the month first to edit Food Feedback.")

                upd_by = (req.updated_by or "").strip()
                cur.execute(
                    """
                    INSERT INTO food_feedback_summaries (
                        period_id, half1_title, half2_title, month_content, half1_content, half2_content, updated_by, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (period_id) DO UPDATE SET
                        half1_title = EXCLUDED.half1_title,
                        half2_title = EXCLUDED.half2_title,
                        month_content = EXCLUDED.month_content,
                        half1_content = EXCLUDED.half1_content,
                        half2_content = EXCLUDED.half2_content,
                        updated_by = EXCLUDED.updated_by,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (
                        req.period_id,
                        (req.half1_title or "").strip(),
                        (req.half2_title or "").strip(),
                        (req.month_content or "").strip(),
                        (req.half1_content or "").strip(),
                        (req.half2_content or "").strip(),
                        upd_by,
                    ),
                )

                cur.execute("DELETE FROM food_feedback_entries WHERE period_id = %s;", (req.period_id,))
                for h_key in ("1", "2"):
                    rows = req.entries_by_half.get(h_key) or []
                    for idx, r in enumerate(rows, start=1):
                        meal = (r.meal_type or "").strip()
                        if not meal:
                            continue
                        cur.execute(
                            """
                            INSERT INTO food_feedback_entries (
                                period_id, half_no, row_order, meal_type, score, persons_count, avg_score, content, updated_by, updated_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                            """,
                            (
                                req.period_id,
                                int(h_key),
                                int(r.row_order or idx),
                                meal,
                                float(r.score or 0.0),
                                int(r.persons_count or 0),
                                float(r.avg_score or 0.0),
                                (r.content or "").strip(),
                                upd_by,
                            ),
                        )

                conn.commit()
                payload = _fetch_food_feedback_payload(cur, target_period_id=req.period_id, include_template=False)
                return {**payload, "message": f"Saved Food Feedback & Content for {pr[0]} successfully."}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/food/feedback/copy-last-month")
def copy_food_feedback_last_month(req: FoodFeedbackActionRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_food_feedback_tables(cur)
                cur.execute(
                    "SELECT period_label, start_date, COALESCE(is_closed, FALSE) FROM billing_periods WHERE id = %s AND module = 'food';",
                    (req.period_id,),
                )
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Food billing period not found")
                p_label, p_start, is_closed = pr[0], pr[1], pr[2]
                if is_closed:
                    raise HTTPException(status_code=403, detail=f"{p_label} is locked. Unlock the month first.")

                cur.execute(
                    """
                    SELECT bp.id, bp.period_label, bp.end_date
                    FROM billing_periods bp
                    WHERE bp.module = 'food'
                      AND bp.id <> %s
                      AND (bp.start_date < %s OR (bp.start_date = %s AND bp.id < %s))
                      AND EXISTS (SELECT 1 FROM food_feedback_entries f WHERE f.period_id = bp.id)
                    ORDER BY bp.start_date DESC, bp.id DESC
                    LIMIT 1;
                    """,
                    (req.period_id, p_start, p_start, req.period_id),
                )
                prev = cur.fetchone()
                if not prev:
                    raise HTTPException(status_code=404, detail="No previous Food Feedback month found to copy from.")

                prev_id, prev_label = prev[0], prev[1]
                upd_by = (req.updated_by or "copied_last_month").strip()

                cur.execute("SELECT end_date FROM billing_periods WHERE id = %s;", (req.period_id,))
                end_row = cur.fetchone()
                def_titles = _default_feedback_titles_for_period({"period_label": p_label, "end_date": str(end_row[0]) if end_row and end_row[0] else ""})

                prev_month_content = ""
                prev_h1_content = ""
                prev_h2_content = ""
                if req.include_content:
                    cur.execute(
                        "SELECT month_content, half1_content, half2_content FROM food_feedback_summaries WHERE period_id = %s;",
                        (prev_id,),
                    )
                    sr = cur.fetchone()
                    if sr:
                        prev_month_content, prev_h1_content, prev_h2_content = sr[0] or "", sr[1] or "", sr[2] or ""

                cur.execute(
                    """
                    INSERT INTO food_feedback_summaries (
                        period_id, half1_title, half2_title, month_content, half1_content, half2_content, updated_by, updated_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                    ON CONFLICT (period_id) DO UPDATE SET
                        half1_title = EXCLUDED.half1_title,
                        half2_title = EXCLUDED.half2_title,
                        month_content = EXCLUDED.month_content,
                        half1_content = EXCLUDED.half1_content,
                        half2_content = EXCLUDED.half2_content,
                        updated_by = EXCLUDED.updated_by,
                        updated_at = CURRENT_TIMESTAMP;
                    """,
                    (req.period_id, def_titles["half1_title"], def_titles["half2_title"], prev_month_content, prev_h1_content, prev_h2_content, upd_by),
                )

                cur.execute("DELETE FROM food_feedback_entries WHERE period_id = %s;", (req.period_id,))
                cur.execute(
                    """
                    INSERT INTO food_feedback_entries (
                        period_id, half_no, row_order, meal_type, score, persons_count, avg_score, content, updated_by, updated_at
                    )
                    SELECT %s, half_no, row_order, meal_type, score, persons_count, avg_score,
                           CASE WHEN %s THEN content ELSE '' END, %s, CURRENT_TIMESTAMP
                    FROM food_feedback_entries
                    WHERE period_id = %s
                    ORDER BY half_no ASC, row_order ASC, id ASC;
                    """,
                    (req.period_id, bool(req.include_content), upd_by, prev_id),
                )
                conn.commit()
                payload = _fetch_food_feedback_payload(cur, target_period_id=req.period_id, include_template=False)
                return {**payload, "message": f"Copied Food Feedback from {prev_label} into {p_label}."}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# ==============================================================================
# CCTV DAILY CHECKLISTS (NVR, WARDEN BIOMETRIC, ZKTECO/HIKVISION BIOMETRIC)
# ==============================================================================

CCTV_CHECKLIST_TYPES = ("nvr", "warden", "zkteco")


def _normalize_checklist_type(val: Optional[str]) -> str:
    c = str(val or "").strip().lower()
    if c not in CCTV_CHECKLIST_TYPES:
        raise HTTPException(status_code=400, detail=f"Invalid checklist_type '{val}'. Expected one of {CCTV_CHECKLIST_TYPES}.")
    return c


def _ensure_cctv_checklist_tables(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS cctv_checklist_devices (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            checklist_type VARCHAR(20) NOT NULL,
            row_order INT NOT NULL DEFAULT 1,
            sno VARCHAR(20) NOT NULL DEFAULT '',
            device_name VARCHAR(200) NOT NULL,
            ip_address VARCHAR(120) NOT NULL DEFAULT '',
            channel_count INT NOT NULL DEFAULT 0,
            direction VARCHAR(60) NOT NULL DEFAULT '',
            brand VARCHAR(80) NOT NULL DEFAULT '',
            is_active BOOLEAN NOT NULL DEFAULT TRUE,
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_chk_dev_period_type
            ON cctv_checklist_devices(period_id, checklist_type, row_order, id);

        CREATE TABLE IF NOT EXISTS cctv_checklist_daily_status (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            checklist_type VARCHAR(20) NOT NULL,
            device_id INTEGER NOT NULL REFERENCES cctv_checklist_devices(id) ON DELETE CASCADE,
            entry_date DATE NOT NULL,
            status VARCHAR(20) NOT NULL DEFAULT 'ONLINE',
            remark TEXT NOT NULL DEFAULT '',
            updated_by VARCHAR(120) NOT NULL DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (device_id, entry_date)
        );
        CREATE INDEX IF NOT EXISTS idx_cctv_chk_status_period_type_date
            ON cctv_checklist_daily_status(period_id, checklist_type, entry_date);

        CREATE TABLE IF NOT EXISTS cctv_checklist_holidays (
            id SERIAL PRIMARY KEY,
            period_id INTEGER NOT NULL REFERENCES billing_periods(id) ON DELETE CASCADE,
            checklist_type VARCHAR(20) NOT NULL,
            holiday_date DATE NOT NULL,
            label VARCHAR(120) NOT NULL DEFAULT 'HOLIDAY',
            UNIQUE (period_id, checklist_type, holiday_date)
        );
        """
    )


def _seed_cctv_checklist_devices(cur, target_pid: int, checklist_type: str):
    _ensure_cctv_checklist_tables(cur)
    cur.execute(
        "SELECT COUNT(*) FROM cctv_checklist_devices WHERE period_id = %s AND checklist_type = %s;",
        (target_pid, checklist_type),
    )
    if cur.fetchone()[0] > 0:
        return

    cur.execute(
        """
        SELECT cd.period_id
        FROM cctv_checklist_devices cd
        JOIN billing_periods bp ON bp.id = cd.period_id
        WHERE cd.checklist_type = %s AND cd.period_id <> %s
        ORDER BY bp.start_date DESC, cd.period_id DESC
        LIMIT 1;
        """,
        (checklist_type, target_pid),
    )
    src = cur.fetchone()
    if src:
        cur.execute(
            """
            INSERT INTO cctv_checklist_devices (
                period_id, checklist_type, row_order, sno, device_name,
                ip_address, channel_count, direction, brand, is_active
            )
            SELECT %s, checklist_type, row_order, sno, device_name,
                   ip_address, channel_count, direction, brand, is_active
            FROM cctv_checklist_devices
            WHERE period_id = %s AND checklist_type = %s
            ORDER BY row_order ASC, id ASC;
            """,
            (target_pid, src[0], checklist_type),
        )


def _fetch_cctv_checklist_payload(cur, target_pid: int, checklist_type: str):
    from datetime import timedelta

    _seed_cctv_checklist_devices(cur, target_pid, checklist_type)
    cur.execute(
        "SELECT id, period_code, period_label, start_date, end_date, is_closed FROM billing_periods WHERE id = %s;",
        (target_pid,),
    )
    p_row = cur.fetchone()
    if not p_row:
        raise HTTPException(status_code=404, detail="Billing period not found")

    cur.execute(
        """
        SELECT id, row_order, sno, device_name, ip_address, channel_count, direction, brand, is_active
        FROM cctv_checklist_devices
        WHERE period_id = %s AND checklist_type = %s
        ORDER BY row_order ASC, id ASC;
        """,
        (target_pid, checklist_type),
    )
    devices = [
        {
            "id": r[0],
            "row_order": int(r[1] or idx),
            "sno": r[2] or str(idx),
            "device_name": r[3] or "",
            "ip_address": r[4] or "",
            "channel_count": int(r[5] or 0),
            "direction": r[6] or "",
            "brand": r[7] or "",
            "is_active": bool(r[8]),
        }
        for idx, r in enumerate(cur.fetchall(), start=1)
    ]

    cur.execute(
        """
        SELECT id, holiday_date, label
        FROM cctv_checklist_holidays
        WHERE period_id = %s AND checklist_type = %s
        ORDER BY holiday_date ASC;
        """,
        (target_pid, checklist_type),
    )
    holidays = [{"id": r[0], "holiday_date": r[1].isoformat(), "label": r[2]} for r in cur.fetchall()]
    hol_map = {h["holiday_date"]: h["label"] for h in holidays}

    cur.execute(
        """
        SELECT device_id, entry_date, status, remark
        FROM cctv_checklist_daily_status
        WHERE period_id = %s AND checklist_type = %s
        ORDER BY entry_date ASC, device_id ASC;
        """,
        (target_pid, checklist_type),
    )
    status_map = {}
    recorded_dates_set = set()
    for r in cur.fetchall():
        d_iso = r[1].isoformat()
        recorded_dates_set.add(d_iso)
        status_map.setdefault(d_iso, {})[str(r[0])] = {
            "status": (r[2] or "ONLINE").upper(),
            "remark": r[3] or "",
        }

    start_date, end_date = p_row[3], p_row[4]
    days = []
    if start_date and end_date:
        curr = start_date
        while curr <= end_date:
            d_iso = curr.isoformat()
            is_sunday = curr.weekday() == 6
            raw_hol = hol_map.get(d_iso)
            if raw_hol and str(raw_hol).strip().upper() == "WORKING":
                hol_label = None
            else:
                hol_label = raw_hol or ("SUNDAY" if is_sunday else None)

            if hol_label:
                days.append({
                    "date": d_iso,
                    "day_num": curr.day,
                    "weekday": curr.strftime("%a"),
                    "is_holiday": True,
                    "holiday_label": hol_label,
                    "has_entries": False,
                    "online_count": 0,
                    "offline_count": 0,
                    "na_count": 0,
                    "pending_count": 0,
                    "statuses": {},
                })
            else:
                day_entries = status_map.get(d_iso, {})
                has_entries = len(day_entries) > 0
                on_cnt = 0
                off_cnt = 0
                na_cnt = 0
                pend_cnt = 0
                statuses_out = {}
                for dev in devices:
                    did = str(dev["id"])
                    entry = day_entries.get(did)
                    if not entry:
                        pend_cnt += 1
                        statuses_out[did] = {"status": "PENDING", "remark": ""}
                    else:
                        st = entry["status"]
                        if st == "OFFLINE":
                            off_cnt += 1
                        elif st == "NA":
                            na_cnt += 1
                        else:
                            on_cnt += 1
                        statuses_out[did] = entry

                days.append({
                    "date": d_iso,
                    "day_num": curr.day,
                    "weekday": curr.strftime("%a"),
                    "is_holiday": False,
                    "holiday_label": None,
                    "has_entries": has_entries,
                    "online_count": on_cnt,
                    "offline_count": off_cnt,
                    "na_count": na_cnt,
                    "pending_count": pend_cnt,
                    "statuses": statuses_out,
                })
            curr += timedelta(days=1)

    working_days = [d for d in days if not d["is_holiday"]]
    recorded_working = [d for d in working_days if d["has_entries"]]
    latest_rec = recorded_working[-1] if recorded_working else None
    sum_on = sum(d["online_count"] for d in recorded_working)
    sum_off = sum(d["offline_count"] for d in recorded_working)
    denom = sum_on + sum_off
    avg_uptime = round((sum_on / denom) * 100.0, 1) if denom > 0 else 0.0

    offline_remarks = []
    dev_lookup = {str(d["id"]): d for d in devices}
    for d in days:
        if d["is_holiday"]:
            continue
        for did, info in d["statuses"].items():
            if info["status"] == "OFFLINE" or info.get("remark"):
                dv = dev_lookup.get(did, {})
                offline_remarks.append({
                    "date": d["date"],
                    "device_id": int(did),
                    "sno": dv.get("sno", ""),
                    "device_name": dv.get("device_name", ""),
                    "ip_address": dv.get("ip_address", ""),
                    "direction": dv.get("direction", ""),
                    "brand": dv.get("brand", ""),
                    "status": info["status"],
                    "remark": info.get("remark", ""),
                })

    return {
        "checklist_type": checklist_type,
        "period": {
            "id": p_row[0],
            "period_code": p_row[1],
            "period_label": p_row[2],
            "start_date": start_date.isoformat() if start_date else None,
            "end_date": end_date.isoformat() if end_date else None,
            "is_closed": bool(p_row[5]),
        },
        "devices": devices,
        "holidays": holidays,
        "days": days,
        "offline_remarks": offline_remarks,
        "summary": {
            "total_devices": len(devices),
            "working_days": len(working_days),
            "recorded_days": len(recorded_working),
            "latest_date": latest_rec["date"] if latest_rec else None,
            "latest_online": latest_rec["online_count"] if latest_rec else 0,
            "latest_offline": latest_rec["offline_count"] if latest_rec else 0,
            "latest_na": latest_rec["na_count"] if latest_rec else 0,
            "avg_uptime_pct": avg_uptime,
        },
    }


class CctvChecklistDayItemIn(BaseModel):
    device_id: int
    status: str = "ONLINE"
    remark: str = ""


class CctvChecklistDaySaveRequest(BaseModel):
    period_id: int
    checklist_type: str
    entry_date: str
    is_holiday: bool = False
    holiday_label: str = "HOLIDAY"
    clear_day: bool = False
    entries: List[CctvChecklistDayItemIn] = []
    updated_by: Optional[str] = ""


class CctvChecklistQuickToggleRequest(BaseModel):
    period_id: int
    checklist_type: str
    device_id: int
    entry_date: str
    status: str = "ONLINE"
    remark: str = ""
    updated_by: Optional[str] = ""


class CctvChecklistDeviceIn(BaseModel):
    id: Optional[int] = None
    sno: str = ""
    device_name: str
    ip_address: str = ""
    channel_count: int = 0
    direction: str = ""
    brand: str = ""


class CctvChecklistDevicesSaveRequest(BaseModel):
    period_id: int
    checklist_type: str
    devices: List[CctvChecklistDeviceIn] = []


@app.get("/api/cctv/checklist")
def get_cctv_checklist(period_id: Optional[int] = None, checklist_type: str = "nvr"):
    ctype = _normalize_checklist_type(checklist_type)
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_checklist_tables(cur)
                cur.execute(
                    """
                    SELECT id, period_code, period_label, start_date, end_date, is_closed
                    FROM billing_periods
                    WHERE module = 'cctv'
                    ORDER BY start_date ASC, id ASC;
                    """
                )
                periods = [
                    {
                        "id": r[0],
                        "period_code": r[1],
                        "period_label": r[2],
                        "start_date": str(r[3]) if r[3] else None,
                        "end_date": str(r[4]) if r[4] else None,
                        "is_closed": bool(r[5]),
                    }
                    for r in cur.fetchall()
                ]
                target_pid = periods[-1]["id"] if (period_id is None and periods) else period_id
                if target_pid is None:
                    return {
                        "status": "ok",
                        "checklist_type": ctype,
                        "periods": [],
                        "devices": [],
                        "holidays": [],
                        "days": [],
                        "offline_remarks": [],
                        "summary": {"total_devices": 0, "working_days": 0, "recorded_days": 0, "latest_online": 0, "latest_offline": 0, "avg_uptime_pct": 0.0},
                    }
                payload = _fetch_cctv_checklist_payload(cur, target_pid, ctype)
                conn.commit()
                return {"status": "ok", "periods": periods, **payload}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/cctv/checklists/summary")
def get_all_cctv_checklists_summary(period_id: Optional[int] = None):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_checklist_tables(cur)
                cur.execute(
                    """
                    SELECT id, period_code, period_label, start_date, end_date, is_closed
                    FROM billing_periods
                    WHERE module = 'cctv'
                    ORDER BY start_date ASC, id ASC;
                    """
                )
                p_rows = cur.fetchall()
                if not p_rows:
                    return {"status": "ok", "period": None, "checklists": {}}

                target_pid = p_rows[-1][0] if period_id is None else period_id
                checklists = {}
                for ctype in CCTV_CHECKLIST_TYPES:
                    pl = _fetch_cctv_checklist_payload(cur, target_pid, ctype)
                    checklists[ctype] = {
                        "checklist_type": ctype,
                        "summary": pl["summary"],
                        "offline_remarks": pl["offline_remarks"],
                        "devices": pl["devices"],
                        "days": pl["days"],
                    }
                conn.commit()
                sel_p = next((r for r in p_rows if r[0] == target_pid), p_rows[-1])
                return {
                    "status": "ok",
                    "period": {
                        "id": sel_p[0],
                        "period_code": sel_p[1],
                        "period_label": sel_p[2],
                        "start_date": str(sel_p[3]) if sel_p[3] else None,
                        "end_date": str(sel_p[4]) if sel_p[4] else None,
                        "is_closed": bool(sel_p[5]),
                    },
                    "checklists": checklists,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cctv/checklist/daily-entry/save")
def save_cctv_checklist_daily_entry(req: CctvChecklistDaySaveRequest):
    from datetime import date as dt_date

    ctype = _normalize_checklist_type(req.checklist_type)
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_checklist_tables(cur)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s;", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                target_date = dt_date.fromisoformat(req.entry_date.strip()[:10])
                is_sunday = target_date.weekday() == 6

                cur.execute(
                    "DELETE FROM cctv_checklist_holidays WHERE period_id = %s AND checklist_type = %s AND holiday_date = %s;",
                    (req.period_id, ctype, target_date),
                )
                if req.is_holiday:
                    hol_label = (req.holiday_label or ("SUNDAY" if is_sunday else "HOLIDAY")).strip().upper()
                    cur.execute(
                        """
                        INSERT INTO cctv_checklist_holidays (period_id, checklist_type, holiday_date, label)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (period_id, checklist_type, holiday_date) DO UPDATE SET label = EXCLUDED.label;
                        """,
                        (req.period_id, ctype, target_date, hol_label),
                    )
                elif is_sunday:
                    cur.execute(
                        """
                        INSERT INTO cctv_checklist_holidays (period_id, checklist_type, holiday_date, label)
                        VALUES (%s, %s, %s, 'WORKING')
                        ON CONFLICT (period_id, checklist_type, holiday_date) DO UPDATE SET label = 'WORKING';
                        """,
                        (req.period_id, ctype, target_date),
                    )

                cur.execute(
                    "DELETE FROM cctv_checklist_daily_status WHERE period_id = %s AND checklist_type = %s AND entry_date = %s;",
                    (req.period_id, ctype, target_date),
                )

                if not req.is_holiday and not req.clear_day:
                    upd_by = (req.updated_by or "").strip()
                    for item in req.entries:
                        st = str(item.status or "ONLINE").strip().upper()
                        if st not in ("ONLINE", "OFFLINE", "NA"):
                            st = "ONLINE"
                        cur.execute(
                            """
                            INSERT INTO cctv_checklist_daily_status (
                                period_id, checklist_type, device_id, entry_date, status, remark, updated_by, updated_at
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                            ON CONFLICT (device_id, entry_date) DO UPDATE SET
                                status = EXCLUDED.status,
                                remark = EXCLUDED.remark,
                                updated_by = EXCLUDED.updated_by,
                                updated_at = CURRENT_TIMESTAMP;
                            """,
                            (req.period_id, ctype, int(item.device_id), target_date, st, (item.remark or "").strip(), upd_by),
                        )

                conn.commit()
                payload = _fetch_cctv_checklist_payload(cur, req.period_id, ctype)
                return {
                    "status": "ok",
                    "message": f"Saved {ctype.upper()} checklist for {target_date.isoformat()}",
                    **payload,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cctv/checklist/quick-toggle")
def quick_toggle_cctv_checklist_cell(req: CctvChecklistQuickToggleRequest):
    from datetime import date as dt_date

    ctype = _normalize_checklist_type(req.checklist_type)
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_checklist_tables(cur)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s;", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                target_date = dt_date.fromisoformat(req.entry_date.strip()[:10])
                st = str(req.status or "ONLINE").strip().upper()
                if st not in ("ONLINE", "OFFLINE", "NA", "PENDING"):
                    st = "ONLINE"

                if st == "PENDING":
                    cur.execute(
                        "DELETE FROM cctv_checklist_daily_status WHERE device_id = %s AND entry_date = %s;",
                        (int(req.device_id), target_date),
                    )
                else:
                    cur.execute(
                        """
                        INSERT INTO cctv_checklist_daily_status (
                            period_id, checklist_type, device_id, entry_date, status, remark, updated_by, updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
                        ON CONFLICT (device_id, entry_date) DO UPDATE SET
                            status = EXCLUDED.status,
                            remark = EXCLUDED.remark,
                            updated_by = EXCLUDED.updated_by,
                            updated_at = CURRENT_TIMESTAMP;
                        """,
                        (req.period_id, ctype, int(req.device_id), target_date, st, (req.remark or "").strip(), (req.updated_by or "").strip()),
                    )
                conn.commit()
                payload = _fetch_cctv_checklist_payload(cur, req.period_id, ctype)
                return {"status": "ok", **payload}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/cctv/checklist/devices/save")
def save_cctv_checklist_devices(req: CctvChecklistDevicesSaveRequest):
    ctype = _normalize_checklist_type(req.checklist_type)
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_cctv_checklist_tables(cur)
                cur.execute("SELECT is_closed FROM billing_periods WHERE id = %s;", (req.period_id,))
                pr = cur.fetchone()
                if not pr:
                    raise HTTPException(status_code=404, detail="Billing period not found")
                if pr[0]:
                    raise HTTPException(status_code=403, detail="This billing period is locked.")

                cur.execute(
                    "SELECT id FROM cctv_checklist_devices WHERE period_id = %s AND checklist_type = %s;",
                    (req.period_id, ctype),
                )
                existing_ids = {r[0] for r in cur.fetchall()}
                kept_ids = set()

                for idx, dev in enumerate(req.devices, start=1):
                    name = (dev.device_name or "").strip()
                    if not name:
                        continue
                    sno_val = (dev.sno or "").strip() or str(idx)
                    ip_val = (dev.ip_address or "").strip()
                    ch_val = max(0, int(dev.channel_count or 0))
                    dir_val = (dev.direction or "").strip()
                    brand_val = (dev.brand or "").strip()

                    if dev.id and dev.id in existing_ids:
                        kept_ids.add(dev.id)
                        cur.execute(
                            """
                            UPDATE cctv_checklist_devices
                            SET row_order = %s, sno = %s, device_name = %s, ip_address = %s,
                                channel_count = %s, direction = %s, brand = %s, updated_at = CURRENT_TIMESTAMP
                            WHERE id = %s AND period_id = %s AND checklist_type = %s;
                            """,
                            (idx, sno_val, name, ip_val, ch_val, dir_val, brand_val, dev.id, req.period_id, ctype),
                        )
                    else:
                        cur.execute(
                            """
                            INSERT INTO cctv_checklist_devices (
                                period_id, checklist_type, row_order, sno, device_name,
                                ip_address, channel_count, direction, brand, is_active
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE);
                            """,
                            (req.period_id, ctype, idx, sno_val, name, ip_val, ch_val, dir_val, brand_val),
                        )

                to_delete = list(existing_ids - kept_ids)
                if to_delete:
                    cur.execute(
                        "DELETE FROM cctv_checklist_devices WHERE period_id = %s AND checklist_type = %s AND id = ANY(%s);",
                        (req.period_id, ctype, to_delete),
                    )

                conn.commit()
                payload = _fetch_cctv_checklist_payload(cur, req.period_id, ctype)
                return {
                    "status": "ok",
                    "message": f"Saved {ctype.upper()} device master list ({len(payload['devices'])} devices)",
                    **payload,
                }
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# =============================================================================
# FOOD OBSERVATIONS & RCA REPORT (QHSE TREND TRACKERS)
# =============================================================================
DEFAULT_FOOD_OBSERVATIONS = [
    (1, "Mar'26", 29, 29, ""),
    (2, "Apr'26", 97, 96, "Animal entering food court - Kings, Westend"),
    (3, "May'26", 100, 100, ""),
    (4, "Jun'26", 62, 62, ""),
    (5, "Jul'26", 46, 46, ""),
    (6, "Aug'26", 31, 31, ""),
    (7, "Sep'26", 37, 37, ""),
    (8, "Oct'26", 37, 37, ""),
    (9, "Nov'26", 24, 24, ""),
]

DEFAULT_FOOD_RCA_REPORTS = [
    (1, "Jul'26", 1, "Chicken Curry"),
    (2, "Aug'26", 0, ""),
    (3, "Sep'26", 2, "25.09.2026 divas; Potato black part (26.09.2026)"),
    (4, "Oct'26", 3, "Tomato Rice (10.10.2026); Foreign Object - centipede (26.10.2026); 31.10.2026"),
    (5, "Nov'26", 0, ""),
    (6, "Dec'26", 0, ""),
]


def _ensure_food_observations_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS food_observations (
            id SERIAL PRIMARY KEY,
            month_order INT NOT NULL DEFAULT 0,
            period_label VARCHAR(40) NOT NULL UNIQUE,
            total_complaints INT NOT NULL DEFAULT 0,
            finished INT NOT NULL DEFAULT 0,
            notes TEXT DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    cur.execute("SELECT COUNT(*) FROM food_observations;")
    if cur.fetchone()[0] == 0:
        for order_i, label, total_c, fin_c, note in DEFAULT_FOOD_OBSERVATIONS:
            cur.execute(
                """
                INSERT INTO food_observations (month_order, period_label, total_complaints, finished, notes, updated_by)
                VALUES (%s, %s, %s, %s, %s, 'excel_seed')
                ON CONFLICT (period_label) DO NOTHING;
                """,
                (order_i, label, total_c, fin_c, note),
            )


def _ensure_food_rca_table(cur):
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS food_rca_reports (
            id SERIAL PRIMARY KEY,
            month_order INT NOT NULL DEFAULT 0,
            period_label VARCHAR(40) NOT NULL UNIQUE,
            food_complaints INT NOT NULL DEFAULT 0,
            notes TEXT DEFAULT '',
            updated_by VARCHAR(100) DEFAULT '',
            updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """
    )
    cur.execute("SELECT COUNT(*) FROM food_rca_reports;")
    if cur.fetchone()[0] == 0:
        for order_i, label, count_c, note in DEFAULT_FOOD_RCA_REPORTS:
            cur.execute(
                """
                INSERT INTO food_rca_reports (month_order, period_label, food_complaints, notes, updated_by)
                VALUES (%s, %s, %s, %s, 'excel_seed')
                ON CONFLICT (period_label) DO NOTHING;
                """,
                (order_i, label, count_c, note),
            )


def _fetch_food_observations(cur):
    _ensure_food_observations_table(cur)
    cur.execute(
        """
        SELECT id, month_order, period_label, total_complaints, finished, notes, updated_by, updated_at
        FROM food_observations
        ORDER BY month_order ASC, id ASC;
        """
    )
    rows = []
    tot_all = 0
    fin_all = 0
    for r in cur.fetchall():
        tc = int(r[3] or 0)
        fc = int(r[4] or 0)
        tot_all += tc
        fin_all += fc
        rows.append({
            "id": r[0],
            "month_order": int(r[1] or 0),
            "period_label": r[2],
            "total_complaints": tc,
            "finished": fc,
            "open": max(0, tc - fc),
            "closure_rate": round((fc / tc) * 100, 1) if tc > 0 else 100.0,
            "notes": r[5] or "",
            "updated_by": r[6] or "",
            "updated_at": r[7].isoformat() if r[7] else None,
        })
    return {
        "status": "success",
        "rows": rows,
        "totals": {
            "total_complaints": tot_all,
            "finished": fin_all,
            "open": max(0, tot_all - fin_all),
            "closure_rate": round((fin_all / tot_all) * 100, 1) if tot_all > 0 else 100.0,
        },
    }


def _fetch_food_rca(cur):
    _ensure_food_rca_table(cur)
    cur.execute(
        """
        SELECT id, month_order, period_label, food_complaints, notes, updated_by, updated_at
        FROM food_rca_reports
        ORDER BY month_order ASC, id ASC;
        """
    )
    rows = []
    tot_all = 0
    peak_month = ""
    peak_count = 0
    for r in cur.fetchall():
        fc = int(r[3] or 0)
        tot_all += fc
        if fc >= peak_count and fc > 0:
            peak_count = fc
            peak_month = r[2]
        rows.append({
            "id": r[0],
            "month_order": int(r[1] or 0),
            "period_label": r[2],
            "food_complaints": fc,
            "notes": r[4] or "",
            "updated_by": r[5] or "",
            "updated_at": r[6].isoformat() if r[6] else None,
        })
    return {
        "status": "success",
        "rows": rows,
        "totals": {
            "total_complaints": tot_all,
            "peak_month": peak_month,
            "peak_count": peak_count,
            "months_count": len(rows),
        },
    }


class FoodObservationRow(BaseModel):
    period_label: str
    total_complaints: int = 0
    finished: int = 0
    notes: Optional[str] = ""


class FoodObservationSaveRequest(BaseModel):
    rows: List[FoodObservationRow]
    updated_by: Optional[str] = ""


class FoodRcaRow(BaseModel):
    period_label: str
    food_complaints: int = 0
    notes: Optional[str] = ""


class FoodRcaSaveRequest(BaseModel):
    rows: List[FoodRcaRow]
    updated_by: Optional[str] = ""


@app.get("/api/food/observations")
def get_food_observations():
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                payload = _fetch_food_observations(cur)
                conn.commit()
                return payload
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/food/observations/save")
def save_food_observations(req: FoodObservationSaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_food_observations_table(cur)
                upd_by = (req.updated_by or "").strip()
                cur.execute("DELETE FROM food_observations;")
                seen = set()
                order_i = 1
                for r in req.rows:
                    label = (r.period_label or "").strip()
                    if not label or label.lower() in seen:
                        continue
                    seen.add(label.lower())
                    tc = max(0, int(r.total_complaints or 0))
                    fc = max(0, int(r.finished or 0))
                    cur.execute(
                        """
                        INSERT INTO food_observations (month_order, period_label, total_complaints, finished, notes, updated_by, updated_at)
                        VALUES (%s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (order_i, label, tc, fc, (r.notes or "").strip(), upd_by),
                    )
                    order_i += 1
                conn.commit()
                payload = _fetch_food_observations(cur)
                return {**payload, "message": f"Saved {len(payload['rows'])} Observation month(s) successfully."}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/food/rca-reports")
def get_food_rca_reports():
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                payload = _fetch_food_rca(cur)
                conn.commit()
                return payload
        finally:
            db.release_db_connection(conn)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/food/rca-reports/save")
def save_food_rca_reports(req: FoodRcaSaveRequest):
    try:
        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                _ensure_food_rca_table(cur)
                upd_by = (req.updated_by or "").strip()
                cur.execute("DELETE FROM food_rca_reports;")
                seen = set()
                order_i = 1
                for r in req.rows:
                    label = (r.period_label or "").strip()
                    if not label or label.lower() in seen:
                        continue
                    seen.add(label.lower())
                    fc = max(0, int(r.food_complaints or 0))
                    cur.execute(
                        """
                        INSERT INTO food_rca_reports (month_order, period_label, food_complaints, notes, updated_by, updated_at)
                        VALUES (%s, %s, %s, %s, %s, CURRENT_TIMESTAMP);
                        """,
                        (order_i, label, fc, (r.notes or "").strip(), upd_by),
                    )
                    order_i += 1
                conn.commit()
                payload = _fetch_food_rca(cur)
                return {**payload, "message": f"Saved {len(payload['rows'])} RCA Report month(s) successfully."}
        finally:
            db.release_db_connection(conn)
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


# -----------------------------------------------------------------------------
# TRANSPORT STUDENT FEEDBACK (PUBLIC FORM + PROTECTED RESPONSES DASHBOARD)
# -----------------------------------------------------------------------------
_TFB_TABLE_READY = False
TFB_FLEETS = ["University", "RPS", "KPM"]
TFB_SUBMISSION_TYPES = ["New Feedback", "Repeated"]
TFB_TYPES = ["Appreciation", "Suggestion", "Complaint", "Safety Concern"]
TFB_STATUSES = ["New", "Reviewed", "Completed", "Resolved"]
TFB_SHIFTS = ["Morning", "Evening", "Both"]
TFB_YN_OPTIONS = ["Yes", "Sometimes", "No"]
TFB_YN_NA_OPTIONS = ["Yes", "Sometimes", "No", "No Changes"]
TFB_QUESTIONS = [
    ("q_on_time", "Does the bus arrive and leave on time every day?", TFB_YN_OPTIONS),
    ("q_safe_driving", "Do you feel safe during travel with proper driving and discipline maintained?", TFB_YN_OPTIONS),
    ("q_polite_staff", "Are the driver and attender polite and professional in their behaviour?", TFB_YN_OPTIONS),
    ("q_sufficient_seats", "Do you get sufficient seating space available for all passengers every day?", TFB_YN_OPTIONS),
    ("q_changes_communicated", "If any route or schedule changes communicated clearly and in advance?", TFB_YN_NA_OPTIONS),
]
TFB_ISSUE_TAGS = [
    "Late Arrival",
    "Overcrowding",
    "AC / Cooling",
    "Cleanliness",
    "Rash Driving",
    "Stop Missed",
    "Breakdowns",
    "Staff Behavior",
    "Route Timing",
    "Other",
]


def _ensure_transport_feedback_table():
    global _TFB_TABLE_READY
    if _TFB_TABLE_READY:
        return
    db.execute_commit(
        """
        CREATE TABLE IF NOT EXISTS transport_feedback_responses (
            id SERIAL PRIMARY KEY,
            ticket_ref VARCHAR(24) NOT NULL DEFAULT '',
            fleet VARCHAR(40) NOT NULL DEFAULT 'University',
            vehicle_no VARCHAR(80) NOT NULL DEFAULT '',
            route VARCHAR(255) NOT NULL DEFAULT '',
            boarding_point VARCHAR(160) NOT NULL DEFAULT '',
            travel_shift VARCHAR(24) NOT NULL DEFAULT 'Both',
            travel_date DATE DEFAULT NULL,
            student_name VARCHAR(120) NOT NULL DEFAULT '',
            roll_no VARCHAR(80) NOT NULL DEFAULT '',
            email VARCHAR(160) NOT NULL DEFAULT '',
            department_class VARCHAR(120) NOT NULL DEFAULT '',
            contact_info VARCHAR(160) NOT NULL DEFAULT '',
            is_anonymous BOOLEAN NOT NULL DEFAULT FALSE,
            submission_type VARCHAR(24) NOT NULL DEFAULT 'New Feedback',
            feedback_type VARCHAR(40) NOT NULL DEFAULT 'Suggestion',
            issue_tags JSONB NOT NULL DEFAULT '[]'::jsonb,
            q_on_time VARCHAR(24) NOT NULL DEFAULT '',
            q_safe_driving VARCHAR(24) NOT NULL DEFAULT '',
            q_polite_staff VARCHAR(24) NOT NULL DEFAULT '',
            q_sufficient_seats VARCHAR(24) NOT NULL DEFAULT '',
            q_changes_communicated VARCHAR(24) NOT NULL DEFAULT '',
            rating_overall SMALLINT NOT NULL CHECK (rating_overall BETWEEN 1 AND 5),
            rating_punctuality SMALLINT DEFAULT NULL CHECK (rating_punctuality IS NULL OR rating_punctuality BETWEEN 1 AND 5),
            rating_safety SMALLINT DEFAULT NULL CHECK (rating_safety IS NULL OR rating_safety BETWEEN 1 AND 5),
            rating_cleanliness SMALLINT DEFAULT NULL CHECK (rating_cleanliness IS NULL OR rating_cleanliness BETWEEN 1 AND 5),
            rating_comfort SMALLINT DEFAULT NULL CHECK (rating_comfort IS NULL OR rating_comfort BETWEEN 1 AND 5),
            rating_route SMALLINT DEFAULT NULL CHECK (rating_route IS NULL OR rating_route BETWEEN 1 AND 5),
            comments TEXT NOT NULL DEFAULT '',
            status VARCHAR(24) NOT NULL DEFAULT 'New',
            admin_note TEXT NOT NULL DEFAULT '',
            reviewed_by VARCHAR(120) NOT NULL DEFAULT '',
            ip_address VARCHAR(64) NOT NULL DEFAULT '',
            created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email VARCHAR(160) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS roll_no VARCHAR(80) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS submission_type VARCHAR(24) NOT NULL DEFAULT 'New Feedback';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_on_time VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_safe_driving VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_polite_staff VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_sufficient_seats VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS q_changes_communicated VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS custom_answers JSONB NOT NULL DEFAULT '{}'::jsonb;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS safe_driving_issue VARCHAR(120) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS safe_driving_remark TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS on_time_issue VARCHAR(120) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS on_time_remark TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS vehicle_damage_type VARCHAR(60) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS vehicle_damage_remark TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS vehicle_damage_image VARCHAR(500) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMP;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_status VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_sent_at TIMESTAMP;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_error TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_status VARCHAR(24) NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_sent_at TIMESTAMP;
        ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_error TEXT NOT NULL DEFAULT '';
        ALTER TABLE transport_feedback_responses ALTER COLUMN rating_overall DROP NOT NULL;
        CREATE INDEX IF NOT EXISTS idx_tfb_created_at ON transport_feedback_responses(created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_tfb_fleet ON transport_feedback_responses(fleet);
        CREATE INDEX IF NOT EXISTS idx_tfb_status ON transport_feedback_responses(status);
        CREATE INDEX IF NOT EXISTS idx_tfb_type ON transport_feedback_responses(feedback_type);
        CREATE INDEX IF NOT EXISTS idx_tfb_submission_type ON transport_feedback_responses(submission_type);
        """
    )
    _TFB_TABLE_READY = True


def _tfb_clamp_rating(val: Optional[int], required: bool = False) -> Optional[int]:
    if val is None or val == "":
        if required:
            raise HTTPException(status_code=400, detail="Overall satisfaction rating (1 to 5) is required")
        return None
    try:
        iv = int(val)
    except (TypeError, ValueError):
        raise HTTPException(status_code=400, detail="Ratings must be integers between 1 and 5")
    if iv < 1 or iv > 5:
        raise HTTPException(status_code=400, detail="Ratings must be between 1 and 5")
    return iv


def _tfb_validate_choice(val: Optional[str], allowed: List[str], label: str, required: bool = False) -> str:
    raw = str(val or "").strip()
    if not raw:
        if required:
            raise HTTPException(status_code=400, detail=f"Please answer: {label}")
        return ""
    matched = next((opt for opt in allowed if opt.lower() == raw.lower()), None)
    if not matched:
        raise HTTPException(status_code=400, detail=f"Invalid option for: {label}")
    return matched


def _tfb_csv_safe(val: Any) -> str:
    s = "" if val is None else str(val)
    if s and s[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + s
    return s


class TransportFeedbackSubmitRequest(BaseModel):
    fleet: str = "University"
    vehicle_no: Optional[str] = ""
    route: Optional[str] = ""
    boarding_point: Optional[str] = ""
    travel_shift: Optional[str] = "Both"
    travel_date: Optional[str] = None
    student_name: Optional[str] = ""
    roll_no: Optional[str] = ""
    email: Optional[str] = ""
    department_class: Optional[str] = ""
    contact_info: Optional[str] = ""
    is_anonymous: Optional[bool] = False
    submission_type: Optional[str] = "New Feedback"
    feedback_type: Optional[str] = None
    issue_tags: Optional[List[str]] = None
    q_on_time: Optional[Any] = ""
    q_safe_driving: Optional[Any] = ""
    q_polite_staff: Optional[Any] = ""
    q_sufficient_seats: Optional[Any] = ""
    q_changes_communicated: Optional[Any] = ""
    rating_overall: Optional[Any] = None
    rating_punctuality: Optional[int] = None
    rating_safety: Optional[int] = None
    rating_cleanliness: Optional[int] = None
    rating_comfort: Optional[int] = None
    rating_route: Optional[int] = None
    comments: Optional[Any] = ""
    custom_answers: Optional[Dict[str, Any]] = None
    safe_driving_issue: Optional[str] = ""
    safe_driving_remark: Optional[str] = ""
    on_time_issue: Optional[str] = ""
    on_time_remark: Optional[str] = ""
    vehicle_damage_type: Optional[str] = ""
    vehicle_damage_remark: Optional[str] = ""
    vehicle_damage_image: Optional[str] = ""


TFB_SAFE_DRIVING_ISSUES = [
    "Driver Complaint",
    "Rough Driver",
    "Rash Driving",
    "Misbehaviour",
    "Over Speeding",
]
TFB_ON_TIME_ISSUES = [
    "Breakdown",
    "Accident / Incident",
    "Vehicle Delay",
    "Not Pickup / Drop",
]
TFB_DAMAGE_TYPES = ["No", "Inside", "Outside", "Both"]
TFB_DAMAGE_MEDIA_DIR = os.path.join(media_dir, "transport", "feedback_damage")
os.makedirs(TFB_DAMAGE_MEDIA_DIR, exist_ok=True)
TFB_DAMAGE_IMAGE_PREFIX = "/api/transport/feedback/damage-image/"
TFB_MAX_DAMAGE_BYTES = 5 * 1024 * 1024


def _tfb_is_low_answer(val: Any) -> bool:
    if val is None or val == "":
        return False
    s = str(val).strip().lower()
    if s == "no":
        return True
    try:
        num = float(s)
        return 0 < num <= 2
    except ValueError:
        return False


def _tfb_sniff_image_ext(head: bytes) -> Optional[str]:
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    return None


@app.post("/api/transport/feedback/upload-damage-image")
async def upload_transport_feedback_damage_image(request: Request, file: UploadFile = File(...)):
    """Public rate-limited upload for vehicle damage photos saved under backend/media/transport/feedback_damage/."""
    ip = security.get_client_ip(request)
    security.check_sensitive_rate_limit(ip, "tfb_damage_upload", max_hits=2000, window_s=60)
    raw_name = os.path.basename(str(file.filename or ""))
    ext = os.path.splitext(raw_name)[1].lower()
    if ext not in (".jpg", ".jpeg", ".png", ".webp"):
        raise HTTPException(status_code=400, detail="Only JPG, PNG, or WebP images are allowed.")
    data = await file.read(TFB_MAX_DAMAGE_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="Uploaded image is empty.")
    if len(data) > TFB_MAX_DAMAGE_BYTES:
        raise HTTPException(status_code=400, detail="Image size must be 5 MB or less.")
    sniffed = _tfb_sniff_image_ext(data[:16])
    if not sniffed:
        raise HTTPException(status_code=400, detail="Invalid image file content. Please upload a real JPG, PNG, or WebP photo.")
    os.makedirs(TFB_DAMAGE_MEDIA_DIR, exist_ok=True)
    safe_filename = f"damage_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{uuid.uuid4().hex[:8]}{sniffed}"
    target_path = os.path.join(TFB_DAMAGE_MEDIA_DIR, safe_filename)
    with open(target_path, "wb") as fh:
        fh.write(data)
    return {
        "status": "success",
        "filename": safe_filename,
        "image_url": f"{TFB_DAMAGE_IMAGE_PREFIX}{safe_filename}",
        "media_path": f"/media/transport/feedback_damage/{safe_filename}",
    }


@app.get("/api/transport/feedback/damage-image/{filename}")
def serve_transport_feedback_damage_image(filename: str):
    """Protected endpoint: serves vehicle damage photo from backend/media/transport/feedback_damage/."""
    clean_name = os.path.basename(str(filename or ""))
    if not clean_name or clean_name != filename or not re.match(r"^[a-zA-Z0-9_.-]+$", clean_name):
        raise HTTPException(status_code=400, detail="Invalid image filename")
    return _serve_protected_file(TFB_DAMAGE_MEDIA_DIR, clean_name)


class TransportFeedbackUpdateRequest(BaseModel):
    status: Optional[str] = None
    admin_note: Optional[str] = None


@app.get("/api/transport/feedback/form-options")
def get_transport_feedback_form_options(request: Request):
    """Public live configuration from Master tables (fleets, buses, routes, boarding points, questions)."""
    try:
        return transport_feedback_master.get_live_form_options_payload()
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/transport/feedback/submit")
def submit_transport_feedback(req: TransportFeedbackSubmitRequest, request: Request, background_tasks: BackgroundTasks):
    """Public student feedback submission endpoint (validated dynamically against active master questions)."""
    ip = security.get_client_ip(request)
    try:
        _ensure_transport_feedback_table()
        live_cfg = transport_feedback_master.get_live_form_options_payload()
        active_fleets = live_cfg["fleets"] or TFB_FLEETS
        active_bus_fields = live_cfg.get("bus_fields") or []
        active_student_fields = live_cfg.get("student_fields") or []
        active_questions = live_cfg["questions"] or []

        # Validate custom fields added to Section 1 (Bus Details) & Section 2 (Student Details)
        incoming_answers: Dict[str, Any] = dict(req.custom_answers or {})
        cleaned_answers: Dict[str, Any] = {}
        for extra_q in list(active_bus_fields) + list(active_student_fields):
            qk = extra_q["question_key"]
            if qk.startswith("sys_"):
                continue
            qtext = extra_q["question_text"]
            qtype = extra_q["question_type"]
            qopts = extra_q.get("options") or []
            qreq = bool(extra_q.get("is_required"))
            raw_val = incoming_answers.get(qk)
            if qtype == "star_rating":
                if raw_val is None or raw_val == "" or raw_val == 0:
                    if qreq:
                        raise HTTPException(status_code=400, detail=f"Please rate: {qtext}")
                    continue
                cleaned_answers[qk] = _tfb_clamp_rating(raw_val, required=qreq)
            elif qtype == "checkboxes":
                arr = raw_val if isinstance(raw_val, list) else ([raw_val] if raw_val else [])
                valid_arr = [str(it or "").strip() for it in arr[:20] if str(it or "").strip() and (not qopts or str(it or "").strip() in qopts)]
                if qreq and not valid_arr:
                    raise HTTPException(status_code=400, detail=f"Please select at least one option for: {qtext}")
                cleaned_answers[qk] = valid_arr
            elif qtype in ("multiple_choice", "dropdown"):
                s_val = str(raw_val or "").strip()
                if not s_val:
                    if qreq:
                        raise HTTPException(status_code=400, detail=f"Please select: {qtext}")
                    cleaned_answers[qk] = ""
                else:
                    matched = next((o for o in qopts if o.lower() == s_val.lower()), None) if qopts else s_val
                    if qopts and not matched:
                        raise HTTPException(status_code=400, detail=f"Invalid option selected for: {qtext}")
                    cleaned_answers[qk] = str(matched)[:200]
            else:
                s_val = str(raw_val or "").strip()[:400]
                if qreq and not s_val:
                    raise HTTPException(status_code=400, detail=f"Please fill: {qtext}")
                if qtype == "email" and s_val and "@" not in s_val:
                    raise HTTPException(status_code=400, detail=f"Please enter a valid email for: {qtext}")
                cleaned_answers[qk] = s_val

        fleet_raw = str(req.fleet or active_fleets[0]).strip()
        fleet_match = next((f for f in active_fleets if f.lower() == fleet_raw.lower()), None)
        if not fleet_match:
            raise HTTPException(status_code=400, detail="Invalid BUS Fleet / Institution selected")

        sub_type = _tfb_validate_choice(req.submission_type or "New Feedback", TFB_SUBMISSION_TYPES, "Feedback Type (New / Repeated)", required=True)

        s_name = str(req.student_name or "").strip()[:120]
        s_roll = str(req.roll_no or "").strip()[:80]
        s_email = str(req.email or "").strip()[:160]
        if not s_name:
            raise HTTPException(status_code=400, detail="Please enter your Name")
        if not s_roll:
            raise HTTPException(status_code=400, detail="Please enter your Roll No")
        if not s_email or "@" not in s_email:
            raise HTTPException(status_code=400, detail="Please enter a valid Email address")

        # Gather answers from both top-level legacy fields and custom_answers map
        legacy_map = {
            "q_on_time": req.q_on_time,
            "q_safe_driving": req.q_safe_driving,
            "q_polite_staff": req.q_polite_staff,
            "q_sufficient_seats": req.q_sufficient_seats,
            "q_changes_communicated": req.q_changes_communicated,
            "rating_overall": req.rating_overall,
            "comments": req.comments,
        }
        for k, v in legacy_map.items():
            if k not in incoming_answers and v is not None and v != "":
                incoming_answers[k] = v

        for q in active_questions:
            qk = q["question_key"]
            qtext = q["question_text"]
            qtype = q["question_type"]
            qopts = q.get("options") or []
            qreq = bool(q.get("is_required"))
            raw_val = incoming_answers.get(qk)

            if qtype == "star_rating":
                if raw_val is None or raw_val == "" or raw_val == 0:
                    if qreq:
                        raise HTTPException(status_code=400, detail=f"Please rate: {qtext}")
                    continue
                cleaned_answers[qk] = _tfb_clamp_rating(raw_val, required=qreq)
            elif qtype == "checkboxes":
                arr = raw_val if isinstance(raw_val, list) else ([raw_val] if raw_val else [])
                valid_arr = []
                for item in arr[:20]:
                    s_item = str(item or "").strip()
                    if s_item and (not qopts or s_item in qopts) and s_item not in valid_arr:
                        valid_arr.append(s_item)
                if qreq and not valid_arr:
                    raise HTTPException(status_code=400, detail=f"Please select at least one option for: {qtext}")
                cleaned_answers[qk] = valid_arr
            elif qtype in ("multiple_choice", "dropdown"):
                s_val = str(raw_val or "").strip()
                if not s_val:
                    if qreq:
                        raise HTTPException(status_code=400, detail=f"Please answer: {qtext}")
                    cleaned_answers[qk] = ""
                else:
                    matched = next((o for o in qopts if o.lower() == s_val.lower()), None) if qopts else s_val
                    if qopts and not matched:
                        raise HTTPException(status_code=400, detail=f"Invalid option selected for: {qtext}")
                    cleaned_answers[qk] = str(matched)[:200]
            else:
                s_val = str(raw_val or "").strip()[:1500]
                if qreq and not s_val:
                    raise HTTPException(status_code=400, detail=f"Please fill: {qtext}")
                cleaned_answers[qk] = s_val

        # Mirror standard columns for backward compatibility
        q_on_time = str(cleaned_answers.get("q_on_time") or "")[:24]
        q_safe_driving = str(cleaned_answers.get("q_safe_driving") or "")[:24]
        q_polite_staff = str(cleaned_answers.get("q_polite_staff") or "")[:24]
        q_sufficient_seats = str(cleaned_answers.get("q_sufficient_seats") or "")[:24]
        q_changes_comm = str(cleaned_answers.get("q_changes_communicated") or "")[:24]
        comments = str(cleaned_answers.get("comments") if "comments" in cleaned_answers else (req.comments or "")).strip()[:1500]
        r_overall_raw = cleaned_answers.get("rating_overall")
        r_overall = int(r_overall_raw) if isinstance(r_overall_raw, (int, float)) and 1 <= int(r_overall_raw) <= 5 else None

        veh_no = str(req.vehicle_no or "").strip()[:80]
        route_val = str(req.route or "").strip()[:255]
        if not route_val and not veh_no:
            raise HTTPException(status_code=400, detail="Please select or enter a Route Name")
        boarding = str(req.boarding_point or "").strip()[:160]

        # Conditional follow-up complaints for low ratings (<= 2 stars or "No")
        safe_issue = ""
        safe_remark = ""
        if _tfb_is_low_answer(cleaned_answers.get("q_safe_driving", q_safe_driving)):
            safe_issue = _tfb_validate_choice(
                req.safe_driving_issue,
                TFB_SAFE_DRIVING_ISSUES,
                "Safety / Driving Complaint Type",
                required=True,
            )
            safe_remark = str(req.safe_driving_remark or "").strip()[:1000]
            cleaned_answers["safe_driving_issue"] = safe_issue
            cleaned_answers["safe_driving_remark"] = safe_remark

        on_time_issue = ""
        on_time_remark = ""
        if _tfb_is_low_answer(cleaned_answers.get("q_on_time", q_on_time)):
            on_time_issue = _tfb_validate_choice(
                req.on_time_issue,
                TFB_ON_TIME_ISSUES,
                "Delay / Punctuality Issue Type",
                required=True,
            )
            on_time_remark = str(req.on_time_remark or "").strip()[:1000]
            cleaned_answers["on_time_issue"] = on_time_issue
            cleaned_answers["on_time_remark"] = on_time_remark

        # Conditional reasons for Q4 (Seats != Yes), Q5 (Route changes != Yes), Q6 (Overall rating 1..3 stars)
        seats_ans = str(cleaned_answers.get("q_sufficient_seats", q_sufficient_seats) or "").strip()
        if seats_ans and seats_ans.lower() != "yes":
            seats_remark = str(incoming_answers.get("seats_remark") or "").strip()[:1000]
            if not seats_remark:
                raise HTTPException(status_code=400, detail="Please enter the reason for your seating space answer (Question 4).")
            cleaned_answers["seats_remark"] = seats_remark

        changes_ans = str(cleaned_answers.get("q_changes_communicated", q_changes_comm) or "").strip()
        if changes_ans and changes_ans.lower() != "yes":
            changes_remark = str(incoming_answers.get("changes_remark") or "").strip()[:1000]
            if not changes_remark:
                raise HTTPException(status_code=400, detail="Please enter the reason for your route / schedule change communication answer (Question 5).")
            cleaned_answers["changes_remark"] = changes_remark

        if r_overall is not None and r_overall <= 3:
            overall_remark = str(incoming_answers.get("overall_rating_remark") or "").strip()[:1000]
            if not overall_remark:
                raise HTTPException(status_code=400, detail=f"Please enter the reason for your {r_overall}-star overall satisfaction rating (Question 6).")
            cleaned_answers["overall_rating_remark"] = overall_remark

        # Vehicle Damage Inside / Outside (optional; if Inside/Outside/Both, remark required + optional uploaded media image)
        raw_dmg_type = str(req.vehicle_damage_type or "").strip()
        dmg_type = _tfb_validate_choice(raw_dmg_type, TFB_DAMAGE_TYPES, "Vehicle Damage Inside / Outside", required=False) if raw_dmg_type else ""
        dmg_remark = ""
        dmg_image = ""
        if dmg_type in ("Inside", "Outside", "Both"):
            dmg_remark = str(req.vehicle_damage_remark or "").strip()[:1000]
            if not dmg_remark:
                raise HTTPException(status_code=400, detail="Please enter a remark describing the vehicle damage.")
            raw_img = str(req.vehicle_damage_image or "").strip()[:500]
            if raw_img:
                if not raw_img.startswith(TFB_DAMAGE_IMAGE_PREFIX):
                    raise HTTPException(status_code=400, detail="Invalid vehicle damage image reference.")
                img_fname = raw_img[len(TFB_DAMAGE_IMAGE_PREFIX):]
                if not re.match(r"^damage_[0-9_]+_[a-f0-9]+\.(jpg|png|webp)$", img_fname):
                    raise HTTPException(status_code=400, detail="Invalid vehicle damage image filename.")
                dmg_image = f"{TFB_DAMAGE_IMAGE_PREFIX}{img_fname}"
            cleaned_answers["vehicle_damage_type"] = dmg_type
            cleaned_answers["vehicle_damage_remark"] = dmg_remark
            if dmg_image:
                cleaned_answers["vehicle_damage_image"] = dmg_image

        t_date = None
        if req.travel_date and str(req.travel_date).strip():
            raw_d = str(req.travel_date).strip()[:10]
            try:
                t_date = datetime.strptime(raw_d, "%Y-%m-%d").date()
            except ValueError:
                raise HTTPException(status_code=400, detail="Travel date must use YYYY-MM-DD format")

        no_answers = sum(1 for a in (q_on_time, q_safe_driving, q_polite_staff, q_sufficient_seats, q_changes_comm) if a == "No")
        if q_safe_driving == "No" or safe_issue or dmg_type in ("Inside", "Outside", "Both"):
            type_val = "Safety Concern"
        elif no_answers > 0 or on_time_issue or (r_overall is not None and r_overall <= 2):
            type_val = "Complaint"
        elif r_overall is not None and r_overall >= 4:
            type_val = "Appreciation"
        else:
            type_val = "Suggestion"

        conn = db.get_db_connection()
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO transport_feedback_responses (
                        fleet, vehicle_no, route, boarding_point, travel_shift, travel_date,
                        student_name, roll_no, email, department_class, contact_info, is_anonymous,
                        submission_type, feedback_type, issue_tags,
                        q_on_time, q_safe_driving, q_polite_staff, q_sufficient_seats, q_changes_communicated,
                        safe_driving_issue, safe_driving_remark, on_time_issue, on_time_remark,
                        vehicle_damage_type, vehicle_damage_remark, vehicle_damage_image,
                        rating_overall, comments, custom_answers, status, ip_address
                    )
                    VALUES (
                        %s, %s, %s, %s, 'Both', %s,
                        %s, %s, %s, '', %s, FALSE,
                        %s, %s, '[]'::jsonb,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s::jsonb, 'New', %s
                    )
                    RETURNING id;
                    """,
                    (
                        fleet_match, veh_no, route_val, boarding, t_date,
                        s_name, s_roll, s_email, s_email,
                        sub_type, type_val,
                        q_on_time, q_safe_driving, q_polite_staff, q_sufficient_seats, q_changes_comm,
                        safe_issue, safe_remark, on_time_issue, on_time_remark,
                        dmg_type, dmg_remark, dmg_image,
                        r_overall, comments, json.dumps(cleaned_answers), ip,
                    ),
                )
                new_id = int(cur.fetchone()[0])
                ticket_ref = f"TFB-{new_id:04d}"
                cur.execute(
                    "UPDATE transport_feedback_responses SET ticket_ref = %s WHERE id = %s;",
                    (ticket_ref, new_id),
                )
            conn.commit()
        finally:
            db.release_db_connection(conn)

        extra_email_fields = []
        for extra_q in list(active_bus_fields) + list(active_student_fields):
            ek = str(extra_q.get("question_key") or "")
            if not ek or ek.startswith("sys_"):
                continue
            eval_raw = cleaned_answers.get(ek)
            if eval_raw not in (None, "", []):
                extra_email_fields.append({
                    "label": str(extra_q.get("question_text") or ek),
                    "value": ", ".join(str(x) for x in eval_raw) if isinstance(eval_raw, list) else str(eval_raw),
                })

        email_submission_payload = {
            "ticket_ref": ticket_ref,
            "submission_type": sub_type,
            "student_name": s_name,
            "roll_no": s_roll,
            "email": s_email,
            "fleet": fleet_match,
            "vehicle_no": veh_no,
            "route": route_val,
            "boarding_point": boarding,
            "travel_date": t_date.isoformat() if t_date else "",
            "submitted_at": datetime.now().strftime("%d-%m-%Y %I:%M %p"),
            "safe_driving_issue": safe_issue,
            "safe_driving_remark": safe_remark,
            "on_time_issue": on_time_issue,
            "on_time_remark": on_time_remark,
            "vehicle_damage_type": dmg_type,
            "vehicle_damage_remark": dmg_remark,
            "vehicle_damage_image": dmg_image,
            "rating_overall": r_overall,
            "extra_fields": extra_email_fields,
            "comments": comments,
            "custom_answers": cleaned_answers,
        }

        # Send emails ONLY for low-score reviews (1–2 stars):
        #   1) Confirmation email to the student / reporter
        #   2) Urgent alert email to the Operations Team (configured alert recipients)
        # Normal 3–5 star reviews do NOT send emails (protects Gmail daily quota).
        low_score_items = transport_feedback_email.find_low_score_items(email_submission_payload, active_questions)
        if low_score_items:
            background_tasks.add_task(
                transport_feedback_email.send_student_confirmation_email_bg,
                new_id,
                email_submission_payload,
                active_questions,
            )
            background_tasks.add_task(
                transport_feedback_email.send_low_score_alert_email_bg,
                new_id,
                email_submission_payload,
                active_questions,
            )
        else:
            transport_feedback_email._update_response_email_status(
                new_id,
                "skipped_high",
                "Low-score only mode: no email sent because all ratings are 3–5 stars.",
            )

        return {
            "status": "success",
            "submission_type": sub_type,
            "message": "Thank you! Your transport feedback has been submitted.",
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


def _query_transport_feedback_rows(
    fleet: Optional[str] = None,
    submission_type: Optional[str] = None,
    feedback_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
) -> Dict[str, Any]:
    _ensure_transport_feedback_table()
    master_questions = transport_feedback_master.get_all_master_questions()
    all_rows = db.execute_query(
        """
        SELECT id, ticket_ref, fleet, vehicle_no, route, boarding_point, travel_date,
               student_name, roll_no, email, submission_type, feedback_type,
               q_on_time, q_safe_driving, q_polite_staff, q_sufficient_seats, q_changes_communicated,
               safe_driving_issue, safe_driving_remark, on_time_issue, on_time_remark,
               vehicle_damage_type, vehicle_damage_remark, vehicle_damage_image,
               rating_overall, comments, custom_answers, status, admin_note, reviewed_by,
               email_status, email_sent_at, email_error,
               resolved_at, resolution_email_status, resolution_email_sent_at, resolution_email_error,
               low_score_alert_status, low_score_alert_sent_at, low_score_alert_error,
               created_at, updated_at
        FROM transport_feedback_responses
        ORDER BY created_at DESC, id DESC;
        """
    ) or []

    def _ser(r: Dict[str, Any]) -> Dict[str, Any]:
        td = r.get("travel_date")
        ca = r.get("created_at")
        ua = r.get("updated_at")
        c_ans = r.get("custom_answers")
        if isinstance(c_ans, str):
            try:
                c_ans = json.loads(c_ans)
            except Exception:
                c_ans = {}
        if not isinstance(c_ans, dict):
            c_ans = {}
        # Ensure built-in keys are mirrored into custom_answers for unified rendering
        for k in ("q_on_time", "q_safe_driving", "q_polite_staff", "q_sufficient_seats", "q_changes_communicated", "comments"):
            if k not in c_ans and r.get(k):
                c_ans[k] = str(r.get(k) or "")
        if "rating_overall" not in c_ans and r.get("rating_overall") is not None:
            c_ans["rating_overall"] = int(r["rating_overall"])

        return {
            "id": int(r["id"]),
            "ticket_ref": str(r.get("ticket_ref") or f"TFB-{int(r['id']):04d}"),
            "fleet": str(r.get("fleet") or "University"),
            "vehicle_no": str(r.get("vehicle_no") or ""),
            "route": str(r.get("route") or ""),
            "boarding_point": str(r.get("boarding_point") or ""),
            "travel_date": td.isoformat() if td else "",
            "student_name": str(r.get("student_name") or ""),
            "roll_no": str(r.get("roll_no") or ""),
            "email": str(r.get("email") or ""),
            "submission_type": str(r.get("submission_type") or "New Feedback"),
            "feedback_type": str(r.get("feedback_type") or "Suggestion"),
            "q_on_time": str(r.get("q_on_time") or ""),
            "q_safe_driving": str(r.get("q_safe_driving") or ""),
            "q_polite_staff": str(r.get("q_polite_staff") or ""),
            "q_sufficient_seats": str(r.get("q_sufficient_seats") or ""),
            "q_changes_communicated": str(r.get("q_changes_communicated") or ""),
            "safe_driving_issue": str(r.get("safe_driving_issue") or ""),
            "safe_driving_remark": str(r.get("safe_driving_remark") or ""),
            "on_time_issue": str(r.get("on_time_issue") or ""),
            "on_time_remark": str(r.get("on_time_remark") or ""),
            "vehicle_damage_type": str(r.get("vehicle_damage_type") or ""),
            "vehicle_damage_remark": str(r.get("vehicle_damage_remark") or ""),
            "vehicle_damage_image": str(r.get("vehicle_damage_image") or ""),
            "rating_overall": int(r["rating_overall"]) if r.get("rating_overall") is not None else None,
            "comments": str(r.get("comments") or ""),
            "custom_answers": c_ans,
            "status": str(r.get("status") or "New"),
            "admin_note": str(r.get("admin_note") or ""),
            "reviewed_by": str(r.get("reviewed_by") or ""),
            "email_status": str(r.get("email_status") or ""),
            "email_sent_at": r.get("email_sent_at").isoformat() if r.get("email_sent_at") else "",
            "email_error": str(r.get("email_error") or ""),
            "resolved_at": r.get("resolved_at").isoformat() if r.get("resolved_at") else "",
            "resolution_email_status": str(r.get("resolution_email_status") or ""),
            "resolution_email_sent_at": r.get("resolution_email_sent_at").isoformat() if r.get("resolution_email_sent_at") else "",
            "resolution_email_error": str(r.get("resolution_email_error") or ""),
            "low_score_alert_status": str(r.get("low_score_alert_status") or ""),
            "low_score_alert_sent_at": r.get("low_score_alert_sent_at").isoformat() if r.get("low_score_alert_sent_at") else "",
            "low_score_alert_error": str(r.get("low_score_alert_error") or ""),
            "created_at": ca.isoformat() if ca else "",
            "updated_at": ua.isoformat() if ua else "",
        }

    norm_all_unfiltered = [_ser(r) for r in all_rows]
    available_months = sorted(
        {x["created_at"][:7] for x in norm_all_unfiltered if len(x.get("created_at") or "") >= 7},
        reverse=True,
    )

    # Apply date & month scope first so KPIs, charts, and exports reflect the selected period
    norm_all = norm_all_unfiltered
    if month and month.strip().lower() not in ("all", ""):
        m_key = month.strip()[:7]
        norm_all = [x for x in norm_all if (x.get("created_at") or "")[:7] == m_key]
    if date_from and date_from.strip():
        df = date_from.strip()[:10]
        norm_all = [x for x in norm_all if (x.get("created_at") or "")[:10] >= df]
    if date_to and date_to.strip():
        dt = date_to.strip()[:10]
        norm_all = [x for x in norm_all if (x.get("created_at") or "")[:10] <= dt]
    overall_vals = [x["rating_overall"] for x in norm_all if x["rating_overall"] is not None]
    avg_overall = round(sum(overall_vals) / len(overall_vals), 2) if overall_vals else 0.0

    by_rating = {str(i): 0 for i in (5, 4, 3, 2, 1)}
    by_fleet_map: Dict[str, List[int]] = {}
    question_stats = []
    for q in master_questions:
        if not q.get("is_active", True) or q.get("section", "feedback") != "feedback":
            continue
        qkey = q["question_key"]
        qtype = q["question_type"]
        qopts = q.get("options") or []
        if qtype in ("multiple_choice", "dropdown"):
            counts = {o: 0 for o in qopts}
            answered = 0
            for item in norm_all:
                ans = str(item["custom_answers"].get(qkey) or item.get(qkey) or "").strip()
                if ans:
                    counts[ans] = counts.get(ans, 0) + 1
                    answered += 1
            question_stats.append({
                "key": qkey,
                "label": q["question_text"],
                "type": qtype,
                "options": qopts,
                "answered": answered,
                "counts": counts,
                "yes_pct": round((counts.get("Yes", 0) / answered) * 100, 1) if answered else 0.0,
                "sometimes_pct": round((counts.get("Sometimes", 0) / answered) * 100, 1) if answered else 0.0,
                "no_pct": round((counts.get("No", 0) / answered) * 100, 1) if answered else 0.0,
                "na_pct": round((counts.get("No Changes", 0) / answered) * 100, 1) if answered else 0.0,
            })
        elif qtype == "star_rating" and qkey != "rating_overall":
            vals = []
            for item in norm_all:
                v = item["custom_answers"].get(qkey)
                if isinstance(v, (int, float)) and 1 <= int(v) <= 5:
                    vals.append(int(v))
            question_stats.append({
                "key": qkey,
                "label": q["question_text"],
                "type": qtype,
                "answered": len(vals),
                "avg": round(sum(vals) / len(vals), 2) if vals else 0.0,
            })

    new_fb_cnt = 0
    repeated_cnt = 0
    reviewed_cnt = 0
    resolved_cnt = 0
    new_status_cnt = 0

    for item in norm_all:
        if item["rating_overall"] is not None:
            rk = str(item["rating_overall"])
            by_rating[rk] = by_rating.get(rk, 0) + 1
            by_fleet_map.setdefault(item["fleet"], []).append(item["rating_overall"])
        else:
            by_fleet_map.setdefault(item["fleet"], [])
        if item["submission_type"] == "Repeated":
            repeated_cnt += 1
        else:
            new_fb_cnt += 1
        if item["status"] == "Reviewed":
            reviewed_cnt += 1
        elif item["status"] in ("Resolved", "Completed"):
            resolved_cnt += 1
        else:
            new_status_cnt += 1

    # Ensure configured active fleets appear even at 0 responses
    for fl in transport_feedback_master.get_live_form_options_payload().get("fleets", []):
        by_fleet_map.setdefault(fl, [])

    by_fleet = [
        {
            "fleet": f,
            "count": sum(1 for x in norm_all if x["fleet"] == f),
            "avg_rating": round(sum(vals) / len(vals), 2) if vals else 0.0,
        }
        for f, vals in by_fleet_map.items()
    ]

    # Apply view filters
    filtered = norm_all
    if fleet and fleet.lower() != "all":
        fl = fleet.strip().lower()
        filtered = [x for x in filtered if x["fleet"].lower() == fl]
    if submission_type and submission_type.lower() != "all":
        stl_sub = submission_type.strip().lower()
        filtered = [x for x in filtered if x["submission_type"].lower() == stl_sub]
    if feedback_type and feedback_type.lower() != "all":
        ftl = feedback_type.strip().lower()
        filtered = [x for x in filtered if x["feedback_type"].lower() == ftl]
    if status and status.lower() != "all":
        stl = status.strip().lower()
        if stl in ("resolved", "completed"):
            filtered = [x for x in filtered if x["status"].lower() in ("resolved", "completed")]
        else:
            filtered = [x for x in filtered if x["status"].lower() == stl]
    if rating_bucket and rating_bucket.lower() != "all":
        rb = rating_bucket.strip().lower()
        if rb == "low":
            filtered = [x for x in filtered if (x["rating_overall"] or 0) <= 2 and x["rating_overall"] is not None]
        elif rb == "mid":
            filtered = [x for x in filtered if x["rating_overall"] == 3]
        elif rb == "high":
            filtered = [x for x in filtered if (x["rating_overall"] or 0) >= 4]
    if search and search.strip():
        q = search.strip().lower()
        filtered = [
            x for x in filtered
            if q in x["ticket_ref"].lower()
            or q in x["vehicle_no"].lower()
            or q in x["route"].lower()
            or q in x["boarding_point"].lower()
            or q in x["student_name"].lower()
            or q in x["roll_no"].lower()
            or q in x["email"].lower()
            or q in x["comments"].lower()
            or q in x["submission_type"].lower()
            or q in json.dumps(x["custom_answers"]).lower()
        ]

    summary = {
        "total": len(norm_all),
        "total_all": len(norm_all_unfiltered),
        "filtered_count": len(filtered),
        "avg_overall": avg_overall,
        "new_feedback_count": new_fb_cnt,
        "repeated_count": repeated_cnt,
        "new_count": new_status_cnt,
        "reviewed_count": reviewed_cnt,
        "resolved_count": resolved_cnt,
        "damage_count": sum(1 for x in norm_all if (x.get("vehicle_damage_type") and x["vehicle_damage_type"] != "No") or x.get("vehicle_damage_image")),
        "low_count": sum(1 for x in norm_all if x.get("rating_overall") is not None and x["rating_overall"] <= 2),
        "question_stats": question_stats,
        "by_rating": by_rating,
        "by_fleet": by_fleet,
        "available_months": available_months,
    }
    return {"rows": filtered, "summary": summary, "questions": master_questions}


@app.get("/api/transport/feedback/responses")
def list_transport_feedback_responses(
    fleet: Optional[str] = None,
    submission_type: Optional[str] = None,
    feedback_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """Protected endpoint: returns all student transport feedback responses & analytics."""
    try:
        return _query_transport_feedback_rows(fleet, submission_type, feedback_type, status, rating_bucket, search, month, date_from, date_to)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.patch("/api/transport/feedback/responses/{feedback_id}")
def update_transport_feedback_response(
    feedback_id: int,
    req: TransportFeedbackUpdateRequest,
    request: Request,
    background_tasks: BackgroundTasks,
):
    """Protected endpoint: update review status & note; closing as Completed/Resolved requires a remark and emails the student."""
    try:
        _ensure_transport_feedback_table()
        existing = db.execute_query(
            """
            SELECT id, ticket_ref, fleet, vehicle_no, route, student_name, email,
                   comments, on_time_issue, safe_driving_issue, vehicle_damage_type,
                   custom_answers, status, admin_note
            FROM transport_feedback_responses
            WHERE id = %s;
            """,
            (feedback_id,),
            fetch_all=False,
        )
        if not existing:
            raise HTTPException(status_code=404, detail="Feedback response not found")

        new_status = existing["status"]
        if req.status is not None:
            raw_st = str(req.status).strip().lower()
            st_match = next((s for s in TFB_STATUSES if s.lower() == raw_st), None)
            if not st_match:
                raise HTTPException(status_code=400, detail="Invalid status. Use New, Reviewed, Completed, or Resolved.")
            new_status = st_match

        new_note = str(existing["admin_note"] or "").strip() if req.admin_note is None else str(req.admin_note).strip()[:1000]
        is_closing = new_status in ("Completed", "Resolved")
        was_closed = str(existing.get("status") or "") in ("Completed", "Resolved")

        auth_u = getattr(request.state, "auth_user", None) or {}
        is_admin = str(auth_u.get("role") or "").strip().lower() == "admin"
        if was_closed and not is_admin:
            raise HTTPException(
                status_code=403,
                detail="This feedback is already completed. Only an Admin can edit or reopen a completed feedback.",
            )

        if is_closing and not new_note:
            raise HTTPException(
                status_code=400,
                detail="Please enter a resolution / closing remark before marking this feedback as Completed.",
            )

        reviewer = str(auth_u.get("full_name") or auth_u.get("username") or "Admin")[:120]

        if is_closing:
            db.execute_commit(
                """
                UPDATE transport_feedback_responses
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
                UPDATE transport_feedback_responses
                SET status = %s, admin_note = %s, reviewed_by = %s, updated_at = CURRENT_TIMESTAMP
                WHERE id = %s;
                """,
                (new_status, new_note, reviewer, feedback_id),
            )

        # Resolve email robustly (fallback to custom_answers if column empty)
        ca = existing.get("custom_answers") or {}
        if isinstance(ca, str):
            try:
                ca = json.loads(ca)
            except Exception:
                ca = {}
        student_email = str(existing.get("email") or "").strip()
        if not student_email and isinstance(ca, dict):
            student_email = str(ca.get("sys_email") or ca.get("email") or "").strip()

        email_queued = False
        mail_status = ""
        mail_error = ""
        if is_closing and (not was_closed or req.admin_note is not None):
            if student_email:
                email_queued = True
                mail_res = transport_feedback_email.send_resolution_email_sync(
                    feedback_id,
                    {
                        "ticket_ref": str(existing.get("ticket_ref") or f"TFB-{feedback_id:04d}"),
                        "student_name": str(existing.get("student_name") or "Student"),
                        "email": student_email,
                        "fleet": str(existing.get("fleet") or "University"),
                        "vehicle_no": str(existing.get("vehicle_no") or ""),
                        "route": str(existing.get("route") or ""),
                        "status_label": new_status,
                        "admin_note": new_note,
                        "reviewed_by": reviewer,
                        "closed_at": datetime.now().strftime("%d-%m-%Y %I:%M %p"),
                        "comments": str(existing.get("comments") or ""),
                        "on_time_issue": str(existing.get("on_time_issue") or ""),
                        "safe_driving_issue": str(existing.get("safe_driving_issue") or ""),
                        "vehicle_damage_type": str(existing.get("vehicle_damage_type") or ""),
                    },
                )
                mail_status = str(mail_res.get("status") or "")
                mail_error = str(mail_res.get("error") or "")
            else:
                mail_status = "skipped"
                mail_error = "No student email recorded on this feedback."
                transport_feedback_email._update_resolution_email_status(feedback_id, "skipped", mail_error)

        return {
            "status": "success",
            "id": feedback_id,
            "new_status": new_status,
            "admin_note": new_note,
            "reviewed_by": reviewer,
            "resolution_email_queued": email_queued,
            "resolution_email_status": mail_status,
            "resolution_email_error": mail_error,
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/transport/feedback/responses/{feedback_id}/resend-completion-email")
def resend_transport_completion_email(feedback_id: int, request: Request):
    """Protected endpoint: manually resend the Completed/Closed email for a transport feedback ticket."""
    _ensure_transport_feedback_table()
    existing = db.execute_query(
        """
        SELECT id, ticket_ref, fleet, vehicle_no, route, student_name, email,
               comments, on_time_issue, safe_driving_issue, vehicle_damage_type,
               custom_answers, status, admin_note, reviewed_by, resolved_at
        FROM transport_feedback_responses
        WHERE id = %s;
        """,
        (feedback_id,),
        fetch_all=False,
    )
    if not existing:
        raise HTTPException(status_code=404, detail="Feedback response not found")
    if str(existing.get("status") or "") not in ("Completed", "Resolved"):
        raise HTTPException(status_code=400, detail="Only Completed or Resolved feedback can send a completion email.")

    ca = existing.get("custom_answers") or {}
    if isinstance(ca, str):
        try:
            ca = json.loads(ca)
        except Exception:
            ca = {}
    student_email = str(existing.get("email") or "").strip()
    if not student_email and isinstance(ca, dict):
        student_email = str(ca.get("sys_email") or ca.get("email") or "").strip()

    res = transport_feedback_email.send_resolution_email_sync(
        feedback_id,
        {
            "ticket_ref": str(existing.get("ticket_ref") or f"TFB-{feedback_id:04d}"),
            "student_name": str(existing.get("student_name") or "Student"),
            "email": student_email,
            "fleet": str(existing.get("fleet") or "University"),
            "vehicle_no": str(existing.get("vehicle_no") or ""),
            "route": str(existing.get("route") or ""),
            "status_label": str(existing.get("status") or "Completed"),
            "admin_note": str(existing.get("admin_note") or "").strip(),
            "reviewed_by": str(existing.get("reviewed_by") or "Transport Operations Team"),
            "closed_at": (existing.get("resolved_at").strftime("%d-%m-%Y %I:%M %p") if existing.get("resolved_at") else datetime.now().strftime("%d-%m-%Y %I:%M %p")),
            "comments": str(existing.get("comments") or ""),
            "on_time_issue": str(existing.get("on_time_issue") or ""),
            "safe_driving_issue": str(existing.get("safe_driving_issue") or ""),
            "vehicle_damage_type": str(existing.get("vehicle_damage_type") or ""),
        },
    )
    return {
        "status": "success" if res.get("status") == "sent" else "error",
        "resolution_email_status": str(res.get("status") or ""),
        "resolution_email_error": str(res.get("error") or ""),
    }


@app.delete("/api/transport/feedback/responses/{feedback_id}")
def delete_transport_feedback_response(feedback_id: int, request: Request):
    """Admin-only endpoint: delete a feedback response."""
    try:
        auth_u = getattr(request.state, "auth_user", None) or {}
        if str(auth_u.get("role") or "").strip().lower() != "admin":
            raise HTTPException(
                status_code=403,
                detail="Only administrators can delete feedback responses.",
            )
        _ensure_transport_feedback_table()
        existing = db.execute_query(
            "SELECT id, vehicle_damage_image FROM transport_feedback_responses WHERE id = %s;",
            (feedback_id,),
            fetch_all=False,
        )
        if not existing:
            raise HTTPException(status_code=404, detail="Feedback response not found")
        db.execute_commit("DELETE FROM transport_feedback_responses WHERE id = %s;", (feedback_id,))
        dmg_ref = str(existing.get("vehicle_damage_image") or "")
        if dmg_ref.startswith(TFB_DAMAGE_IMAGE_PREFIX):
            fname = dmg_ref[len(TFB_DAMAGE_IMAGE_PREFIX):]
            if re.match(r"^damage_[0-9_]+_[a-f0-9]+\.(jpg|png|webp)$", fname):
                fpath = os.path.realpath(os.path.join(TFB_DAMAGE_MEDIA_DIR, fname))
                if fpath.startswith(os.path.realpath(TFB_DAMAGE_MEDIA_DIR) + os.sep) and os.path.isfile(fpath):
                    try:
                        os.remove(fpath)
                    except OSError:
                        pass
        return {"status": "success", "id": feedback_id, "message": "Feedback response deleted"}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/transport/feedback/export")
def export_transport_feedback_csv(
    fleet: Optional[str] = None,
    submission_type: Optional[str] = None,
    feedback_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """Protected endpoint: export filtered feedback responses as formula-safe CSV."""
    import io
    data = _query_transport_feedback_rows(fleet, submission_type, feedback_type, status, rating_bucket, search, month, date_from, date_to)
    buf = io.StringIO()
    writer = csv.writer(buf)
    master_qs = data.get("questions") or []
    builtin_keys = {"q_on_time", "q_safe_driving", "q_polite_staff", "q_sufficient_seats", "q_changes_communicated", "rating_overall", "comments"}
    extra_qs = [
        q for q in master_qs
        if q["question_key"] not in builtin_keys and not str(q.get("question_key") or "").startswith("sys_")
    ]

    writer.writerow(
        [
            "Ticket Ref", "Submitted At", "Submission Type (New/Repeated)",
            "BUS Fleet / Institution", "Bus / Vehicle Number", "Route Name", "Boarding Point / Stop",
            "Travel Date", "Name", "Roll No", "Email",
            "Arrive & Leave On Time?", "On-Time Issue", "On-Time Remark",
            "Safe Driving & Discipline?", "Safety Issue", "Safety Remark",
            "Polite & Professional Staff?",
            "Sufficient Seating Space?", "Seating Space Reason",
            "Route/Schedule Changes Communicated?", "Route Changes Reason",
            "Vehicle Damage (Inside/Outside)", "Vehicle Damage Remark", "Vehicle Damage Image",
            "Overall Satisfaction (1-5)", "Overall Rating Reason", "Suggestions",
        ]
        + [_tfb_csv_safe(q["question_text"]) for q in extra_qs]
        + ["Status", "Admin Note", "Reviewed By"]
    )
    for r in data["rows"]:
        c_ans = r.get("custom_answers") or {}
        extra_vals = []
        for q in extra_qs:
            v = c_ans.get(q["question_key"], "")
            if isinstance(v, list):
                v = "; ".join(str(x) for x in v)
            extra_vals.append(_tfb_csv_safe(v))
        writer.writerow(
            [
                _tfb_csv_safe(r["ticket_ref"]),
                _tfb_csv_safe(r["created_at"][:19].replace("T", " ")),
                _tfb_csv_safe(r["submission_type"]),
                _tfb_csv_safe(r["fleet"]),
                _tfb_csv_safe(r["vehicle_no"]),
                _tfb_csv_safe(r["route"]),
                _tfb_csv_safe(r["boarding_point"]),
                _tfb_csv_safe(r["travel_date"]),
                _tfb_csv_safe(r["student_name"]),
                _tfb_csv_safe(r["roll_no"]),
                _tfb_csv_safe(r["email"]),
                _tfb_csv_safe(r["q_on_time"]),
                _tfb_csv_safe(r.get("on_time_issue", "")),
                _tfb_csv_safe(r.get("on_time_remark", "")),
                _tfb_csv_safe(r["q_safe_driving"]),
                _tfb_csv_safe(r.get("safe_driving_issue", "")),
                _tfb_csv_safe(r.get("safe_driving_remark", "")),
                _tfb_csv_safe(r["q_polite_staff"]),
                _tfb_csv_safe(r["q_sufficient_seats"]),
                _tfb_csv_safe(c_ans.get("seats_remark", "")),
                _tfb_csv_safe(r["q_changes_communicated"]),
                _tfb_csv_safe(c_ans.get("changes_remark", "")),
                _tfb_csv_safe(r.get("vehicle_damage_type", "")),
                _tfb_csv_safe(r.get("vehicle_damage_remark", "")),
                _tfb_csv_safe(r.get("vehicle_damage_image", "")),
                r["rating_overall"] if r["rating_overall"] is not None else "",
                _tfb_csv_safe(c_ans.get("overall_rating_remark", "")),
                _tfb_csv_safe(r["comments"]),
            ]
            + extra_vals
            + [
                _tfb_csv_safe(r["status"]),
                _tfb_csv_safe(r["admin_note"]),
                _tfb_csv_safe(r["reviewed_by"]),
            ]
        )
    date_str = datetime.now().strftime("%Y%m%d_%H%M%S")
    return Response(
        content=buf.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f"attachment; filename=transport_feedback_{date_str}.csv",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/transport/feedback/export-excel")
def export_transport_feedback_excel(
    fleet: Optional[str] = None,
    submission_type: Optional[str] = None,
    feedback_type: Optional[str] = None,
    status: Optional[str] = None,
    rating_bucket: Optional[str] = None,
    search: Optional[str] = None,
    month: Optional[str] = None,
    date_from: Optional[str] = None,
    date_to: Optional[str] = None,
):
    """Protected endpoint: full multi-sheet styled Excel (.xlsx) report honoring every active filter."""
    import io
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill, Alignment, Border, Side
    from openpyxl.utils import get_column_letter

    data = _query_transport_feedback_rows(
        fleet, submission_type, feedback_type, status, rating_bucket, search, month, date_from, date_to
    )
    rows = data["rows"]
    summary = data["summary"]
    master_qs = data.get("questions") or []
    builtin_keys = {"q_on_time", "q_safe_driving", "q_polite_staff", "q_sufficient_seats", "q_changes_communicated", "rating_overall", "comments"}
    extra_qs = [
        q for q in master_qs
        if q["question_key"] not in builtin_keys and not str(q.get("question_key") or "").startswith("sys_")
    ]

    wb = Workbook()
    navy_fill = PatternFill("solid", fgColor="14245C")
    gold_fill = PatternFill("solid", fgColor="F5A524")
    sub_fill = PatternFill("solid", fgColor="EEF2FF")
    alt_fill = PatternFill("solid", fgColor="F8FAFC")
    green_fill = PatternFill("solid", fgColor="E4F6EC")
    amber_fill = PatternFill("solid", fgColor="FEF3C7")
    blue_fill = PatternFill("solid", fgColor="EAF0FF")
    rose_fill = PatternFill("solid", fgColor="FDE8E8")
    thin = Side(border_style="thin", color="CBD5E1")
    grid_border = Border(left=thin, right=thin, top=thin, bottom=thin)

    # ---------------- SHEET 1: SUMMARY & FILTERS ----------------
    ws1 = wb.active
    ws1.title = "Summary & Report"
    ws1.merge_cells("A1:F1")
    ws1["A1"] = "RATHINAM GLOBAL UNIVERSITY — TRANSPORT FEEDBACK FULL REPORT"
    ws1["A1"].font = Font(bold=True, size=14, color="FFFFFF")
    ws1["A1"].fill = navy_fill
    ws1["A1"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws1.row_dimensions[1].height = 30

    ws1.merge_cells("A2:F2")
    ws1["A2"] = f"Generated on: {datetime.now().strftime('%d-%m-%Y %I:%M %p')}  |  Showing {len(rows)} filtered response(s)"
    ws1["A2"].font = Font(bold=True, size=10, color="14245C")
    ws1["A2"].fill = gold_fill
    ws1["A2"].alignment = Alignment(horizontal="left", vertical="center", indent=1)
    ws1.row_dimensions[2].height = 20

    # Applied Filters
    ws1["A4"] = "APPLIED FILTERS"
    ws1["A4"].font = Font(bold=True, size=11, color="14245C")
    filters_pairs = [
        ("Month", month if month and month != "all" else "All Months"),
        ("From Date", date_from or "—"),
        ("To Date", date_to or "—"),
        ("Fleet", fleet if fleet and fleet != "all" else "All Fleets"),
        ("Feedback Type", submission_type if submission_type and submission_type != "all" else "New & Repeated"),
        ("Status", status if status and status != "all" else "All Status"),
        ("Rating Bucket", rating_bucket if rating_bucket and rating_bucket != "all" else "All Ratings"),
        ("Search Keyword", search or "—"),
    ]
    r_cur = 5
    for k, v in filters_pairs:
        ws1.cell(r_cur, 1, k).font = Font(bold=True, size=10, color="334155")
        ws1.cell(r_cur, 1).fill = sub_fill
        ws1.cell(r_cur, 1).border = grid_border
        ws1.cell(r_cur, 2, _tfb_csv_safe(v)).font = Font(size=10, color="0F172A")
        ws1.cell(r_cur, 2).border = grid_border
        r_cur += 1

    # KPI Summary (from filtered rows)
    ws1["D4"] = "KEY SUMMARY METRICS"
    ws1["D4"].font = Font(bold=True, size=11, color="14245C")
    f_ratings = [x["rating_overall"] for x in rows if x.get("rating_overall") is not None]
    kpi_pairs = [
        ("Filtered Responses", len(rows)),
        ("Avg Overall Rating", round(sum(f_ratings) / len(f_ratings), 2) if f_ratings else 0),
        ("New Status", sum(1 for x in rows if x["status"] == "New")),
        ("Reviewed", sum(1 for x in rows if x["status"] == "Reviewed")),
        ("Completed / Closed", sum(1 for x in rows if x["status"] in ("Completed", "Resolved"))),
        ("Low Ratings (1–2 ★)", sum(1 for x in rows if x.get("rating_overall") is not None and x["rating_overall"] <= 2)),
        ("Vehicle Damages Reported", sum(1 for x in rows if (x.get("vehicle_damage_type") and x["vehicle_damage_type"] != "No") or x.get("vehicle_damage_image"))),
        ("Repeated Feedbacks", sum(1 for x in rows if x.get("submission_type") == "Repeated")),
    ]
    rk = 5
    for k, v in kpi_pairs:
        ws1.cell(rk, 4, k).font = Font(bold=True, size=10, color="334155")
        ws1.cell(rk, 4).fill = sub_fill
        ws1.cell(rk, 4).border = grid_border
        cv = ws1.cell(rk, 5, v)
        cv.font = Font(bold=True, size=11, color="14245C")
        cv.alignment = Alignment(horizontal="center")
        cv.border = grid_border
        rk += 1

    # Rating Distribution
    r_dist = 15
    ws1.cell(r_dist, 1, "RATING DISTRIBUTION").font = Font(bold=True, size=11, color="14245C")
    for ci, hdr in enumerate(["Rating", "Count", "% Share"], start=1):
        c = ws1.cell(r_dist + 1, ci, hdr)
        c.font = Font(bold=True, size=10, color="FFFFFF")
        c.fill = navy_fill
        c.alignment = Alignment(horizontal="center")
        c.border = grid_border
    total_rated = len(f_ratings)
    for idx_r, star_n in enumerate([5, 4, 3, 2, 1], start=2):
        cnt = sum(1 for x in f_ratings if x == star_n)
        pct = round((cnt / total_rated) * 100, 1) if total_rated else 0.0
        ws1.cell(r_dist + idx_r, 1, f"{star_n} Star").border = grid_border
        c2 = ws1.cell(r_dist + idx_r, 2, cnt)
        c2.alignment = Alignment(horizontal="center"); c2.border = grid_border
        c3 = ws1.cell(r_dist + idx_r, 3, f"{pct}%")
        c3.alignment = Alignment(horizontal="center"); c3.border = grid_border

    # Route-wise Summary
    r_rt = 23
    ws1.cell(r_rt, 1, "ROUTE-WISE SUMMARY").font = Font(bold=True, size=11, color="14245C")
    for ci, hdr in enumerate(["Route Name", "Responses", "Avg Rating", "Low (1–2 ★)", "Damages", "Completed"], start=1):
        c = ws1.cell(r_rt + 1, ci, hdr)
        c.font = Font(bold=True, size=10, color="FFFFFF")
        c.fill = navy_fill
        c.alignment = Alignment(horizontal="center" if ci > 1 else "left")
        c.border = grid_border
    route_map: Dict[str, List[Dict[str, Any]]] = {}
    for x in rows:
        rk_name = (x.get("route") or x.get("vehicle_no") or "UNSPECIFIED").upper()
        route_map.setdefault(rk_name, []).append(x)
    for off, (rname, items) in enumerate(sorted(route_map.items()), start=2):
        rv = [it["rating_overall"] for it in items if it.get("rating_overall") is not None]
        vals = [
            _tfb_csv_safe(rname),
            len(items),
            round(sum(rv) / len(rv), 2) if rv else 0,
            sum(1 for it in items if it.get("rating_overall") is not None and it["rating_overall"] <= 2),
            sum(1 for it in items if (it.get("vehicle_damage_type") and it["vehicle_damage_type"] != "No") or it.get("vehicle_damage_image")),
            sum(1 for it in items if it["status"] in ("Completed", "Resolved")),
        ]
        for ci, v in enumerate(vals, start=1):
            c = ws1.cell(r_rt + off, ci, v)
            c.border = grid_border
            if off % 2 == 1:
                c.fill = alt_fill
            if ci > 1:
                c.alignment = Alignment(horizontal="center")

    for col_i, w in [(1, 30), (2, 22), (3, 14), (4, 24), (5, 16), (6, 14)]:
        ws1.column_dimensions[get_column_letter(col_i)].width = w

    # ---------------- SHEET 2: FEEDBACK RESPONSES ----------------
    ws2 = wb.create_sheet(title="Feedback Responses")
    headers = (
        [
            "Ticket Ref", "Submitted Date & Time", "Type (New/Repeated)",
            "Fleet", "Bus / Vehicle No", "Route Name", "Boarding Stop",
            "Travel Date", "Student Name", "Roll No", "Email",
        ]
        + [_tfb_csv_safe(q["question_text"]) for q in extra_qs]
        + [
            "On Time?", "On-Time Issue", "On-Time Remark",
            "Safe Driving?", "Safety Issue", "Safety Remark",
            "Polite Staff?", "Sufficient Seats?", "Seats Reason",
            "Route Changes Info?", "Route Changes Reason",
            "Vehicle Damage", "Damage Remark", "Damage Image Attached", "Damage Image Path",
            "Overall Rating (1-5)", "Overall Rating Reason", "Suggestions / Comments",
            "Status", "Resolution / Admin Remark", "Reviewed / Closed By", "Closed On",
            "Confirmation Email", "Closure Email",
        ]
    )
    for ci, h_txt in enumerate(headers, start=1):
        c = ws2.cell(1, ci, h_txt)
        c.font = Font(bold=True, size=10, color="FFFFFF")
        c.fill = navy_fill
        c.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        c.border = grid_border
    ws2.row_dimensions[1].height = 28

    status_col_idx = headers.index("Status") + 1
    for r_idx, r in enumerate(rows, start=2):
        c_ans = r.get("custom_answers") or {}
        extra_vals = []
        for q in extra_qs:
            v = c_ans.get(q["question_key"], "")
            if isinstance(v, list):
                v = "; ".join(str(x) for x in v)
            extra_vals.append(_tfb_csv_safe(v))
        row_vals = (
            [
                _tfb_csv_safe(r["ticket_ref"]),
                _tfb_csv_safe((r.get("created_at") or "")[:19].replace("T", " ")),
                _tfb_csv_safe(r.get("submission_type", "")),
                _tfb_csv_safe(r.get("fleet", "")),
                _tfb_csv_safe(r.get("vehicle_no", "")),
                _tfb_csv_safe(r.get("route", "")),
                _tfb_csv_safe(r.get("boarding_point", "")),
                _tfb_csv_safe(r.get("travel_date", "")),
                _tfb_csv_safe(r.get("student_name", "")),
                _tfb_csv_safe(r.get("roll_no", "")),
                _tfb_csv_safe(r.get("email", "")),
            ]
            + extra_vals
            + [
                _tfb_csv_safe(r.get("q_on_time", "")),
                _tfb_csv_safe(r.get("on_time_issue", "")),
                _tfb_csv_safe(r.get("on_time_remark", "")),
                _tfb_csv_safe(r.get("q_safe_driving", "")),
                _tfb_csv_safe(r.get("safe_driving_issue", "")),
                _tfb_csv_safe(r.get("safe_driving_remark", "")),
                _tfb_csv_safe(r.get("q_polite_staff", "")),
                _tfb_csv_safe(r.get("q_sufficient_seats", "")),
                _tfb_csv_safe(c_ans.get("seats_remark", "")),
                _tfb_csv_safe(r.get("q_changes_communicated", "")),
                _tfb_csv_safe(c_ans.get("changes_remark", "")),
                _tfb_csv_safe(r.get("vehicle_damage_type", "") or "No"),
                _tfb_csv_safe(r.get("vehicle_damage_remark", "")),
                "Yes" if r.get("vehicle_damage_image") else "No",
                _tfb_csv_safe(r.get("vehicle_damage_image", "")),
                r["rating_overall"] if r.get("rating_overall") is not None else "",
                _tfb_csv_safe(c_ans.get("overall_rating_remark", "")),
                _tfb_csv_safe(r.get("comments", "")),
                _tfb_csv_safe(r.get("status", "")),
                _tfb_csv_safe(r.get("admin_note", "")),
                _tfb_csv_safe(r.get("reviewed_by", "")),
                _tfb_csv_safe((r.get("resolved_at") or "")[:19].replace("T", " ")),
                _tfb_csv_safe(r.get("email_status", "")),
                _tfb_csv_safe(r.get("resolution_email_status", "")),
            ]
        )
        for ci, v in enumerate(row_vals, start=1):
            c = ws2.cell(r_idx, ci, v)
            c.border = grid_border
            c.alignment = Alignment(vertical="top", wrap_text=True)
            if r_idx % 2 == 1:
                c.fill = alt_fill
            if ci == status_col_idx:
                sv = str(v).lower()
                c.fill = green_fill if sv in ("completed", "resolved") else (amber_fill if sv == "reviewed" else blue_fill)
                c.font = Font(bold=True, size=10)
            if headers[ci - 1] in ("On-Time Issue", "Safety Issue") and v:
                c.fill = rose_fill
                c.font = Font(bold=True, size=9.5, color="991B1B")

    for ci, h_txt in enumerate(headers, start=1):
        hl = str(h_txt)
        width = 16
        if any(k in hl for k in ("Remark", "Suggestions", "Email", "Route Name", "Path")):
            width = 26
        elif any(k in hl for k in ("Submitted", "Closed On", "Issue", "Damage")):
            width = 20
        elif hl in ("Ticket Ref", "Fleet", "Status", "On Time?", "Safe Driving?", "Polite Staff?", "Sufficient Seats?"):
            width = 13
        ws2.column_dimensions[get_column_letter(ci)].width = width

    ws2.freeze_panes = "A2"
    ws2.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{max(2, len(rows) + 1)}"

    out = io.BytesIO()
    wb.save(out)
    out.seek(0)
    tag = (month or date_from or datetime.now().strftime("%Y-%m")).replace("-", "")
    filename = f"transport_feedback_report_{tag}_{datetime.now().strftime('%H%M%S')}.xlsx"
    return Response(
        content=out.getvalue(),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={
            "Content-Disposition": f"attachment; filename={filename}",
            "X-Content-Type-Options": "nosniff",
        },
    )



