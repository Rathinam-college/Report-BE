"""
Transport Student Feedback QR Code & Print-Ready Bus Sticker Generator.

Generates (100% locally, zero external API calls):
  - Vector SVG QR codes (ERROR_CORRECT_H for reliable scanning in buses)
  - 300-DPI printable Rathinam Bus Sticker PNGs (Universal or Bus-Specific)
  - Multi-page A4 print-ready PDF sheets (4-up, 2-up, or 1-up poster) with dashed cut lines
"""

import io
import os
import re
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote_plus, urlencode, urlparse

import qrcode
import qrcode.image.svg
from fastapi import APIRouter, HTTPException, Query
from fastapi.responses import Response
from PIL import Image, ImageDraw, ImageFont
from reportlab.lib.pagesizes import A4
from reportlab.lib.utils import ImageReader
from reportlab.pdfgen import canvas as pdf_canvas

import database as db
import transport_feedback_master

router = APIRouter(prefix="/api/transport/feedback/qr", tags=["Transport Feedback QR"])

# Brand Palette (matches Rathinam Operations Portal)
NAVY = (20, 36, 92)        # #14245C
NAVY_DARK = (13, 25, 66)   # #0D1942
AMBER = (245, 165, 36)     # #F5A524
AMBER_LIGHT = (255, 248, 234)  # #FFF8EA
BLUE_SOFT = (234, 240, 255)    # #EAF0FF
SLATE = (71, 85, 105)      # #475569
MUTED = (100, 116, 139)    # #64748B
BORDER = (213, 220, 238)   # #D5DCEE
WHITE = (255, 255, 255)
INK = (15, 23, 42)         # #0F172A
GREEN_BG = (228, 246, 236) # #E4F6EC
GREEN_TXT = (15, 107, 58)  # #0F6B3A

_BACKEND_DIR = os.path.dirname(os.path.abspath(__file__))
_LOGO_CANDIDATES = [
    os.path.join(_BACKEND_DIR, "static", "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "..", "frontend", "public", "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "..", "frontend", "dist", "rathinam_logo.png"),
]

_FONT_BOLD_CANDIDATES = [
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    r"C:\Windows\Fonts\segoeuib.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSansBold.ttf",
]
_FONT_REG_CANDIDATES = [
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
    r"C:\Windows\Fonts\segoeui.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    "/usr/share/fonts/truetype/liberation/LiberationSans-Regular.ttf",
    "/usr/share/fonts/truetype/freefont/FreeSans.ttf",
]


def _load_font(size: int, bold: bool = False) -> ImageFont.ImageFont:
    candidates = _FONT_BOLD_CANDIDATES if bold else _FONT_REG_CANDIDATES
    for path in candidates:
        if os.path.isfile(path):
            try:
                return ImageFont.truetype(path, size=size)
            except Exception:
                continue
    return ImageFont.load_default()


def _load_logo(target_px: int) -> Optional[Image.Image]:
    for path in _LOGO_CANDIDATES:
        if os.path.isfile(path):
            try:
                img = Image.open(path).convert("RGBA")
                img.thumbnail((target_px, target_px), Image.Resampling.LANCZOS)
                return img
            except Exception:
                continue
    return None


def _sanitize_url(raw_url: str) -> str:
    val = (raw_url or "").strip()
    if not val or len(val) > 600:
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


def _build_feedback_url(base_url: str, fleet: str = "", bus: str = "") -> str:
    clean_base = _sanitize_base_url(base_url)
    params = {}
    if (fleet or "").strip():
        params["fleet"] = fleet.strip()
    if (bus or "").strip():
        params["bus"] = bus.strip()
    if params:
        return f"{clean_base}/#transport-feedback?{urlencode(params, quote_via=quote_plus)}"
    return f"{clean_base}/#transport-feedback"


def _short_display_url(url: str) -> str:
    return re.sub(r"^https?://", "", url, flags=re.IGNORECASE)


def _safe_filename(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]+", "_", (text or "").strip()).strip("_") or "bus"


def _wrap_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_width: int, max_lines: int = 2) -> List[str]:
    clean = " ".join((text or "").split())
    if not clean:
        return []
    words = clean.split(" ")
    lines: List[str] = []
    current = ""
    for w in words:
        candidate = w if not current else f"{current} {w}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if bbox[2] - bbox[0] <= max_width:
            current = candidate
        else:
            if current:
                lines.append(current)
            current = w
            if len(lines) == max_lines - 1:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    # Truncate final line cleanly if words remained
    consumed = " ".join(lines).split(" ")
    if len(consumed) < len(words) and lines:
        last = lines[-1]
        while last and draw.textbbox((0, 0), last + "...", font=font)[2] > max_width:
            last = last[:-1].rstrip()
        lines[-1] = (last + "...") if last else "..."
    return lines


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


