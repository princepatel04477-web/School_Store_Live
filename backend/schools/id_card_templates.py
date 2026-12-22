"""
School-specific ID card design templates (Prompt 3).

Supports separate STUDENT and TEACHER templates, one active version per
(school, card_type), front/back artwork (PNG, JPEG, or PDF with explicit page
selection), physical card dimensions in mm, bleed/safe margin, normalized
layout coordinates, sample-data PDF preview, versioning, and strict scoped
authorization.
"""

from decimal import Decimal
import io
import mimetypes
import re
import threading

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.db.models import Max
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from PIL import Image, ImageOps
from pypdf import PdfReader
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import FormParser, JSONParser, MultiPartParser
from rest_framework.response import Response

from .models import IdCardTemplate, School

ALLOWED_ARTWORK_EXTS = ("png", "jpg", "jpeg", "pdf")
HEX_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")

STUDENT_FIELDS = [
    {"key": "photo", "label": "Student photo", "type": "photo"},
    {"key": "name", "label": "Student name", "type": "text"},
    {"key": "class_name", "label": "Class", "type": "text"},
    {"key": "section", "label": "Section", "type": "text"},
    {"key": "gr_number", "label": "GR / Roll number", "type": "text"},
    {"key": "card_number", "label": "Unique ID", "type": "text"},
    {"key": "date_of_birth", "label": "Date of birth", "type": "text"},
    {"key": "blood_group", "label": "Blood group", "type": "text"},
    {"key": "gender", "label": "Gender", "type": "text"},
    {"key": "father_name", "label": "Father's name", "type": "text"},
    {"key": "father_mobile", "label": "Father's mobile", "type": "text"},
    {"key": "mother_name", "label": "Mother's name", "type": "text"},
    {"key": "mother_mobile", "label": "Mother's mobile", "type": "text"},
    {"key": "father_or_guardian_name", "label": "Guardian name", "type": "text"},
    {"key": "phone", "label": "Parent phone", "type": "text"},
    {"key": "address", "label": "Address", "type": "text"},
    {"key": "remark", "label": "Remark", "type": "text"},
    {"key": "school_name", "label": "School name", "type": "text"},
    {"key": "branch_name", "label": "Branch name", "type": "text"},
]

TEACHER_FIELDS = [
    {"key": "photo", "label": "Teacher photo", "type": "photo"},
    {"key": "name", "label": "Full name", "type": "text"},
    {"key": "designation", "label": "Designation", "type": "text"},
    {"key": "employee_id", "label": "Employee ID", "type": "text"},
    {"key": "card_number", "label": "Unique ID", "type": "text"},
    {"key": "phone", "label": "Mobile number", "type": "text"},
    {"key": "blood_group", "label": "Blood group", "type": "text"},
    {"key": "joining_date", "label": "Joining date", "type": "text"},
    {"key": "qualification", "label": "Qualification", "type": "text"},
    {"key": "father_name", "label": "Father's name", "type": "text"},
    {"key": "husband_name", "label": "Husband's name", "type": "text"},
    {"key": "remark", "label": "Remark", "type": "text"},
    {"key": "school_name", "label": "School name", "type": "text"},
    {"key": "branch_name", "label": "Branch name", "type": "text"},
]

SAMPLE_STUDENT = {
    "name": "Aarav Patel",
    "class_name": "Class 5",
    "section": "A",
    "gr_number": "GR-2026-042",
    "card_number": "ID-SAMPLE-001",
    "date_of_birth": "2016-04-12",
    "blood_group": "O+",
    "gender": "MALE",
    "father_name": "Rajesh Patel",
    "father_mobile": "9876543210",
    "mother_name": "Priya Patel",
    "mother_mobile": "9876543211",
    "father_or_guardian_name": "Rajesh Patel",
    "phone": "9876543210",
    "address": "14 Shanti Nagar, Near Station Road, Surat 395001",
    "remark": "Bus Route 4",
    "has_photo": True,
}

SAMPLE_TEACHER = {
    "name": "Ritu Sharma",
    "designation": "Senior Science Teacher",
    "employee_id": "EMP-108",
    "card_number": "T-SAMPLE-108",
    "phone": "9825012345",
    "blood_group": "B+",
    "joining_date": "2020-06-15",
    "qualification": "M.Sc., B.Ed.",
    "father_name": "Mahesh Sharma",
    "husband_name": "",
    "remark": "Morning Shift",
    "has_photo": True,
}


