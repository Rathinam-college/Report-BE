"""
Transport Student Feedback — Automatic Confirmation Email (configured via backend/.env).

Required environment variables in backend/.env (NEVER commit real credentials to Git!):
  SMTP_ENABLED=true
  SMTP_HOST=smtp.gmail.com
  SMTP_PORT=587
  SMTP_ENCRYPTION=tls          # tls | ssl | none
  SMTP_USER=you@gmail.com
  SMTP_PASSWORD=your_16_char_app_password
  SMTP_FROM_NAME=Rathinam Transport Team
  SMTP_FROM_EMAIL=you@gmail.com
  SMTP_REPLY_TO=               # optional
  SMTP_CC_EMAILS=              # optional comma-separated emails
  SMTP_SUBJECT_TEMPLATE=Feedback Received ({ticket_ref}) - Rathinam Campus Transport
  SMTP_INTRO_MESSAGE=...       # optional override
  SMTP_INCLUDE_DETAILS=true
"""

import html
import os
import queue
import re
import smtplib
import ssl
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Dict, List, Optional, Tuple

from dotenv import load_dotenv
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import database as db

_ENV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".env")
load_dotenv(_ENV_PATH, override=False)

router = APIRouter(prefix="/api/transport/feedback/email-settings", tags=["Transport Feedback Email"])

_EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
_READY = False
_READY_LOCK = threading.Lock()

# Single-worker FIFO background email queue so 1,000+ simultaneous student submissions
# return immediately (<50ms) and send emails smoothly without Gmail burst throttling.
_EMAIL_QUEUE: "queue.Queue[Tuple[Any, tuple]]" = queue.Queue()
_EMAIL_WORKER_STARTED = False
_EMAIL_WORKER_LOCK = threading.Lock()
_EMAIL_PACE_SECONDS = float(os.getenv("SMTP_QUEUE_DELAY_SECONDS", "0.5"))


def _email_queue_worker() -> None:
    while True:
        fn, args = _EMAIL_QUEUE.get()
        try:
            fn(*args)
        except Exception:
            pass
        finally:
            _EMAIL_QUEUE.task_done()
            if _EMAIL_PACE_SECONDS > 0:
                time.sleep(_EMAIL_PACE_SECONDS)


def _enqueue_email_task(fn: Any, *args: Any) -> None:
    global _EMAIL_WORKER_STARTED
    if not _EMAIL_WORKER_STARTED:
        with _EMAIL_WORKER_LOCK:
            if not _EMAIL_WORKER_STARTED:
                t = threading.Thread(target=_email_queue_worker, name="feedback-email-worker", daemon=True)
                t.start()
                _EMAIL_WORKER_STARTED = True
    _EMAIL_QUEUE.put((fn, args))


def _clean_header(val: str, max_len: int = 200) -> str:
    """Strip CR/LF to prevent SMTP header injection."""
    return re.sub(r"[\r\n]+", " ", str(val or "")).strip()[:max_len]


def _is_valid_email(addr: str) -> bool:
    a = (addr or "").strip()
    return bool(a and len(a) <= 254 and _EMAIL_RE.match(a))


