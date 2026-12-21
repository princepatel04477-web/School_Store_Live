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

    GET  /api/id-office/schools/                schools with class, teacher and new-request counts
    GET  /api/id-office/schools/<id>/           one school with its branches
    GET  /api/id-office/classes/?school=        classes with student counts
    POST /api/id-office/classes/                {school, branch, class_name, sections: ["A", "B"]}
    DELETE /api/id-office/classes/<id>/         only when the class has no students
    GET  /api/id-office/teachers/?school=       teacher logins of a school
    POST /api/id-office/teachers/               {school, branch, first_name, last_name, phone}
    PATCH /api/id-office/teachers/<id>/         {is_active}
    POST /api/id-office/teachers/<id>/password/ new 6-digit password
    GET  /api/id-office/students/<id>/photo/    a requested child's ID card photo
"""

import csv
import mimetypes
import secrets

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

from accounts.models import User
from accounts.revocation import revoke_sessions
from accounts.serializers import UserSerializer
from common.pagination import BoundedPageNumberPagination

from .models import IdCardRequest, IdCardRequestStudent, School, SchoolBranch, SchoolClass, Student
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
            "sent_by_name",
            "note",
            "status",
            "status_label",
            "office_note",
            "student_count", "teacher_card",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields


class IdCardRequestDetailSerializer(IdCardRequestSerializer):
    students = serializers.SerializerMethodField()

    class Meta(IdCardRequestSerializer.Meta):
        fields = IdCardRequestSerializer.Meta.fields + ("students",)
        read_only_fields = fields

    def get_students(self, obj):
        user = self.context["request"].user
        office = _is_office(user)
        rows = []
        for row in obj.students.defer("teacher_portrait").select_related("student").order_by("details__class_name", "details__section", "details__name"):
            student = row.student
            photo_url = f"/api/id-card-requests/{obj.pk}/portrait/" if obj.teacher_card else None
            if student is not None and student.photo:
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


class SetRequestStatusSerializer(serializers.Serializer):
    status = serializers.ChoiceField(choices=IdCardRequest.Status.choices)
    office_note = serializers.CharField(required=False, allow_blank=True, max_length=1000)


class TeacherCardInput(serializers.Serializer):
    school = serializers.UUIDField()
    branch = serializers.UUIDField(required=False)
    name = serializers.CharField(max_length=150)
    designation = serializers.CharField(max_length=100)
    employee_id = serializers.CharField(max_length=50, required=False, allow_blank=True)
    phone = serializers.RegexField(r"^[0-9]{10}\Z")
    blood_group = serializers.ChoiceField(choices=["A+", "A-", "B+", "B-", "AB+", "AB-", "O+", "O-"], allow_blank=True, required=False)
    remark = serializers.CharField(max_length=500, required=False, allow_blank=True)
    photo = serializers.ImageField()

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
    queryset = IdCardRequest.objects.select_related("school", "branch", "city").order_by("-created_at")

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

    @action(detail=False, methods=["post"], url_path="teacher")
    @transaction.atomic
    def teacher(self, request):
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
        User.objects.select_for_update().get(pk=user.pk)
        if IdCardRequest.objects.filter(teacher_card=True, sent_by_id=user.pk, school=school,
                branch_id=branch_id, status__in=["NEW", "PRINTING"]).exists():
            raise ValidationError({"detail": "Your teacher card is already with the ID office."})
        batch = IdCardRequest.objects.create(
            request_number=_new_request_number(), school=school, branch_id=branch_id,
            city_id=school.city_id, sent_by_id=user.pk, sent_by_name=_display_name(user),
            teacher_card=True, student_count=1,
        )
        portrait = data.pop("photo")
        data.update(has_photo=True, card_number=f"T-{user.pk}")
        IdCardRequestStudent.objects.create(request=batch, teacher_portrait=portrait, details=data)
        return Response(IdCardRequestSerializer(batch).data, status=status.HTTP_201_CREATED)

    def create(self, request, *args, **kwargs):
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
                ).select_related("grade")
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
            req = IdCardRequest.objects.create(
                request_number=_new_request_number(),
                school_id=first.school_id,
                branch_id=branches.pop() if len(branches) == 1 else None,
                city_id=first.city_id,
                sent_by_id=user.id,
                sent_by_name=_display_name(user),
                note=note,
                student_count=len(students),
            )
            IdCardRequestStudent.objects.bulk_create(
                [IdCardRequestStudent(request=req, student=s, details=_card_details(s)) for s in students]
            )
            Student.objects.filter(id__in=[s.id for s in students]).update(id_card_sent_at=now)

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
            req.status = new_status
            if "office_note" in payload.validated_data:
                req.office_note = payload.validated_data["office_note"].strip()
            req.save(update_fields=["status", "office_note", "updated_at"])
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
                         "Father", "Father mobile", "Mother", "Mother mobile", "Remark", "Designation", "Employee ID"])
        for row in req.students.defer("teacher_portrait").order_by("details__class_name", "details__section", "details__name"):
            d = row.details or {}
            values = [
                d.get("name", ""), d.get("gr_number", ""), d.get("class_name", ""), d.get("section", ""),
                d.get("gender", ""), d.get("date_of_birth", ""), d.get("blood_group", ""),
                d.get("father_or_guardian_name", ""), d.get("phone", ""), d.get("address", ""),
                "Yes" if d.get("has_photo") else "No", "Teacher" if req.teacher_card else "Student",
                *(d.get(key, "") for key in ("card_number", "father_name", "father_mobile",
                  "mother_name", "mother_mobile", "remark", "designation", "employee_id")),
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
            return Response(
                {
                    "id": str(school.id),
                    "name": school.name,
                    "code": school.code,
                    "city_name": school.city.name if school.city_id else None,
                    "active": school.active,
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
        rows = [
            {
                "id": str(s.id),
                "name": s.name,
                "code": s.code,
                "city_name": s.city.name if s.city_id else None,
                "class_count": classes.get(s.id, 0),
                "teacher_count": teachers.get(s.id, 0),
                "new_request_count": new_requests.get(s.id, 0),
            }
            for s in page
        ]
        return paginator.get_paginated_response(rows)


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


def _six_digits() -> str:
    return str(secrets.randbelow(900000) + 100000)


class IdOfficeTeachersView(APIView):
    permission_classes = [IsIdOffice]

    def get(self, request):
        school_id = request.query_params.get("school")
        if not school_id:
            raise ValidationError({"school": "Choose a school."})
        # Every login that can fill this school's ID card forms, whoever made it (this office,
        # the boss panel or the admin portal): its teachers, its school admins, and teachers
        # who cover every school. Only this school's own teachers can be changed here.
        qs = (
            User.objects.select_related("city", "school", "branch")
            .filter(
                Q(school_id=school_id, role__in=[User.Role.TEACHER, User.Role.SCHOOL_ADMIN])
                | Q(role=User.Role.TEACHER, all_schools_access=True)
            )
            .order_by("-is_active", "first_name", "username")[:300]
        )
        rows = UserSerializer(qs, many=True, context={"request": request}).data
        for row, user in zip(rows, qs):
            row["office_can_change"] = (
                user.role == User.Role.TEACHER and not user.all_schools_access and str(user.school_id) == str(school_id)
            )
            row["password_kept"] = bool(user.issued_password_token)
        return Response({"results": rows})

    def post(self, request):
        school = get_object_or_404(School.objects.select_related("city"), pk=request.data.get("school"))
        branch = None
        if request.data.get("branch"):
            branch = get_object_or_404(SchoolBranch, pk=request.data["branch"], school=school)
        first_name = str(request.data.get("first_name") or "").strip()[:150]
        if not first_name:
            raise ValidationError({"first_name": "Type the teacher's name."})
        phone = "".join(ch for ch in str(request.data.get("phone") or "") if ch.isdigit())[-10:]

        username = ""
        for _ in range(25):
            candidate = _six_digits()
            if not User.objects.filter(username=candidate).exists():
                username = candidate
                break
        if not username:
            raise ValidationError({"detail": "Could not make a login. Try again."})
        password = _six_digits()
        user = User(
            username=username,
            role=User.Role.TEACHER,
            first_name=first_name,
            last_name=str(request.data.get("last_name") or "").strip()[:150],
            phone=phone,
            school=school,
            branch=branch,
            city_id=school.city_id,
        )
        user.set_password(password)
        user.set_issued_password(password)
        user.save()
        from common.audit import log_audit_event
        from common.models import AuditLog

        log_audit_event(
            action=AuditLog.Action.LOGIN_CREATED,
            target_type="User",
            target_id=user.id,
            request=request,
            details={"username": user.username, "role": user.role, "school_id": str(school.id), "by": "id_office"},
        )
        user = User.objects.select_related("city", "school", "branch").get(pk=user.pk)
        return Response(UserSerializer(user, context={"request": request}).data, status=status.HTTP_201_CREATED)

    def _teacher(self, pk):
        # School admins and every-school teachers are shown but managed from the boss panel.
        return get_object_or_404(
            User.objects.select_related("city", "school", "branch"),
            pk=pk, role=User.Role.TEACHER, all_schools_access=False, school__isnull=False,
        )

    def patch(self, request, pk=None):
        teacher = self._teacher(pk)
        if "is_active" not in request.data:
            raise ValidationError({"is_active": "Say whether the login is on or paused."})
        active = str(request.data["is_active"]).lower() in ("1", "true", "yes", "on")
        if teacher.is_active and not active:
            teacher.is_active = False
            teacher.save(update_fields=["is_active", "updated_at"])
            revoke_sessions(teacher.id)
        elif active and not teacher.is_active:
            teacher.is_active = True
            teacher.save(update_fields=["is_active", "updated_at"])
        return Response(UserSerializer(teacher, context={"request": request}).data)


class IdOfficeTeacherPasswordView(APIView):
    permission_classes = [IsIdOffice]

    def post(self, request, pk=None):
        teacher = get_object_or_404(User, pk=pk, role=User.Role.TEACHER, all_schools_access=False, school__isnull=False)
        pin = _six_digits()
        teacher.set_password(pin)
        teacher.set_issued_password(pin)
        teacher.must_change_password = False
        teacher.save(update_fields=["password", "issued_password_token", "must_change_password", "updated_at"])
        revoke_sessions(teacher.id)
        return Response({"id": str(teacher.id), "username": teacher.username, "issued_password": pin})


class IdOfficeStudentPhotoView(APIView):
    """A child's ID card photo, for the ID office only, and only once their card was requested."""

    permission_classes = [IsIdOffice]

    def post(self, request, pk=None):
        """Fill a missing photo only on the current, open submission."""
        from io import BytesIO
        from PIL import Image, ImageOps
        from django.core.files.base import ContentFile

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
            student.save(update_fields=["photo", "photo_consent_by", "photo_consent_at", "updated_at"])
            row.details = {**row.details, "has_photo": True}
            row.save(update_fields=["details"])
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