def allowed_field_keys(card_type: str) -> dict[str, str]:
    defs = TEACHER_FIELDS if card_type == IdCardTemplate.CardType.TEACHER else STUDENT_FIELDS
    return {f["key"]: f["type"] for f in defs}


def default_layout(card_type: str) -> dict:
    if card_type == IdCardTemplate.CardType.TEACHER:
        return {
            "front": [
                {"id": "t-school", "type": "text", "field": "school_name", "label": "School name",
                 "x": 0.08, "y": 0.06, "w": 0.84, "h": 0.08, "fontSize": 9, "fontWeight": "bold",
                 "color": "#0f172a", "align": "center", "multiline": True, "overflow": "shrink"},
                {"id": "t-photo", "type": "photo", "field": "photo", "label": "Teacher photo",
                 "x": 0.25, "y": 0.17, "w": 0.50, "h": 0.36, "crop": "cover"},
                {"id": "t-name", "type": "text", "field": "name", "label": "Full name",
                 "x": 0.08, "y": 0.56, "w": 0.84, "h": 0.08, "fontSize": 11, "fontWeight": "bold",
                 "color": "#111827", "align": "center", "multiline": False, "overflow": "shrink"},
                {"id": "t-desig", "type": "text", "field": "designation", "label": "Designation",
                 "x": 0.08, "y": 0.64, "w": 0.84, "h": 0.06, "fontSize": 8.5, "fontWeight": "normal",
                 "color": "#334155", "align": "center", "multiline": False, "overflow": "shrink"},
                {"id": "t-emp", "type": "text", "field": "employee_id", "label": "Employee ID",
                 "x": 0.10, "y": 0.72, "w": 0.80, "h": 0.05, "fontSize": 7.5, "fontWeight": "normal",
                 "color": "#334155", "align": "center", "multiline": False, "overflow": "ellipsis"},
                {"id": "t-phone", "type": "text", "field": "phone", "label": "Mobile number",
                 "x": 0.10, "y": 0.79, "w": 0.80, "h": 0.05, "fontSize": 7.5, "fontWeight": "normal",
                 "color": "#111827", "align": "center", "multiline": False, "overflow": "ellipsis"},
            ],
            "back": [
                {"id": "t-qual", "type": "text", "field": "qualification", "label": "Qualification",
                 "x": 0.10, "y": 0.14, "w": 0.80, "h": 0.07, "fontSize": 7.5, "fontWeight": "normal",
                 "color": "#111827", "align": "left", "multiline": True, "overflow": "wrap"},
                {"id": "t-join", "type": "text", "field": "joining_date", "label": "Joining date",
                 "x": 0.10, "y": 0.24, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "normal",
                 "color": "#111827", "align": "left", "multiline": False, "overflow": "ellipsis"},
                {"id": "t-blood", "type": "text", "field": "blood_group", "label": "Blood group",
                 "x": 0.10, "y": 0.33, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "bold",
                 "color": "#991b1b", "align": "left", "multiline": False, "overflow": "ellipsis"},
                {"id": "t-father", "type": "text", "field": "father_name", "label": "Father's name",
                 "x": 0.10, "y": 0.42, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "normal",
                 "color": "#111827", "align": "left", "multiline": False, "overflow": "ellipsis"},
                {"id": "t-husband", "type": "text", "field": "husband_name", "label": "Husband's name",
                 "x": 0.10, "y": 0.50, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "normal",
                 "color": "#111827", "align": "left", "multiline": False, "overflow": "ellipsis"},
            ],
        }
    return {
        "front": [
            {"id": "s-school", "type": "text", "field": "school_name", "label": "School name",
             "x": 0.08, "y": 0.06, "w": 0.84, "h": 0.08, "fontSize": 9, "fontWeight": "bold",
             "color": "#0f172a", "align": "center", "multiline": True, "overflow": "shrink"},
            {"id": "s-photo", "type": "photo", "field": "photo", "label": "Student photo",
             "x": 0.25, "y": 0.17, "w": 0.50, "h": 0.36, "crop": "cover"},
            {"id": "s-name", "type": "text", "field": "name", "label": "Student name",
             "x": 0.08, "y": 0.56, "w": 0.84, "h": 0.08, "fontSize": 11, "fontWeight": "bold",
             "color": "#111827", "align": "center", "multiline": False, "overflow": "shrink"},
            {"id": "s-class", "type": "text", "field": "class_name", "label": "Class",
             "x": 0.10, "y": 0.66, "w": 0.42, "h": 0.06, "fontSize": 8.5, "fontWeight": "normal",
             "color": "#334155", "align": "left", "multiline": False, "overflow": "ellipsis"},
            {"id": "s-section", "type": "text", "field": "section", "label": "Section",
             "x": 0.54, "y": 0.66, "w": 0.36, "h": 0.06, "fontSize": 8.5, "fontWeight": "normal",
             "color": "#334155", "align": "right", "multiline": False, "overflow": "ellipsis"},
            {"id": "s-gr", "type": "text", "field": "gr_number", "label": "GR / Roll number",
             "x": 0.10, "y": 0.74, "w": 0.80, "h": 0.06, "fontSize": 8, "fontWeight": "normal",
             "color": "#111827", "align": "center", "multiline": False, "overflow": "ellipsis"},
        ],
        "back": [
            {"id": "s-dob", "type": "text", "field": "date_of_birth", "label": "Date of birth",
             "x": 0.10, "y": 0.14, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "normal",
             "color": "#111827", "align": "left", "multiline": False, "overflow": "ellipsis"},
            {"id": "s-blood", "type": "text", "field": "blood_group", "label": "Blood group",
             "x": 0.10, "y": 0.23, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "bold",
             "color": "#991b1b", "align": "left", "multiline": False, "overflow": "ellipsis"},
            {"id": "s-father", "type": "text", "field": "father_name", "label": "Father's name",
             "x": 0.10, "y": 0.32, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "normal",
             "color": "#111827", "align": "left", "multiline": False, "overflow": "ellipsis"},
            {"id": "s-phone", "type": "text", "field": "phone", "label": "Parent phone",
             "x": 0.10, "y": 0.41, "w": 0.80, "h": 0.06, "fontSize": 7.5, "fontWeight": "normal",
             "color": "#111827", "align": "left", "multiline": False, "overflow": "ellipsis"},
            {"id": "s-addr", "type": "text", "field": "address", "label": "Address",
             "x": 0.10, "y": 0.50, "w": 0.80, "h": 0.20, "fontSize": 7, "fontWeight": "normal",
             "color": "#111827", "align": "left", "multiline": True, "overflow": "wrap"},
        ],
    }


