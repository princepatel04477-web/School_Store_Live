from io import BytesIO

from django.contrib.auth import authenticate
from django.contrib.auth.password_validation import validate_password
from django.db import IntegrityError, transaction
from PIL import Image, ImageOps
from rest_framework import permissions, serializers
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from .models import User
from .revocation import revoke_sessions
from .serializers import UserSerializer, build_tokens_for_user
from .views import LoginRateThrottle


class Credentials(serializers.Serializer):
    code = serializers.RegexField(r"^[0-9]{6}$", max_length=6)
    password = serializers.CharField(trim_whitespace=False, max_length=128, write_only=True)


class NewTeacher(Credentials):
    name = serializers.CharField(max_length=150)
    password = serializers.CharField(trim_whitespace=False, min_length=8, max_length=128, write_only=True)


class TeacherProfile(serializers.Serializer):
    full_name = serializers.CharField(max_length=150)
    email = serializers.EmailField(required=False, allow_blank=True)
    photo = serializers.ImageField(required=False)

    def validate_photo(self, file):
        if file.size > 5000000:
            raise ValidationError("Choose an image under 5 MB.")
        with Image.open(file) as image:
            if image.width * image.height > 20000000:
                raise ValidationError("Choose a smaller image.")
            image.thumbnail((480, 600))
            output = BytesIO()
            ImageOps.exif_transpose(image).convert("RGB").save(output, "JPEG", quality=85)
            return output.getvalue()


class TeacherOffice(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def school(self, user):
        if user.role == User.Role.SCHOOL_PARTNER and not user.must_change_password:
            profile = getattr(user, "partner_profile", None)
            if user.branch_id and (not user.branch.active or not profile or user.branch.school_id != profile.school_id):
                raise PermissionDenied("Your school campus is unavailable.")
            if profile and profile.school.active:
                return profile.school
        raise PermissionDenied("Sign in as a school partner and finish password setup.")

    def teachers(self, school):
        teachers = User.objects.filter(role=User.Role.TEACHER, school=school,
                                   all_schools_access=False, is_staff=False, is_superuser=False,
                                   username__regex=r"^[0-9]{6}$")
        if self.request.user.branch_id:
            teachers = teachers.filter(branch_id=self.request.user.branch_id)
        return teachers

    def get(self, request):
        school = self.school(request.user)
        return Response([{"id": t.pk, "name": t.get_full_name(), "code": t.username,
                          "pending": t.teacher_profile_pending, "active": t.is_active}
                         for t in self.teachers(school).defer("teacher_photo")])

    def post(self, request):
        school = self.school(request.user)
        form = NewTeacher(data=request.data)
        form.is_valid(raise_exception=True)
        fields = form.validated_data
        teacher = User(username=fields["code"], first_name=fields["name"], school=school,
                       city=request.user.branch.city if request.user.branch_id else school.city,
                       branch=request.user.branch, role=User.Role.TEACHER, teacher_profile_pending=True)
        validate_password_for_teacher(fields["password"], teacher)
        teacher.set_password(fields["password"])
        try:
            with transaction.atomic():
                teacher.save(force_insert=True)
        except IntegrityError:
            raise ValidationError({"code": "That code is taken. Choose another six-digit code."})
        return Response({"code": teacher.username}, status=201)

    def patch(self, request):
        school = self.school(request.user)
        field = serializers.UUIDField().run_validation(request.data.get("id"))
        teacher = self.teachers(school).filter(pk=field).first()
        if not teacher or not isinstance(request.data.get("active"), bool):
            raise ValidationError("Choose a teacher from your school and an active status.")
        teacher.is_active = request.data["active"]
        teacher.save(update_fields=["is_active", "updated_at"])
        if not teacher.is_active:
            revoke_sessions(teacher.pk)
        return Response({"active": teacher.is_active})


def validate_password_for_teacher(password, teacher):
    from django.core.exceptions import ValidationError as PasswordError
    try:
        validate_password(password, teacher)
    except PasswordError as exc:
        raise ValidationError({"password": exc.messages})


class TeacherLogin(APIView):
    authentication_classes = []
    permission_classes = [permissions.AllowAny]
    throttle_classes = [LoginRateThrottle]

    def post(self, request):
        form = Credentials(data=request.data)
        form.is_valid(raise_exception=True)
        fields = form.validated_data
        teacher = authenticate(request=request, username=fields["code"], password=fields["password"])
        if not teacher or teacher.role != User.Role.TEACHER or not teacher.is_active:
            raise ValidationError({"detail": "Check your teacher code and password."})
        if teacher.teacher_profile_pending:
            if "full_name" not in request.data:
                return Response({"pending": True, "name": teacher.get_full_name(),
                                 "school": teacher.school.name if teacher.school else ""})
            profile = TeacherProfile(data=request.data)
            profile.is_valid(raise_exception=True)
            values = profile.validated_data
            name = values["full_name"].split(maxsplit=1)
            changed = User.objects.filter(pk=teacher.pk, teacher_profile_pending=True,
                                          is_active=True, password=teacher.password).update(
                first_name=name[0], last_name=name[1] if len(name) > 1 else "",
                email=values.get("email", ""), teacher_photo=values.get("photo"),
                teacher_profile_pending=False,
            )
            if not changed:
                raise ValidationError("Sign in again to continue.")
            teacher.refresh_from_db()
        return Response({**build_tokens_for_user(teacher), "user": UserSerializer(teacher).data})
