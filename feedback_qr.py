"""
Unified Feedback QR Code Hub & Campus Poster Generator.

Connects BOTH Transport (universal + per-bus/route) and Hostel (all + boys + girls + per-block)
feedback forms in one place, rendering print-ready 300-DPI posters matching the official
Rathinam Global University campus QR poster design (zero external API calls).
"""

import io
import os
import re
import threading
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlencode, urlparse

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, HTTPException, Query, Request
from fastapi.responses import Response
from pydantic import BaseModel
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as pdf_canvas

import database as db
import hostel_feedback
import transport_feedback_master

router = APIRouter(prefix="/api/feedback/qr", tags=["Feedback QR Hub"])

# Permanent production base URL — locked so printed posters/stickers NEVER break or change
PERMANENT_BASE_URL = "https://rguedu.in/Report"

_QR_SETTINGS_READY = False
_QR_SETTINGS_LOCK = threading.Lock()


def ensure_qr_settings_table() -> None:
    global _QR_SETTINGS_READY
    if _QR_SETTINGS_READY:
        return
    with _QR_SETTINGS_LOCK:
        if _QR_SETTINGS_READY:
            return
        db.execute_commit(
            """
            CREATE TABLE IF NOT EXISTS feedback_qr_settings (
                qr_key VARCHAR(40) PRIMARY KEY,
                contact_number VARCHAR(60) NOT NULL DEFAULT '',
                updated_by VARCHAR(120) NOT NULL DEFAULT '',
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            );
            INSERT INTO feedback_qr_settings (qr_key, contact_number) VALUES
                ('transport', ''),
                ('hostel', '')
            ON CONFLICT (qr_key) DO NOTHING;
            """
        )
        _QR_SETTINGS_READY = True


def _clean_contact_number(val: str) -> str:
    raw = " ".join((val or "").strip().split())
    if not raw:
        return ""
    if len(raw) > 50:
        raise HTTPException(status_code=400, detail="Contact number must be 50 characters or fewer.")
    if not re.match(r"^[0-9+\-\s/(),.]+$", raw):
        raise HTTPException(status_code=400, detail="Contact number may only contain digits, +, -, /, spaces, and brackets.")
    return raw


def get_saved_contacts() -> Dict[str, str]:
    ensure_qr_settings_table()
    rows = db.execute_query("SELECT qr_key, contact_number FROM feedback_qr_settings;") or []
    out = {"transport": "", "hostel": ""}
    for r in rows:
        k = str(r.get("qr_key") or "").strip().lower()
        if k in out:
            out[k] = str(r.get("contact_number") or "").strip()
    return out


def get_saved_contact(qr_key: str) -> str:
    return get_saved_contacts().get((qr_key or "").strip().lower(), "")


def format_contact_badge(contact_number: str) -> str:
    num = " ".join((contact_number or "").strip().split())
    return f"Contact: {num}" if num else ""


class QrContactUpdatePayload(BaseModel):
    qr_key: str
    contact_number: Optional[str] = ""

# Official poster palette
NAVY = (20, 36, 92)          # #14245C
NAVY_DEEP = (13, 25, 66)     # #0D1942
ROYAL_TOP = (27, 67, 128)    # #1B4380
AMBER = (245, 165, 36)       # #F5A524
WHITE = (255, 255, 255)

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))

_BG_CANDIDATES = [
    os.path.join(_BACKEND_DIR, "static", "feedback_qr_bg.jpg"),
    os.path.join(_BACKEND_DIR, "feedback_qr_bg.jpg"),
]
_BANNER_LOGO_CANDIDATES = [
    os.path.join(_BACKEND_DIR, "static", "rgu_logo_white_bg.png"),
    os.path.join(_BACKEND_DIR, "..", "frontend", "public", "rgu_logo_white_bg.png"),
    os.path.join(_BACKEND_DIR, "..", "frontend", "dist", "rgu_logo_white_bg.png"),
]
_CENTER_LOGO_CANDIDATES = [
    os.path.join(_BACKEND_DIR, "static", "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "..", "frontend", "public", "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "..", "frontend", "dist", "rathinam_logo.png"),
]