def _make_qr_image(url: str, size_px: int = 580) -> Image.Image:
    qr = qrcode.QRCode(
        version=None,
        error_correction=qrcode.constants.ERROR_CORRECT_H,
        box_size=14,
        border=2,
    )
    qr.add_data(url)
    qr.make(fit=True)
    qr_img = qr.make_image(fill_color="#14245C", back_color="#FFFFFF").convert("RGBA")
    qr_img = qr_img.resize((size_px, size_px), Image.Resampling.NEAREST)

    # Small clean center emblem badge (safe under ERROR_CORRECT_H ~30% tolerance)
    logo = _load_logo(int(size_px * 0.145))
    if logo:
        badge_r = int(size_px * 0.19)
        bx0 = (size_px - badge_r) // 2
        by0 = (size_px - badge_r) // 2
        draw = ImageDraw.Draw(qr_img)
        draw.rounded_rectangle(
            [bx0, by0, bx0 + badge_r, by0 + badge_r],
            radius=18,
            fill=WHITE,
            outline=AMBER,
            width=4,
        )
        lx = (size_px - logo.width) // 2
        ly = (size_px - logo.height) // 2
        qr_img.alpha_composite(logo, (lx, ly))
    return qr_img


def render_bus_sticker_png(
    url: str,
    fleet_label: str = "",
    vehicle_no: str = "",
    route_name: str = "",
) -> bytes:
    """Delegates to the unified campus-poster QR generator (official RGU poster design)."""
    import feedback_qr
    contact_badge = feedback_qr.format_contact_badge(feedback_qr.get_saved_contact("transport"))
    return feedback_qr.render_feedback_poster_png(
        url=url,
        title="TRANSPORT FEEDBACK",
        subtitle="Scan to Share Feedback",
        badge_text=contact_badge,
        badge_sub="",
    )


@router.get("/svg")
def get_qr_svg(url: str = Query(..., description="Full feedback form URL")):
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
    return Response(
        content=buf.getvalue(),
        media_type="image/svg+xml",
        headers={
            "Content-Disposition": 'inline; filename="rathinam_transport_feedback_qr.svg"',
            "Cache-Control": "no-store",
        },
    )


PERMANENT_TRANSPORT_BASE = "https://rguedu.in/Report"


@router.get("/sticker.png")
def download_sticker_png(
    inline: bool = Query(False),
):
    """Locked to the ONE permanent Universal Transport QR link so printed bus stickers never break."""
    url = _build_feedback_url(PERMANENT_TRANSPORT_BASE)
    png_bytes = render_bus_sticker_png(url=url)
    disp = "inline" if inline else "attachment"
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": f'{disp}; filename="bus_sticker_universal_permanent.png"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/all-buses.pdf")
def download_all_buses_pdf(
    layout: str = Query("4up"),
):
    """Generates A4 sheets of the ONE permanent Universal Transport QR sticker (no per-bus QRs)."""
    url = _build_feedback_url(PERMANENT_TRANSPORT_BASE)
    count = 4 if layout == "4up" else (2 if layout == "2up" else 1)
    stickers: List[Dict[str, str]] = [
        {"url": url, "fleet_label": "", "vehicle_no": "", "route_name": ""}
        for _ in range(count)
    ]
    filename = f"rathinam_transport_universal_permanent_{layout}.pdf"

    # A4 portrait (595.28 x 841.89 pt)
    page_w, page_h = A4
    if layout == "1up":
        cols, rows_per_page = 1, 1
        margin_x, margin_y, gap_x, gap_y = 32, 32, 0, 0
    elif layout == "2up":
        cols, rows_per_page = 1, 2
        margin_x, margin_y, gap_x, gap_y = 60, 22, 0, 16
    else:
        cols, rows_per_page = 2, 2
        margin_x, margin_y, gap_x, gap_y = 22, 24, 18, 18

    cell_w = (page_w - margin_x * 2 - gap_x * (cols - 1)) / cols
    cell_h = (page_h - margin_y * 2 - gap_y * (rows_per_page - 1)) / rows_per_page

    # Preserve sticker aspect ratio 1200:1540
    aspect = 1200.0 / 1540.0
    if cell_w / cell_h > aspect:
        draw_h = cell_h - 6
        draw_w = draw_h * aspect
    else:
        draw_w = cell_w - 6
        draw_h = draw_w / aspect

    pdf_buf = io.BytesIO()
    c = pdf_canvas.Canvas(pdf_buf, pagesize=A4)
    c.setTitle("Rathinam Transport Feedback QR Bus Stickers")

    per_page = cols * rows_per_page
    for idx, st_item in enumerate(stickers):
        slot = idx % per_page
        if idx > 0 and slot == 0:
            c.showPage()

        col = slot % cols
        row = slot // cols
        x0 = margin_x + col * (cell_w + gap_x)
        y_top = page_h - margin_y - row * (cell_h + gap_y)
        y0 = y_top - cell_h

        # Dashed light scissor cut guide around cell
        if per_page > 1:
            c.saveState()
            c.setDash(4, 4)
            c.setStrokeColorRGB(0.65, 0.70, 0.78)
            c.setLineWidth(0.75)
            c.rect(x0, y0, cell_w, cell_h, stroke=1, fill=0)
            c.restoreState()

        png_bytes = render_bus_sticker_png(
            url=st_item["url"],
            fleet_label=st_item["fleet_label"],
            vehicle_no=st_item["vehicle_no"],
            route_name=st_item["route_name"],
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
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )
