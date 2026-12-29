"""
Transport Student Feedback — Automatic Confirmation Email & Admin SMTP Settings.

Features:
  - PostgreSQL singleton settings table (`transport_feedback_email_settings`)
  - Strictly admin-only GET / PUT / TEST API endpoints (SMTP password NEVER returned in GET)
  - Sends responsive HTML + plain-text confirmation email containing full submitted form details
  - Runs in FastAPI BackgroundTasks so student submissions remain instant and never fail if SMTP fails
  - Logs delivery status (`sent` / `failed` / `disabled` / `skipped`) on `transport_feedback_responses`
"""

import html
import re
import smtplib
import ssl
import threading
from datetime import datetime
from email.message import EmailMessage
from email.utils import formataddr
from typing import Any, Dict, List, Optional, Tuple

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

import database as db

router = APIRouter(prefix="/api/transport/feedback/email-settings", tags=["Transport Feedback Email"])

_EMAIL_RE = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")
_READY = False
_READY_LOCK = threading.Lock()


def _clean_header(val: str, max_len: int = 200) -> str:
    """Strip CR/LF to prevent SMTP header injection."""
    return re.sub(r"[\r\n]+", " ", str(val or "")).strip()[:max_len]


def _is_valid_email(addr: str) -> bool:
    a = (addr or "").strip()
    return bool(a and len(a) <= 254 and _EMAIL_RE.match(a))


def _parse_email_list(raw: str) -> List[str]:
    parts = [p.strip() for p in re.split(r"[,;\s]+", str(raw or "")) if p.strip()]
    out: List[str] = []
    for p in parts:
        if not _is_valid_email(p):
            raise HTTPException(status_code=400, detail=f"Invalid CC email address: {p}")
        if p.lower() not in [x.lower() for x in out]:
            out.append(p)
    return out[:10]


def _require_admin(request: Request) -> Dict[str, Any]:
    auth_u = getattr(request.state, "auth_user", None) or {}
    if not auth_u:
        raise HTTPException(status_code=401, detail="Authentication required.")
    if str(auth_u.get("role") or "").strip().lower() != "admin":
        raise HTTPException(status_code=403, detail="Only administrators can manage email settings.")
    return auth_u


