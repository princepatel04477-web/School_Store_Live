"""
ID card requests and the ID office panel.

Teachers tick students and send one request to the ID office (no payment). Each student
then shows "Sent"; editing anything printed on the card puts them back to "Not sent".

The ID office (role ID_OFFICE, separate from the boss panel) adds classes and sections
for a school, makes teacher logins and works through the requests.

    GET  /api/id-card-requests/                 requests in the caller's scope
    POST /api/id-card-requests/                 {student_ids: [...], note}  teacher sends
    GET  /api/id-card-requests/<id>/            one request with its students
    POST /api/id-card-requests/<id>/status/     {status, office_note}  ID office
    GET  /api/id-card-requests/<id>/csv/        printable list
    POST /api/id-card-requests/<id>/generate-pdf/  {template_id, reason}  queue a new PDF version
    GET  /api/id-card-requests/<id>/pdf/        ?version= an earlier one
    GET  /api/id-card-requests/<id>/preview/    ?page= the generated PDF as an image
    GET  /api/id-card-requests/print-classes/   ?school= classes that have cards to print
    POST /api/id-card-requests/batch-pdf/       {request_ids, layout: cards|a4, class_name, section}

    GET  /api/id-office/schools/                schools with class, teacher and new-request counts
    GET  /api/id-office/schools/<id>/           one school with its branches
    GET  /api/id-office/classes/?school=        classes with student counts
    POST /api/id-office/classes/                {school, branch, class_name, sections: ["A", "B"]}
    DELETE /api/id-office/classes/<id>/         only when the class has no students
    GET  /api/id-office/teachers/?school=       every login that can fill this school's cards
    POST /api/id-office/teachers/               {school, branch, first_name, last_name, phone}
    PATCH /api/id-office/teachers/<id>/         {is_active}
    POST /api/id-office/teachers/<id>/setup-link/  one-time link to choose a new password
    GET  /api/id-office/students/<id>/photo/    a requested child's ID card photo
"""

import csv
import mimetypes
import re
import secrets
from datetime import date, timedelta

from django.db import IntegrityError, transaction
from django.db.models import Count, Q
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import PasswordSetupToken, User
from accounts.revocation import revoke_sessions
from accounts.serializers import UserSerializer
from common.pagination import BoundedPageNumberPagination

from .models import (
    IdCardNotificationEvent,
    IdCardRequest,
    IdCardRequestStatusEvent,
    IdCardRequestStudent,
    IdCardTemplate,
    School,
    SchoolBranch,
    SchoolClass,
    Student,
)
from .serializers import SchoolClassSerializer

MAX_STUDENTS_PER_REQUEST = 500
SENDER_ROLES = ("BOSS", "SCHOOL_ADMIN", "TEACHER")
OFFICE_ROLES = ("BOSS", "ID_OFFICE")


def _is_office(user) -> bool:
    return bool(user and user.is_authenticated and (user.role in OFFICE_ROLES or getattr(user, "is_superuser", False)))


class IsIdOffice(permissions.BasePermission):
    def has_permission(self, request, view):
        return _is_office(request.user)


class CanSeeIdCardRequests(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and (
                user.role in ("BOSS", "ADMIN", "SCHOOL_ADMIN", "TEACHER", "ID_OFFICE")
                or getattr(user, "is_superuser", False)
            )
        )


def _card_details(student: Student) -> dict:
    """What the card shows, copied when sent so later edits never change a sent request."""
    return {
        "card_number": student.card_number or str(student.pk),
        "father_name": student.father_name,
        "mother_name": student.mother_name,
        "father_mobile": student.father_mobile,
        "mother_mobile": student.mother_mobile,
        "remark": student.remark,
        "name": student.name,
        "gr_number": student.gr_number,
        "class_name": student.grade.name if student.grade_id else student.class_name,
        "section": student.section,
        "gender": student.gender,
        "date_of_birth": student.date_of_birth.isoformat() if student.date_of_birth else "",
        "blood_group": student.blood_group,
        "father_or_guardian_name": student.father_or_guardian_name,
        "phone": student.roster_phone,
        "address": student.address,
        "has_photo": bool(student.photo),
    }


def _new_request_number() -> str:
    stamp = timezone.localtime().strftime("%y%m%d")
    for _ in range(20):
        number = f"ID-{stamp}-{secrets.token_hex(2).upper()}"
        if not IdCardRequest.objects.filter(request_number=number).exists():
            return number
    return f"ID-{stamp}-{secrets.token_hex(4).upper()}"


# --------------------------------------------------------------------------- #
# Requests                                                                    #
# --------------------------------------------------------------------------- #