def _bool_env(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def _require_admin(request: Request) -> Dict[str, Any]:
    auth_u = getattr(request.state, "auth_user", None) or {}
    if not auth_u:
        raise HTTPException(status_code=401, detail="Authentication required.")
    if str(auth_u.get("role") or "").strip().lower() != "admin":
        raise HTTPException(status_code=403, detail="Only administrators can access email diagnostics.")
    return auth_u


def ensure_email_status_columns() -> None:
    global _READY
    if _READY:
        return
    with _READY_LOCK:
        if _READY:
            return
        db.execute_commit(
            """
            CREATE TABLE IF NOT EXISTS transport_feedback_email_settings (
                id INT PRIMARY KEY DEFAULT 1,
                is_enabled BOOLEAN NOT NULL DEFAULT FALSE,
                smtp_host VARCHAR(255) NOT NULL DEFAULT 'smtp.gmail.com',
                smtp_port INT NOT NULL DEFAULT 587,
                encryption VARCHAR(16) NOT NULL DEFAULT 'tls',
                smtp_username VARCHAR(255) NOT NULL DEFAULT '',
                smtp_password TEXT NOT NULL DEFAULT '',
                from_name VARCHAR(160) NOT NULL DEFAULT 'Rathinam Transport Team',
                from_email VARCHAR(255) NOT NULL DEFAULT '',
                reply_to VARCHAR(255) NOT NULL DEFAULT '',
                cc_emails TEXT NOT NULL DEFAULT '',
                subject_template VARCHAR(255) NOT NULL DEFAULT 'Feedback Received ({ticket_ref}) - Rathinam Campus Transport',
                intro_message TEXT NOT NULL DEFAULT 'Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly.',
                include_form_details BOOLEAN NOT NULL DEFAULT TRUE,
                low_score_alerts_enabled BOOLEAN NOT NULL DEFAULT TRUE,
                low_score_alert_email_1 VARCHAR(255) NOT NULL DEFAULT '',
                low_score_alert_email_2 VARCHAR(255) NOT NULL DEFAULT '',
                updated_by VARCHAR(120) NOT NULL DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS low_score_alerts_enabled BOOLEAN NOT NULL DEFAULT TRUE;
            ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS low_score_alert_email_1 VARCHAR(255) NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS low_score_alert_email_2 VARCHAR(255) NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS updated_by VARCHAR(120) NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_email_settings ADD COLUMN IF NOT EXISTS updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP;
            INSERT INTO transport_feedback_email_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_status VARCHAR(24) NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_sent_at TIMESTAMP;
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_error TEXT NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolved_at TIMESTAMP;
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_status VARCHAR(24) NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_sent_at TIMESTAMP;
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS resolution_email_error TEXT NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_status VARCHAR(24) NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_sent_at TIMESTAMP;
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS low_score_alert_error TEXT NOT NULL DEFAULT '';
            """
        )
        _READY = True


def _load_env_settings() -> Dict[str, Any]:
    """Read SMTP settings dynamically from environment / backend/.env."""
    username = _clean_header(os.getenv("SMTP_USER") or "", 255)
    # Strip spaces so pasted Google 16-character App Passwords work automatically
    password = re.sub(r"\s+", "", str(os.getenv("SMTP_PASSWORD") or ""))
    from_email = _clean_header(os.getenv("SMTP_FROM_EMAIL") or username, 255)
    port_raw = str(os.getenv("SMTP_PORT") or "587").strip()
    try:
        port = int(port_raw)
    except ValueError:
        port = 587
    enc = str(os.getenv("SMTP_ENCRYPTION") or "tls").strip().lower()
    if enc not in ("tls", "ssl", "none"):
        enc = "tls"

    has_creds = bool(username and password and _is_valid_email(from_email))
    is_enabled = _bool_env("SMTP_ENABLED", default=has_creds)

    return {
        "is_enabled": is_enabled,
        "smtp_host": _clean_header(os.getenv("SMTP_HOST") or "smtp.gmail.com", 255),
        "smtp_port": port,
        "encryption": enc,
        "smtp_username": username,
        "smtp_password": password,
        "from_name": _clean_header(os.getenv("SMTP_FROM_NAME") or "Rathinam Transport Team", 160),
        "from_email": from_email,
        "reply_to": _clean_header(os.getenv("SMTP_REPLY_TO") or "", 255),
        "cc_emails": str(os.getenv("SMTP_CC_EMAILS") or "").strip(),
        "subject_template": _clean_header(
            os.getenv("SMTP_SUBJECT_TEMPLATE") or "Feedback Received ({ticket_ref}) - Rathinam Campus Transport",
            255,
        ),
        "intro_message": str(
            os.getenv("SMTP_INTRO_MESSAGE")
            or "Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly."
        ).strip(),
        "include_form_details": _bool_env("SMTP_INCLUDE_DETAILS", default=True),
        "low_score_alerts_enabled": _bool_env("LOW_SCORE_ALERTS_ENABLED", default=True),
        "low_score_alert_email_1": _clean_header(os.getenv("LOW_SCORE_ALERT_EMAIL_1") or "", 255),
        "low_score_alert_email_2": _clean_header(os.getenv("LOW_SCORE_ALERT_EMAIL_2") or "", 255),
    }


def _render_template(template: str, ctx: Dict[str, str]) -> str:
    text = str(template or "")
    for k, v in ctx.items():
        text = text.replace("{" + k + "}", str(v or ""))
    return _clean_header(text, 240)


def _format_answer_text(val: Any, qtype: str) -> str:
    if val is None or val == "" or val == []:
        return "—"
    if isinstance(val, list):
        return ", ".join(str(x) for x in val) if val else "—"
    if qtype == "star_rating":
        try:
            n = int(val)
            return f"{'★' * n}{'☆' * max(0, 5 - n)} ({n}/5)"
        except Exception:
            return str(val)
    return str(val)


def _build_confirmation_email(
    settings: Dict[str, Any],
    submission: Dict[str, Any],
    questions: List[Dict[str, Any]],
) -> Tuple[str, str, str]:
    """Returns (subject, plain_text, html_body)."""
    ticket_ref = str(submission.get("ticket_ref") or "TFB-0000")
    sub_type = str(submission.get("submission_type") or "New Feedback")
    student_name = str(submission.get("student_name") or "Student")
    roll_no = str(submission.get("roll_no") or "")
    student_email = str(submission.get("email") or "")
    fleet = str(submission.get("fleet") or "")
    vehicle_no = str(submission.get("vehicle_no") or "Not specified")
    route = str(submission.get("route") or "—")
    boarding_point = str(submission.get("boarding_point") or "—")
    travel_date = str(submission.get("travel_date") or "—")
    submitted_at = str(submission.get("submitted_at") or datetime.now().strftime("%d-%m-%Y %I:%M %p"))
    comments = str(submission.get("comments") or "").strip()
    custom_answers = submission.get("custom_answers") or {}
    include_details = bool(settings.get("include_form_details", True))

    ctx = {
        "ticket_ref": ticket_ref,
        "name": student_name,
        "roll_no": roll_no,
        "bus": vehicle_no,
        "fleet": fleet,
        "route": route,
        "type": sub_type,
    }
    raw_tpl = str(
        settings.get("subject_template") or "Feedback Received - Rathinam Campus Transport"
    )
    # Hide internal ticket_ref counter (e.g. TFB-0014) from public student emails
    raw_tpl = re.sub(r"\s*\(\s*\{ticket_ref\}\s*\)", "", raw_tpl)
    raw_tpl = re.sub(r"\s*\{ticket_ref\}\s*", " ", raw_tpl)
    subject = _render_template(raw_tpl.strip() or "Feedback Received - Rathinam Campus Transport", ctx)
    intro_msg = str(
        settings.get("intro_message")
        or "Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly."
    ).strip()

    extra_fields = [
        ef for ef in (submission.get("extra_fields") or [])
        if isinstance(ef, dict) and ef.get("label") and ef.get("value") not in (None, "")
    ]
    on_time_issue = str(submission.get("on_time_issue") or "").strip()
    on_time_remark = str(submission.get("on_time_remark") or "").strip()
    safe_driving_issue = str(submission.get("safe_driving_issue") or "").strip()
    safe_driving_remark = str(submission.get("safe_driving_remark") or "").strip()
    seats_remark = str(custom_answers.get("seats_remark") or "").strip()
    changes_remark = str(custom_answers.get("changes_remark") or "").strip()
    overall_rating_remark = str(custom_answers.get("overall_rating_remark") or "").strip()
    damage_type = str(submission.get("vehicle_damage_type") or "").strip()
    damage_remark = str(submission.get("vehicle_damage_remark") or "").strip()
    damage_image_ref = str(submission.get("vehicle_damage_image") or "").strip()
    has_damage_photo = bool(damage_type and damage_type != "No" and damage_image_ref)

    text_lines = [
        "RATHINAM GROUP OF INSTITUTIONS — CAMPUS TRANSPORT FEEDBACK",
        "=" * 60,
        f"Hello {student_name},",
        "",
        intro_msg,
        "",
        f"Remark Type  : {sub_type}",
        f"Submitted On : {submitted_at}",
    ]
    if include_details:
        text_lines += [
            "",
            "--- BUS & STUDENT DETAILS ---",
            f"Name          : {student_name}",
            f"Roll No       : {roll_no}",
            f"Email         : {student_email}",
            f"Fleet         : {fleet}",
            f"Bus / Vehicle : {vehicle_no}",
            f"Route         : {route}",
            f"Boarding Stop : {boarding_point}",
            f"Travel Date   : {travel_date}",
        ]
        for ef in extra_fields:
            text_lines.append(f"{ef['label']:<14}: {ef['value']}")
        text_lines += [
            "",
            "--- YOUR SUBMITTED ANSWERS ---",
        ]
        for idx, q in enumerate(questions, start=1):
            qk = str(q.get("question_key") or "")
            if qk == "comments":
                continue
            qtxt = str(q.get("question_text") or qk)
            qtype = str(q.get("question_type") or "")
            ans_str = _format_answer_text(custom_answers.get(qk), qtype)
            text_lines.append(f"{idx}. {qtxt}: {ans_str}")
        if comments:
            text_lines += ["", f"Suggestions ({sub_type}): {comments}"]
        if on_time_issue:
            text_lines += [f"On-Time Issue : {on_time_issue}"]
            if on_time_remark:
                text_lines += [f"On-Time Remark: {on_time_remark}"]
        if safe_driving_issue:
            text_lines += [f"Safety Issue  : {safe_driving_issue}"]
            if safe_driving_remark:
                text_lines += [f"Safety Remark : {safe_driving_remark}"]
        if seats_remark:
            text_lines += [f"Seats Reason  : {seats_remark}"]
        if changes_remark:
            text_lines += [f"Route Info Rsn: {changes_remark}"]
        if overall_rating_remark:
            text_lines += [f"Rating Reason : {overall_rating_remark}"]
        if damage_type and damage_type != "No":
            text_lines += [f"Vehicle Damage: {damage_type}"]
            if damage_remark:
                text_lines += [f"Damage Remark : {damage_remark}"]
            if has_damage_photo:
                text_lines += ["Damage Photo  : Attached to this email"]
    text_lines += [
        "",
        "Regards,",
        str(settings.get("from_name") or "Rathinam Transport Team"),
        "Rathinam Global University",
    ]
    plain_body = "\n".join(text_lines)

    e = html.escape
    details_html = ""
    if include_details:
        meta_rows = [
            ("Student Name", student_name),
            ("Roll No", roll_no or "—"),
            ("Email", student_email or "—"),
            ("Fleet / Institution", fleet or "—"),
            ("Bus / Vehicle No", vehicle_no or "—"),
            ("Route Name", route or "—"),
            ("Boarding Point / Stop", boarding_point or "—"),
            ("Travel Date", travel_date or "—"),
        ]
        for ef in extra_fields:
            meta_rows.append((str(ef["label"]), str(ef["value"])))
        meta_rows.append(("Submitted On", submitted_at))
        meta_trs = "".join(
            f"""
            <tr>
              <td style="padding:8px 12px;border-bottom:1px solid #eef2f7;color:#64748b;font-size:13px;font-weight:600;width:38%;">{e(lbl)}</td>
              <td style="padding:8px 12px;border-bottom:1px solid #eef2f7;color:#0f172a;font-size:13px;font-weight:700;">{e(str(val))}</td>
            </tr>
            """
            for lbl, val in meta_rows
        )

        ans_trs = ""
        shown_idx = 0
        for q in questions:
            qk = str(q.get("question_key") or "")
            if qk == "comments":
                continue
            shown_idx += 1
            qtxt = str(q.get("question_text") or qk)
            qtype = str(q.get("question_type") or "")
            raw_val = custom_answers.get(qk)
            ans_txt = _format_answer_text(raw_val, qtype)

            if qtype == "star_rating" and raw_val:
                ans_cell = f'<span style="color:#d97706;font-weight:800;font-size:13px;">{e(ans_txt)}</span>'
            elif ans_txt == "Yes":
                ans_cell = '<span style="display:inline-block;padding:2px 10px;border-radius:999px;background:#e4f6ec;color:#0f6b3a;font-weight:800;font-size:12px;">Yes</span>'
            elif ans_txt == "Sometimes":
                ans_cell = '<span style="display:inline-block;padding:2px 10px;border-radius:999px;background:#fef3c7;color:#92400e;font-weight:800;font-size:12px;">Sometimes</span>'
            elif ans_txt == "No":
                ans_cell = '<span style="display:inline-block;padding:2px 10px;border-radius:999px;background:#fde8e8;color:#991b1b;font-weight:800;font-size:12px;">No</span>'
            else:
                ans_cell = f'<span style="color:#74236c;font-weight:700;font-size:13px;">{e(ans_txt)}</span>'

            ans_trs += f"""
            <tr>
              <td style="padding:9px 12px;border-bottom:1px solid #eef2f7;color:#1e293b;font-size:13px;line-height:1.4;"><strong>{shown_idx}.</strong> {e(qtxt)}</td>
              <td style="padding:9px 12px;border-bottom:1px solid #eef2f7;text-align:right;vertical-align:top;white-space:nowrap;">{ans_cell}</td>
            </tr>
            """

        extra_cards_html = ""
        if on_time_issue:
            extra_cards_html += f"""
            <div style="margin-top:12px;padding:12px 14px;background:#fffbeb;border:1px solid #fcd34d;border-left:4px solid #d97706;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#92400e;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Delay / Punctuality Issue: {e(on_time_issue)}</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(on_time_remark or 'No additional remark provided.')}</div>
            </div>
            """
        if safe_driving_issue:
            extra_cards_html += f"""
            <div style="margin-top:12px;padding:12px 14px;background:#fef2f2;border:1px solid #fca5a5;border-left:4px solid #dc2626;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#991b1b;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Safety / Driving Issue: {e(safe_driving_issue)}</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(safe_driving_remark or 'No additional remark provided.')}</div>
            </div>
            """
        if seats_remark:
            extra_cards_html += f"""
            <div style="margin-top:12px;padding:12px 14px;background:#fffbeb;border:1px solid #fcd34d;border-left:4px solid #d97706;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#92400e;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Seating Space Reason</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(seats_remark)}</div>
            </div>
            """
        if changes_remark:
            extra_cards_html += f"""
            <div style="margin-top:12px;padding:12px 14px;background:#eef2ff;border:1px solid #a5b4fc;border-left:4px solid #4f46e5;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#3730a3;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Route / Schedule Change Reason</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(changes_remark)}</div>
            </div>
            """
        if overall_rating_remark:
            extra_cards_html += f"""
            <div style="margin-top:12px;padding:12px 14px;background:#fef2f2;border:1px solid #fca5a5;border-left:4px solid #dc2626;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#991b1b;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Overall Rating Reason</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(overall_rating_remark)}</div>
            </div>
            """
        if damage_type and damage_type != "No":
            photo_html = ""
            if has_damage_photo:
                photo_html = '<div style="margin-top:10px;"><img src="cid:damage_photo" alt="Vehicle Damage Photo" style="max-width:100%;max-height:320px;border-radius:8px;border:1px solid #fdba74;display:block;" /></div>'
            extra_cards_html += f"""
            <div style="margin-top:12px;padding:12px 14px;background:#fff7ed;border:1px solid #fdba74;border-left:4px solid #ea580c;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#9a3412;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Vehicle Damage Inside / Outside: {e(damage_type)}</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(damage_remark or 'No remark provided.')}</div>
              {photo_html}
            </div>
            """

        comments_block = ""
        if comments:
            comments_block = f"""
            <div style="margin-top:16px;padding:12px 14px;background:#f8f5fa;border:1px solid #e2d4e4;border-left:4px solid #74236c;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#74236c;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Your Suggestions ({e(sub_type)})</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(comments)}</div>
            </div>
            """

        details_html = f"""
        <h3 style="margin:22px 0 8px 0;font-size:14px;font-weight:800;color:#74236c;text-transform:uppercase;letter-spacing:0.04em;">Bus &amp; Student Details</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-radius:10px;border-collapse:separate;overflow:hidden;background:#ffffff;">
          {meta_trs}
        </table>

        <h3 style="margin:22px 0 8px 0;font-size:14px;font-weight:800;color:#74236c;text-transform:uppercase;letter-spacing:0.04em;">Submitted Feedback Answers</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-radius:10px;border-collapse:separate;overflow:hidden;background:#ffffff;">
          {ans_trs}
        </table>
        {extra_cards_html}
        {comments_block}
        """

    intro_html = e(intro_msg).replace("\n", "<br>")
    from_name_safe = e(str(settings.get("from_name") or "Rathinam Transport Team"))

    html_body = f"""<!doctype html>
<html>
  <head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
  <body style="margin:0;padding:20px 12px;background:#f8f5fa;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
    <table width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;margin:0 auto;background:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #eae2ee;box-shadow:0 6px 24px rgba(116,35,108,0.08);">
      <tr>
        <td style="padding:0;height:5px;background:#74236c;font-size:0;line-height:0;">
          <table width="100%" cellpadding="0" cellspacing="0"><tr>
            <td width="25%" style="height:5px;background:#f58220;"></td>
            <td width="25%" style="height:5px;background:#1e9ad6;"></td>
            <td width="25%" style="height:5px;background:#8cb627;"></td>
            <td width="25%" style="height:5px;background:#74236c;"></td>
          </tr></table>
        </td>
      </tr>
      <tr>
        <td style="background:#74236c;padding:22px 26px;">
          <div style="font-size:11px;font-weight:800;color:#f9be7a;letter-spacing:0.08em;text-transform:uppercase;">Rathinam Global University</div>
          <div style="font-size:21px;font-weight:800;color:#ffffff;margin-top:4px;">We Received Your Feedback!</div>
          <div style="font-size:12.5px;color:#f2dfef;margin-top:3px;">Campus Transport Operations · Confirmation Copy</div>
        </td>
      </tr>
      <tr>
        <td style="padding:24px 26px;">
          <table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:18px;background:#fef1e4;border:1px solid #f5be89;border-radius:10px;">
            <tr>
              <td style="padding:12px 16px;">
                <div style="font-size:11px;font-weight:800;color:#9a4408;text-transform:uppercase;letter-spacing:0.05em;">Submission Status</div>
                <div style="font-size:18px;font-weight:900;color:#0f6b3a;margin-top:2px;">Received ✓</div>
              </td>
              <td style="padding:12px 16px;text-align:right;vertical-align:middle;">
                <span style="display:inline-block;padding:4px 11px;border-radius:999px;background:#74236c;color:#f9be7a;font-size:11.5px;font-weight:800;">{e(sub_type)}</span>
              </td>
            </tr>
          </table>

          <p style="margin:0 0 10px 0;font-size:14.5px;font-weight:700;color:#74236c;">Hello {e(student_name)},</p>
          <p style="margin:0;font-size:13.5px;color:#334155;line-height:1.6;">{intro_html}</p>

          {details_html}

          <p style="margin:24px 0 0 0;font-size:13px;color:#475569;line-height:1.5;">
            Warm regards,<br>
            <strong style="color:#74236c;">{from_name_safe}</strong><br>
            Rathinam Global University
          </p>
        </td>
      </tr>
      <tr>
        <td style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:14px 26px;text-align:center;font-size:11.5px;color:#64748b;">
          This is an automated confirmation email containing a copy of your submitted feedback.
        </td>
      </tr>
    </table>
  </body>
</html>"""
    return subject, plain_body, html_body


def _resolve_damage_image_bytes(image_ref: str) -> Optional[Tuple[bytes, str, str]]:
    """Safely load uploaded vehicle damage photo bytes from backend/media/transport/feedback_damage/."""
    prefix = "/api/transport/feedback/damage-image/"
    ref = str(image_ref or "").strip()
    if not ref.startswith(prefix):
        return None
    fname = ref[len(prefix):]
    if not re.match(r"^damage_[0-9_]+_[a-f0-9]+\.(jpg|jpeg|png|webp)$", fname):
        return None
    media_root = os.path.realpath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "media", "transport", "feedback_damage")
    )
    target = os.path.realpath(os.path.join(media_root, fname))
    try:
        if os.path.commonpath((media_root, target)) != media_root or not os.path.isfile(target):
            return None
    except ValueError:
        return None
    if os.path.getsize(target) > 5 * 1024 * 1024:
        return None
    ext = os.path.splitext(fname)[1].lower()
    subtype = "jpeg" if ext in (".jpg", ".jpeg") else ("webp" if ext == ".webp" else "png")
    with open(target, "rb") as fh:
        return fh.read(), subtype, fname