def ensure_email_settings_table() -> None:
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
                updated_by VARCHAR(120) NOT NULL DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO transport_feedback_email_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_status VARCHAR(24) NOT NULL DEFAULT '';
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_sent_at TIMESTAMP;
            ALTER TABLE transport_feedback_responses ADD COLUMN IF NOT EXISTS email_error TEXT NOT NULL DEFAULT '';
            """
        )
        _READY = True


def _load_raw_settings() -> Dict[str, Any]:
    ensure_email_settings_table()
    row = db.execute_query(
        "SELECT * FROM transport_feedback_email_settings WHERE id = 1;",
        fetch_all=False,
    )
    if not row:
        db.execute_commit("INSERT INTO transport_feedback_email_settings (id) VALUES (1) ON CONFLICT (id) DO NOTHING;")
        row = db.execute_query(
            "SELECT * FROM transport_feedback_email_settings WHERE id = 1;",
            fetch_all=False,
        ) or {}
    return dict(row)


def _public_settings(row: Dict[str, Any]) -> Dict[str, Any]:
    ua = row.get("updated_at")
    return {
        "is_enabled": bool(row.get("is_enabled")),
        "smtp_host": str(row.get("smtp_host") or "smtp.gmail.com"),
        "smtp_port": int(row.get("smtp_port") or 587),
        "encryption": str(row.get("encryption") or "tls"),
        "smtp_username": str(row.get("smtp_username") or ""),
        "has_password": bool(str(row.get("smtp_password") or "")),
        "from_name": str(row.get("from_name") or "Rathinam Transport Team"),
        "from_email": str(row.get("from_email") or ""),
        "reply_to": str(row.get("reply_to") or ""),
        "cc_emails": str(row.get("cc_emails") or ""),
        "subject_template": str(row.get("subject_template") or "Feedback Received ({ticket_ref}) - Rathinam Campus Transport"),
        "intro_message": str(
            row.get("intro_message")
            or "Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly."
        ),
        "include_form_details": bool(row.get("include_form_details", True)),
        "updated_by": str(row.get("updated_by") or ""),
        "updated_at": ua.isoformat() if ua else "",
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
    subject = _render_template(
        settings.get("subject_template") or "Feedback Received ({ticket_ref}) - Rathinam Campus Transport",
        ctx,
    )
    intro_msg = str(
        settings.get("intro_message")
        or "Thank you for sharing your feedback with Rathinam Group of Institutions. We have received your submission and our transport operations team will review it shortly."
    ).strip()

    # Plain-text version
    text_lines = [
        "RATHINAM GROUP OF INSTITUTIONS — CAMPUS TRANSPORT FEEDBACK",
        "=" * 60,
        f"Hello {student_name},",
        "",
        intro_msg,
        "",
        f"Reference ID : {ticket_ref}",
        f"Feedback Type: {sub_type}",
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
            text_lines += ["", f"Suggestions: {comments}"]
    text_lines += [
        "",
        "Regards,",
        str(settings.get("from_name") or "Rathinam Transport Team"),
        "Rathinam Group of Institutions",
    ]
    plain_body = "\n".join(text_lines)

    # HTML version (strictly escape all user content!)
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
            ("Submitted On", submitted_at),
        ]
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
                ans_cell = f'<span style="color:#14245c;font-weight:700;font-size:13px;">{e(ans_txt)}</span>'

            ans_trs += f"""
            <tr>
              <td style="padding:9px 12px;border-bottom:1px solid #eef2f7;color:#1e293b;font-size:13px;line-height:1.4;"><strong>{shown_idx}.</strong> {e(qtxt)}</td>
              <td style="padding:9px 12px;border-bottom:1px solid #eef2f7;text-align:right;vertical-align:top;white-space:nowrap;">{ans_cell}</td>
            </tr>
            """

        comments_block = ""
        if comments:
            comments_block = f"""
            <div style="margin-top:16px;padding:12px 14px;background:#f8fafc;border:1px solid #e2e8f0;border-left:4px solid #f5a524;border-radius:8px;">
              <div style="font-size:11px;font-weight:800;color:#64748b;text-transform:uppercase;letter-spacing:0.05em;margin-bottom:4px;">Your Suggestions</div>
              <div style="font-size:13px;color:#0f172a;line-height:1.5;white-space:pre-wrap;">{e(comments)}</div>
            </div>
            """

        details_html = f"""
        <h3 style="margin:22px 0 8px 0;font-size:14px;font-weight:800;color:#14245c;text-transform:uppercase;letter-spacing:0.04em;">Bus &amp; Student Details</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-radius:10px;border-collapse:separate;overflow:hidden;background:#ffffff;">
          {meta_trs}
        </table>

        <h3 style="margin:22px 0 8px 0;font-size:14px;font-weight:800;color:#14245c;text-transform:uppercase;letter-spacing:0.04em;">Submitted Feedback Answers</h3>
        <table width="100%" cellpadding="0" cellspacing="0" style="border:1px solid #e2e8f0;border-radius:10px;border-collapse:separate;overflow:hidden;background:#ffffff;">
          {ans_trs}
        </table>
        {comments_block}
        """

    intro_html = e(intro_msg).replace("\n", "<br>")
    from_name_safe = e(str(settings.get("from_name") or "Rathinam Transport Team"))

    html_body = f"""<!doctype html>
<html>
  <head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"></head>
  <body style="margin:0;padding:20px 12px;background:#f4f6fa;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',Roboto,Arial,sans-serif;color:#0f172a;">
    <table width="100%" cellpadding="0" cellspacing="0" style="max-width:620px;margin:0 auto;background:#ffffff;border-radius:16px;overflow:hidden;border:1px solid #d5dcee;box-shadow:0 6px 24px rgba(20,36,92,0.08);">
      <tr>
        <td style="background:#14245c;padding:22px 26px;border-bottom:4px solid #f5a524;">
          <div style="font-size:11px;font-weight:800;color:#f5a524;letter-spacing:0.08em;text-transform:uppercase;">Rathinam Group of Institutions</div>
          <div style="font-size:21px;font-weight:800;color:#ffffff;margin-top:4px;">We Received Your Feedback!</div>
          <div style="font-size:12.5px;color:#cbd5e1;margin-top:3px;">Campus Transport Operations · Confirmation Copy</div>
        </td>
      </tr>
      <tr>
        <td style="padding:24px 26px;">
          <table width="100%" cellpadding="0" cellspacing="0" style="margin-bottom:18px;background:#fff8ea;border:1px solid #f5a524;border-radius:10px;">
            <tr>
              <td style="padding:12px 16px;">
                <div style="font-size:11px;font-weight:800;color:#8a4a00;text-transform:uppercase;letter-spacing:0.05em;">Feedback Reference</div>
                <div style="font-size:20px;font-weight:900;color:#14245c;margin-top:2px;">{e(ticket_ref)}</div>
              </td>
              <td style="padding:12px 16px;text-align:right;vertical-align:middle;">
                <span style="display:inline-block;padding:4px 11px;border-radius:999px;background:#14245c;color:#f5a524;font-size:11.5px;font-weight:800;">{e(sub_type)}</span>
              </td>
            </tr>
          </table>

          <p style="margin:0 0 10px 0;font-size:14.5px;font-weight:700;color:#14245c;">Hello {e(student_name)},</p>
          <p style="margin:0;font-size:13.5px;color:#334155;line-height:1.6;">{intro_html}</p>

          {details_html}

          <p style="margin:24px 0 0 0;font-size:13px;color:#475569;line-height:1.5;">
            Warm regards,<br>
            <strong style="color:#14245c;">{from_name_safe}</strong><br>
            Rathinam Group of Institutions
          </p>
        </td>
      </tr>
      <tr>
        <td style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:14px 26px;text-align:center;font-size:11.5px;color:#64748b;">
          This is an automated confirmation email containing a copy of your submitted feedback.<br>
          Please do not reply directly unless a reply-to address is configured.
        </td>
      </tr>
    </table>
  </body>
