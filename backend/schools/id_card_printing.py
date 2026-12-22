"""
Print-ready PDF generation for ID cards (Prompt 4).

Produces front/back physical-size PDFs with bleed, subtle trim/crop marks,
embedded Unicode fonts when available, 300 DPI target raster artwork and
portraits, explicit overflow handling (shrink, wrap, ellipsis), and transparent
diagnostics without inventing missing data.
"""

import io
import logging
import uuid
from datetime import timedelta
from pathlib import Path

from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from PIL import Image, ImageOps
from pypdf import PdfReader, PdfWriter, Transformation
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont, shapeStr
from reportlab.pdfgen import canvas

from .id_card_templates import SAMPLE_STUDENT, SAMPLE_TEACHER, _artwork_dpi_warning, render_artwork_to_png_bytes, render_pdf_page
from .models import (
    IdCardPrintArtifact,
    IdCardRequest,
    IdCardRequestStatusEvent,
    IdCardRequestStudent,
    IdCardTemplate,
    print_artifact_path,
)

logger = logging.getLogger(__name__)

# A generation claim older than this belongs to a worker that died.
CLAIM_TIMEOUT = timedelta(minutes=15)
MAX_AUTO_ATTEMPTS = 3

# (regular, bold), each a file and its index inside a .ttc. Nirmala covers every Indian script
# on Windows; the Debian Noto files are one script each, so text is split between them.
_NOTO = "/usr/share/fonts/truetype/noto/NotoSans"
_FONT_FILES = [
    (("C:/Windows/Fonts/Nirmala.ttc", 0), ("C:/Windows/Fonts/Nirmala.ttc", 1)),
    (("C:/Windows/Fonts/Nirmala.ttf", 0), ("C:/Windows/Fonts/NirmalaB.ttf", 0)),  # older Windows, store server
    *(
        ((f"{_NOTO}{script}-Regular.ttf", 0), (f"{_NOTO}{script}-Bold.ttf", 0))
        for script in ("", "Gujarati", "Devanagari", "Bengali", "Tamil", "Telugu", "Kannada", "Malayalam", "Gurmukhi", "Oriya")
    ),
    (("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 0), ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 0)),
]
_FONTS: dict[bool, list[str]] | None = None


def _fonts(bold: bool) -> list[str]:
    """Names of the embedded fonts found on this host, in order of preference."""
    global _FONTS
    if _FONTS is None:
        found: dict[bool, list[str]] = {False: [], True: []}
        for number, files in enumerate(_FONT_FILES):
            for is_bold, (path, index) in zip((False, True), files):
                if not Path(path).exists():
                    continue
                name = f"SSCard{number}{'B' if is_bold else ''}"
                try:
                    pdfmetrics.registerFont(TTFont(name, path, subfontIndex=index, shapable=True))
                    found[is_bold].append(name)
                except Exception as exc:
                    logger.warning("Could not register font %s: %s", path, exc)
        found[True] = found[True] or found[False]
        _FONTS = found
    return _FONTS[bold]


def _covers(font_name: str, char: str) -> bool:
    return ord(char) in pdfmetrics.getFont(font_name).face.charToGlyph


def _unprintable(text: str, bold: bool) -> bool:
    names = _fonts(bold)
    if not names:
        return any(ord(ch) > 255 for ch in text)
    return any(
        not ch.isspace() and ch not in "\u200c\u200d" and not any(_covers(n, ch) for n in names) for ch in text
    )


def _runs(text: str, bold: bool, size: float) -> list[tuple[str, str]]:
    """Split text into (font, piece) so that every character has a glyph, shaping Indic pieces."""
    names = _fonts(bold)
    if not names:
        return [("Helvetica-Bold" if bold else "Helvetica", text)]
    pieces: list[list[str]] = []
    for ch in text:
        current = pieces[-1][0] if pieces else None
        if current and (ch.isspace() or ch in "\u200c\u200d" or _covers(current, ch)):
            pieces[-1][1] += ch
            continue
        name = next((n for n in names if _covers(n, ch)), current or names[0])
        if name == current:
            pieces[-1][1] += ch
        else:
            pieces.append([name, ch])
    return [
        (name, shapeStr(piece, name, size) if any(ord(ch) > 0x2FF for ch in piece) else piece)
        for name, piece in pieces
    ]


def _piece_width(name: str, piece: str, size: float) -> float:
    """Drawn width. stringWidth ignores that joined Indic letters take less room, so names sat off centre."""
    shape = getattr(piece, "__shapeData__", None)
    if shape:
        return sum(glyph.x_advance for glyph in shape) * size / 1000
    return pdfmetrics.stringWidth(piece, name, size)


def _width(text: str, bold: bool, size: float) -> float:
    return sum(_piece_width(name, piece, size) for name, piece in _runs(text, bold, size))


def _draw_text(c: canvas.Canvas, x: float, y: float, w: float, text: str, bold: bool, size: float, align: str):
    runs = _runs(text, bold, size)
    total = sum(_piece_width(name, piece, size) for name, piece in runs)
    x += (w - total) / 2 if align == "center" else (w - total) if align == "right" else 0
    for name, piece in runs:
        c.setFont(name, size)
        c.drawString(x, y, piece)
        x += _piece_width(name, piece, size)


def _fit_photo(raw_bytes: bytes, target_w_px: int, target_h_px: int, crop_mode: str = "cover") -> tuple[bytes, int, int]:
    """Fit a portrait photo into the target pixel frame (cover or contain) preserving EXIF orientation."""
    with Image.open(io.BytesIO(raw_bytes)) as img:
        img = ImageOps.exif_transpose(img).convert("RGB")
        src_w, src_h = img.size
        target_w_px = max(1, target_w_px)
        target_h_px = max(1, target_h_px)
        if crop_mode == "contain":
            fitted = ImageOps.contain(img, (target_w_px, target_h_px), method=Image.Resampling.LANCZOS)
            bg = Image.new("RGB", (target_w_px, target_h_px), (255, 255, 255))
            bg.paste(fitted, ((target_w_px - fitted.width) // 2, (target_h_px - fitted.height) // 2))
            out = bg
        else:
            out = ImageOps.fit(img, (target_w_px, target_h_px), method=Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        out.save(buf, format="JPEG", quality=92)
        return buf.getvalue(), src_w, src_h


def _format_value(field: str, details: dict, school_name: str, branch_name: str) -> str:
    if field == "school_name":
        return school_name or ""
    if field == "branch_name":
        return branch_name or ""
    val = details.get(field, "")
    if val is None:
        return ""
    text = str(val).strip()
    if field in ("date_of_birth", "joining_date") and text and "-" in text:
        parts = text.split("-")
        if len(parts) == 3:
            return f"{parts[2]}/{parts[1]}/{parts[0]}"
    if field == "phone" and not text:
        # The form needs any one parent number, and it may be the father's or mother's mobile.
        return str(details.get("father_mobile") or details.get("mother_mobile") or "").strip()
    if field == "gender" and text:
        return "Girl" if text.upper() == "FEMALE" else "Boy" if text.upper() == "MALE" else text
    return text


def _draw_crop_marks(c: canvas.Canvas, page_w: float, page_h: float, bleed: float):
    if bleed <= 0:
        return
    c.saveState()
    c.setStrokeColor(HexColor("#94a3b8"))
    c.setLineWidth(0.35)
    tick = min(bleed * 0.75, 3 * mm)
    # 4 corners: top-left, top-right, bottom-left, bottom-right
    for x in (bleed, page_w - bleed):
        c.line(x, 0, x, tick)
        c.line(x, page_h - tick, x, page_h)
    for y in (bleed, page_h - bleed):
        c.line(0, y, tick, y)
        c.line(page_w - tick, y, page_w, y)
    c.restoreState()


def _wrap_text(text: str, bold: bool, size: float, max_width: float) -> list[str]:
    lines: list[str] = []
    for word in text.split():
        candidate = f"{lines[-1]} {word}" if lines else word
        if lines and _width(candidate, bold, size) <= max_width:
            lines[-1] = candidate
        else:
            lines.append(word)
    return lines


def _ellipsis_fit(text: str, bold: bool, size: float, max_width: float, *, cut: bool = False) -> str:
    """Shorten to the width. cut=True marks text that already lost its following lines."""
    if not cut and _width(text, bold, size) <= max_width:
        return text
    while text and _width(text + "...", bold, size) > max_width:
        text = text[:-1]
    return text.rstrip() + "..." if text else ""


def _blank_warnings(tpl, rows, include_back: bool, school_name: str, branch_name: str) -> list[str]:
    """One line per detail the design has room for but some cards do not have."""
    lines = []
    for side in ("front", "back") if include_back else ("front",):
        for el in (tpl.layout or {}).get(side, []):
            if el.get("type") == "photo":
                continue
            field = el.get("field", "")
            blank = [r for r in rows if not _format_value(field, dict(r.details or {}), school_name, branch_name)]
            if blank:
                names = ", ".join(str((r.details or {}).get("name", "card"))[:40] for r in blank[:3])
                more = f" and {len(blank) - 3} more" if len(blank) > 3 else ""
                lines.append(f"{el.get('label') or field} is blank for {names}{more}.")
    return lines


def _draw_side(
    c: canvas.Canvas,
    tpl: IdCardTemplate,
    side: str,
    details: dict,
    portrait_bytes: bytes | None,
    school_name: str,
    branch_name: str,
    background: ImageReader | None,
    warnings: list[str],
):
    trim_w = float(tpl.width_mm) * mm
    trim_h = float(tpl.height_mm) * mm
    bleed = float(tpl.bleed_mm) * mm
    page_w = trim_w + 2 * bleed
    page_h = trim_h + 2 * bleed

    c.setPageSize((page_w, page_h))
    c.setBleedBox((0, 0, page_w, page_h))
    c.setTrimBox((bleed, bleed, page_w - bleed, page_h - bleed))
    # White canvas background
    c.setFillColor(HexColor("#ffffff"))
    c.rect(0, 0, page_w, page_h, stroke=0, fill=1)

    if background:
        c.drawImage(background, 0, 0, width=page_w, height=page_h, mask="auto")
    else:
        # Clean outline so cards without artwork remain readable and aligned
        c.setStrokeColor(HexColor("#cbd5e1"))
        c.setLineWidth(0.5)
        c.rect(bleed, bleed, trim_w, trim_h, stroke=1, fill=0)

    _draw_crop_marks(c, page_w, page_h, bleed)

    elements = (tpl.layout or {}).get(side, [])
    for el in elements:
        ex = bleed + float(el.get("x", 0)) * trim_w
        ey_top = float(el.get("y", 0)) * trim_h
        ew = float(el.get("w", 0.2)) * trim_w
        eh = float(el.get("h", 0.08)) * trim_h
        # ReportLab Y axis starts at bottom
        ey = page_h - bleed - ey_top - eh

        if el.get("type") == "photo":
            if portrait_bytes:
                target_w_px = max(60, int(ew / (72.0 / 300.0)))
                target_h_px = max(60, int(eh / (72.0 / 300.0)))
                try:
                    fitted, src_w, src_h = _fit_photo(portrait_bytes, target_w_px, target_h_px, el.get("crop", "cover"))
                    if src_w < target_w_px * 0.55 or src_h < target_h_px * 0.55:
                        warnings.append(f"Low-resolution photo for {details.get('name', 'card')} ({src_w}x{src_h}px).")
                    c.drawImage(ImageReader(io.BytesIO(fitted)), ex, ey, width=ew, height=eh, mask="auto")
                except Exception as exc:
                    warnings.append(f"Could not place photo for {details.get('name', 'card')}: {exc}")
            else:
                warnings.append(f"Missing photo for {details.get('name', 'card')}.")
                c.saveState()
                c.setStrokeColor(HexColor("#cbd5e1"))
                c.setFillColor(HexColor("#f8fafc"))
                c.rect(ex, ey, ew, eh, stroke=1, fill=1)
                c.restoreState()
            continue

        field = el.get("field", "")
        text = _format_value(field, details, school_name, branch_name)
        if not text:
            continue

        bold = el.get("fontWeight") == "bold"
        size = float(el.get("fontSize", 8.5))
        overflow = el.get("overflow", "shrink")
        align = el.get("align", "left")
        who = details.get("name", "card")
        if _unprintable(text, bold):
            warnings.append(f"Field '{field}' for {who} has characters no installed font can print.")

        c.saveState()
        c.setFillColor(HexColor(el.get("color", "#111827")))

        if el.get("multiline") or overflow == "wrap":
            def fits():
                lines = _wrap_text(text, bold, size, ew)
                room = max(1, int(eh / (size * 1.22)))
                return lines, room, len(lines) <= room and all(_width(ln, bold, size) <= ew for ln in lines)

            lines, room, ok = fits()
            while not ok and overflow == "shrink" and size > 5.0:
                size -= 0.5
                lines, room, ok = fits()
            if not ok:
                lost = len(lines) > room
                lines = [_ellipsis_fit(ln, bold, size, ew) for ln in lines[:room]]
                if lost:
                    lines[-1] = _ellipsis_fit(lines[-1], bold, size, ew, cut=True)
                warnings.append(f"Text truncated in field '{field}' for {who}.")
            y_cursor = ey + eh - size
            for line in lines:
                _draw_text(c, ex, y_cursor, ew, line, bold, size, align)
                y_cursor -= size * 1.22
        else:
            while overflow == "shrink" and size > 5.0 and _width(text, bold, size) > ew:
                size -= 0.4
            fitted_text = _ellipsis_fit(text, bold, size, ew)
            if fitted_text != text:
                warnings.append(f"Text truncated in field '{field}' for {who}.")
            _draw_text(c, ex, ey + (eh - size * 0.72) / 2, ew, fitted_text, bold, size, align)

        c.restoreState()

    c.showPage()


def _prepare_template_backgrounds(tpl: IdCardTemplate, dpi: int = 300) -> list[ImageReader | None]:
    out: list[ImageReader | None] = []
    for side, artwork, content_type, page in (
        ("front", tpl.front_artwork, tpl.front_content_type, tpl.front_page),
        ("back", tpl.back_artwork, tpl.back_content_type, tpl.back_page),
    ):
        png = render_artwork_to_png_bytes(artwork, content_type, page, target_dpi=dpi)
        if artwork and not png:
            # Printing blank cards in place of the school's design would hide the problem.
            raise ValueError(f"The {side} artwork file of template v{tpl.version} is missing. Upload it in a new version.")
        out.append(ImageReader(io.BytesIO(png)) if png else None)
    return out


def _artwork_warnings(tpl: IdCardTemplate) -> list[str]:
    if not tpl.front_artwork:
        return ["Template has no front artwork uploaded."]
    out = []
    for side, w, h in (("Front", tpl.front_width_px, tpl.front_height_px), ("Back", tpl.back_width_px, tpl.back_height_px)):
        low = _artwork_dpi_warning(w, h, tpl.width_mm, tpl.height_mm)
        if low:
            out.append(f"{side} artwork: {low}")
    return out


def _read(field) -> bytes | None:
    if not field:
        return None
    try:
        with field.open("rb") as fh:
            return fh.read()
    except (OSError, ValueError):
        return None


def _load_row_portrait(row: IdCardRequestStudent, is_teacher: bool) -> bytes | None:
    if is_teacher and row.teacher_portrait:
        return bytes(row.teacher_portrait)
    snapshot = _read(row.portrait_snapshot)
    if snapshot or row.photo_pinned:
        return snapshot
    # Requests from before snapshots existed follow the student's current photo.
    return _read(row.student.photo) if row.student else None


def snapshot_student_portrait(row: IdCardRequestStudent) -> bool:
    """Capture a private immutable snapshot of a student's portrait at request time."""
    if not row.student or not row.student.photo:
        return False
    try:
        with row.student.photo.open("rb") as fh:
            raw = fh.read()
        row.portrait_snapshot.save("portrait.jpg", ContentFile(raw), save=False)
        row.save(update_fields=["portrait_snapshot"])
        return True
    except (OSError, ValueError):
        return False


def render_sample_template_pdf(tpl: IdCardTemplate) -> tuple[bytes, dict]:
    sample = SAMPLE_TEACHER if tpl.card_type == IdCardTemplate.CardType.TEACHER else SAMPLE_STUDENT
    # Generate a simple neutral placeholder portrait for preview
    placeholder = Image.new("RGB", (300, 400), (226, 232, 240))
    buf_img = io.BytesIO()
    placeholder.save(buf_img, format="JPEG", quality=90)
    portrait_bytes = buf_img.getvalue()

    front_bg, back_bg = _prepare_template_backgrounds(tpl, dpi=150)
    warnings: list[str] = []
    warnings += _artwork_warnings(tpl)

    buf = io.BytesIO()
    c = canvas.Canvas(buf, invariant=1)
    school_name = tpl.school.name
    _draw_side(c, tpl, "front", sample, portrait_bytes, school_name, "", front_bg, warnings)
    has_back = bool(back_bg or (tpl.layout or {}).get("back"))
    if has_back:
        _draw_side(c, tpl, "back", sample, portrait_bytes, school_name, "", back_bg, warnings)
    c.save()
    return buf.getvalue(), {"warnings": warnings, "page_count": 2 if has_back else 1}


def request_print(req_id, *, template: IdCardTemplate | None = None) -> None:
    """Mark a request as waiting for its PDF. The caller enqueues the worker afterwards."""
    changes = {
        "print_status": IdCardRequest.PrintStatus.PENDING,
        "print_error": "",
        "print_attempts": 0,
        "print_token": "",  # a run already in progress loses its claim, so its result is dropped
        "print_started_at": None,
        "updated_at": timezone.now(),
    }
    if template is not None:
        changes["template"] = template
    IdCardRequest.objects.filter(pk=req_id).update(**changes)


def enqueue_print(req_id) -> None:
    """Hand the PDF to the worker. If the queue is down the request stays pending for the recovery task."""
    from .tasks import generate_id_card_pdf

    try:
        generate_id_card_pdf.delay(str(req_id))
    except Exception as exc:
        logger.warning("Could not enqueue ID card PDF for request %s (recovery will retry): %s", req_id, exc)


def _claim(req_id) -> tuple[IdCardRequest | None, str]:
    """Take a pending request for this worker. Returns an empty token when there is nothing to do."""
    with transaction.atomic():
        req = IdCardRequest.objects.select_for_update().filter(pk=req_id).first()
        if req is None or req.status == IdCardRequest.Status.CANCELLED:
            return req, ""
        now = timezone.now()
        dead = (
            req.print_status == IdCardRequest.PrintStatus.GENERATING
            and (req.print_started_at is None or req.print_started_at < now - CLAIM_TIMEOUT)
        )
        if req.print_status != IdCardRequest.PrintStatus.PENDING and not dead:
            return req, ""
        if req.print_attempts >= MAX_AUTO_ATTEMPTS:
            req.print_status = IdCardRequest.PrintStatus.FAILED
            req.print_error = "The PDF could not be finished after several tries. Generate it again."
            req.save(update_fields=["print_status", "print_error", "updated_at"])
            return req, ""
        if req.template_id is None:
            card_type = IdCardTemplate.CardType.TEACHER if req.teacher_card else IdCardTemplate.CardType.STUDENT
            req.template = IdCardTemplate.objects.filter(
                school_id=req.school_id, card_type=card_type, is_active=True
            ).first()
        if req.template is None:
            _fail(req, IdCardRequest.PrintStatus.NEEDS_TEMPLATE,
                  "No active ID card template configured for this school and card type.")
            return req, ""
        req.print_status = IdCardRequest.PrintStatus.GENERATING
        req.print_error = ""
        req.print_token = uuid.uuid4().hex
        req.print_started_at = now
        req.print_attempts += 1
        req.save(update_fields=["template", "print_status", "print_error", "print_token", "print_started_at",
                                "print_attempts", "updated_at"])
        return req, req.print_token


def _fail(req: IdCardRequest, new_status: str, message: str) -> None:
    # A request from before templates existed must not get stuck because a PDF was tried.
    legacy = not req.status_events.filter(from_status="").exists()
    req.print_status = IdCardRequest.PrintStatus.LEGACY if legacy and not req.print_version else new_status
    req.print_error = message[:500]
    req.print_token = ""
    req.save(update_fields=["print_status", "print_error", "print_token", "updated_at"])


def _render(req: IdCardRequest, dpi: int) -> tuple[bytes, dict]:
    tpl = req.template
    rows = list(
        req.students.select_related("student").order_by(
            "details__class_name", "details__section", "details__name", "pk"
        )
    )
    if not rows:
        raise ValueError("This request has no cards to generate.")
    front_bg, back_bg = _prepare_template_backgrounds(tpl, dpi=dpi)
    include_back = bool(back_bg or (tpl.layout or {}).get("back"))
    warnings = _artwork_warnings(tpl)
    school_name = req.school.name
    branch_name = req.branch.display_name if req.branch_id else ""

    buf = io.BytesIO()
    # invariant: the same request, template and photos always give the same file.
    c = canvas.Canvas(buf, invariant=1)
    c.setTitle(req.request_number)
    for row in rows:
        portrait = _load_row_portrait(row, req.teacher_card)
        details = dict(row.details or {})
        _draw_side(c, tpl, "front", details, portrait, school_name, branch_name, front_bg, warnings)
        if include_back:
            _draw_side(c, tpl, "back", details, portrait, school_name, branch_name, back_bg, warnings)
    c.save()
    warnings = list(dict.fromkeys(_blank_warnings(tpl, rows, include_back, school_name, branch_name) + warnings))
    return buf.getvalue(), {
        "template_id": str(tpl.pk),
        "template_version": tpl.version,
        "template_name": tpl.name,
        "orientation": tpl.orientation,
        "width_mm": str(tpl.width_mm),
        "height_mm": str(tpl.height_mm),
        "bleed_mm": str(tpl.bleed_mm),
        "dpi": dpi,
        "include_back": include_back,
        "card_count": len(rows),
        # Page order, so that one class can be picked out of the file later.
        "cards": [
            [str(r.pk), (r.details or {}).get("class_name", ""), (r.details or {}).get("section", "")] for r in rows
        ],
        "warnings": warnings[:50],
        "warning_count": len(warnings),
    }


def run_print(req_id, *, dpi: int = 300) -> IdCardRequest | None:
    """Generate the PDF of a pending request. Safe to call twice: only one call does the work."""
    req, token = _claim(req_id)
    if not token:
        return req
    try:
        pdf_bytes, metadata = _render(req, dpi)
        error = None
    except Exception as exc:
        logger.exception("Failed generating ID card PDF for request %s", req.request_number)
        error = str(exc) or exc.__class__.__name__

    with transaction.atomic():
        req = IdCardRequest.objects.select_for_update().get(pk=req_id)
        if req.print_token != token:
            return req  # cancelled, asked for again, or a photo was removed meanwhile
        if error is not None:
            _fail(req, IdCardRequest.PrintStatus.FAILED, error)
            return req
        version = req.print_version + 1
        pages = metadata["card_count"] * (2 if metadata["include_back"] else 1)
        artifact = IdCardPrintArtifact(
            request=req, version=version, template_id=req.template_id, page_count=pages, metadata=metadata
        )
        artifact.file.name = artifact.file.storage.save(
            print_artifact_path(req, "cards.pdf"), ContentFile(pdf_bytes)
        )
        artifact.save()
        req.print_artifact.name = artifact.file.name
        req.print_version = version
        req.print_page_count = pages
        req.print_generated_at = timezone.now()
        req.print_status = IdCardRequest.PrintStatus.READY
        req.print_error = ""
        req.print_token = ""
        req.print_metadata = metadata
        req.save(update_fields=["print_artifact", "print_version", "print_page_count", "print_generated_at",
                                "print_status", "print_error", "print_token", "print_metadata", "updated_at"])
    return req


def pending_prints():
    """Requests whose worker never started or died."""
    now = timezone.now()
    return IdCardRequest.objects.exclude(status=IdCardRequest.Status.CANCELLED).filter(
        Q(print_status=IdCardRequest.PrintStatus.PENDING, updated_at__lt=now - timedelta(minutes=2))
        | Q(print_status=IdCardRequest.PrintStatus.GENERATING, print_started_at__lt=now - CLAIM_TIMEOUT)
    )


# --------------------------------------------------------------------------- #
# Privacy: photos also live inside the snapshots and the PDFs                  #
# --------------------------------------------------------------------------- #


def _purge_files(req: IdCardRequest) -> int:
    """Delete every PDF of a request, keeping the version rows. Caller holds the request lock."""
    removed = 0
    for artifact in req.print_versions.exclude(file=""):
        name, storage = artifact.file.name, artifact.file.storage
        artifact.file = ""
        artifact.purged_at = timezone.now()
        artifact.save(update_fields=["file", "purged_at"])
        transaction.on_commit(lambda n=name, st=storage: st.delete(n))
        removed += 1
    req.print_artifact = ""
    req.print_token = ""
    return removed


def _purge_snapshot(row: IdCardRequestStudent) -> int:
    if not row.portrait_snapshot:
        return 0
    name, storage = row.portrait_snapshot.name, row.portrait_snapshot.storage
    row.portrait_snapshot = ""
    transaction.on_commit(lambda: storage.delete(name))
    return 1


def purge_student_portraits(student_id) -> int:
    """
    The photo or the parent's agreement was removed: delete the copies kept for printing as well.
    Requests not printed yet get a new PDF without that photo.
    """
    removed = 0
    with transaction.atomic():
        ids = IdCardRequestStudent.objects.filter(student_id=student_id).values("request_id")
        for req in IdCardRequest.objects.select_for_update().filter(pk__in=ids).order_by("pk"):
            had_photo = False
            for row in req.students.filter(student_id=student_id):
                had_photo = had_photo or bool((row.details or {}).get("has_photo"))
                removed += _purge_snapshot(row)
                row.details = {**(row.details or {}), "has_photo": False}
                row.save(update_fields=["portrait_snapshot", "details"])
            working = req.print_status == IdCardRequest.PrintStatus.GENERATING
            if not had_photo or not (req.print_artifact or working):
                continue
            removed += _purge_files(req)
            note = "A student's photo was removed, so the PDFs containing it were deleted."
            if req.status == IdCardRequest.Status.NEW:
                req.print_status = IdCardRequest.PrintStatus.PENDING
                req.print_attempts = 0
                transaction.on_commit(lambda pk=req.pk: enqueue_print(pk))
            else:
                req.print_status = IdCardRequest.PrintStatus.PURGED
                req.print_error = note
            req.save(update_fields=["print_artifact", "print_token", "print_status", "print_error", "print_attempts",
                                    "updated_at"])
            IdCardRequestStatusEvent.objects.create(
                request=req, from_status=req.status, to_status=req.status, note=note, changed_by_name="System"
            )
    return removed


def purge_finished_prints(days: int) -> int:
    """Delete snapshots and PDFs of requests delivered or cancelled more than `days` ago."""
    cutoff = timezone.now() - timedelta(days=days)
    done = IdCardRequest.objects.filter(
        status__in=[IdCardRequest.Status.DELIVERED, IdCardRequest.Status.CANCELLED], status_changed_at__lt=cutoff
    ).filter(~Q(print_artifact="") | Q(pk__in=IdCardRequestStudent.objects.exclude(portrait_snapshot="").values("request_id")))
    removed = 0
    for pk in list(done.values_list("pk", flat=True)):
        with transaction.atomic():
            req = IdCardRequest.objects.select_for_update().get(pk=pk)
            if req.status not in (IdCardRequest.Status.DELIVERED, IdCardRequest.Status.CANCELLED):
                continue
            for row in req.students.exclude(portrait_snapshot=""):
                removed += _purge_snapshot(row)
                row.save(update_fields=["portrait_snapshot"])
            removed += _purge_files(req)
            req.print_status = IdCardRequest.PrintStatus.PURGED
            req.print_error = f"Print files are deleted {days} days after a request is finished."
            req.save(update_fields=["print_artifact", "print_token", "print_status", "print_error", "updated_at"])
    return removed


# --------------------------------------------------------------------------- #
# Batches                                                                      #
# --------------------------------------------------------------------------- #


class SheetError(ValueError):
    """The selection cannot be put on print sheets; the message is for the operator."""


def _selected_cards(requests_list, class_name: str, section: str):
    """Yield (front page, back page or None) for each selected card, in file order."""
    for req in requests_list:
        try:
            with req.print_artifact.open("rb") as fh:
                pages = PdfReader(io.BytesIO(fh.read())).pages
        except (OSError, ValueError):
            raise SheetError(f"The PDF of {req.request_number} is missing. Generate it again.")
        meta = req.print_metadata or {}
        step = 2 if meta.get("include_back") else 1
        cards = meta.get("cards")
        if cards is None and (class_name or section):
            raise SheetError(f"Generate the PDF of {req.request_number} again to pick one class.")
        for i in range(len(pages) // step):
            if class_name and cards[i][1] != class_name or section and cards[i][2] != section:
                continue
            yield pages[i * step], (pages[i * step + 1] if step == 2 else None)


def build_batch_pdf(
    requests_list: list[IdCardRequest], *, layout: str = "cards", class_name: str = "", section: str = ""
) -> tuple[bytes, int, int]:
    """
    Merge ready PDFs. layout="cards" keeps one card side per page; layout="a4" places cards on A4
    sheets, each front sheet followed by its back sheet mirrored left to right, for duplex printing
    turned on the left or right edge. Returns (pdf, pages, cards).
    """
    writer = PdfWriter()
    cards = list(_selected_cards(requests_list, class_name, section))
    if not cards:
        raise SheetError("No cards in the selected requests match this class.")
    if layout == "a4":
        _impose_a4(writer, cards)
    else:
        for front, back in cards:
            writer.add_page(front)
            if back is not None:
                writer.add_page(back)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue(), len(writer.pages), len(cards)


def _grid(sheet: tuple[float, float], w: float, h: float, gap: float, margin: float) -> tuple[int, int]:
    return (
        int((sheet[0] - 2 * margin + gap + 0.01) // (w + gap)),
        int((sheet[1] - 2 * margin + gap + 0.01) // (h + gap)),
    )


def _impose_a4(writer: PdfWriter, cards) -> None:
    gap, margin = 2 * mm, 8 * mm
    groups: dict[tuple, list] = {}
    for front, back in cards:
        size = (round(float(front.mediabox.width), 1), round(float(front.mediabox.height), 1))
        groups.setdefault((*size, back is not None), []).append((front, back))
    for (w, h, has_back), group in groups.items():
        sheet = A4
        cols, rows = _grid(sheet, w, h, gap, margin)
        if not cols or not rows:
            sheet = (A4[1], A4[0])
            cols, rows = _grid(sheet, w, h, gap, margin)
        if not cols or not rows:
            raise SheetError("These cards are too large for A4 sheets. Download them as single cards.")
        left = (sheet[0] - cols * w - (cols - 1) * gap) / 2
        top = (sheet[1] - rows * h - (rows - 1) * gap) / 2
        per_sheet = cols * rows
        total = -(-len(group) // per_sheet)
        for number in range(total):
            chunk = group[number * per_sheet:(number + 1) * per_sheet]
            for side in (0, 1) if has_back else (0,):
                page = writer.add_blank_page(width=sheet[0], height=sheet[1])
                for i, card in enumerate(chunk):
                    row, col = divmod(i, cols)
                    if side:
                        col = cols - 1 - col
                    x = left + col * (w + gap)
                    y = sheet[1] - top - h - row * (h + gap)
                    page.merge_transformed_page(card[side], Transformation().translate(x, y))
                page.merge_page(_sheet_label(sheet, number + 1, total, has_back, side))


def _sheet_label(sheet, number: int, total: int, has_back: bool, side: int):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=sheet, invariant=1)
    c.setFont("Helvetica", 6)
    text = f"{'Back' if side else 'Front'} {number} of {total}. Print at 100% size"
    c.drawCentredString(sheet[0] / 2, 3.5 * mm, text + (", both sides, flip on the left edge." if has_back else "."))
    c.save()
    return PdfReader(buf).pages[0]


def render_page_png(file, page_number: int, dpi: int = 150) -> tuple[bytes, int]:
    """One page of a stored PDF as PNG, for looking at the real output on screen."""
    with file.open("rb") as fh:
        return render_pdf_page(fh.read(), page_number, dpi)