def _send_via_smtp(
    settings: Dict[str, Any],
    to_email: str,
    subject: str,
    plain_body: str,
    html_body: str,
    cc_list: Optional[List[str]] = None,
    inline_image: Optional[Tuple[bytes, str, str]] = None,
) -> None:
    host = _clean_header(settings.get("smtp_host") or "", 200)
    port = int(settings.get("smtp_port") or 587)
    enc = str(settings.get("encryption") or "tls").strip().lower()
    username = _clean_header(settings.get("smtp_username") or "", 200)
    password = str(settings.get("smtp_password") or "")
    from_name = _clean_header(settings.get("from_name") or "Rathinam Transport Team", 120)
    from_email = _clean_header(settings.get("from_email") or username, 200)
    reply_to = _clean_header(settings.get("reply_to") or "", 200)

    if not host:
        raise ValueError("SMTP_HOST is not configured in .env.")
    if not _is_valid_email(from_email):
        raise ValueError("Valid SMTP_FROM_EMAIL or SMTP_USER is required in .env.")
    if not _is_valid_email(to_email):
        raise ValueError(f"Invalid recipient email: {to_email}")

    msg = EmailMessage()
    msg["Subject"] = _clean_header(subject, 240)
    msg["From"] = formataddr((from_name, from_email))
    msg["To"] = to_email.strip()
    if reply_to and _is_valid_email(reply_to):
        msg["Reply-To"] = reply_to

    recipients = [to_email.strip()]
    if cc_list:
        valid_cc = [c for c in cc_list if _is_valid_email(c) and c.lower() != to_email.strip().lower()]
        if valid_cc:
            msg["Cc"] = ", ".join(valid_cc)
            recipients.extend(valid_cc)

    msg.set_content(plain_body)
    msg.add_alternative(html_body, subtype="html")
    if inline_image:
        img_bytes, img_subtype, img_fname = inline_image
        html_part = msg.get_payload()[1]
        html_part.add_related(img_bytes, maintype="image", subtype=img_subtype, cid="<damage_photo>", filename=img_fname)

    ssl_ctx = ssl.create_default_context()
    attempts: List[Tuple[int, str]] = [(port, enc)]
    # Fall back immediately between Gmail 587/TLS and 465/SSL (many VPS/cloud hosts block one port)
    if host.lower() == "smtp.gmail.com" and port == 587 and enc == "tls":
        attempts.append((465, "ssl"))
    elif host.lower() == "smtp.gmail.com" and port == 465 and enc == "ssl":
        attempts.append((587, "tls"))
    else:
        attempts.append((port, enc))

    last_err: Optional[Exception] = None
    for idx, (try_port, try_enc) in enumerate(attempts):
        if idx > 0:
            time.sleep(0.6)
        try:
            if try_enc == "ssl":
                with smtplib.SMTP_SSL(host, try_port, timeout=12, context=ssl_ctx) as server:
                    server.ehlo()
                    if username and password:
                        server.login(username, password)
                    server.send_message(msg, to_addrs=recipients)
            else:
                with smtplib.SMTP(host, try_port, timeout=12) as server:
                    server.ehlo()
                    if try_enc == "tls":
                        server.starttls(context=ssl_ctx)
                        server.ehlo()
                    if username and password:
                        server.login(username, password)
                    server.send_message(msg, to_addrs=recipients)
            return
        except (smtplib.SMTPServerDisconnected, ConnectionResetError, TimeoutError, OSError) as ex:
            last_err = ex
            continue
    if last_err is not None:
        raise last_err


def _update_response_email_status(response_id: int, status: str, err: str = "") -> None:
    try:
        ensure_email_status_columns()
        if status == "sent":
            db.execute_commit(
                """
                UPDATE transport_feedback_responses
                SET email_status = 'sent', email_sent_at = CURRENT_TIMESTAMP, email_error = ''
                WHERE id = %s;
                """,
                (response_id,),
            )
        else:
            db.execute_commit(
                """
                UPDATE transport_feedback_responses
                SET email_status = %s, email_error = %s
                WHERE id = %s;
                """,
                (status[:24], str(err or "")[:400], response_id),
            )
    except Exception:
        pass