def _can_manage_school_templates(user, school_id) -> bool:
    if not user or not user.is_authenticated:
        return False
    if getattr(user, "is_superuser", False) or user.role in ("BOSS", "ID_OFFICE"):
        return True
    if user.role in ("SCHOOL_ADMIN", "SCHOOL_PARTNER", "TEACHER"):
        if getattr(user, "all_schools_access", False):
            return False  # Global teachers should not silently manage arbitrary school branding
        return bool(user.school_id and str(user.school_id) == str(school_id))
    return False


def _validate_layout(layout, card_type: str) -> dict:
    if not isinstance(layout, dict):
        raise ValidationError({"layout": "Layout must be an object with front and back lists."})
    allowed = allowed_field_keys(card_type)
    clean = {"front": [], "back": []}
    for side in ("front", "back"):
        items = layout.get(side, [])
        if not isinstance(items, list):
            raise ValidationError({"layout": f"{side} must be a list of field placements."})
        if len(items) > 40:
            raise ValidationError({"layout": f"At most 40 elements allowed on {side}."})
        for idx, raw in enumerate(items):
            if not isinstance(raw, dict):
                raise ValidationError({"layout": f"Invalid element at {side}[{idx}]."})
            field = str(raw.get("field") or "").strip()
            if field not in allowed:
                raise ValidationError({"layout": f"Unsupported field '{field}' for {card_type} template."})
            el_type = raw.get("type") or allowed[field]
            if el_type not in ("text", "photo") or (el_type == "photo" and allowed[field] != "photo"):
                raise ValidationError({"layout": f"Invalid element type for field '{field}'."})

            try:
                x = max(0.0, min(0.98, float(raw.get("x", 0.05))))
                y = max(0.0, min(0.98, float(raw.get("y", 0.05))))
                w = max(0.02, min(1.0 - x, float(raw.get("w", 0.3))))
                h = max(0.02, min(1.0 - y, float(raw.get("h", 0.08))))
            except (TypeError, ValueError):
                raise ValidationError({"layout": f"Coordinates for '{field}' must be numbers between 0 and 1."})

            item = {
                "id": str(raw.get("id") or f"{side}-{field}-{idx}")[:60],
                "type": el_type,
                "field": field,
                "label": str(raw.get("label") or field)[:80],
                "x": round(x, 4),
                "y": round(y, 4),
                "w": round(w, 4),
                "h": round(h, 4),
            }
            if el_type == "photo":
                crop = raw.get("crop", "cover")
                item["crop"] = crop if crop in ("cover", "contain") else "cover"
            else:
                try:
                    font_size = max(4.0, min(48.0, float(raw.get("fontSize", 8.5))))
                except (TypeError, ValueError):
                    font_size = 8.5
                color = str(raw.get("color") or "#111827")
                if not HEX_COLOR_RE.match(color):
                    raise ValidationError({"layout": f"Color for '{field}' must be a hex code like #111827."})
                weight = raw.get("fontWeight", "normal")
                align = raw.get("align", "left")
                overflow = raw.get("overflow", "shrink")
                item.update({
                    "fontSize": round(font_size, 1),
                    "fontWeight": weight if weight in ("normal", "bold") else "normal",
                    "color": color,
                    "align": align if align in ("left", "center", "right") else "left",
                    "multiline": bool(raw.get("multiline", False)),
                    "overflow": overflow if overflow in ("shrink", "wrap", "ellipsis") else "shrink",
                })
            clean[side].append(item)
    return clean