</html>"""
    return subject, plain_body, html_body


def _send_via_smtp(
    settings: Dict[str, Any],
    to_email: str,
    subject: str,
    plain_body: str,
    html_body: str,
    cc_list: Optional[List[str]] = None,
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
        raise ValueError("SMTP Host is not configured.")
    if not _is_valid_email(from_email):
        raise ValueError("Valid From Email (or SMTP Username email) is required.")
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

    ssl_ctx = ssl.create_default_context()
    if enc == "ssl":
        with smtplib.SMTP_SSL(host, port, timeout=15, context=ssl_ctx) as server:
            server.ehlo()
            if username and password:
                server.login(username, password)
            server.send_message(msg, to_addrs=recipients)
    else:
        with smtplib.SMTP(host, port, timeout=15) as server:
            server.ehlo()
            if enc == "tls":
                server.starttls(context=ssl_ctx)
                server.ehlo()
            if username and password:
                server.login(username, password)
            server.send_message(msg, to_addrs=recipients)


def _update_response_email_status(response_id: int, status: str, err: str = "") -> None:
    try:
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


def send_student_confirmation_email_bg(
    response_id: int,
    submission: Dict[str, Any],
    questions: List[Dict[str, Any]],
) -> None:
    """Safe background task executed after student submission DB commit."""
    try:
        settings = _load_raw_settings()
        if not settings.get("is_enabled"):
            _update_response_email_status(response_id, "disabled")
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
        _send_via_smtp(settings, student_email, subject, plain_body, html_body, cc_list=cc_list)
        _update_response_email_status(response_id, "sent")
    except Exception as ex:
        _update_response_email_status(response_id, "failed", str(ex))


# ---------------------------------------------------------------------------
# Pydantic Schemas & Admin-Only API Routes
# ---------------------------------------------------------------------------
class EmailSettingsPayload(BaseModel):
    is_enabled: bool = False
    smtp_host: str = "smtp.gmail.com"
    smtp_port: int = 587
    encryption: str = "tls"
    smtp_username: str = ""
    smtp_password: Optional[str] = None
    clear_password: bool = False
    from_name: str = "Rathinam Transport Team"
    from_email: str = ""
    reply_to: str = ""
    cc_emails: str = ""
    subject_template: str = "Feedback Received ({ticket_ref}) - Rathinam Campus Transport"
    intro_message: str = ""
    include_form_details: bool = True


class TestEmailPayload(BaseModel):
    to_email: str
    override_settings: Optional[EmailSettingsPayload] = None


@router.get("")
def get_email_settings(request: Request):
    _require_admin(request)
    return _public_settings(_load_raw_settings())


@router.put("")
def update_email_settings(req: EmailSettingsPayload, request: Request):
    auth_u = _require_admin(request)
    existing = _load_raw_settings()

    host = _clean_header(req.smtp_host, 255)
    port = int(req.smtp_port or 587)
    if port < 1 or port > 65535:
        raise HTTPException(status_code=400, detail="SMTP port must be between 1 and 65535.")
    enc = str(req.encryption or "tls").strip().lower()
    if enc not in ("tls", "ssl", "none"):
        raise HTTPException(status_code=400, detail="Encryption must be 'tls', 'ssl', or 'none'.")

    username = _clean_header(req.smtp_username, 255)
    from_name = _clean_header(req.from_name or "Rathinam Transport Team", 160)
    from_email = _clean_header(req.from_email, 255)
    reply_to = _clean_header(req.reply_to, 255)
    if from_email and not _is_valid_email(from_email):
        raise HTTPException(status_code=400, detail="Please enter a valid From Email address.")
    if reply_to and not _is_valid_email(reply_to):
        raise HTTPException(status_code=400, detail="Please enter a valid Reply-To Email address.")
    cc_list = _parse_email_list(req.cc_emails)
    cc_joined = ", ".join(cc_list)

    if req.clear_password:
        final_password = ""
    elif req.smtp_password is not None and str(req.smtp_password) != "":
        final_password = str(req.smtp_password)
    else:
        final_password = str(existing.get("smtp_password") or "")

    if req.is_enabled:
        if not host:
            raise HTTPException(status_code=400, detail="SMTP Host is required when auto-email is enabled.")
        if not (from_email or _is_valid_email(username)):
            raise HTTPException(status_code=400, detail="Enter a valid From Email (or SMTP Username email) before enabling.")

    subject_tpl = _clean_header(
        req.subject_template or "Feedback Received ({ticket_ref}) - Rathinam Campus Transport", 255
    )
    intro_msg = str(req.intro_message or "").strip()[:2000] or (
        "Thank you for sharing your feedback with Rathinam Group of Institutions. "
        "We have received your submission and our transport operations team will review it shortly."
    )
    actor = _clean_header(auth_u.get("full_name") or auth_u.get("username") or "Admin", 120)

    db.execute_commit(
        """
        UPDATE transport_feedback_email_settings
        SET is_enabled = %s,
            smtp_host = %s,
            smtp_port = %s,
            encryption = %s,
            smtp_username = %s,
            smtp_password = %s,
            from_name = %s,
            from_email = %s,
            reply_to = %s,
            cc_emails = %s,
            subject_template = %s,
            intro_message = %s,
            include_form_details = %s,
            updated_by = %s,
            updated_at = CURRENT_TIMESTAMP
        WHERE id = 1;
        """,
        (
            bool(req.is_enabled), host, port, enc, username, final_password,
            from_name, from_email, reply_to, cc_joined, subject_tpl, intro_msg,
            bool(req.include_form_details), actor,
        ),
    )
    return {
        "status": "success",
        "message": "Email settings saved successfully.",
        "settings": _public_settings(_load_raw_settings()),
    }


@router.post("/test")
def send_test_email(req: TestEmailPayload, request: Request):
    _require_admin(request)
    to_addr = str(req.to_email or "").strip()
    if not _is_valid_email(to_addr):
        raise HTTPException(status_code=400, detail="Please enter a valid recipient email for the test.")

    saved = _load_raw_settings()
    if req.override_settings:
        ov = req.override_settings
        pw = (
            ""
            if ov.clear_password
            else (ov.smtp_password if ov.smtp_password else str(saved.get("smtp_password") or ""))
        )
        cfg = {
            "smtp_host": ov.smtp_host,
            "smtp_port": ov.smtp_port,
            "encryption": ov.encryption,
            "smtp_username": ov.smtp_username,
            "smtp_password": pw,
            "from_name": ov.from_name,
            "from_email": ov.from_email,
            "reply_to": ov.reply_to,
            "subject_template": ov.subject_template,
            "intro_message": ov.intro_message,
            "include_form_details": ov.include_form_details,
        }
    else:
        cfg = saved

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
        "comments": "This is a test confirmation email sent from Transport Feedback Email Settings.",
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
        {"question_key": "q_safe_driving", "question_text": "Do you feel safe during travel with proper driving and discipline maintained?", "question_type": "multiple_choice"},
        {"question_key": "q_polite_staff", "question_text": "Are the driver and attender Polite and professional in their behaviour?", "question_type": "multiple_choice"},
        {"question_key": "q_sufficient_seats", "question_text": "Do you get sufficient seating space available for all passengers every day?", "question_type": "multiple_choice"},
        {"question_key": "q_changes_communicated", "question_text": "If any route or schedule changes communicated clearly and in advance?", "question_type": "multiple_choice"},
        {"question_key": "rating_overall", "question_text": "How would you rate your overall satisfaction with our transport service?", "question_type": "star_rating"},
    ]
    subject, plain_body, html_body = _build_confirmation_email(cfg, sample_submission, sample_questions)
    subject = f"[TEST] {subject}"

    try:
        _send_via_smtp(cfg, to_addr, subject, plain_body, html_body)
    except smtplib.SMTPAuthenticationError:
        raise HTTPException(
            status_code=400,
            detail="SMTP authentication failed. For Gmail / Google Workspace, use a 16-character App Password (not your regular password).",
        )
    except Exception as ex:
        raise HTTPException(status_code=400, detail=f"Failed to send test email: {ex}")

    return {"status": "success", "message": f"Test confirmation email sent to {to_addr}!"}