def _load_db_row() -> Optional[Dict[str, Any]]:
    try:
        ensure_email_status_columns()
        return db.execute_query(
            """
            SELECT id, is_enabled, smtp_host, smtp_port, encryption,
                   smtp_username, smtp_password, from_name, from_email,
                   reply_to, cc_emails, subject_template, intro_message,
                   include_form_details,
                   low_score_alerts_enabled, low_score_alert_email_1, low_score_alert_email_2,
                   updated_by, updated_at
            FROM transport_feedback_email_settings
            WHERE id = 1;
            """,
            fetch_all=False,
        )
    except Exception:
        return None


def _load_effective_settings() -> Dict[str, Any]:
    """
    One-time Admin DB configuration takes priority (no SSH / restart needed on live),
    falling back to backend/.env when DB credentials have not been saved yet.
    """
    env_cfg = _load_env_settings()
    row = _load_db_row()
    if row:
        db_user = _clean_header(row.get("smtp_username") or "", 255)
        db_pass = re.sub(r"\s+", "", str(row.get("smtp_password") or ""))
        db_from = _clean_header(row.get("from_email") or db_user, 255)
        if db_user and db_pass:
            port_val = int(row.get("smtp_port") or 587)
            enc_val = str(row.get("encryption") or "tls").strip().lower()
            if enc_val not in ("tls", "ssl", "none"):
                enc_val = "tls"
            ua = row.get("updated_at")
            return {
                "is_enabled": bool(row.get("is_enabled")),
                "smtp_host": _clean_header(row.get("smtp_host") or "smtp.gmail.com", 255),
                "smtp_port": port_val,
                "encryption": enc_val,
                "smtp_username": db_user,
                "smtp_password": db_pass,
                "from_name": _clean_header(row.get("from_name") or "Rathinam Transport Team", 160),
                "from_email": db_from,
                "reply_to": _clean_header(row.get("reply_to") or "", 255),
                "cc_emails": str(row.get("cc_emails") or "").strip(),
                "subject_template": _clean_header(
                    row.get("subject_template") or "Feedback Received ({ticket_ref}) - Rathinam Campus Transport",
                    255,
                ),
                "intro_message": str(
                    row.get("intro_message")
                    or "Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly."
                ).strip(),
                "include_form_details": bool(row.get("include_form_details", True)),
                "low_score_alerts_enabled": bool(row.get("low_score_alerts_enabled", True)),
                "low_score_alert_email_1": _clean_header(row.get("low_score_alert_email_1") or "", 255),
                "low_score_alert_email_2": _clean_header(row.get("low_score_alert_email_2") or "", 255),
                "source": "db",
                "updated_by": str(row.get("updated_by") or ""),
                "updated_at": ua.isoformat() if ua else "",
            }

    if row:
        env_cfg["low_score_alerts_enabled"] = bool(row.get("low_score_alerts_enabled", True))
        env_a1 = _clean_header(row.get("low_score_alert_email_1") or "", 255)
        env_a2 = _clean_header(row.get("low_score_alert_email_2") or "", 255)
        if env_a1:
            env_cfg["low_score_alert_email_1"] = env_a1
        if env_a2:
            env_cfg["low_score_alert_email_2"] = env_a2

    env_has_creds = bool(env_cfg["smtp_username"] and env_cfg["smtp_password"] and _is_valid_email(env_cfg["from_email"]))
    env_cfg["source"] = "env" if env_has_creds else "none"
    env_cfg["updated_by"] = ""
    env_cfg["updated_at"] = ""
    return env_cfg


def _mask_settings_response(s: Dict[str, Any]) -> Dict[str, Any]:
    has_pw = bool(s.get("smtp_password"))
    return {
        "is_enabled": bool(s.get("is_enabled")),
        "configured": bool(s.get("smtp_username") and has_pw and _is_valid_email(s.get("from_email") or "")),
        "smtp_host": str(s.get("smtp_host") or "smtp.gmail.com"),
        "smtp_port": int(s.get("smtp_port") or 587),
        "encryption": str(s.get("encryption") or "tls"),
        "smtp_username": str(s.get("smtp_username") or ""),
        "has_password": has_pw,
        "from_name": str(s.get("from_name") or "Rathinam Transport Team"),
        "from_email": str(s.get("from_email") or ""),
        "reply_to": str(s.get("reply_to") or ""),
        "cc_emails": str(s.get("cc_emails") or ""),
        "subject_template": str(s.get("subject_template") or "Feedback Received ({ticket_ref}) - Rathinam Campus Transport"),
        "intro_message": str(s.get("intro_message") or ""),
        "include_form_details": bool(s.get("include_form_details", True)),
        "low_score_alerts_enabled": bool(s.get("low_score_alerts_enabled", True)),
        "low_score_alert_email_1": str(s.get("low_score_alert_email_1") or ""),
        "low_score_alert_email_2": str(s.get("low_score_alert_email_2") or ""),
        "source": str(s.get("source") or "none"),
        "updated_by": str(s.get("updated_by") or ""),
        "updated_at": str(s.get("updated_at") or ""),
    }


def _send_student_confirmation_email_now(
    response_id: int,
    submission: Dict[str, Any],
    questions: List[Dict[str, Any]],
) -> None:
    """Actual SMTP worker call for student confirmation email (runs serialized via FIFO queue)."""
    try:
        settings = _load_effective_settings()
        if not settings.get("is_enabled"):
            _update_response_email_status(response_id, "disabled")
            return
        if not settings.get("smtp_username") or not settings.get("smtp_password"):
            _update_response_email_status(response_id, "unconfigured", "Configure SMTP settings in Admin → Email Settings.")
            return

        student_email = str(submission.get("email") or "").strip()
        if not _is_valid_email(student_email):
            _update_response_email_status(response_id, "skipped", "Invalid or empty student email.")
            return

        cc_list: List[str] = []
        raw_cc = str(settings.get("cc_emails") or "").strip()
        if raw_cc:
            cc_list = [p.strip() for p in re.split(r"[,;\s]+", raw_cc) if _is_valid_email(p.strip())]

        subject, plain_body, html_body = _build_confirmation_email(settings, submission, questions)
        inline_img = None
        dmg_t = str(submission.get("vehicle_damage_type") or "").strip()
        if dmg_t and dmg_t != "No" and submission.get("vehicle_damage_image"):
            inline_img = _resolve_damage_image_bytes(str(submission.get("vehicle_damage_image") or ""))
        _send_via_smtp(settings, student_email, subject, plain_body, html_body, cc_list=cc_list, inline_image=inline_img)
        _update_response_email_status(response_id, "sent")
    except Exception as ex:
        _update_response_email_status(response_id, "failed", str(ex))


def send_student_confirmation_email_bg(
    response_id: int,
    submission: Dict[str, Any],
    questions: List[Dict[str, Any]],
) -> None:
    """Enqueue confirmation email on the serialized FIFO worker (non-blocking for 1,000+ bursts)."""
    _enqueue_email_task(_send_student_confirmation_email_now, response_id, submission, questions)


def _update_resolution_email_status(response_id: int, status: str, err: str = "") -> None:
    try:
        ensure_email_status_columns()
        if status == "sent":
            db.execute_commit(
                """
                UPDATE transport_feedback_responses
                SET resolution_email_status = 'sent', resolution_email_sent_at = CURRENT_TIMESTAMP, resolution_email_error = ''
                WHERE id = %s;
                """,
                (response_id,),
            )
        else:
            db.execute_commit(
                """
                UPDATE transport_feedback_responses
                SET resolution_email_status = %s, resolution_email_error = %s
                WHERE id = %s;
                """,
                (status[:24], str(err or "")[:400], response_id),
            )
    except Exception:
        pass