def _inspect_and_normalize_artwork(upload_file):
    """Validate PNG/JPEG/PDF artwork upload safely without executing content."""
    max_bytes = getattr(settings, "ID_CARD_TEMPLATE_MAX_BYTES", 10 * 1024 * 1024)
    if not upload_file:
        raise ValidationError({"file": "No artwork file provided."})
    if upload_file.size > max_bytes:
        raise ValidationError({"file": f"Artwork must be {max_bytes // (1024 * 1024)} MB or smaller."})
    raw = upload_file.read()
    if len(raw) > max_bytes:
        raise ValidationError({"file": f"Artwork must be {max_bytes // (1024 * 1024)} MB or smaller."})

    ext = (upload_file.name.rsplit(".", 1)[-1] if "." in upload_file.name else "").lower()
    if raw[:5] == b"%PDF-" or ext == "pdf":
        if raw[:5] != b"%PDF-":
            raise ValidationError({"file": "File is not a valid PDF document."})
        try:
            reader = PdfReader(io.BytesIO(raw))
            if reader.is_encrypted:
                raise ValidationError({"file": "Password-protected PDFs are not supported."})
            page_count = len(reader.pages)
            if page_count < 1 or page_count > 20:
                raise ValidationError({"file": "PDF must have between 1 and 20 pages."})
            page0 = reader.pages[0]
            # Approximate pixel size at 300 DPI from PDF points (72 pt/in)
            w_px = max(1, int(float(page0.mediabox.width) * 300 / 72))
            h_px = max(1, int(float(page0.mediabox.height) * 300 / 72))
        except ValidationError:
            raise
        except Exception:
            raise ValidationError({"file": "Could not read the uploaded PDF."})
        return ContentFile(raw, name="artwork.pdf"), "application/pdf", page_count, w_px, h_px

    # Otherwise must be PNG or JPEG.
    try:
        with Image.open(io.BytesIO(raw)) as img:
            img.verify()
        with Image.open(io.BytesIO(raw)) as img:
            fmt = (img.format or "").upper()
            if fmt not in ("PNG", "JPEG", "JPG"):
                raise ValidationError({"file": "Upload a PNG, JPEG, or PDF file."})
            if img.width * img.height > 64_000_000:
                raise ValidationError({"file": "Image resolution is too large (max 64 megapixels)."})
            img = ImageOps.exif_transpose(img)
            w_px, h_px = img.size
            if fmt == "PNG":
                out_ext = "png"
                content_type = "image/png"
            else:
                out_ext = "jpg"
                content_type = "image/jpeg"
            return ContentFile(raw, name=f"artwork.{out_ext}"), content_type, 1, w_px, h_px
    except ValidationError:
        raise
    except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
        raise ValidationError({"file": "Upload a valid PNG, JPEG, or PDF file."})