_FONT_BOLD_CANDIDATES = [
    r"C:\Windows\Fonts\segoeuib.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]
_FONT_REG_CANDIDATES = [
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    for path in (_FONT_BOLD_CANDIDATES if bold else _FONT_REG_CANDIDATES):
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _load_image_first(candidates: List[str], max_size: Optional[Tuple[int, int]] = None) -> Optional[Image.Image]:
    for path in candidates:
        if os.path.isfile(path):
            try:
                img = Image.open(path).convert("RGBA")
                if max_size:
                    img.thumbnail(max_size, Image.Resampling.LANCZOS)
                return img
            except Exception:
                continue
    return None


def _sanitize_url(raw_url: str) -> str:
    val = (raw_url or "").strip()
    if not val or len(val) > 650:
        raise HTTPException(status_code=400, detail="Valid http/https URL is required.")
    parsed = urlparse(val)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")
    return val


def _sanitize_base_url(base_url: str) -> str:
    val = (base_url or "https://rguedu.in/Report").strip().rstrip("/")
    parsed = urlparse(val)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or len(val) > 300:
        raise HTTPException(status_code=400, detail="Invalid base URL. Use http(s)://domain/Report")
    return val


def _safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", (text or "").strip()).strip("_") or "poster"


def _build_transport_url(base_url: str, fleet: str = "", bus: str = "") -> str:
    clean = _sanitize_base_url(base_url)
    params: Dict[str, str] = {}
    if (fleet or "").strip():
        params["fleet"] = fleet.strip()
    if (bus or "").strip():
        params["bus"] = bus.strip()
    if params:
        return f"{clean}/#transport-feedback?{urlencode(params, quote_via=quote_plus)}"
    return f"{clean}/#transport-feedback"


def _build_hostel_url(base_url: str, category: str = "", hostel_name: str = "") -> str:
    clean = _sanitize_base_url(base_url)
    params: Dict[str, str] = {}
    cat = (category or "").strip()
    if cat and cat.lower() != "all":
        params["category"] = "Boys" if cat.lower().startswith("boy") else ("Girls" if cat.lower().startswith("girl") else cat)
    if (hostel_name or "").strip():
        params["hostel"] = hostel_name.strip()
    if params:
        return f"{clean}/#hostel-feedback?{urlencode(params, quote_via=quote_plus)}"
    return f"{clean}/#hostel-feedback"


def _fit_font_single_line(
    draw: ImageDraw.ImageDraw,
    text: str,
    max_width: int,
    start_size: int,
    min_size: int = 28,
    bold: bool = True,
) -> ImageFont.ImageFont:
    sz = start_size
    while sz >= min_size:
        f = _load_font(sz, bold=bold)
        bbox = draw.textbbox((0, 0), text, font=f)
        if bbox[2] - bbox[0] <= max_width:
            return f
        sz -= 2
    return _load_font(min_size, bold=bold)


def _draw_centered_text(
    draw: ImageDraw.ImageDraw,
    y: int,
    text: str,
    font: ImageFont.ImageFont,
    fill: Tuple[int, int, int],
    canvas_w: int,
) -> int:
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    draw.text(((canvas_w - tw) // 2, y - bbox[1]), text, font=font, fill=fill)
    return th


def _make_center_logo_qr(url: str, size_px: int = 620) -> Image.Image:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=14,
        border=1,
    )
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#14245C", back_color="#FFFFFF").convert("RGBA")
    qr_img = qr_img.resize((size_px, size_px), Image.Resampling.NEAREST)

    logo = _load_image_first(_CENTER_LOGO_CANDIDATES, (int(size_px * 0.16), int(size_px * 0.16)))
    if logo:
        badge_sz = int(size_px * 0.21)
        bx0 = (size_px - badge_sz) // 2
        by0 = (size_px - badge_sz) // 2
        draw = ImageDraw.Draw(qr_img)
        draw.rounded_rectangle(
            [bx0, by0, bx0 + badge_sz, by0 + badge_sz],
            radius=20,
            fill=WHITE,
            outline=AMBER,
            width=4,
        )
        lx = (size_px - logo.width) // 2
        ly = (size_px - logo.height) // 2
        qr_img.alpha_composite(logo, (lx, ly))
    return qr_img


def _make_gradient_fallback(W: int, H: int) -> Image.Image:
    bg = Image.new("RGBA", (W, H), ROYAL_TOP)
    d = ImageDraw.Draw(bg)
    for y in range(H):
        t = y / float(H)
        r = int(27 + (13 - 27) * t)
        g = int(67 + (25 - 67) * t)
        b = int(128 + (66 - 128) * t)
        d.line([(0, y), (W, y)], fill=(r, g, b, 255))
    return bg


def render_feedback_poster_png(
    url: str,
    title: str = "TRANSPORT FEEDBACK",
    subtitle: str = "Scan to Share Feedback",
    badge_text: str = "",
    badge_sub: str = "",
    output_format: str = "PNG",
) -> bytes:
    """
    Renders a 1200x1540 px (300 DPI) official Rathinam Campus Feedback QR poster:
      - White rounded header card with full RGU NAAC A++ logo
      - Bold white uppercase title + golden amber accent bar + subtitle
      - Rounded white QR frame with 4 amber corner brackets over campus photo
      - Deep navy QR code (ERROR_CORRECT_H) with centered Rathinam logo badge
      - Optional dark-navy translucent pill at the bottom for bus/block labels
    """
    W, H = 1200, 1540
    bg_raw = _load_image_first(_BG_CANDIDATES)
    if bg_raw:
        img = bg_raw.resize((W, H), Image.Resampling.LANCZOS).convert("RGBA")
    else:
        img = _make_gradient_fallback(W, H)

    draw = ImageDraw.Draw(img)

    # 1. Rounded white top header banner with full RGU NAAC A++ logo
    hx0, hy0, hx1, hy1 = 30, 30, W - 30, 260
    draw.rounded_rectangle([hx0, hy0, hx1, hy1], radius=40, fill=WHITE)
    banner_logo = _load_image_first(_BANNER_LOGO_CANDIDATES, (hx1 - hx0 - 110, hy1 - hy0 - 38))
    if not banner_logo:
        banner_logo = _load_image_first(_CENTER_LOGO_CANDIDATES, (220, 180))
    if banner_logo:
        lx = hx0 + ((hx1 - hx0) - banner_logo.width) // 2
        ly = hy0 + ((hy1 - hy0) - banner_logo.height) // 2
        img.alpha_composite(banner_logo, (lx, ly))

    # 2. Main uppercase title + golden amber accent bar + subtitle
    clean_title = " ".join((title or "FEEDBACK").strip().upper().split())
    clean_sub = " ".join((subtitle or "Scan to Share Feedback").strip().split())

    f_title = _fit_font_single_line(draw, clean_title, W - 120, start_size=74, min_size=36, bold=True)
    th = _draw_centered_text(draw, 344, clean_title, f_title, WHITE, W)

    # Amber underline accent bar
    bar_w, bar_h = 200, 8
    bar_y = 344 + th + 42
    bx0 = (W - bar_w) // 2
    draw.rounded_rectangle([bx0, bar_y, bx0 + bar_w, bar_y + bar_h], radius=4, fill=AMBER)

    f_sub = _fit_font_single_line(draw, clean_sub, W - 140, start_size=48, min_size=26, bold=True)
    _draw_centered_text(draw, bar_y + bar_h + 44, clean_sub, f_sub, WHITE, W)

    # 3. White rounded QR container (sits identically over the clean campus background patch)
    qx0, qy0, qx1, qy1 = 248, 665, 952, 1369
    # Soft drop shadow under QR card
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.rounded_rectangle([qx0, qy0 + 10, qx1, qy1 + 14], radius=44, fill=(8, 18, 44, 110))
    shadow = shadow.filter(ImageFilter.GaussianBlur(radius=16))
    img = Image.alpha_composite(img, shadow)
    draw = ImageDraw.Draw(img)

    # Pure white QR rounded frame
    draw.rounded_rectangle([qx0, qy0, qx1, qy1], radius=42, fill=WHITE)

    # Four razor-sharp golden-amber L-shaped corner brackets hugging the rounded QR frame
    bl = 92
    bw = 15
    gap = 12
    lx0, ly0, rx1, by1 = qx0 - gap, qy0 - gap, qx1 + gap, qy1 + gap
    # Top-left
    draw.rectangle([lx0, ly0, lx0 + bl, ly0 + bw], fill=AMBER)
    draw.rectangle([lx0, ly0, lx0 + bw, ly0 + bl], fill=AMBER)
    # Top-right
    draw.rectangle([rx1 - bl, ly0, rx1, ly0 + bw], fill=AMBER)
    draw.rectangle([rx1 - bw, ly0, rx1, ly0 + bl], fill=AMBER)
    # Bottom-left
    draw.rectangle([lx0, by1 - bw, lx0 + bl, by1], fill=AMBER)
    draw.rectangle([lx0, by1 - bl, lx0 + bw, by1], fill=AMBER)
    # Bottom-right
    draw.rectangle([rx1 - bl, by1 - bw, rx1, by1], fill=AMBER)
    draw.rectangle([rx1 - bw, by1 - bl, rx1, by1], fill=AMBER)

    # Crisp centered QR code with Rathinam emblem badge
    qr_size = 612
    qr_img = _make_center_logo_qr(url, size_px=qr_size)
    qr_ix = qx0 + ((qx1 - qx0) - qr_size) // 2
    qr_iy = qy0 + ((qy1 - qy0) - qr_size) // 2
    img.alpha_composite(qr_img, (qr_ix, qr_iy))

    # 4. Optional translucent pill below QR (for specific Bus / Hostel Block posters ONLY)
    b_main = " ".join((badge_text or "").strip().split())
    b_sub = " ".join((badge_sub or "").strip().split())
    if b_main:
        pill_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        pd = ImageDraw.Draw(pill_layer)
        f_bmain = _fit_font_single_line(pd, b_main, W - 220, start_size=34, min_size=22, bold=True)
        mb = pd.textbbox((0, 0), b_main, font=f_bmain)
        mw = mb[2] - mb[0]

        if b_sub:
            f_bsub = _fit_font_single_line(pd, b_sub, W - 240, start_size=22, min_size=16, bold=False)
            sb = pd.textbbox((0, 0), b_sub, font=f_bsub)
            sw = sb[2] - sb[0]
            pw = min(W - 120, max(mw, sw) + 84)
            ph = 96
            py0 = 1408
            px0 = (W - pw) // 2
            pd.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=28, fill=(13, 27, 68, 224), outline=AMBER, width=4)
            pd.text(((W - mw) // 2, py0 + 14 - mb[1]), b_main, font=f_bmain, fill=WHITE)
            pd.text(((W - sw) // 2, py0 + 56 - sb[1]), b_sub, font=f_bsub, fill=(254, 240, 199))
        else:
            pw = min(W - 140, mw + 84)
            ph = 68
            py0 = 1422
            px0 = (W - pw) // 2
            pd.rounded_rectangle([px0, py0, px0 + pw, py0 + ph], radius=34, fill=(13, 27, 68, 224), outline=AMBER, width=4)
            pd.text(((W - mw) // 2, py0 + (ph - (mb[3] - mb[1])) // 2 - mb[1]), b_main, font=f_bmain, fill=WHITE)

        img = Image.alpha_composite(img, pill_layer)

    out = io.BytesIO()
    rgb = img.convert("RGB")
    if output_format.upper() == "JPEG":
        rgb.save(out, format="JPEG", quality=92, dpi=(300, 300))
    else:
        rgb.save(out, format="PNG", dpi=(300, 300), optimize=True)
    return out.getvalue()


@router.get("/catalog")
def get_feedback_qr_catalog():
    """
    Returns ONLY the 2 permanent common QR posters locked to https://rguedu.in/Report:
      - Transport Feedback (ALL buses): https://rguedu.in/Report/#transport-feedback
      - Hostel Feedback (ALL hostels — Boys & Girls): https://rguedu.in/Report/#hostel-feedback
    Each entry includes its saved Contact / Helpline phone number (printed on the poster only;
    the encoded QR link itself never changes).
    """
    clean_base = PERMANENT_BASE_URL
    contacts = get_saved_contacts()
    t_contact = contacts.get("transport", "")
    h_contact = contacts.get("hostel", "")

    universal = [
        {
            "id": "universal:transport",
            "qr_key": "transport",
            "group": "transport",
            "permanent": True,
            "contact_number": t_contact,
            "title": "TRANSPORT FEEDBACK",
            "subtitle": "Scan to Share Feedback",
            "badge_text": format_contact_badge(t_contact),
            "badge_sub": "",
            "label": "Transport Feedback (All Buses)",
            "meta": "One permanent common QR for ALL campus buses",
            "url": _build_transport_url(clean_base),
        },
        {
            "id": "universal:hostel",
            "qr_key": "hostel",
            "group": "hostel",
            "permanent": True,
            "contact_number": h_contact,
            "title": "HOSTEL FEEDBACK",
            "subtitle": "Scan to Share Feedback",
            "badge_text": format_contact_badge(h_contact),
            "badge_sub": "",
            "label": "Hostel Feedback (All Hostels)",
            "meta": "One permanent common QR for ALL Boys & Girls hostels",
            "url": _build_hostel_url(clean_base),
        },
    ]

    return {
        "base_url": clean_base,
        "locked_permanent": True,
        "universal": universal,
        "transport_buses": [],
        "hostel_blocks": [],
        "counts": {
            "universal": len(universal),
        },
    }


@router.put("/contact")
def update_qr_contact_number(req: QrContactUpdatePayload, request: Request):
    """Saves the Contact / Helpline phone number shown at the bottom of the Transport or Hostel QR poster."""
    ensure_qr_settings_table()
    key = (req.qr_key or "").strip().lower()
    if key not in ("transport", "hostel"):
        raise HTTPException(status_code=400, detail="Invalid qr_key. Use 'transport' or 'hostel'.")
    cleaned = _clean_contact_number(req.contact_number or "")
    auth_u = getattr(request.state, "auth_user", None) or {}
    actor = str(auth_u.get("full_name") or auth_u.get("username") or "Admin")[:120]
    db.execute_commit(
        """
        INSERT INTO feedback_qr_settings (qr_key, contact_number, updated_by, updated_at)
        VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
        ON CONFLICT (qr_key) DO UPDATE SET
            contact_number = EXCLUDED.contact_number,
            updated_by = EXCLUDED.updated_by,
            updated_at = CURRENT_TIMESTAMP;
        """,
        (key, cleaned, actor),
    )
    return {
        "status": "success",
        "qr_key": key,
        "contact_number": cleaned,
        "badge_text": format_contact_badge(cleaned),
        "updated_by": actor,
    }


@router.get("/poster.png")
def get_poster_png(
    url: str = Query(..., description="Target URL encoded inside the QR"),
    title: str = Query("TRANSPORT FEEDBACK"),
    subtitle: str = Query("Scan to Share Feedback"),
    badge_text: str = Query(""),
    badge_sub: str = Query(""),
    inline: bool = Query(False),
    filename: str = Query(""),
):
    clean_url = _sanitize_url(url)
    png_bytes = render_feedback_poster_png(
        url=clean_url,
        title=title[:60],
        subtitle=subtitle[:80],
        badge_text=badge_text[:60],
        badge_sub=badge_sub[:90],
    )
    fname = _safe_filename(filename or f"{title}_{badge_text}" if badge_text else title) + ".png"
    disp = "inline" if inline else "attachment"
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": f'{disp}; filename="{fname}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/svg")
def get_poster_qr_svg(url: str = Query(...), filename: str = Query("rathinam_feedback_qr")):
    clean_url = _sanitize_url(url)
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=10,
        border=2,
        image_factory=qrcode.image.svg.SvgPathImage,
    )
    qr.add_data(clean_url)
    qr.make(fit=True)
    buf = io.BytesIO()
    qr.make_image(fill_color="#14245C", back_color="#FFFFFF").save(buf)
    fname = _safe_filename(filename) + ".svg"
    return Response(
        content=buf.getvalue(),
        media_type="image/svg+xml",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/sheet.pdf")
def download_qr_sheet_pdf(
    scope: str = Query("all_universal"),  # all_universal | transport_universal | hostel_all | single
    layout: str = Query("4up"),           # 4up | 2up | 1up
    url: str = Query(""),
    title: str = Query("TRANSPORT FEEDBACK"),
    subtitle: str = Query("Scan to Share Feedback"),
    badge_text: str = Query(""),
    badge_sub: str = Query(""),
):
    clean_base = PERMANENT_BASE_URL
    items: List[Dict[str, str]] = []
    sc = (scope or "all_universal").strip().lower()

    if sc == "all_universal":
        cat = get_feedback_qr_catalog()
        for u in cat["universal"]:
            items.append({
                "url": u["url"],
                "title": u["title"],
                "subtitle": u["subtitle"],
                "badge_text": u["badge_text"],
                "badge_sub": u["badge_sub"],
            })
        fname = f"rathinam_all_feedback_qr_permanent_{layout}.pdf"
    elif sc in ("hostel_universal", "hostel_all"):
        # Locked to the ONE permanent common Hostel link (Boys & Girls combined)
        h_url = _build_hostel_url(clean_base)
        h_badge = format_contact_badge(get_saved_contact("hostel"))
        count = 4 if layout == "4up" else (2 if layout == "2up" else 1)
        for _ in range(count):
            items.append({
                "url": h_url,
                "title": "HOSTEL FEEDBACK",
                "subtitle": "Scan to Share Feedback",
                "badge_text": h_badge,
                "badge_sub": "",
            })
        fname = f"rathinam_hostel_common_qr_permanent_{layout}.pdf"
    elif sc in ("transport_universal", "transport_all"):
        # Locked to the ONE permanent Universal Transport link (no per-bus QRs)
        t_url = _build_transport_url(clean_base)
        t_badge = format_contact_badge(get_saved_contact("transport"))
        count = 4 if layout == "4up" else (2 if layout == "2up" else 1)
        for _ in range(count):
            items.append({
                "url": t_url,
                "title": "TRANSPORT FEEDBACK",
                "subtitle": "Scan to Share Feedback",
                "badge_text": t_badge,
                "badge_sub": "",
            })
        fname = f"rathinam_transport_universal_qr_permanent_{layout}.pdf"
    else:
        clean_url = _sanitize_url(url) if url else _build_transport_url(clean_base)
        count = 4 if layout == "4up" else (2 if layout == "2up" else 1)
        for _ in range(count):
            items.append({
                "url": clean_url,
                "title": title[:60],
                "subtitle": subtitle[:80],
                "badge_text": badge_text[:60],
                "badge_sub": badge_sub[:90],
            })
        fname = f"rathinam_qr_poster_{_safe_filename(title)}_{layout}.pdf"

    page_w, page_h = A4
    if layout == "1up":
        cols, rows_per_page = 1, 1
        margin_x, margin_y, gap_x, gap_y = 28, 28, 0, 0
    elif layout == "2up":
        cols, rows_per_page = 1, 2
        margin_x, margin_y, gap_x, gap_y = 56, 22, 0, 16
    else:
        cols, rows_per_page = 2, 2
        margin_x, margin_y, gap_x, gap_y = 20, 22, 16, 16

    cell_w = (page_w - margin_x * 2 - gap_x * (cols - 1)) / cols
    cell_h = (page_h - margin_y * 2 - gap_y * (rows_per_page - 1)) / rows_per_page

    aspect = 1200.0 / 1540.0
    if cell_w / cell_h > aspect:
        draw_h = cell_h - 6
        draw_w = draw_h * aspect
    else:
        draw_w = cell_w - 6
        draw_h = draw_w / aspect

    pdf_buf = io.BytesIO()
    c = pdf_canvas.Canvas(pdf_buf, pagesize=A4)
    c.setTitle("Rathinam Global University — Feedback QR Posters")

    per_page = cols * rows_per_page
    for idx, st_item in enumerate(items):
        slot = idx % per_page
        if idx > 0 and slot == 0:
            c.showPage()

        col = slot % cols
        row = slot // cols
        x0 = margin_x + col * (cell_w + gap_x)
        y_top = page_h - margin_y - row * (cell_h + gap_y)
        y0 = y_top - cell_h

        if per_page > 1:
            c.saveState()
            c.setDash(4, 4)
            c.setStrokeColorRGB(0.65, 0.70, 0.78)
            c.setLineWidth(0.75)
            c.rect(x0, y0, cell_w, cell_h, stroke=1, fill=0)
            c.restoreState()

        png_bytes = render_feedback_poster_png(
            url=st_item["url"],
            title=st_item["title"],
            subtitle=st_item["subtitle"],
            badge_text=st_item["badge_text"],
            badge_sub=st_item["badge_sub"],
            output_format="JPEG",
        )
        img_reader = ImageReader(io.BytesIO(png_bytes))
        ix = x0 + (cell_w - draw_w) / 2
        iy = y0 + (cell_h - draw_h) / 2
        c.drawImage(img_reader, ix, iy, width=draw_w, height=draw_h, mask="auto")

    c.save()
    return Response(
        content=pdf_buf.getvalue(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "no-store",
        },
    )