def send_resolution_email_sync(response_id: int, record: Dict[str, Any]) -> Dict[str, str]:
    """Synchronously send 'Feedback Completed / Issue Closed' email and return exact {status, error}."""
    try:
        settings = _load_effective_settings()
        if not settings.get("is_enabled"):
            err = "Email sending is disabled in Admin → Email Settings."
            _update_resolution_email_status(response_id, "disabled", err)
            return {"status": "disabled", "error": err}
        if not settings.get("smtp_username") or not settings.get("smtp_password"):
            err = "SMTP credentials are not configured in Admin → Email Settings."
            _update_resolution_email_status(response_id, "unconfigured", err)
            return {"status": "unconfigured", "error": err}

        student_email = str(record.get("email") or "").strip()
        if not _is_valid_email(student_email):
            err = "Invalid or empty student email address."
            _update_resolution_email_status(response_id, "skipped", err)
            return {"status": "skipped", "error": err}

        ticket_ref = str(record.get("ticket_ref") or f"TFB-{response_id:04d}")
        student_name = str(record.get("student_name") or "Student")
        route = str(record.get("route") or "—")
        vehicle_no = str(record.get("vehicle_no") or "—")
        fleet = str(record.get("fleet") or "University")
        status_label = str(record.get("status_label") or "Completed")
        resolution_remark = str(record.get("admin_note") or "").strip()
        closed_by = str(record.get("reviewed_by") or "Transport Operations Team")
        closed_at = str(record.get("closed_at") or datetime.now().strftime("%d-%m-%Y %I:%M %p"))
        comments = str(record.get("comments") or "").strip()
        ot_issue = str(record.get("on_time_issue") or "").strip()
        sd_issue = str(record.get("safe_driving_issue") or "").strip()
        dmg_type = str(record.get("vehicle_damage_type") or "").strip()
        from_name = str(settings.get("from_name") or "Rathinam Transport Team")

        subject = _clean_header("Feedback Completed - Action Taken Update | Rathinam Transport", 240)

        text_lines = [
            "RATHINAM GROUP OF INSTITUTIONS — TRANSPORT FEEDBACK CLOSED",
            "=" * 60,
            f"Hello {student_name},",
            "",
            f"Your transport feedback has been reviewed and marked as {status_label}.",
            "",
            f"Status         : {status_label}",
            f"Route / Fleet  : {route} ({fleet})",
            f"Bus / Vehicle  : {vehicle_no}",
            f"Closed By      : {closed_by}",
            f"Closed On      : {closed_at}",
            "",
            "--- ACTION TAKEN / RESOLUTION REMARK ---",
            resolution_remark or "Issue addressed and closed by the transport operations team.",
        ]
        if ot_issue:
            text_lines.append(f"Reported Delay Issue  : {ot_issue}")
        if sd_issue:
            text_lines.append(f"Reported Safety Issue : {sd_issue}")
        if dmg_type and dmg_type != "No":
            text_lines.append(f"Reported Damage       : {dmg_type}")
        if comments:
            text_lines += ["", f"Your Original Suggestion: {comments}"]
        text_lines += ["", "Thank you for helping us improve campus transport!", "", f"Regards,\n{from_name}\nRathinam Global University"]
        plain_body = "\n".join(text_lines)

        e = html.escape
        summary_rows = [
            ("Status", status_label),
            ("Route Name", route),
            ("Fleet / Bus No", f"{fleet} · {vehicle_no}" if vehicle_no and vehicle_no != "—" else fleet),
            ("Closed By", closed_by),
            ("Closed On", closed_at),
        ]
        if ot_issue:
            summary_rows.append(("Reported Delay Issue", ot_issue))
        if sd_issue:
            summary_rows.append(("Reported Safety Issue", sd_issue))
        if dmg_type and dmg_type != "No":
            summary_rows.append(("Reported Damage", dmg_type))

        meta_trs = "".join(
            f"""
            <tr>
              <td style="padding:8px 12px;border-bottom:1px solid #eef2f7;color:#64748b;font-size:13px;font-weight:600;width:38%;">{e(k)}</td>
              <td style="padding:8px 12px;border-bottom:1px solid #eef2f7;color:#0f172a;font-size:13px;font-weight:700;">{e(str(v))}</td>
            </tr>
            """
            for k, v in summary_rows
        )

        orig_comment_html = (
            f"""
            <div style="margin-top:14px;padding:11px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#64748b;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:3px;">Your Original Suggestion</div>
              <div style="font-size:13px;color:#334155;line-height:1.5;white-space:pre-wrap;">{e(comments)}</div>
            </div>
            """
            if comments else ""
        )

        html_body = f"""<!doctype html>
<html>
  <head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
  <body style="margin:0;padding:20px 12px;background:#f0fdf4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
    <table width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;margin:0 auto;background:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #bbf7d0;box-shadow:0 6px 24px rgba(15,107,58,0.08);">
      <tr>
        <td style="background:#0f6b3a;padding:22px 26px;">
          <div style="font-size:11px;font-weight:800;color:#bbf7d0;letter-spacing:0.08em;text-transform:uppercase;">Rathinam Global University · Campus Transport</div>
          <div style="font-size:21px;font-weight:800;color:#ffffff;margin-top:4px;">Your Feedback Is Marked {e(status_label)} ✓</div>
          <div style="font-size:12.5px;color:#dcfce7;margin-top:3px;">Action Taken &amp; Closure Update</div>
        </td>
      </tr>
      <tr>
        <td style="padding:24px 26px;">
          <p style="margin:0 0 10px 0;font-size:14.5px;font-weight:700;color:#0f172a;">Hello {e(student_name)},</p>
          <p style="margin:0 0 16px 0;font-size:13.5px;color:#334155;line-height:1.6;">
            Thank you for reaching out to us. Our transport operations team has reviewed your feedback and marked it as <strong>{e(status_label)}</strong>.
          </p>

          <div style="margin-bottom:18px;padding:14px 16px;background:#ecfdf5;border:1.5px solid #86efac;border-left:5px solid #16a34a;border-radius:10px;">
            <div style="font-size:11px;font-weight:800;color:#0f6b3a;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:5px;">Resolution / Action Taken Remark</div>
            <div style="font-size:13.5px;color:#0f172a;line-height:1.55;white-space:pre-wrap;font-weight:600;">{e(resolution_remark or 'Issue addressed and closed by the transport operations team.')}</div>
          </div>

          <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-radius:10px;border-collapse:separate;overflow:hidden;background:#ffffff;">
            {meta_trs}
          </table>

          {orig_comment_html}

          <p style="margin:22px 0 0 0;font-size:13px;color:#475569;line-height:1.5;">
            Warm regards,<br>
            <strong style="color:#0f6b3a;">{e(from_name)}</strong><br>
            Rathinam Global University
          </p>
        </td>
      </tr>
      <tr>
        <td style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:13px 26px;text-align:center;font-size:11.5px;color:#64748b;">
          This is an automated closure notification for your campus transport feedback.
        </td>
      </tr>
    </table>
  </body>
</html>"""

        cc_list: List[str] = []
        raw_cc = str(settings.get("cc_emails") or "").strip()
        if raw_cc:
            cc_list = [p.strip() for p in re.split(r"[,;\s]+", raw_cc) if _is_valid_email(p.strip())]

        _send_via_smtp(settings, student_email, subject, plain_body, html_body, cc_list=cc_list)
        _update_resolution_email_status(response_id, "sent")
        return {"status": "sent", "error": ""}
    except Exception as ex:
        err_txt = str(ex)[:400]
        _update_resolution_email_status(response_id, "failed", err_txt)
        return {"status": "failed", "error": err_txt}


def send_resolution_email_bg(response_id: int, record: Dict[str, Any]) -> None:
    """Backward-compatible wrapper that runs send_resolution_email_sync."""
    send_resolution_email_sync(response_id, record)


def _update_hostel_resolution_email_status(response_id: int, status: str, err: str = "") -> None:
    try:
        if status == "sent":
            db.execute_commit(
                """
                UPDATE hostel_feedback_responses
                SET resolution_email_status = 'sent', resolution_email_sent_at = CURRENT_TIMESTAMP, resolution_email_error = ''
                WHERE id = %s;
                """,
                (response_id,),
            )
        else:
            db.execute_commit(
                """
                UPDATE hostel_feedback_responses
                SET resolution_email_status = %s, resolution_email_error = %s
                WHERE id = %s;
                """,
                (status[:24], str(err or "")[:400], response_id),
            )
    except Exception:
        pass