def _artwork_dpi_warning(width_px, height_px, width_mm, height_mm) -> str | None:
    if not width_px or not height_px or not width_mm or not height_mm:
        return None
    w_in = float(width_mm) / 25.4
    h_in = float(height_mm) / 25.4
    if w_in <= 0 or h_in <= 0:
        return None
    dpi_x = width_px / w_in
    dpi_y = height_px / h_in
    low = min(dpi_x, dpi_y)
    if low < 200:
        return f"Low resolution (~{int(low)} DPI). Upload at least 300 DPI for sharp printing."
    return None


# PDFium is not thread safe: two requests inside it at once can crash the whole process.
_PDFIUM_LOCK = threading.Lock()


def render_pdf_page(raw: bytes, page_number: int, dpi: int) -> tuple[bytes, int]:
    """One page (from 1, kept inside the file) as PNG, and the number of pages."""
    import pypdfium2 as pdfium

    with _PDFIUM_LOCK:
        pdf = pdfium.PdfDocument(raw)
        try:
            count = len(pdf)
            page = pdf[max(0, min(count, page_number) - 1)]
            bitmap = page.render(scale=float(dpi) / 72.0)
            image = bitmap.to_pil().convert("RGB").copy()
            # Closed here, not by the garbage collector, which would run outside the lock.
            bitmap.close()
            page.close()
        finally:
            pdf.close()
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue(), count


def render_artwork_to_png_bytes(field_file, content_type: str, page_number: int = 1, target_dpi: int = 150) -> bytes | None:
    """Render an uploaded image or specific PDF page to PNG bytes for preview or printing."""
    if not field_file:
        return None
    try:
        with field_file.open("rb") as fh:
            raw = fh.read()
    except (OSError, ValueError):
        return None

    if content_type == "application/pdf" or raw[:5] == b"%PDF-":
        return render_pdf_page(raw, int(page_number or 1), target_dpi)[0]

    with Image.open(io.BytesIO(raw)) as img:
        img = ImageOps.exif_transpose(img)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "transparency" in img.info else "RGB")
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()


