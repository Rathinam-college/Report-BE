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
    os.path.join(_BACKEND_DIR, "..", "frontend", "public", "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "..", "frontend", "dist", "rathinam_logo.png"),
    os.path.join(_BACKEND_DIR, "static", "rathinam_logo.png"),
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
    """Renders a 300-DPI print-ready 1200x1680 px (approx 4x5.6 in / A5 ratio) bus sticker."""
    W, H = 1200, 1680
    img = Image.new("RGBA", (W, H), WHITE)
    draw = ImageDraw.Draw(img)

    # Subtle outer cut-guide border & white bleed margin
    pad = 26
    card_x0, card_y0, card_x1, card_y1 = pad, pad, W - pad, H - pad
    draw.rounded_rectangle([card_x0, card_y0, card_x1, card_y1], radius=48, fill=WHITE, outline=NAVY, width=10)

    # Clipped Header (deep navy rounded top)
    hdr_h = 335
    hdr_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    hd = ImageDraw.Draw(hdr_layer)
    hd.rounded_rectangle([card_x0 + 5, card_y0 + 5, card_x1 - 5, card_y0 + hdr_h], radius=42, fill=NAVY)
    hd.rectangle([card_x0 + 5, card_y0 + 180, card_x1 - 5, card_y0 + hdr_h], fill=NAVY)
    img.alpha_composite(hdr_layer)

    # Amber accent stripe directly under header
    draw.rectangle([card_x0 + 5, card_y0 + hdr_h, card_x1 - 5, card_y0 + hdr_h + 18], fill=AMBER)

    # Header Logo in crisp white rounded square
    logo = _load_logo(130)
    logo_box_w = 158
    logo_box_x = (W - logo_box_w) // 2
    logo_box_y = card_y0 + 36
    draw.rounded_rectangle([logo_box_x, logo_box_y, logo_box_x + logo_box_w, logo_box_y + 132], radius=24, fill=WHITE)
    if logo:
        lx = logo_box_x + (logo_box_w - logo.width) // 2
        ly = logo_box_y + (132 - logo.height) // 2
        img.alpha_composite(logo, (lx, ly))

    f_org = _load_font(30, bold=True)
    f_title = _load_font(56, bold=True)
    f_sub_hdr = _load_font(26, bold=False)

    _draw_centered_text(draw, card_y0 + 184, "RATHINAM GROUP OF INSTITUTIONS", f_org, AMBER, W)
    _draw_centered_text(draw, card_y0 + 226, "TRANSPORT FEEDBACK", f_title, WHITE, W)
    _draw_centered_text(draw, card_y0 + 292, "Campus Bus Operations  •  Student Voice", f_sub_hdr, (219, 234, 254), W)

    # Call-to-action pill + headline
    f_pill = _load_font(25, bold=True)
    f_scan = _load_font(44, bold=True)
    f_prompt = _load_font(26, bold=False)

    pill_y = card_y0 + hdr_h + 44
    pill_w, pill_h = 460, 52
    px0 = (W - pill_w) // 2
    draw.rounded_rectangle([px0, pill_y, px0 + pill_w, pill_y + pill_h], radius=26, fill=AMBER_LIGHT, outline=AMBER, width=3)
    _draw_centered_text(draw, pill_y + 11, "POINT PHONE CAMERA HERE", f_pill, (138, 74, 0), W)

    _draw_centered_text(draw, pill_y + 72, "Scan to Share Feedback", f_scan, NAVY, W)
    _draw_centered_text(draw, pill_y + 130, "On-time  •  Safe Driving  •  Staff Behaviour  •  Seating", f_prompt, SLATE, W)

    # QR Frame with stylish corner scan brackets
    qr_size = 576
    qr_pad = 30
    frame_size = qr_size + qr_pad * 2
    fx0 = (W - frame_size) // 2
    fy0 = pill_y + 190
    fx1 = fx0 + frame_size
    fy1 = fy0 + frame_size

    draw.rounded_rectangle([fx0, fy0, fx1, fy1], radius=34, fill=WHITE, outline=BORDER, width=5)

    # Amber corner scan brackets outside QR
    bl = 58
    bw = 10
    o = 10
    # Top-left
    draw.line([(fx0 - o, fy0 - o + bl), (fx0 - o, fy0 - o), (fx0 - o + bl, fy0 - o)], fill=AMBER, width=bw)
    # Top-right
    draw.line([(fx1 + o - bl, fy0 - o), (fx1 + o, fy0 - o), (fx1 + o, fy0 - o + bl)], fill=AMBER, width=bw)
    # Bottom-left
    draw.line([(fx0 - o, fy1 + o - bl), (fx0 - o, fy1 + o), (fx0 - o + bl, fy1 + o)], fill=AMBER, width=bw)
    # Bottom-right
    draw.line([(fx1 + o - bl, fy1 + o), (fx1 + o, fy1 + o), (fx1 + o, fy1 + o - bl)], fill=AMBER, width=bw)

    qr_img = _make_qr_image(url, qr_size)
    img.alpha_composite(qr_img, (fx0 + qr_pad, fy0 + qr_pad))

    # Bus / Universal Badge Box below QR
    info_y0 = fy1 + 42
    info_h = 216
    ix0, ix1 = card_x0 + 68, card_x1 - 68
    is_bus_specific = bool((vehicle_no or "").strip())

    draw.rounded_rectangle([ix0, info_y0, ix1, info_y0 + info_h], radius=26, fill=BLUE_SOFT, outline=(191, 219, 254), width=3)

    if is_bus_specific:
        f_lbl = _load_font(22, bold=True)
        f_bus = _load_font(54, bold=True)
        f_route = _load_font(27, bold=True)
        f_tag = _load_font(23, bold=True)

        badge_text = (fleet_label or "Campus Bus").upper()
        _draw_centered_text(draw, info_y0 + 18, badge_text, f_lbl, (47, 75, 184), W)
        _draw_centered_text(draw, info_y0 + 50, vehicle_no.strip().upper(), f_bus, NAVY, W)

        if (route_name or "").strip():
            lines = _wrap_text(draw, f"Route: {route_name.strip()}", f_route, (ix1 - ix0) - 48, max_lines=2)
            ly = info_y0 + 124
            for ln in lines:
                _draw_centered_text(draw, ly, ln, f_route, SLATE, W)
                ly += 34
        else:
            _draw_centered_text(draw, info_y0 + 132, "Auto-selects this bus when scanned", f_tag, GREEN_TXT, W)
    else:
        f_lbl = _load_font(23, bold=True)
        f_all = _load_font(46, bold=True)
        f_sub = _load_font(26, bold=False)
        _draw_centered_text(draw, info_y0 + 28, "UNIVERSAL STICKER", f_lbl, (47, 75, 184), W)
        _draw_centered_text(draw, info_y0 + 68, "FOR ALL CAMPUS BUSES", f_all, NAVY, W)
        _draw_centered_text(draw, info_y0 + 134, "University Fleet  •  RPS Branch  •  KPM Branch", f_sub, SLATE, W)

    # Bottom Footer Bar (clipped inside outer navy border)
    ftr_h = 132
    ftr_y0 = card_y1 - ftr_h - 5
    ftr_layer = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    fd = ImageDraw.Draw(ftr_layer)
    fd.rounded_rectangle([card_x0 + 5, ftr_y0, card_x1 - 5, card_y1 - 5], radius=40, fill=NAVY_DARK)
    fd.rectangle([card_x0 + 5, ftr_y0, card_x1 - 5, ftr_y0 + 48], fill=NAVY_DARK)
    img.alpha_composite(ftr_layer)

    # Re-stroke outer rounded border on top so header/footer corners sit seamlessly flush
    draw.rounded_rectangle([card_x0, card_y0, card_x1, card_y1], radius=48, outline=NAVY, width=10)

    f_ftr1 = _load_font(28, bold=True)
    f_ftr2 = _load_font(22, bold=False)
    _draw_centered_text(draw, ftr_y0 + 24, "Takes 30 seconds  •  No Login Required", f_ftr1, AMBER, W)
    # Show clean base URL in footer (full ?fleet=&bus= query stays encoded inside the QR)
    disp = _short_display_url(url.split("?", 1)[0])
    if len(disp) > 58:
        disp = disp[:55] + "..."
    _draw_centered_text(draw, ftr_y0 + 72, disp, f_ftr2, (226, 232, 240), W)

    out = io.BytesIO()
    img.convert("RGB").save(out, format="PNG", dpi=(300, 300), optimize=True)
    return out.getvalue()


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


@router.get("/sticker.png")
def download_sticker_png(
    base_url: str = Query("https://rguedu.in/Report"),
    mode: str = Query("universal"),
    fleet: str = Query(""),
    fleet_label: str = Query(""),
    bus: str = Query(""),
    route: str = Query(""),
    inline: bool = Query(False),
):
    is_bus = mode.lower() == "bus" and bool((bus or "").strip())
    url = _build_feedback_url(base_url, fleet=fleet if is_bus else "", bus=bus if is_bus else "")
    label = (fleet_label or fleet or "Campus Bus").strip()
    if label == "University":
        label = "University Fleet"
    elif label in ("RPS", "KPM"):
        label = f"{label} Branch"

    png_bytes = render_bus_sticker_png(
        url=url,
        fleet_label=label if is_bus else "",
        vehicle_no=bus if is_bus else "",
        route_name=route if is_bus else "",
    )
    fname = (
        f"bus_sticker_{_safe_filename(fleet)}_{_safe_filename(bus)}.png"
        if is_bus
        else "bus_sticker_universal_all_buses.png"
    )
    disp = "inline" if inline else "attachment"
    return Response(
        content=png_bytes,
        media_type="image/png",
        headers={
            "Content-Disposition": f'{disp}; filename="{fname}"',
            "Cache-Control": "no-store",
        },
    )


@router.get("/all-buses.pdf")
def download_all_buses_pdf(
    base_url: str = Query("https://rguedu.in/Report"),
    fleet: str = Query("all"),
    mode: str = Query("bus"),
    layout: str = Query("4up"),
):
    transport_feedback_master.ensure_master_tables_and_seed()
    clean_base = _sanitize_base_url(base_url)

    fleet_labels_rows = db.execute_query(
        "SELECT fleet_name, display_label FROM transport_feedback_master_fleets;"
    ) or []
    fleet_label_map = {
        str(r["fleet_name"]): str(r.get("display_label") or r["fleet_name"])
        for r in fleet_labels_rows
    }

    stickers: List[Dict[str, str]] = []
    if mode.lower() == "universal":
        url = _build_feedback_url(clean_base)
        count = 4 if layout == "4up" else (2 if layout == "2up" else 1)
        for _ in range(count):
            stickers.append({"url": url, "fleet_label": "", "vehicle_no": "", "route_name": ""})
        filename = f"rathinam_transport_universal_qr_{layout}.pdf"
    else:
        if fleet and fleet.lower() != "all":
            bus_rows = db.execute_query(
                """
                SELECT fleet, vehicle_no, route_name
                FROM transport_feedback_master_buses
                WHERE is_active = TRUE AND LOWER(fleet) = LOWER(%s)
                ORDER BY display_order ASC, id ASC;
                """,
                (fleet.strip(),),
            ) or []
        else:
            bus_rows = db.execute_query(
                """
                SELECT fleet, vehicle_no, route_name
                FROM transport_feedback_master_buses
                WHERE is_active = TRUE
                ORDER BY fleet ASC, display_order ASC, id ASC;
                """
            ) or []

        if not bus_rows:
            raise HTTPException(status_code=404, detail="No active buses found for the selected fleet.")

        for b in bus_rows:
            fl = str(b.get("fleet") or "").strip()
            vno = str(b.get("vehicle_no") or "").strip()
            rt = str(b.get("route_name") or "").strip()
            stickers.append({
                "url": _build_feedback_url(clean_base, fleet=fl, bus=vno),
                "fleet_label": fleet_label_map.get(fl, fl),
                "vehicle_no": vno,
                "route_name": rt,
            })
        filename = f"rathinam_bus_qr_stickers_{_safe_filename(fleet)}_{layout}.pdf"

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

    # Preserve sticker aspect ratio 1200:1680 (5:7)
    aspect = 1200.0 / 1680.0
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