def send_hostel_resolution_email_sync(response_id: int, record: Dict[str, Any]) -> Dict[str, str]:
    """Synchronously send 'Hostel Feedback Completed' email using the shared SMTP configuration."""
    try:
        settings = _load_effective_settings()
        if not settings.get("is_enabled"):
            err = "Email sending is disabled in Admin → Email Settings."
            _update_hostel_resolution_email_status(response_id, "disabled", err)
            return {"status": "disabled", "error": err}
        if not settings.get("smtp_username") or not settings.get("smtp_password"):
            err = "SMTP credentials are not configured in Admin → Email Settings."
            _update_hostel_resolution_email_status(response_id, "unconfigured", err)
            return {"status": "unconfigured", "error": err}

        student_email = str(record.get("email") or "").strip()
        if not _is_valid_email(student_email):
            err = "Invalid or empty student email address."
            _update_hostel_resolution_email_status(response_id, "skipped", err)
            return {"status": "skipped", "error": err}

        ticket_ref = str(record.get("ticket_ref") or f"HFB-{response_id:04d}")
        student_name = str(record.get("student_name") or "Student")
        category = str(record.get("hostel_category") or "Hostel")
        hostel_name = str(record.get("hostel_name") or "—")
        room_no = str(record.get("room_no") or "—")
        status_label = str(record.get("status_label") or "Completed")
        resolution_remark = str(record.get("admin_note") or "").strip()
        closed_by = str(record.get("reviewed_by") or "Hostel Operations Team")
        closed_at = str(record.get("closed_at") or datetime.now().strftime("%d-%m-%Y %I:%M %p"))
        comments = str(record.get("comments") or "").strip()
        from_name = "Rathinam Hostel Team"

        subject = _clean_header("Hostel Feedback Completed - Action Taken Update | Rathinam Hostel", 240)
        plain_body = "\n".join([
            "RATHINAM GROUP OF INSTITUTIONS — HOSTEL FEEDBACK CLOSED",
            "=" * 60,
            f"Hello {student_name},",
            "",
            f"Your hostel feedback has been reviewed and marked as {status_label}.",
            "",
            f"Status       : {status_label}",
            f"Hostel       : {category} Hostel — {hostel_name}",
            f"Room No      : {room_no}",
            f"Closed By    : {closed_by}",
            f"Closed On    : {closed_at}",
            "",
            "--- ACTION TAKEN / RESOLUTION REMARK ---",
            resolution_remark or "Issue addressed and closed by the hostel operations team.",
            *(["", f"Your Original Suggestion: {comments}"] if comments else []),
            "",
            f"Regards,\n{from_name}\nRathinam Global University",
        ])

        e = html.escape
        orig_html = (
            f'<div style="margin-top:14px;padding:11px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-radius:8px;">'
            f'<div style="font-size:11px;font-weight:800;color:#64748b;text-transform:uppercase;margin-bottom:3px;">Your Original Suggestion</div>'
            f'<div style="font-size:13px;color:#334155;white-space:pre-wrap;">{e(comments)}</div></div>'
            if comments else ""
        )
        rows_html = "".join(
            f'<tr><td style="padding:8px 12px;border-bottom:1px solid #eef2f7;color:#64748b;font-size:13px;font-weight:600;width:38%;">{e(k)}</td>'
            f'<td style="padding:8px 12px;border-bottom:1px solid #eef2f7;color:#0f172a;font-size:13px;font-weight:700;">{e(str(v))}</td></tr>'
            for k, v in [
                ("Status", status_label),
                ("Hostel", f"{category} Hostel — {hostel_name}"),
                ("Room No", room_no or "—"),
                ("Closed By", closed_by),
                ("Closed On", closed_at),
            ]
        )
        html_body = f"""<!doctype html>
<html>
  <head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
  <body style="margin:0;padding:20px 12px;background:#f0fdf4;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
    <table width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;margin:0 auto;background:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #bbf7d0;">
      <tr>
        <td style="background:#0f6b3a;padding:22px 26px;">
          <div style="font-size:11px;font-weight:800;color:#bbf7d0;letter-spacing:0.08em;text-transform:uppercase;">Rathinam Global University · Hostel Welfare</div>
          <div style="font-size:21px;font-weight:800;color:#ffffff;margin-top:4px;">Your Feedback Is Marked {e(status_label)} ✓</div>
          <div style="font-size:12.5px;color:#dcfce7;margin-top:3px;">Action Taken &amp; Closure Update</div>
        </td>
      </tr>
      <tr>
        <td style="padding:24px 26px;">
          <p style="margin:0 0 10px 0;font-size:14.5px;font-weight:700;color:#0f172a;">Hello {e(student_name)},</p>
          <p style="margin:0 0 16px 0;font-size:13.5px;color:#334155;line-height:1.6;">
            Our hostel operations team has reviewed your feedback and marked it as <strong>{e(status_label)}</strong>.
          </p>
          <div style="margin-bottom:18px;padding:14px 16px;background:#ecfdf5;border:1.5px solid #86efac;border-left:5px solid #16a34a;border-radius:10px;">
            <div style="font-size:11px;font-weight:800;color:#0f6b3a;text-transform:uppercase;margin-bottom:5px;">Resolution / Action Taken Remark</div>
            <div style="font-size:13.5px;color:#0f172a;line-height:1.55;white-space:pre-wrap;font-weight:600;">{e(resolution_remark or 'Issue addressed and closed by the hostel operations team.')}</div>
          </div>
          <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-radius:10px;border-collapse:separate;overflow:hidden;">{rows_html}</table>
          {orig_html}
          <p style="margin:22px 0 0 0;font-size:13px;color:#475569;">Warm regards,<br><strong style="color:#0f6b3a;">{e(from_name)}</strong><br>Rathinam Global University</p>
        </td>
      </tr>
    </table>
  </body>
</html>"""

        cc_list: List[str] = []
        raw_cc = str(settings.get("cc_emails") or "").strip()
        if raw_cc:
            cc_list = [p.strip() for p in re.split(r"[,;\s]+", raw_cc) if _is_valid_email(p.strip())]

        _send_via_smtp(settings, student_email, subject, plain_body, html_body, cc_list=cc_list)
        _update_hostel_resolution_email_status(response_id, "sent")
        return {"status": "sent", "error": ""}
    except Exception as ex:
        err_txt = str(ex)[:400]
        _update_hostel_resolution_email_status(response_id, "failed", err_txt)
        return {"status": "failed", "error": err_txt}


def _update_low_score_alert_status(response_id: int, status: str, err: str = "") -> None:
    try:
        ensure_email_status_columns()
        if status == "sent":
            db.execute_commit(
                """
                UPDATE transport_feedback_responses
                SET low_score_alert_status = 'sent', low_score_alert_sent_at = CURRENT_TIMESTAMP, low_score_alert_error = ''
                WHERE id = %s;
                """,
                (response_id,),
            )
        else:
            db.execute_commit(
                """
                UPDATE transport_feedback_responses
                SET low_score_alert_status = %s, low_score_alert_error = %s
                WHERE id = %s;
                """,
                (status[:24], str(err or "")[:400], response_id),
            )
    except Exception:
        pass


def find_low_score_items(
    submission: Dict[str, Any],
    questions: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Return all numeric rating items scored <= 2 (1 or 2 stars) on a feedback submission."""
    ca = submission.get("custom_answers") or {}
    if not isinstance(ca, dict):
        ca = {}

    q_map: Dict[str, Dict[str, Any]] = {}
    for q in (questions or []):
        qk = str(q.get("question_key") or "").strip()
        if qk:
            q_map[qk] = q

    default_labels = {
        "rating_overall": "Overall Satisfaction",
        "q_on_time": "Does the bus arrive and leave on time every day?",
        "q_safe_driving": "Do you feel safe during travel with proper driving and discipline maintained?",
        "q_polite_staff": "Are the driver and attender Polite and professional in their behaviour?",
        "q_sufficient_seats": "Do you get sufficient seating space available for all passengers every day?",
        "q_changes_communicated": "If any route or schedule changes communicated clearly and in advance?",
    }

    keys_to_check: List[str] = ["rating_overall"]
    for q in (questions or []):
        qk = str(q.get("question_key") or "").strip()
        if qk and qk not in keys_to_check and (
            q.get("question_type") == "star_rating" or qk in default_labels
        ):
            keys_to_check.append(qk)
    for dk in default_labels:
        if dk not in keys_to_check:
            keys_to_check.append(dk)

    low_items: List[Dict[str, Any]] = []
    seen = set()
    for qk in keys_to_check:
        if qk in seen:
            continue
        raw = ca.get(qk)
        if raw is None or raw == "":
            raw = submission.get(qk)
        if raw is None or raw == "" or isinstance(raw, (bool, list, dict)):
            continue
        s_raw = str(raw).strip()
        if not re.match(r"^[1-5](\.0+)?$", s_raw):
            continue
        score = int(float(s_raw))
        if 1 <= score <= 2:
            seen.add(qk)
            lbl = str((q_map.get(qk) or {}).get("question_text") or default_labels.get(qk) or qk)
            low_items.append({"key": qk, "label": lbl, "score": score})
    return low_items


def _send_low_score_alert_email_now(
    response_id: int,
    submission: Dict[str, Any],
    questions: List[Dict[str, Any]],
) -> None:
    """Actual SMTP worker call for low-score admin alerts (runs serialized via FIFO queue)."""
    try:
        low_items = find_low_score_items(submission, questions)
        if not low_items:
            return

        settings = _load_effective_settings()
        if not settings.get("is_enabled") or not settings.get("low_score_alerts_enabled", True):
            _update_low_score_alert_status(response_id, "disabled")
            return
        if not settings.get("smtp_username") or not settings.get("smtp_password"):
            _update_low_score_alert_status(response_id, "unconfigured", "Configure SMTP settings in Admin → Email Settings.")
            return

        recipients: List[str] = []
        for raw_addr in (
            settings.get("low_score_alert_email_1"),
            settings.get("low_score_alert_email_2"),
        ):
            addr = str(raw_addr or "").strip()
            if _is_valid_email(addr) and addr.lower() not in [r.lower() for r in recipients]:
                recipients.append(addr)

        if not recipients:
            _update_low_score_alert_status(response_id, "skipped", "No low-score alert recipient emails configured.")
            return

        ticket_ref = str(submission.get("ticket_ref") or f"TFB-{response_id:04d}")
        sub_type = str(submission.get("submission_type") or "New Feedback")
        student_name = str(submission.get("student_name") or "Student")
        roll_no = str(submission.get("roll_no") or "—")
        student_email = str(submission.get("email") or "—")
        fleet = str(submission.get("fleet") or "University")
        vehicle_no = str(submission.get("vehicle_no") or "—")
        route = str(submission.get("route") or "—")
        boarding_point = str(submission.get("boarding_point") or "—")
        travel_date = str(submission.get("travel_date") or "—")
        submitted_at = str(submission.get("submitted_at") or datetime.now().strftime("%d-%m-%Y %I:%M %p"))
        comments = str(submission.get("comments") or "").strip()
        ca = submission.get("custom_answers") or {}
        if not isinstance(ca, dict):
            ca = {}

        on_time_issue = str(submission.get("on_time_issue") or "").strip()
        on_time_remark = str(submission.get("on_time_remark") or "").strip()
        safe_driving_issue = str(submission.get("safe_driving_issue") or "").strip()
        safe_driving_remark = str(submission.get("safe_driving_remark") or "").strip()
        seats_remark = str(ca.get("seats_remark") or "").strip()
        changes_remark = str(ca.get("changes_remark") or "").strip()
        overall_rating_remark = str(ca.get("overall_rating_remark") or "").strip()
        damage_type = str(submission.get("vehicle_damage_type") or "").strip()
        damage_remark = str(submission.get("vehicle_damage_remark") or "").strip()
        damage_image_ref = str(submission.get("vehicle_damage_image") or "").strip()
        has_damage_photo = bool(damage_type and damage_type != "No" and damage_image_ref)
        extra_fields = [
            ef for ef in (submission.get("extra_fields") or [])
            if isinstance(ef, dict) and ef.get("label") and ef.get("value") not in (None, "")
        ]
        min_score = min(item["score"] for item in low_items)
        from_name = str(settings.get("from_name") or "Rathinam Transport Team")

        subject = _clean_header(
            f"[LOW SCORE ALERT {min_score}/5] {ticket_ref} · {route} - Rathinam Transport Feedback",
            240,
        )

        text_lines = [
            "URGENT: LOW-SCORE TRANSPORT FEEDBACK ALERT (SCORE <= 2/5)",
            "=" * 60,
            f"Ticket Ref   : {ticket_ref} ({sub_type})",
            f"Submitted On : {submitted_at}",
            f"Lowest Score : {min_score} / 5",
            "",
            "--- LOW-SCORED ITEM(S) ---",
        ]
        for li in low_items:
            text_lines.append(f"- {li['label']}: {li['score']} / 5")
        text_lines += [
            "",
            "--- STUDENT & ROUTE DETAILS ---",
            f"Student Name : {student_name}",
            f"Roll No      : {roll_no}",
            f"Email        : {student_email}",
            f"Fleet        : {fleet}",
            f"Bus / Vehicle: {vehicle_no}",
            f"Route        : {route}",
            f"Boarding Stop: {boarding_point}",
            f"Travel Date  : {travel_date}",
        ]
        for ef in extra_fields:
            text_lines.append(f"{ef['label']:<13}: {ef['value']}")
        if on_time_issue or on_time_remark:
            text_lines += ["", f"On-Time Issue : {on_time_issue or '—'}"]
            if on_time_remark:
                text_lines.append(f"On-Time Remark: {on_time_remark}")
        if safe_driving_issue or safe_driving_remark:
            text_lines += ["", f"Safety Issue  : {safe_driving_issue or '—'}"]
            if safe_driving_remark:
                text_lines.append(f"Safety Remark : {safe_driving_remark}")
        if seats_remark:
            text_lines += [f"Seats Reason  : {seats_remark}"]
        if changes_remark:
            text_lines += [f"Route Info Rsn: {changes_remark}"]
        if overall_rating_remark:
            text_lines += [f"Rating Reason : {overall_rating_remark}"]
        if damage_type and damage_type != "No":
            text_lines += [f"Vehicle Damage: {damage_type}"]
            if damage_remark:
                text_lines.append(f"Damage Remark : {damage_remark}")
            if has_damage_photo:
                text_lines.append("Damage Photo  : Attached to this email")
        if comments:
            text_lines += ["", f"Suggestions   : {comments}"]
        text_lines += [
            "",
            "Please review and take action in the Transport Feedback Dashboard.",
            f"- {from_name}",
        ]
        plain_body = "\n".join(text_lines)

        e = html.escape
        low_lis_html = "".join(
            f"""
            <tr>
              <td style="padding:8px 12px;border-bottom:1px solid #fecaca;color:#7f1d1d;font-size:13px;font-weight:700;">{e(li['label'])}</td>
              <td style="padding:8px 12px;border-bottom:1px solid #fecaca;text-align:right;white-space:nowrap;">
                <span style="display:inline-block;padding:2px 10px;border-radius:999px;background:#dc2626;color:#ffffff;font-weight:800;font-size:12px;">{li['score']} / 5</span>
              </td>
            </tr>
            """
            for li in low_items
        )

        meta_rows = [
            ("Ticket Ref", f"{ticket_ref} ({sub_type})"),
            ("Submitted On", submitted_at),
            ("Student Name", student_name),
            ("Roll No", roll_no),
            ("Student Email", student_email),
            ("Fleet / Bus", f"{fleet} · {vehicle_no}"),
            ("Route Name", route),
            ("Boarding Stop", boarding_point),
            ("Travel Date", travel_date),
        ]
        for ef in extra_fields:
            meta_rows.append((str(ef["label"]), str(ef["value"])))
        meta_trs = "".join(
            f"""
            <tr>
              <td style="padding:7px 12px;border-bottom:1px solid #eef2f7;color:#64748b;font-size:12.5px;font-weight:600;width:36%;">{e(lbl)}</td>
              <td style="padding:7px 12px;border-bottom:1px solid #eef2f7;color:#0f172a;font-size:12.5px;font-weight:700;">{e(str(val))}</td>
            </tr>
            """
            for lbl, val in meta_rows
        )

        remark_cards = ""
        if on_time_issue or on_time_remark:
            remark_cards += f"""
            <div style="margin-top:11px;padding:11px 14px;background:#fffbeb;border:1px solid #fcd34d;border-left:4px solid #d97706;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#92400e;text-transform:uppercase;margin-bottom:3px;">On-Time Issue: {e(on_time_issue or 'Reported')}</div>
              <div style="font-size:13px;color:#0f172a;white-space:pre-wrap;">{e(on_time_remark or 'No additional remark provided.')}</div>
            </div>"""
        if safe_driving_issue or safe_driving_remark:
            remark_cards += f"""
            <div style="margin-top:11px;padding:11px 14px;background:#fef2f2;border:1px solid #fca5a5;border-left:4px solid #dc2626;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#991b1b;text-transform:uppercase;margin-bottom:3px;">Safety / Driving Issue: {e(safe_driving_issue or 'Reported')}</div>
              <div style="font-size:13px;color:#0f172a;white-space:pre-wrap;">{e(safe_driving_remark or 'No additional remark provided.')}</div>
            </div>"""
        if seats_remark:
            remark_cards += f"""
            <div style="margin-top:11px;padding:11px 14px;background:#fffbeb;border:1px solid #fcd34d;border-left:4px solid #d97706;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#92400e;text-transform:uppercase;margin-bottom:3px;">Seating Space Reason</div>
              <div style="font-size:13px;color:#0f172a;white-space:pre-wrap;">{e(seats_remark)}</div>
            </div>"""
        if changes_remark:
            remark_cards += f"""
            <div style="margin-top:11px;padding:11px 14px;background:#eef2ff;border:1px solid #a5b4fc;border-left:4px solid #4f46e5;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#3730a3;text-transform:uppercase;margin-bottom:3px;">Route / Schedule Change Reason</div>
              <div style="font-size:13px;color:#0f172a;white-space:pre-wrap;">{e(changes_remark)}</div>
            </div>"""
        if overall_rating_remark:
            remark_cards += f"""
            <div style="margin-top:11px;padding:11px 14px;background:#fef2f2;border:1px solid #fca5a5;border-left:4px solid #dc2626;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#991b1b;text-transform:uppercase;margin-bottom:3px;">Overall Rating Reason</div>
              <div style="font-size:13px;color:#0f172a;white-space:pre-wrap;">{e(overall_rating_remark)}</div>
            </div>"""
        if damage_type and damage_type != "No":
            photo_html = (
                '<div style="margin-top:9px;"><img src="cid:damage_photo" alt="Vehicle Damage Photo" style="max-width:100%;max-height:300px;border-radius:8px;border:1px solid #fdba74;display:block;" /></div>'
                if has_damage_photo else ""
            )
            remark_cards += f"""
            <div style="margin-top:11px;padding:11px 14px;background:#fff7ed;border:1px solid #fdba74;border-left:4px solid #ea580c;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#9a3412;text-transform:uppercase;margin-bottom:3px;">Vehicle Damage Inside / Outside: {e(damage_type)}</div>
              <div style="font-size:13px;color:#0f172a;white-space:pre-wrap;">{e(damage_remark or 'No remark provided.')}</div>
              {photo_html}
            </div>"""
        if comments:
            remark_cards += f"""
            <div style="margin-top:11px;padding:11px 14px;background:#f8fafc;border:1px solid #cbd5e1;border-left:4px solid #14245c;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#14245c;text-transform:uppercase;margin-bottom:3px;">Student Suggestions</div>
              <div style="font-size:13px;color:#0f172a;white-space:pre-wrap;">{e(comments)}</div>
            </div>"""

        html_body = f"""<!DOCTYPE html>
<html>
  <body style="margin:0;padding:24px 12px;background:#f8fafc;font-family:'Segoe UI',Arial,sans-serif;color:#0f172a;">
    <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="max-width:620px;margin:0 auto;background:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #fecaca;">
      <tr>
        <td style="background:#991b1b;padding:20px 26px;border-bottom:4px solid #f59e0b;">
          <div style="font-size:11px;font-weight:800;letter-spacing:0.08em;text-transform:uppercase;color:#fde68a;">Urgent Action Required · Rathinam Transport</div>
          <div style="font-size:21px;font-weight:800;color:#ffffff;margin-top:4px;">Low-Score Feedback Alert ({min_score}/5)</div>
          <div style="font-size:12.5px;color:#fee2e2;margin-top:3px;">Ticket {e(ticket_ref)} · {e(route)} · {e(student_name)}</div>
        </td>
      </tr>
      <tr>
        <td style="padding:22px 26px;">
          <div style="font-size:11px;font-weight:800;color:#991b1b;text-transform:uppercase;letter-spacing:0.06em;margin-bottom:6px;">Questions Scored 2 or Below</div>
          <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="background:#fef2f2;border:1px solid #fca5a5;border-radius:10px;border-collapse:separate;overflow:hidden;">
            {low_lis_html}
          </table>

          {remark_cards}

          <div style="margin-top:18px;font-size:11px;font-weight:800;color:#14245c;text-transform:uppercase;letter-spacing:0.06em;margin-bottom:6px;">Student &amp; Route Details</div>
          <table role="presentation" cellpadding="0" cellspacing="0" width="100%" style="border:1px solid #e2e8f0;border-radius:10px;border-collapse:separate;overflow:hidden;">
            {meta_trs}
          </table>

          <p style="margin:20px 0 0 0;font-size:12.5px;color:#475569;line-height:1.5;">
            Please inspect and close this feedback ticket with an action remark in the <strong>Transport Feedback Dashboard</strong>.<br>
            <strong style="color:#14245c;">{e(from_name)}</strong>
          </p>
        </td>
      </tr>
      <tr>
        <td style="background:#fef2f2;border-top:1px solid #fecaca;padding:12px 26px;text-align:center;font-size:11px;color:#991b1b;">
          Automated low-score escalation alert sent to configured Transport Admin recipients.
        </td>
      </tr>
    </table>
  </body>
</html>"""

        inline_img = None
        if has_damage_photo:
            inline_img = _resolve_damage_image_bytes(damage_image_ref)

        _send_via_smtp(
            settings,
            recipients[0],
            subject,
            plain_body,
            html_body,
            cc_list=recipients[1:],
            inline_image=inline_img,
        )
        _update_low_score_alert_status(response_id, "sent")
    except Exception as ex:
        _update_low_score_alert_status(response_id, "failed", str(ex))


def send_low_score_alert_email_bg(
    response_id: int,
    submission: Dict[str, Any],
    questions: List[Dict[str, Any]],
) -> None:
    """Enqueue low-score admin alert on the serialized FIFO worker (non-blocking for 1,000+ bursts)."""
    _enqueue_email_task(_send_low_score_alert_email_now, response_id, submission, questions)


# ---------------------------------------------------------------------------
# Admin-Only Email Settings API (One-Time Setup in Admin Page, DB-Persisted)
# ---------------------------------------------------------------------------
class EmailSettingsUpdatePayload(BaseModel):
    is_enabled: bool = True
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    encryption: str = "tls"
    smtp_username: str = ""
    smtp_password: str = ""  # blank preserves existing saved password
    from_name: str = "Rathinam Transport Team"
    from_email: str = ""
    reply_to: str = ""
    cc_emails: str = ""
    subject_template: str = "Feedback Received ({ticket_ref}) - Rathinam Campus Transport"
    intro_message: str = ""
    include_form_details: bool = True
    low_score_alerts_enabled: bool = True
    low_score_alert_email_1: str = ""
    low_score_alert_email_2: str = ""


class TestEmailPayload(BaseModel):
    to_email: str


@router.get("")
def get_email_settings(request: Request):
    _require_admin(request)
    return _mask_settings_response(_load_effective_settings())


@router.put("")
def save_email_settings(req: EmailSettingsUpdatePayload, request: Request):
    admin_u = _require_admin(request)
    ensure_email_status_columns()

    host = _clean_header(req.smtp_host or "", 255)
    if not host:
        raise HTTPException(status_code=400, detail="SMTP Host is required (e.g. smtp.gmail.com).")
    try:
        port = int(req.smtp_port)
    except Exception:
        raise HTTPException(status_code=400, detail="SMTP Port must be a number (e.g. 587 or 465).")
    if port < 1 or port > 65535:
        raise HTTPException(status_code=400, detail="SMTP Port must be between 1 and 65535.")
    enc = str(req.encryption or "tls").strip().lower()
    if enc not in ("tls", "ssl", "none"):
        raise HTTPException(status_code=400, detail="Encryption must be tls, ssl, or none.")

    username = _clean_header(req.smtp_username or "", 255)
    if username and not _is_valid_email(username):
        raise HTTPException(status_code=400, detail="SMTP Username should be a valid email address.")
    from_email = _clean_header(req.from_email or username, 255)
    if req.is_enabled and not _is_valid_email(from_email):
        raise HTTPException(status_code=400, detail="Enter a valid From Email / SMTP Username to enable email sending.")

    reply_to = _clean_header(req.reply_to or "", 255)
    if reply_to and not _is_valid_email(reply_to):
        raise HTTPException(status_code=400, detail="Reply-To must be a valid email address.")

    alert_email_1 = _clean_header(req.low_score_alert_email_1 or "", 255)
    if alert_email_1 and not _is_valid_email(alert_email_1):
        raise HTTPException(status_code=400, detail=f"Invalid Low-Score Alert Email 1: {alert_email_1}")
    alert_email_2 = _clean_header(req.low_score_alert_email_2 or "", 255)
    if alert_email_2 and not _is_valid_email(alert_email_2):
        raise HTTPException(status_code=400, detail=f"Invalid Low-Score Alert Email 2: {alert_email_2}")

    raw_cc = str(req.cc_emails or "").strip()
    clean_cc_list: List[str] = []
    if raw_cc:
        for p in re.split(r"[,;\s]+", raw_cc):
            addr = p.strip()
            if not addr:
                continue
            if not _is_valid_email(addr):
                raise HTTPException(status_code=400, detail=f"Invalid CC email: {addr}")
            if addr not in clean_cc_list:
                clean_cc_list.append(addr)

    existing = _load_db_row() or {}
    new_pw = re.sub(r"\s+", "", str(req.smtp_password or ""))
    existing_pw = re.sub(r"\s+", "", str(existing.get("smtp_password") or ""))
    final_pw = new_pw if new_pw else existing_pw

    if req.is_enabled and (not username or not final_pw):
        raise HTTPException(
            status_code=400,
            detail="Enter both the Gmail/SMTP Username and 16-character App Password to enable confirmation emails.",
        )

    from_name = _clean_header(req.from_name or "Rathinam Transport Team", 160)
    subject_tpl = _clean_header(
        req.subject_template or "Feedback Received ({ticket_ref}) - Rathinam Campus Transport",
        255,
    )
    intro_msg = str(
        req.intro_message
        or "Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly."
    ).strip()[:2000]
    updated_by = _clean_header(
        str(admin_u.get("full_name") or admin_u.get("username") or "admin"),
        120,
    )

    db.execute_commit(
        """
        INSERT INTO transport_feedback_email_settings (
            id, is_enabled, smtp_host, smtp_port, encryption,
            smtp_username, smtp_password, from_name, from_email,
            reply_to, cc_emails, subject_template, intro_message,
            include_form_details,
            low_score_alerts_enabled, low_score_alert_email_1, low_score_alert_email_2,
            updated_by, updated_at
        )
        VALUES (1, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (id) DO UPDATE SET
            is_enabled = EXCLUDED.is_enabled,
            smtp_host = EXCLUDED.smtp_host,
            smtp_port = EXCLUDED.smtp_port,
            encryption = EXCLUDED.encryption,
            smtp_username = EXCLUDED.smtp_username,
            smtp_password = EXCLUDED.smtp_password,
            from_name = EXCLUDED.from_name,
            from_email = EXCLUDED.from_email,
            reply_to = EXCLUDED.reply_to,
            cc_emails = EXCLUDED.cc_emails,
            subject_template = EXCLUDED.subject_template,
            intro_message = EXCLUDED.intro_message,
            include_form_details = EXCLUDED.include_form_details,
            low_score_alerts_enabled = EXCLUDED.low_score_alerts_enabled,
            low_score_alert_email_1 = EXCLUDED.low_score_alert_email_1,
            low_score_alert_email_2 = EXCLUDED.low_score_alert_email_2,
            updated_by = EXCLUDED.updated_by,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (
            bool(req.is_enabled), host, port, enc,
            username, final_pw, from_name, from_email,
            reply_to, ", ".join(clean_cc_list), subject_tpl, intro_msg,
            bool(req.include_form_details),
            bool(req.low_score_alerts_enabled), alert_email_1, alert_email_2,
            updated_by,
        ),
    )
    return {
        "status": "success",
        "message": "Email settings saved to database. Changes apply immediately!",
        "settings": _mask_settings_response(_load_effective_settings()),
    }


@router.get("/status")
def get_email_env_status(request: Request):
    _require_admin(request)
    s = _load_effective_settings()
    return {
        "is_enabled": bool(s["is_enabled"]),
        "configured": bool(s["smtp_username"] and s["smtp_password"] and _is_valid_email(s["from_email"])),
        "smtp_host": s["smtp_host"],
        "smtp_port": s["smtp_port"],
        "encryption": s["encryption"],
        "from_email": s["from_email"],
        "source": s["source"],
        "updated_by": s["updated_by"],
        "updated_at": s["updated_at"],
    }


@router.post("/test")
def send_test_email(req: TestEmailPayload, request: Request):
    _require_admin(request)
    to_addr = str(req.to_email or "").strip()
    if not _is_valid_email(to_addr):
        raise HTTPException(status_code=400, detail="Please enter a valid recipient email.")
    cfg = _load_effective_settings()
    if not cfg["smtp_username"] or not cfg["smtp_password"]:
        raise HTTPException(status_code=400, detail="Save your SMTP Username and App Password first.")

    sample_submission = {
        "ticket_ref": "TFB-TEST",
        "submission_type": "New Feedback",
        "student_name": "Sample Student",
        "roll_no": "24BCA001",
        "email": to_addr,
        "fleet": "University",
        "vehicle_no": "TN99 Q 3209",
        "route": "GOMANGALAM-POLLACHI",
        "boarding_point": "Pollachi",
        "travel_date": datetime.now().strftime("%Y-%m-%d"),
        "submitted_at": datetime.now().strftime("%d-%m-%Y %I:%M %p"),
        "comments": "Sample confirmation test email using .env SMTP settings.",
        "custom_answers": {
            "q_on_time": "Yes",
            "q_safe_driving": "Yes",
            "q_polite_staff": "Yes",
            "q_sufficient_seats": "Sometimes",
            "q_changes_communicated": "No Changes",
            "rating_overall": 5,
        },
    }
    sample_questions = [
        {"question_key": "q_on_time", "question_text": "Does the bus arrive and leave on time every day?", "question_type": "multiple_choice"},
        {"question_key": "rating_overall", "question_text": "How would you rate your overall satisfaction with our transport service?", "question_type": "star_rating"},
    ]
    subject, plain_body, html_body = _build_confirmation_email(cfg, sample_submission, sample_questions)
    try:
        _send_via_smtp(cfg, to_addr, f"[TEST] {subject}", plain_body, html_body)
    except Exception as ex:
        raise HTTPException(status_code=400, detail=f"Failed to send test email: {ex}")
    return {"status": "success", "message": f"Test confirmation email sent to {to_addr}!"}