class IdCardTemplateSerializer(serializers.ModelSerializer):
    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)
    front_artwork_url = serializers.SerializerMethodField()
    back_artwork_url = serializers.SerializerMethodField()
    warnings = serializers.SerializerMethodField()

    class Meta:
        model = IdCardTemplate
        fields = (
            "id",
            "school",
            "school_name",
            "school_code",
            "card_type",
            "name",
            "version",
            "status",
            "is_active",
            "orientation",
            "width_mm",
            "height_mm",
            "bleed_mm",
            "safe_margin_mm",
            "front_content_type",
            "front_page",
            "front_page_count",
            "front_width_px",
            "front_height_px",
            "front_artwork_url",
            "back_content_type",
            "back_page",
            "back_page_count",
            "back_width_px",
            "back_height_px",
            "back_artwork_url",
            "layout",
            "notes",
            "warnings",
            "created_by",
            "activated_by",
            "activated_at",
            "created_at",
            "updated_at",
        )
        read_only_fields = (
            "id",
            "school_name",
            "school_code",
            "version",
            "status",
            "is_active",
            "front_content_type",
            "front_page_count",
            "front_width_px",
            "front_height_px",
            "front_artwork_url",
            "back_content_type",
            "back_page_count",
            "back_width_px",
            "back_height_px",
            "back_artwork_url",
            "warnings",
            "created_by",
            "activated_by",
            "activated_at",
            "created_at",
            "updated_at",
        )

    def get_front_artwork_url(self, obj):
        if not obj.front_artwork:
            return None
        stamp = int(obj.updated_at.timestamp()) if obj.updated_at else 0
        return f"/api/id-card-templates/{obj.pk}/artwork/front/?v={stamp}&page={obj.front_page}"

    def get_back_artwork_url(self, obj):
        if not obj.back_artwork:
            return None
        stamp = int(obj.updated_at.timestamp()) if obj.updated_at else 0
        return f"/api/id-card-templates/{obj.pk}/artwork/back/?v={stamp}&page={obj.back_page}"

    def get_warnings(self, obj):
        warnings = []
        if not obj.front_artwork:
            warnings.append("Front artwork is not uploaded yet.")
        else:
            w = _artwork_dpi_warning(obj.front_width_px, obj.front_height_px, obj.width_mm, obj.height_mm)
            if w:
                warnings.append(f"Front: {w}")
        if obj.back_artwork:
            w = _artwork_dpi_warning(obj.back_width_px, obj.back_height_px, obj.width_mm, obj.height_mm)
            if w:
                warnings.append(f"Back: {w}")
        return warnings

    def validate(self, attrs):
        card_type = attrs.get("card_type") or getattr(self.instance, "card_type", IdCardTemplate.CardType.STUDENT)
        orientation = attrs.get("orientation") or getattr(self.instance, "orientation", IdCardTemplate.Orientation.PORTRAIT)
        width_mm = Decimal(str(attrs.get("width_mm", getattr(self.instance, "width_mm", "53.98"))))
        height_mm = Decimal(str(attrs.get("height_mm", getattr(self.instance, "height_mm", "85.60"))))
        bleed_mm = Decimal(str(attrs.get("bleed_mm", getattr(self.instance, "bleed_mm", "2.00"))))
        safe_margin_mm = Decimal(str(attrs.get("safe_margin_mm", getattr(self.instance, "safe_margin_mm", "3.00"))))

        if width_mm < 20 or width_mm > 300 or height_mm < 20 or height_mm > 300:
            raise ValidationError({"width_mm": "Card dimensions must be between 20 mm and 300 mm."})
        if bleed_mm < 0 or bleed_mm > 20:
            raise ValidationError({"bleed_mm": "Bleed must be between 0 mm and 20 mm."})
        if safe_margin_mm < 0 or safe_margin_mm > 25:
            raise ValidationError({"safe_margin_mm": "Safe margin must be between 0 mm and 25 mm."})
        if orientation == IdCardTemplate.Orientation.LANDSCAPE and width_mm < height_mm:
            attrs["width_mm"], attrs["height_mm"] = height_mm, width_mm
        elif orientation == IdCardTemplate.Orientation.PORTRAIT and width_mm > height_mm:
            attrs["width_mm"], attrs["height_mm"] = height_mm, width_mm

        if "layout" in attrs:
            attrs["layout"] = _validate_layout(attrs["layout"], card_type)

        if self.instance:
            if "front_page" in attrs and attrs["front_page"] > max(1, self.instance.front_page_count):
                raise ValidationError({"front_page": f"Choose a page between 1 and {self.instance.front_page_count}."})
            if "back_page" in attrs and attrs["back_page"] > max(1, self.instance.back_page_count):
                raise ValidationError({"back_page": f"Choose a page between 1 and {self.instance.back_page_count}."})
        return attrs


class CanAccessIdCardTemplates(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and (
                getattr(user, "is_superuser", False)
                or user.role in ("BOSS", "ID_OFFICE", "SCHOOL_ADMIN", "SCHOOL_PARTNER", "TEACHER")
            )
        )