class IdCardRequestSerializer(serializers.ModelSerializer):
    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)
    branch_name = serializers.CharField(source="branch.display_name", read_only=True, default=None)
    city_name = serializers.CharField(source="city.name", read_only=True, default=None)
    status_label = serializers.CharField(source="get_status_display", read_only=True)
    print_status_label = serializers.CharField(source="get_print_status_display", read_only=True)
    template_name = serializers.CharField(source="template.name", read_only=True, default=None)
    template_version = serializers.IntegerField(source="template.version", read_only=True, default=None)
    has_print_pdf = serializers.SerializerMethodField()
    status_changed_by_name = serializers.SerializerMethodField()
    print_metadata = serializers.SerializerMethodField()

    class Meta:
        model = IdCardRequest
        fields = (
            "id",
            "request_number",
            "school",
            "school_name",
            "school_code",
            "branch",
            "branch_name",
            "city_name",
            "template",
            "template_name",
            "template_version",
            "sent_by_name",
            "note",
            "status",
            "status_label",
            "office_note",
            "status_changed_by_name",
            "status_changed_at",
            "print_status",
            "print_status_label",
            "print_error",
            "print_page_count",
            "print_generated_at",
            "print_version",
            "print_metadata",
            "has_print_pdf",
            "student_count",
            "teacher_card",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_print_metadata(self, obj):
        # The card list is only for picking classes out of the file on the server.
        return {k: v for k, v in (obj.print_metadata or {}).items() if k != "cards"}

    def get_has_print_pdf(self, obj):
        return bool(obj.print_artifact)

    def get_status_changed_by_name(self, obj):
        u = obj.status_changed_by
        if not u:
            return ""
        return f"{u.first_name} {u.last_name}".strip() or u.username


class IdCardRequestDetailSerializer(IdCardRequestSerializer):
    students = serializers.SerializerMethodField()
    status_events = serializers.SerializerMethodField()
    notifications = serializers.SerializerMethodField()
    print_versions = serializers.SerializerMethodField()

    class Meta(IdCardRequestSerializer.Meta):
        fields = IdCardRequestSerializer.Meta.fields + (
            "students", "status_events", "notifications", "print_versions",
        )
        read_only_fields = fields

    def get_print_versions(self, obj):
        if not _is_office(self.context["request"].user):
            return []
        return [
            {
                "version": a.version,
                "template_version": (a.metadata or {}).get("template_version"),
                "page_count": a.page_count,
                "created_at": a.created_at.isoformat(),
                "printed_at": a.printed_at.isoformat() if a.printed_at else None,
                "available": bool(a.file),
            }
            for a in obj.print_versions.all()[:30]
        ]

    def get_status_events(self, obj):
        return [
            {
                "id": str(ev.pk),
                "from_status": ev.from_status,
                "to_status": ev.to_status,
                "note": ev.note,
                "changed_by_name": ev.changed_by_name,
                "created_at": ev.created_at.isoformat(),
            }
            for ev in obj.status_events.all()[:30]
        ]

    def get_notifications(self, obj):
        user = self.context["request"].user
        if not _is_office(user) and user.role not in ("SCHOOL_ADMIN",):
            return []
        return [
            {
                "id": str(n.pk),
                "recipient_email": n.recipient_email,
                "recipient_role": n.recipient_role,
                "status": n.status,
                "status_label": n.get_status_display(),
                "attempts": n.attempts,
                "max_attempts": n.max_attempts,
                "last_error": n.last_error,
                "sent_at": n.sent_at.isoformat() if n.sent_at else None,
                "created_at": n.created_at.isoformat(),
            }
            for n in obj.notifications.all()[:20]
        ]

    def get_students(self, obj):
        user = self.context["request"].user
        office = _is_office(user)
        rows = []
        for row in obj.students.defer("teacher_portrait").select_related("student").order_by("details__class_name", "details__section", "details__name"):
            student = row.student
            photo_url = f"/api/id-card-requests/{obj.pk}/portrait/" if obj.teacher_card else None
            if row.portrait_snapshot and not obj.teacher_card:
                stamp = int(obj.created_at.timestamp()) if obj.created_at else 0
                photo_url = f"/api/id-card-requests/{obj.pk}/rows/{row.pk}/photo/?v={stamp}"
            elif student is not None and student.photo and not row.photo_pinned:
                stamp = int(student.updated_at.timestamp()) if student.updated_at else 0
                base = f"/api/id-office/students/{student.pk}/photo/" if office else f"/api/students/{student.pk}/photo/"
                photo_url = f"{base}?v={stamp}"
            rows.append(
                {
                    "id": str(row.pk),
                    "student": str(student.pk) if student else None,
                    "details": row.details,
                    "photo_url": photo_url,
                    # Changed since this request: the teacher has to send the card again.
                    "changed_since": bool(student is not None and not student.id_card_sent_at),
                }
            )
        return rows


class SendIdCardRequestSerializer(serializers.Serializer):
    student_ids = serializers.ListField(
        child=serializers.UUIDField(), min_length=1, max_length=MAX_STUDENTS_PER_REQUEST
    )
    note = serializers.CharField(required=False, allow_blank=True, max_length=1000, default="")


# Where a request may go next. Cancelled is final: the students can be sent again instead.
NEXT_STATUS = {
    "NEW": {"PRINTING", "CANCELLED"},
    "PRINTING": {"DELIVERED", "NEW", "CANCELLED"},
    "DELIVERED": {"PRINTING"},
    "CANCELLED": set(),
}


class SetRequestStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=IdCardRequest.Status.choices)
    office_note = serializers.CharField(required=False, allow_blank=True, max_length=1000)


class BatchPdfSerializer(serializers.Serializer):
    request_ids = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=100)
    layout = serializers.ChoiceField(choices=["cards", "a4"], default="cards")
    class_name = serializers.CharField(required=False, allow_blank=True, default="", max_length=50)
    section = serializers.CharField(required=False, allow_blank=True, default="", max_length=20)


class TeacherCardInput(serializers.Serializer):
    school = serializers.UUIDField()
    branch = serializers.UUIDField(required=False)
    name = serializers.CharField(max_length=150)
    designation = serializers.CharField(max_length=100)
    employee_id = serializers.CharField(max_length=50, required=False, allow_blank=True, default="")
    phone = serializers.RegexField(r"^[0-9]{10}\Z")
    blood_group = serializers.ChoiceField(choices=["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"], allow_blank=True, required=False, default="")
    joining_date = serializers.DateField(required=False, allow_null=True, default=None)
    qualification = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    father_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    husband_name = serializers.CharField(max_length=150, required=False, allow_blank=True, default="")
    remark = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    photo = serializers.ImageField()

    def to_internal_value(self, data):
        if hasattr(data, "copy"):
            mutable = data.copy()
        else:
            mutable = dict(data)
        if mutable.get("joining_date") in ("", "null", "undefined"):
            mutable["joining_date"] = None
        if mutable.get("branch") in ("", "null", "undefined"):
            mutable.pop("branch", None)
        return super().to_internal_value(mutable)

    def validate_joining_date(self, value):
        if value is None:
            return None
        if value < date(1950, 1, 1):
            raise serializers.ValidationError("Joining date cannot be earlier than 1950-01-01.")
        if value > timezone.localdate() + timedelta(days=90):
            raise serializers.ValidationError("Joining date cannot be more than 90 days in the future.")
        return value

    def validate(self, attrs):
        for field in ("name", "designation", "employee_id", "qualification", "father_name", "husband_name", "remark"):
            if field in attrs and isinstance(attrs[field], str):
                attrs[field] = attrs[field].strip()
        return attrs

    def validate_photo(self, photo):
        from io import BytesIO
        from PIL import Image, ImageOps

        if photo.size > 5 * 1024 * 1024 or photo.image.width * photo.image.height > 16000000:
            raise serializers.ValidationError("Choose a smaller portrait (5 MB, 16 MP maximum).")
        try:
            with Image.open(photo) as image:
                image.thumbnail((900, 900))
                output = BytesIO()
                ImageOps.exif_transpose(image).convert("RGB").save(output, "JPEG", quality=85)
                return output.getvalue()
        except (OSError, ValueError):
            raise serializers.ValidationError("Choose a valid portrait.")


class IdCardRequestViewSet(viewsets.ReadOnlyModelViewSet):
    permission_classes = [CanSeeIdCardRequests]
    pagination_class = BoundedPageNumberPagination
    queryset = IdCardRequest.objects.select_related(
        "school", "branch", "city", "template", "status_changed_by"
    ).order_by("-created_at")

    def get_serializer_class(self):
        if self.action == "retrieve":
            return IdCardRequestDetailSerializer
        return IdCardRequestSerializer

    def get_queryset(self):
        qs = super().get_queryset()
        user = self.request.user
        if _is_office(user):
            pass
        elif user.role == "ADMIN":
            if user.city_id:
                qs = qs.filter(city_id__in=user.state_city_ids)
        elif user.role == "TEACHER" and getattr(user, "all_schools_access", False):
            pass
        elif user.role == "TEACHER" and getattr(user, "branch_id", None):
            qs = qs.filter(branch_id=user.branch_id)
        elif user.role in ("TEACHER", "SCHOOL_ADMIN") and user.school_id:
            qs = qs.filter(school_id=user.school_id)
        else:
            return qs.none()

        if not _is_office(user):
            qs = qs.filter(Q(teacher_card=False) | Q(sent_by_id=user.id))
        params = self.request.query_params
        if params.get("kind") == "teacher":
            qs = qs.filter(teacher_card=True)
        if params.get("school"):
            qs = qs.filter(school_id=params["school"])
        if params.get("branch"):
            qs = qs.filter(branch_id=params["branch"])
        if params.get("status"):
            qs = qs.filter(status=params["status"].upper())
        if params.get("print_queue") == "1":
            qs = qs.filter(status__in=[IdCardRequest.Status.NEW, IdCardRequest.Status.PRINTING])
        if self.action == "list" and (params.get("class_name") or params.get("section")):
            rows = IdCardRequestStudent.objects.all()
            if params.get("class_name"):
                rows = rows.filter(details__class_name=params["class_name"])
            if params.get("section"):
                rows = rows.filter(details__section=params["section"])
            qs = qs.filter(pk__in=rows.values("request_id"))
        search = (params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(request_number__icontains=search) | Q(school__name__icontains=search))
        return qs

    @action(detail=True, methods=["get"])
    def portrait(self, request, pk=None):
        batch = self.get_object()
        if not batch.teacher_card:
            raise NotFound()
        row = get_object_or_404(batch.students, teacher_portrait__isnull=False)
        return HttpResponse(bytes(row.teacher_portrait), content_type="image/jpeg",
                            headers={"Cache-Control": "private, no-store"})

    @action(detail=True, methods=["get"], url_path=r"rows/(?P<row_id>[0-9a-f-]+)/photo")
    def row_photo(self, request, pk=None, row_id=None):
        batch = self.get_object()
        row = get_object_or_404(batch.students.select_related("student"), pk=row_id)
        if row.portrait_snapshot:
            try:
                handle = row.portrait_snapshot.open("rb")
                resp = FileResponse(handle, content_type="image/jpeg")
                resp["Cache-Control"] = "private, no-store, max-age=0"
                resp["X-Content-Type-Options"] = "nosniff"
                return resp
            except (FileNotFoundError, OSError):
                pass
        if row.student and row.student.photo and not row.photo_pinned:
            try:
                handle = row.student.photo.open("rb")
                ct = mimetypes.guess_type(row.student.photo.name)[0] or "image/jpeg"
                resp = FileResponse(handle, content_type=ct)
                resp["Cache-Control"] = "private, no-store, max-age=0"
                resp["X-Content-Type-Options"] = "nosniff"
                return resp
            except (FileNotFoundError, OSError):
                pass
        raise NotFound("No photo snapshot available.")

    @action(detail=False, methods=["post"], url_path="teacher")
    @transaction.atomic
    def teacher(self, request):
        from .id_card_notifications import create_notification_events_for_request, enqueue_notification_events
        from .id_card_printing import enqueue_print

        user = request.user
        if user.role != "TEACHER":
            raise PermissionDenied("Sign in with your teacher account.")
        form = TeacherCardInput(data=request.data)
        form.is_valid(raise_exception=True)
        data = dict(form.validated_data)
        school_id = data.pop("school")
        branch_id = data.pop("branch", None)
        if not user.all_schools_access:
            if str(school_id) != str(user.school_id) or (
                user.branch_id and str(branch_id) != str(user.branch_id)
            ):
                raise PermissionDenied("Choose your assigned school and campus.")
        school = get_object_or_404(School, pk=school_id)
        if branch_id:
            get_object_or_404(SchoolBranch, pk=branch_id, school=school)
        # Serialize submissions from the same account, including double taps.
        db_user = User.objects.select_for_update().get(pk=user.pk)
        if IdCardRequest.objects.filter(teacher_card=True, sent_by_id=user.pk, school=school,
                branch_id=branch_id, status__in=["NEW", "PRINTING"]).exists():
            raise ValidationError({"detail": "Your teacher card is already with the ID office."})
        active_tpl = IdCardTemplate.objects.filter(
            school=school, card_type=IdCardTemplate.CardType.TEACHER, is_active=True
        ).first()
        batch = IdCardRequest.objects.create(
            request_number=_new_request_number(), school=school, branch_id=branch_id,
            city_id=school.city_id, template=active_tpl, sent_by_id=user.pk, sent_by_name=_display_name(user),
            teacher_card=True, student_count=1,
            print_status=(
                IdCardRequest.PrintStatus.PENDING if active_tpl else IdCardRequest.PrintStatus.NEEDS_TEMPLATE
            ),
            status_changed_by_id=user.pk, status_changed_at=timezone.now(),
        )
        portrait = data.pop("photo")
        joining_date = data.get("joining_date")
        data["joining_date"] = joining_date.isoformat() if joining_date else ""
        data.update(has_photo=True, card_number=f"T-{user.pk}")
        IdCardRequestStudent.objects.create(request=batch, teacher_portrait=portrait, photo_pinned=True, details=data)
        IdCardRequestStatusEvent.objects.create(
            request=batch, from_status="", to_status=batch.status,
            note="Teacher ID card request submitted.", changed_by_id=user.pk, changed_by_name=batch.sent_by_name,
        )
        notif_events = create_notification_events_for_request(batch, teacher_email=db_user.email or "")
        enqueue_notification_events(notif_events)
        if active_tpl:
            transaction.on_commit(lambda: enqueue_print(batch.pk))
        return Response(IdCardRequestSerializer(batch).data, status=status.HTTP_201_CREATED)

    def create(self, request, *args, **kwargs):
        from .id_card_notifications import create_notification_events_for_request, enqueue_notification_events
        from .id_card_printing import enqueue_print, snapshot_student_portrait

        user = request.user
        if not (user.role in SENDER_ROLES or getattr(user, "is_superuser", False)):
            raise PermissionDenied("Only teachers send ID card requests.")
        payload = SendIdCardRequestSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        ids = list(dict.fromkeys(payload.validated_data["student_ids"]))
        note = payload.validated_data.get("note", "").strip()

        from common.scoping import apply_user_scope

        with transaction.atomic():
            students = list(
                apply_user_scope(
                    Student.objects.select_for_update(of=("self",)).filter(id__in=ids, active=True),
                    user,
                    branch_field="branch_id",
                ).select_related("grade", "school")
            )
            if len(students) != len(ids):
                raise ValidationError({"student_ids": "Some of these students could not be found. Refresh and try again."})
            schools = {s.school_id for s in students}
            if len(schools) != 1:
                raise ValidationError({"student_ids": "Send one school at a time."})
            already = [s.name for s in students if s.id_card_sent_at]
            if already:
                names = ", ".join(already[:5]) + (f" and {len(already) - 5} more" if len(already) > 5 else "")
                raise ValidationError({"student_ids": f"Already sent: {names}."})

            first = students[0]
            branches = {s.branch_id for s in students}
            now = timezone.now()
            active_tpl = IdCardTemplate.objects.filter(
                school_id=first.school_id, card_type=IdCardTemplate.CardType.STUDENT, is_active=True
            ).first()
            sender_name = _display_name(user)
            req = IdCardRequest.objects.create(
                request_number=_new_request_number(),
                school_id=first.school_id,
                branch_id=branches.pop() if len(branches) == 1 else None,
                city_id=first.city_id,
                template=active_tpl,
                sent_by_id=user.id,
                sent_by_name=sender_name,
                note=note,
                student_count=len(students),
                print_status=(
                    IdCardRequest.PrintStatus.PENDING if active_tpl else IdCardRequest.PrintStatus.NEEDS_TEMPLATE
                ),
                status_changed_by_id=user.id,
                status_changed_at=now,
            )
            created_rows = IdCardRequestStudent.objects.bulk_create(
                [IdCardRequestStudent(request=req, student=s, photo_pinned=True, details=_card_details(s)) for s in students]
            )
            for row in created_rows:
                if row.student and row.student.photo:
                    snapshot_student_portrait(row)
            Student.objects.filter(id__in=[s.id for s in students]).update(id_card_sent_at=now)
            IdCardRequestStatusEvent.objects.create(
                request=req, from_status="", to_status=req.status,
                note=note or "Student ID card request submitted.",
                changed_by_id=user.id, changed_by_name=sender_name,
            )
            db_user = User.objects.filter(pk=user.pk).only("email").first()
            notif_events = create_notification_events_for_request(
                req, teacher_email=(db_user.email if db_user else "") or ""
            )
            enqueue_notification_events(notif_events)
            if active_tpl:
                transaction.on_commit(lambda pk=req.pk: enqueue_print(pk))

        req = self.get_queryset().get(pk=req.pk)
        return Response(
            IdCardRequestDetailSerializer(req, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )

    @action(detail=True, methods=["post"], url_path="status")
    def set_status(self, request, pk=None):
        if not _is_office(request.user):
            raise PermissionDenied("Only the ID office changes a request's status.")
        req = self.get_object()
        payload = SetRequestStatusSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        new_status = payload.validated_data["status"]

        with transaction.atomic():
            # Locked: two people working the same request must not both move it.
            req = IdCardRequest.objects.select_for_update().get(pk=req.pk)
            old_status = req.status
            if new_status != old_status and new_status not in NEXT_STATUS[old_status]:
                labels = dict(IdCardRequest.Status.choices)
                raise ValidationError(
                    {"status": f"A request that is {labels[old_status]} cannot move to {labels[new_status]}."}
                )
            starts_printing = new_status == IdCardRequest.Status.PRINTING and old_status != new_status
            # Requests from before templates existed are printed from the list, without a PDF.
            if starts_printing and req.print_status not in (
                IdCardRequest.PrintStatus.LEGACY, IdCardRequest.PrintStatus.READY
            ):
                raise ValidationError(
                    {"status": "Generate the print-ready PDF before moving this request to Printing."}
                )
            req.status = new_status
            if "office_note" in payload.validated_data:
                req.office_note = payload.validated_data["office_note"].strip()
            actor_name = _display_name(request.user)
            changed = ["status", "office_note", "updated_at"]
            if new_status != old_status:
                req.status_changed_by_id = request.user.id
                req.status_changed_at = timezone.now()
                changed += ["status_changed_by", "status_changed_at"]
            if new_status == IdCardRequest.Status.CANCELLED:
                req.print_token = ""  # a PDF still being made is dropped when it finishes
                if req.print_status in (
                    IdCardRequest.PrintStatus.INTAKE,
                    IdCardRequest.PrintStatus.PENDING,
                    IdCardRequest.PrintStatus.GENERATING,
                ):
                    req.print_status = IdCardRequest.PrintStatus.FAILED
                    req.print_error = "Cancelled before the PDF was made."
                changed += ["print_token", "print_status", "print_error"]
            req.save(update_fields=changed)
            if starts_printing:
                req.print_versions.filter(version=req.print_version, printed_at=None).update(printed_at=timezone.now())
            IdCardRequestStatusEvent.objects.create(
                request=req,
                from_status=old_status,
                to_status=new_status,
                note=payload.validated_data.get("office_note", "").strip(),
                changed_by_id=request.user.id,
                changed_by_name=actor_name,
            )
            if new_status == IdCardRequest.Status.CANCELLED:
                # The cards were not made: these students show "Not sent" again, unless a
                # newer request already carries them.
                student_ids = list(req.students.exclude(student=None).values_list("student_id", flat=True))
                in_newer = IdCardRequestStudent.objects.filter(
                    student_id__in=student_ids,
                    request__created_at__gt=req.created_at,
                ).exclude(request__status=IdCardRequest.Status.CANCELLED).values_list("student_id", flat=True)
                Student.objects.filter(id__in=student_ids).exclude(id__in=list(in_newer)).update(id_card_sent_at=None)
        req = self.get_queryset().get(pk=req.pk)
        return Response(IdCardRequestDetailSerializer(req, context={"request": request}).data)

    @action(detail=True, methods=["post"], url_path="generate-pdf")
    def generate_pdf(self, request, pk=None):
        if not _is_office(request.user):
            raise PermissionDenied("Only the ID office generates print PDFs.")
        from .id_card_intake import intake_request
        from .id_card_printing import enqueue_print, request_print

        req = self.get_object()
        if req.print_status == IdCardRequest.PrintStatus.INTAKE:
            intake_request(req.pk)  # fix the photos first, so the PDF shows the ones that were sent
        template_id = request.data.get("template_id")
        reason = str(request.data.get("reason") or "").strip()[:500]
        with transaction.atomic():
            req = IdCardRequest.objects.select_for_update().get(pk=req.pk)
            if req.status == IdCardRequest.Status.CANCELLED:
                raise ValidationError({"detail": "Cancelled requests cannot generate print PDFs."})
            if req.print_version and req.status != IdCardRequest.Status.NEW and not reason:
                raise ValidationError(
                    {"reason": "This request was already printed. Say why a new version is needed."}
                )
            tpl = None
            if template_id:
                # Drafts can still change, so a request may only be tied to a locked version.
                tpl = IdCardTemplate.objects.filter(
                    pk=serializers.UUIDField().run_validation(template_id),
                    school_id=req.school_id,
                    card_type=(
                        IdCardTemplate.CardType.TEACHER if req.teacher_card else IdCardTemplate.CardType.STUDENT
                    ),
                ).exclude(status=IdCardTemplate.Status.DRAFT).first()
                if tpl is None:
                    raise ValidationError(
                        {"template_id": "Choose an activated template of this school for this type of card."}
                    )
            request_print(req.pk, template=tpl)
            IdCardRequestStatusEvent.objects.create(
                request=req, from_status=req.status, to_status=req.status,
                note="PDF requested" + (f" with template v{tpl.version}" if tpl else "") + (f": {reason}" if reason else "."),
                changed_by_id=request.user.id, changed_by_name=_display_name(request.user),
            )
        enqueue_print(req.pk)
        updated = self.get_queryset().get(pk=req.pk)
        return Response(IdCardRequestDetailSerializer(updated, context={"request": request}).data)

    def _print_file(self, request):
        """The stored PDF the office asked for, and its version number."""
        if not _is_office(request.user):
            raise PermissionDenied("Only the ID office can open print PDFs.")
        req = self.get_object()
        if req.status == IdCardRequest.Status.CANCELLED:
            raise ValidationError({"detail": "This request was cancelled, so its PDF is locked."})
        version = request.query_params.get("version") or str(req.print_version)
        artifact = req.print_versions.filter(version=version).first() if version.isdigit() else None
        if artifact is None or not artifact.file:
            raise NotFound("There is no print PDF for this version.")
        return req, artifact.file, artifact.version

    @action(detail=True, methods=["get"], url_path="pdf")
    def download_pdf(self, request, pk=None):
        req, file, version = self._print_file(request)
        try:
            handle = file.open("rb")
        except (FileNotFoundError, OSError):
            raise NotFound("Print PDF file is missing. Regenerate it.")
        resp = FileResponse(handle, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="{req.request_number}-v{version}.pdf"'
        resp["Cache-Control"] = "private, no-store, max-age=0"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    @action(detail=True, methods=["get"], url_path="preview")
    def preview(self, request, pk=None):
        from .id_card_printing import render_page_png

        _req, file, _version = self._print_file(request)
        page = request.query_params.get("page") or "1"
        try:
            png, _count = render_page_png(file, int(page) if page.isdigit() else 1)
        except (FileNotFoundError, OSError):
            raise NotFound("Print PDF file is missing. Regenerate it.")
        resp = HttpResponse(png, content_type="image/png")
        resp["Cache-Control"] = "private, no-store, max-age=0"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    @action(detail=False, methods=["get"], url_path="print-classes")
    def print_classes(self, request):
        """Classes that have cards in requests still to be printed or delivered."""
        if not _is_office(request.user):
            raise PermissionDenied("Only the ID office prints cards.")
        open_requests = self.get_queryset().filter(
            teacher_card=False, status__in=[IdCardRequest.Status.NEW, IdCardRequest.Status.PRINTING]
        ).order_by()
        pairs = set(
            IdCardRequestStudent.objects.filter(request__in=open_requests)
            .values_list("details__class_name", "details__section")
        )
        return Response({"results": [
            {"class_name": c or "", "section": s or ""} for c, s in sorted(
                pairs, key=lambda p: ([int(x) if x.isdecimal() else 0 for x in re.split(r"(\d+)", p[0] or "")], p[0] or "", p[1] or "")
            )
        ]})

    @action(detail=False, methods=["post"], url_path="batch-pdf")
    def batch_pdf(self, request):
        if not _is_office(request.user):
            raise PermissionDenied("Only the ID office can download batch print PDFs.")
        from .id_card_printing import SheetError, build_batch_pdf

        payload = BatchPdfSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        ids = set(data["request_ids"])
        reqs = list(self.get_queryset().filter(id__in=ids).order_by("school__name", "created_at", "pk"))
        # Never leave a selected request out quietly: the office would think it was printed.
        blocked = [
            r.request_number for r in reqs
            if r.status == IdCardRequest.Status.CANCELLED or r.print_status != IdCardRequest.PrintStatus.READY
        ]
        if blocked or len(reqs) != len(ids):
            names = ", ".join(blocked[:5]) or "a request that no longer exists"
            raise ValidationError({"request_ids": f"Not ready to print: {names}. Refresh and choose again."})
        try:
            pdf_bytes, page_count, card_count = build_batch_pdf(
                reqs, layout=data["layout"], class_name=data["class_name"], section=data["section"]
            )
        except SheetError as exc:
            raise ValidationError({"detail": str(exc)})
        resp = HttpResponse(pdf_bytes, content_type="application/pdf")
        resp["Content-Disposition"] = f'attachment; filename="id-cards-batch-{len(reqs)}.pdf"'
        resp["X-Print-Page-Count"] = str(page_count)
        resp["X-Print-Card-Count"] = str(card_count)
        resp["Cache-Control"] = "private, no-store, max-age=0"
        resp["X-Content-Type-Options"] = "nosniff"
        return resp

    @action(detail=True, methods=["post"], url_path=r"notifications/(?P<event_id>[0-9a-f-]+)/retry")
    def retry_notification(self, request, pk=None, event_id=None):
        if not _is_office(request.user):
            raise PermissionDenied("Only authorized office staff can retry confirmation emails.")
        from .id_card_notifications import send_notification_event

        req = self.get_object()
        evt = get_object_or_404(IdCardNotificationEvent, pk=event_id, request=req)
        force = bool(request.data.get("force", False))
        if evt.status == IdCardNotificationEvent.Status.SENT:
            raise ValidationError({"detail": "This notification was already sent."})
        if evt.status == IdCardNotificationEvent.Status.SENDING:
            raise ValidationError({"detail": "This email is being sent right now. Refresh in a minute."})
        if evt.status == IdCardNotificationEvent.Status.AMBIGUOUS and not force:
            raise ValidationError(
                {"detail": "Delivery outcome is uncertain. Verify the recipient inbox first, then resend explicitly."}
            )
        updated = send_notification_event(str(evt.pk), force=True)
        return Response({
            "id": str(updated.pk),
            "status": updated.status,
            "status_label": updated.get_status_display(),
            "attempts": updated.attempts,
            "last_error": updated.last_error,
            "sent_at": updated.sent_at.isoformat() if updated.sent_at else None,
        })

    @action(detail=True, methods=["get"], url_path="csv")
    def csv_file(self, request, pk=None):
        req = self.get_object()
        response = HttpResponse(content_type="text/csv; charset=utf-8")
        response["Content-Disposition"] = f'attachment; filename="{req.request_number}.csv"'
        response.write("﻿")  # Excel opens UTF-8 names correctly with a BOM
        writer = csv.writer(response)
        writer.writerow(["School", req.school.name, "Request", req.request_number, "Sent", timezone.localtime(req.created_at).strftime("%d %b %Y")])
        writer.writerow([])
        writer.writerow(["Name", "GR number", "Class", "Section", "Gender", "Date of birth", "Blood group",
                         "Guardian", "Phone", "Address", "Photo", "Card type", "Unique ID",
                         "Father", "Father mobile", "Mother", "Mother mobile", "Remark", "Designation", "Employee ID",
                         "Joining date", "Qualification", "Husband name"])
        for row in req.students.defer("teacher_portrait").order_by("details__class_name", "details__section", "details__name"):
            d = row.details or {}
            values = [
                d.get("name", ""), d.get("gr_number", ""), d.get("class_name", ""), d.get("section", ""),
                d.get("gender", ""), d.get("date_of_birth", ""), d.get("blood_group", ""),
                d.get("father_or_guardian_name", ""), d.get("phone", ""), d.get("address", ""),
                "Yes" if d.get("has_photo") else "No", "Teacher" if req.teacher_card else "Student",
                *(d.get(key, "") for key in ("card_number", "father_name", "father_mobile",
                  "mother_name", "mother_mobile", "remark", "designation", "employee_id",
                  "joining_date", "qualification", "husband_name")),
            ]
            writer.writerow(["'" + v if v.lstrip().startswith(("=", "+", "-", "@")) else v for v in values])
        return response


def _display_name(user) -> str:
    db_user = User.objects.filter(pk=user.pk).only("first_name", "last_name", "username").first()
    if db_user is None:
        return getattr(user, "username", "") or ""
    full = f"{db_user.first_name} {db_user.last_name}".strip()
    return full or db_user.username


# --------------------------------------------------------------------------- #
# ID office panel                                                             #
# --------------------------------------------------------------------------- #


class IdOfficeSchoolsView(APIView):
    permission_classes = [IsIdOffice]

    def get(self, request, pk=None):
        if pk is not None:
            school = get_object_or_404(School.objects.select_related("city"), pk=pk)
            branches = SchoolBranch.objects.filter(school=school).order_by("name")
            active_types = set(
                IdCardTemplate.objects.filter(school=school, is_active=True).values_list("card_type", flat=True)
            )
            return Response(
                {
                    "id": str(school.id),
                    "name": school.name,
                    "code": school.code,
                    "city_name": school.city.name if school.city_id else None,
                    "active": school.active,
                    "contact_email": school.contact_email,
                    "id_card_notification_emails": school.id_card_notification_emails,
                    "student_template_active": IdCardTemplate.CardType.STUDENT in active_types,
                    "teacher_template_active": IdCardTemplate.CardType.TEACHER in active_types,
                    "branches": [{"id": str(b.id), "name": b.display_name} for b in branches],
                }
            )

        qs = School.objects.select_related("city").filter(active=True).order_by("name")
        search = (request.query_params.get("search") or "").strip()
        if search:
            qs = qs.filter(Q(name__icontains=search) | Q(code__icontains=search) | Q(city__name__icontains=search))
        if request.query_params.get("has_new") in ("1", "true"):
            qs = qs.filter(id_card_requests__status=IdCardRequest.Status.NEW).distinct()
        paginator = BoundedPageNumberPagination()
        page = paginator.paginate_queryset(qs, request, view=self)
        ids = [s.id for s in page]
        classes = dict(
            SchoolClass.objects.filter(school_id__in=ids, active=True)
            .values("school_id").annotate(n=Count("id")).values_list("school_id", "n")
        )
        teachers = dict(
            User.objects.filter(school_id__in=ids, role=User.Role.TEACHER, is_active=True)
            .values("school_id").annotate(n=Count("id")).values_list("school_id", "n")
        )
        new_requests = dict(
            IdCardRequest.objects.filter(school_id__in=ids, status=IdCardRequest.Status.NEW)
            .values("school_id").annotate(n=Count("id")).values_list("school_id", "n")
        )
        active_tpls = {}
        for sid, ctype in IdCardTemplate.objects.filter(school_id__in=ids, is_active=True).values_list("school_id", "card_type"):
            active_tpls.setdefault(sid, set()).add(ctype)
        rows = [
            {
                "id": str(s.id),
                "name": s.name,
                "code": s.code,
                "city_name": s.city.name if s.city_id else None,
                "class_count": classes.get(s.id, 0),
                "teacher_count": teachers.get(s.id, 0),
                "new_request_count": new_requests.get(s.id, 0),
                "student_template_active": IdCardTemplate.CardType.STUDENT in active_tpls.get(s.id, set()),
                "teacher_template_active": IdCardTemplate.CardType.TEACHER in active_tpls.get(s.id, set()),
            }
            for s in page
        ]
        return paginator.get_paginated_response(rows)

    def patch(self, request, pk=None):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from django.core.validators import validate_email
        import re

        if pk is None:
            raise ValidationError({"detail": "Specify a school id."})
        school = get_object_or_404(School, pk=pk)
        raw = str(request.data.get("id_card_notification_emails", "") or "")
        cleaned = []
        invalid = []
        for part in re.split(r"[\s,;]+", raw):
            addr = part.strip().lower()
            if not addr:
                continue
            try:
                validate_email(addr)
                if addr not in cleaned:
                    cleaned.append(addr)
            except DjangoValidationError:
                invalid.append(addr)
        if invalid:
            raise ValidationError(
                {"id_card_notification_emails": f"Invalid email address(es): {', '.join(invalid)}."}
            )
        school.id_card_notification_emails = ", ".join(cleaned)
        school.save(update_fields=["id_card_notification_emails", "updated_at"])
        return self.get(request, pk=pk)


class IdOfficeClassesView(APIView):
    permission_classes = [IsIdOffice]

    def get(self, request):
        school_id = request.query_params.get("school")
        if not school_id:
            raise ValidationError({"school": "Choose a school."})
        qs = SchoolClass.objects.select_related("school", "branch").filter(school_id=school_id, active=True)
        branch_id = request.query_params.get("branch")
        if branch_id:
            qs = qs.filter(branch_id=branch_id)
        rows = SchoolClassSerializer(qs.order_by("class_name", "section")[:300], many=True).data
        if rows:
            from .views import _add_class_counts

            _add_class_counts(rows, None)
        return Response({"results": rows})

    def post(self, request):
        school = get_object_or_404(School, pk=request.data.get("school"))
        branch = None
        if request.data.get("branch"):
            branch = get_object_or_404(SchoolBranch, pk=request.data["branch"], school=school)
        class_name = str(request.data.get("class_name") or "").strip()[:30]
        if not class_name:
            raise ValidationError({"class_name": "Choose a class."})
        raw = request.data.get("sections") or ["A"]
        if isinstance(raw, str):
            raw = raw.replace(",", " ").split()
        sections = []
        for sec in raw:
            sec = str(sec).strip().upper()[:20]
            if sec and sec not in sections:
                sections.append(sec)
        if not sections:
            raise ValidationError({"sections": "Add at least one division, for example A."})
        if len(sections) > 26:
            raise ValidationError({"sections": "At most 26 divisions at a time."})

        added, skipped = [], []
        for sec in sections:
            existing = SchoolClass.objects.filter(
                school=school, branch=branch, class_name=class_name, section=sec
            ).first()
            if existing and existing.active:
                skipped.append(existing.label)
                continue
            if existing:
                existing.active = True
                existing.save(update_fields=["active"])
                added.append(existing)
                continue
            try:
                with transaction.atomic():
                    added.append(
                        SchoolClass.objects.create(
                            school=school, branch=branch, class_name=class_name, section=sec,
                            created_by_id=request.user.id,
                        )
                    )
            except IntegrityError:
                skipped.append(f"{class_name}{sec}")
        return Response(
            {
                "added": SchoolClassSerializer(added, many=True).data,
                "skipped": skipped,
            },
            status=status.HTTP_201_CREATED if added else status.HTTP_200_OK,
        )

    def delete(self, request, pk=None):
        school_class = get_object_or_404(SchoolClass, pk=pk, active=True)
        from .views import _students_in_class

        if _students_in_class(school_class, None).exists():
            raise ValidationError(
                {"detail": f"Class {school_class.label} still has students. The teacher has to move or remove them first."}
            )
        school_class.active = False
        school_class.save(update_fields=["active"])
        return Response(status=status.HTTP_204_NO_CONTENT)


def _office_teacher(pk):
    # School admins and every-school teachers are shown but managed from the boss panel.
    return get_object_or_404(
        User.objects.select_related("city", "school", "branch"),
        pk=pk, role=User.Role.TEACHER, all_schools_access=False, school__isnull=False,
    )


def _login_row(user, request) -> dict:
    row = dict(UserSerializer(user, context={"request": request}).data)
    # Shown but never the password itself: nobody, including the office, can read it.
    row["password_set"] = user.has_usable_password()
    return row


def _issue_setup_link(user, request, purpose, ttl_hours) -> dict:
    token, raw = PasswordSetupToken.issue_for_user(
        user, created_by=request.user, purpose=purpose, ttl_hours=ttl_hours
    )
    return {"setup_token": raw, "setup_expires_at": token.expires_at.isoformat()}


class IdOfficeTeachersView(APIView):
    permission_classes = [IsIdOffice]

    def get(self, request):
        school_id = request.query_params.get("school")
        if not school_id:
            raise ValidationError({"school": "Choose a school."})
        school_id = serializers.UUIDField().run_validation(school_id)
        # Every login that can fill this school's ID card forms, whoever made it (this office,
        # the boss panel or the admin portal): its teachers, its school admins, and teachers
        # who cover every school. Only this school's own teachers can be changed here.
        users = (
            User.objects.select_related("city", "school", "branch")
            .filter(
                Q(school_id=school_id, role__in=[User.Role.TEACHER, User.Role.SCHOOL_ADMIN])
                | Q(role=User.Role.TEACHER, all_schools_access=True)
            )
            .order_by("-is_active", "first_name", "username")[:300]
        )
        rows = []
        for user in users:
            row = _login_row(user, request)
            row["office_can_change"] = (
                user.role == User.Role.TEACHER and not user.all_schools_access and user.school_id == school_id
            )
            rows.append(row)
        return Response({"results": rows})

    @transaction.atomic
    def post(self, request):
        school_id = serializers.UUIDField().run_validation(request.data.get("school"))
        school = get_object_or_404(School.objects.select_related("city"), pk=school_id)
        branch = None
        if request.data.get("branch"):
            branch_id = serializers.UUIDField().run_validation(request.data["branch"])
            branch = get_object_or_404(SchoolBranch, pk=branch_id, school=school)
        first_name = str(request.data.get("first_name") or "").strip()[:150]
        if not first_name:
            raise ValidationError({"first_name": "Type the teacher's name."})
        phone = re.sub(r"\D", "", str(request.data.get("phone") or ""))[-10:]

        for _ in range(25):
            username = str(secrets.randbelow(900000) + 100000)
            if not User.objects.filter(username=username).exists():
                break
        else:
            raise ValidationError({"detail": "Could not make a login. Try again."})
        user = User(
            username=username,
            role=User.Role.TEACHER,
            first_name=first_name,
            last_name=str(request.data.get("last_name") or "").strip()[:150],
            phone=phone,
            school=school,
            branch=branch,
            city_id=school.city_id,
            must_change_password=True,
        )
        user.set_unusable_password()
        user.save()
        link = _issue_setup_link(user, request, PasswordSetupToken.Purpose.INVITE, 24)

        from common.audit import log_audit_event
        from common.models import AuditLog

        log_audit_event(
            action=AuditLog.Action.LOGIN_CREATED,
            target_type="User",
            target_id=user.id,
            request=request,
            details={"username": user.username, "role": user.role, "school_id": str(school.id), "by": "id_office"},
        )
        return Response({**_login_row(user, request), **link}, status=status.HTTP_201_CREATED)

    def patch(self, request, pk=None):
        teacher = _office_teacher(pk)
        active = serializers.BooleanField().run_validation(request.data.get("is_active"))
        if teacher.is_active != active:
            teacher.is_active = active
            teacher.save(update_fields=["is_active", "updated_at"])
            if not active:
                revoke_sessions(teacher.id)
        return Response(_login_row(teacher, request))


class IdOfficeTeacherSetupLinkView(APIView):
    """Retire the old password, sign the teacher out and hand back a one-time link."""

    permission_classes = [IsIdOffice]

    def post(self, request, pk=None):
        teacher = _office_teacher(pk)
        if not teacher.is_active:
            raise ValidationError({"detail": "Turn this login on first."})
        with transaction.atomic():
            teacher.set_unusable_password()
            teacher.must_change_password = True
            teacher.save(update_fields=["password", "must_change_password", "updated_at"])
            link = _issue_setup_link(teacher, request, PasswordSetupToken.Purpose.RESET, 1)
        revoke_sessions(teacher.id)
        return Response({**_login_row(teacher, request), **link})


class IdOfficeStudentPhotoView(APIView):
    """A child's ID card photo, for the ID office only, and only once their card was requested."""

    permission_classes = [IsIdOffice]

    def post(self, request, pk=None):
        """Fill a missing photo only on the current, open submission."""
        from io import BytesIO
        from PIL import Image, ImageOps
        from django.core.files.base import ContentFile
        from .id_card_printing import enqueue_print, request_print, snapshot_student_portrait

        request_id = serializers.UUIDField().run_validation(request.data.get("request_id"))
        if request.data.get("consent") != "1":
            raise ValidationError({"consent": "Confirm the parent's agreement first."})
        photo = request.FILES.get("photo")
        if not photo or photo.size > 5 * 1024 * 1024:
            raise ValidationError({"photo": "Select a photo smaller than 5 MB."})
        try:
            with Image.open(photo, formats=["JPEG", "PNG", "WEBP"]) as source:
                if source.width * source.height > 24000000:
                    raise ValueError()
                source.thumbnail((1600, 1600))
                image = ImageOps.exif_transpose(source).convert("RGB")
                output = BytesIO()
                image.save(output, "JPEG", quality=88)
        except (OSError, ValueError, Image.DecompressionBombError, SyntaxError):
            raise ValidationError({"photo": "Choose a valid JPEG, PNG or WebP photo."})

        with transaction.atomic():
            batch = get_object_or_404(
                IdCardRequest.objects.select_for_update(), pk=request_id,
                status__in=[IdCardRequest.Status.NEW, IdCardRequest.Status.PRINTING],
            )
            row = get_object_or_404(IdCardRequestStudent, request=batch, student_id=pk)
            student = get_object_or_404(
                Student.objects.select_for_update(), pk=pk, active=True, school_id=batch.school_id,
                id_card_sent_at__isnull=False,
            )
            if student.photo or row.details.get("has_photo"):
                raise ValidationError({"photo": "A photo already exists. Refresh the request."})
            if student.id_card_sent_at > batch.created_at or (batch.branch_id and batch.branch_id != student.branch_id):
                raise ValidationError({"photo": "Open the latest card request for this student."})
            student.photo.save("id-card.jpg", ContentFile(output.getvalue()), save=False)
            student.photo_consent_by_id = request.user.id
            student.photo_consent_at = timezone.now()
            row.student = student
            student.save(update_fields=["photo", "photo_consent_by", "photo_consent_at", "updated_at"])
            row.details = {**row.details, "has_photo": True}
            row.photo_pinned = True
            row.save(update_fields=["details", "photo_pinned"])
            snapshot_student_portrait(row)
            # The PDF was made without this photo. A request already printing keeps the version it
            # was printed from until the office asks for a new one.
            if batch.status == IdCardRequest.Status.NEW and batch.template_id:
                request_print(batch.pk)
                transaction.on_commit(lambda: enqueue_print(batch.pk))
        return Response({"has_photo": True})

    def get(self, request, pk=None):
        student = get_object_or_404(Student, pk=pk)
        if not IdCardRequestStudent.objects.filter(student=student).exists():
            raise NotFound("No ID card request for this student.")
        if not student.photo:
            raise NotFound("No photo yet.")
        try:
            handle = student.photo.open("rb")
        except (FileNotFoundError, OSError):
            raise NotFound("No photo yet.")
        content_type = mimetypes.guess_type(student.photo.name)[0] or "image/jpeg"
        response = FileResponse(handle, content_type=content_type)
        response["Cache-Control"] = "private, no-store, max-age=0"
        response["X-Content-Type-Options"] = "nosniff"
        return response