class IdCardTemplateViewSet(viewsets.ModelViewSet):
    serializer_class = IdCardTemplateSerializer
    permission_classes = [CanAccessIdCardTemplates]
    parser_classes = [JSONParser, MultiPartParser, FormParser]
    queryset = IdCardTemplate.objects.select_related("school").order_by("school_id", "card_type", "-version")

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if not (getattr(user, "is_superuser", False) or user.role in ("BOSS", "ID_OFFICE")):
            if user.school_id and not getattr(user, "all_schools_access", False):
                qs = qs.filter(school_id=user.school_id)
            else:
                return qs.none()

        school_id = self.request.query_params.get("school")
        card_type = self.request.query_params.get("card_type")
        if school_id:
            qs = qs.filter(school_id=school_id)
        if card_type:
            qs = qs.filter(card_type=card_type.upper())
        return qs

    @action(detail=False, methods=["get"], url_path="fields")
    def fields(self, request):
        return Response({
            "STUDENT": {"fields": STUDENT_FIELDS, "sample": SAMPLE_STUDENT},
            "TEACHER": {"fields": TEACHER_FIELDS, "sample": SAMPLE_TEACHER},
        })

    def perform_create(self, serializer):
        school = serializer.validated_data["school"]
        if not _can_manage_school_templates(self.request.user, school.pk):
            raise PermissionDenied("You can only create templates for your assigned school.")
        card_type = serializer.validated_data.get("card_type", IdCardTemplate.CardType.STUDENT)
        layout = serializer.validated_data.get("layout") or default_layout(card_type)
        with transaction.atomic():
            School.objects.select_for_update().get(pk=school.pk)
            last_ver = (
                IdCardTemplate.objects.filter(school=school, card_type=card_type)
                .aggregate(m=Max("version"))["m"]
                or 0
            )
            serializer.save(
                version=last_ver + 1,
                status=IdCardTemplate.Status.DRAFT,
                is_active=False,
                layout=layout,
                created_by=self.request.user,
            )

    def perform_update(self, serializer):
        tpl = self.get_object()
        if not _can_manage_school_templates(self.request.user, tpl.school_id):
            raise PermissionDenied("You can only manage templates for your assigned school.")
        if tpl.status != IdCardTemplate.Status.DRAFT:
            raise ValidationError(
                {"detail": "Active and archived template versions are locked to protect previous orders. Clone it to create a new draft version."}
            )
        serializer.save()

    def perform_destroy(self, instance):
        if not _can_manage_school_templates(self.request.user, instance.school_id):
            raise PermissionDenied("You can only manage templates for your assigned school.")
        if instance.is_active or instance.requests.exists():
            raise ValidationError(
                {"detail": "Active or previously used template versions cannot be deleted. Archive or clone instead."}
            )
        instance.delete()

    @action(detail=True, methods=["post"], url_path="artwork", parser_classes=[MultiPartParser, FormParser])
    def upload_artwork(self, request, pk=None):
        tpl = self.get_object()
        if not _can_manage_school_templates(request.user, tpl.school_id):
            raise PermissionDenied("You can only upload artwork for your assigned school.")
        if tpl.status != IdCardTemplate.Status.DRAFT:
            raise ValidationError({"detail": "Clone this version into a draft before replacing artwork."})

        side = str(request.data.get("side") or "front").lower()
        if side not in ("front", "back"):
            raise ValidationError({"side": "Side must be 'front' or 'back'."})
        upload_file = request.FILES.get("file") or request.FILES.get("artwork")
        content_file, content_type, page_count, w_px, h_px = _inspect_and_normalize_artwork(upload_file)

        raw_page = request.data.get("page")
        try:
            page_num = max(1, min(page_count, int(raw_page))) if raw_page not in (None, "") else 1
        except (TypeError, ValueError):
            page_num = 1

        if side == "front":
            tpl.front_artwork.save(content_file.name, content_file, save=False)
            tpl.front_content_type = content_type
            tpl.front_page_count = page_count
            tpl.front_page = page_num
            tpl.front_width_px = w_px
            tpl.front_height_px = h_px
        else:
            tpl.back_artwork.save(content_file.name, content_file, save=False)
            tpl.back_content_type = content_type
            tpl.back_page_count = page_count
            tpl.back_page = page_num
            tpl.back_width_px = w_px
            tpl.back_height_px = h_px
        tpl.save()
        return Response(self.get_serializer(tpl).data)

    @action(detail=True, methods=["get"], url_path=r"artwork/(?P<side>front|back)")
    def artwork(self, request, pk=None, side="front"):
        tpl = self.get_object()
        field = tpl.front_artwork if side == "front" else tpl.back_artwork
        ctype = tpl.front_content_type if side == "front" else tpl.back_content_type
        page = tpl.front_page if side == "front" else tpl.back_page
        if not field:
            raise NotFound("No artwork uploaded for this side.")
        try:
            if request.query_params.get("raw") == "1":
                handle = field.open("rb")
                resp = FileResponse(handle, content_type=ctype or mimetypes.guess_type(field.name)[0] or "application/octet-stream")
            else:
                png = render_artwork_to_png_bytes(field, ctype, page_number=page, target_dpi=150)
                if not png:
                    raise NotFound("Artwork file missing.")
                resp = HttpResponse(png, content_type="image/png")
        except (FileNotFoundError, OSError):
            raise NotFound("Artwork file missing.")
        resp["Cache-Control"] = "private, no-store, max-age=0"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    @action(detail=True, methods=["post"], url_path="activate")
    def activate(self, request, pk=None):
        tpl = self.get_object()
        if not _can_manage_school_templates(request.user, tpl.school_id):
            raise PermissionDenied("You can only activate templates for your assigned school.")
        if tpl.status == IdCardTemplate.Status.ARCHIVED:
            raise ValidationError({"detail": "Clone an archived version to reactivate it as a new version."})
        with transaction.atomic():
            School.objects.select_for_update().get(pk=tpl.school_id)
            IdCardTemplate.objects.filter(
                school_id=tpl.school_id, card_type=tpl.card_type, is_active=True
            ).exclude(pk=tpl.pk).update(
                is_active=False, status=IdCardTemplate.Status.ARCHIVED, updated_at=timezone.now()
            )
            tpl.is_active = True
            tpl.status = IdCardTemplate.Status.ACTIVE
            tpl.activated_by = request.user
            tpl.activated_at = timezone.now()
            tpl.save(update_fields=["is_active", "status", "activated_by", "activated_at", "updated_at"])
        return Response(self.get_serializer(tpl).data)

    @action(detail=True, methods=["post"], url_path="clone")
    def clone(self, request, pk=None):
        tpl = self.get_object()
        if not _can_manage_school_templates(request.user, tpl.school_id):
            raise PermissionDenied("You can only clone templates for your assigned school.")
        with transaction.atomic():
            School.objects.select_for_update().get(pk=tpl.school_id)
            last_ver = (
                IdCardTemplate.objects.filter(school_id=tpl.school_id, card_type=tpl.card_type)
                .aggregate(m=Max("version"))["m"]
                or 0
            )
            cloned = IdCardTemplate.objects.create(
                school_id=tpl.school_id,
                card_type=tpl.card_type,
                name=f"{tpl.name}"[:110],
                version=last_ver + 1,
                status=IdCardTemplate.Status.DRAFT,
                is_active=False,
                orientation=tpl.orientation,
                width_mm=tpl.width_mm,
                height_mm=tpl.height_mm,
                bleed_mm=tpl.bleed_mm,
                safe_margin_mm=tpl.safe_margin_mm,
                front_content_type=tpl.front_content_type,
                front_page=tpl.front_page,
                front_page_count=tpl.front_page_count,
                front_width_px=tpl.front_width_px,
                front_height_px=tpl.front_height_px,
                back_content_type=tpl.back_content_type,
                back_page=tpl.back_page,
                back_page_count=tpl.back_page_count,
                back_width_px=tpl.back_width_px,
                back_height_px=tpl.back_height_px,
                layout=tpl.layout,
                notes=tpl.notes,
                created_by=request.user,
            )
            if tpl.front_artwork:
                try:
                    with tpl.front_artwork.open("rb") as fh:
                        ext = tpl.front_artwork.name.rsplit(".", 1)[-1]
                        cloned.front_artwork.save(f"front.{ext}", ContentFile(fh.read()), save=False)
                except OSError:
                    pass
            if tpl.back_artwork:
                try:
                    with tpl.back_artwork.open("rb") as fh:
                        ext = tpl.back_artwork.name.rsplit(".", 1)[-1]
                        cloned.back_artwork.save(f"back.{ext}", ContentFile(fh.read()), save=False)
                except OSError:
                    pass
            cloned.save()
        return Response(self.get_serializer(cloned).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"], url_path="preview-pdf")
    def preview_pdf(self, request, pk=None):
        from .id_card_printing import render_sample_template_pdf

        tpl = self.get_object()
        pdf_bytes, _meta = render_sample_template_pdf(tpl)
        resp = HttpResponse(pdf_bytes, content_type="application/pdf")
        resp["Content-Disposition"] = f'inline; filename="{tpl.school.code}-{tpl.card_type.lower()}-v{tpl.version}-preview.pdf"'
        resp["Cache-Control"] = "private, no-store, max-age=0"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp
