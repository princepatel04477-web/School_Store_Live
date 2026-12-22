import uuid
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from common.permissions import can_view_commissions
from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from common.constants import normalize_class_name
from common.exceptions import Conflict
from common.models import ImportJob

from .models import City, Grade, School, SchoolBranch, SchoolClass, Student, StudentMeasurement, card_values


class CitySerializer(serializers.ModelSerializer):
    class Meta:
        model = City
        fields = ("id", "name", "code", "state", "active", "created_at")
        read_only_fields = ("id", "created_at")


class SchoolBranchSerializer(serializers.ModelSerializer):
    city_name = serializers.CharField(source="city.name", read_only=True)
    city_state = serializers.CharField(source="city.state", read_only=True)
    school_name = serializers.CharField(source="school.name", read_only=True)
    display_name = serializers.CharField(read_only=True)

    class Meta:
        model = SchoolBranch
        fields = (
            "id",
            "school",
            "school_name",
            "city",
            "city_name",
            "city_state",
            "name",
            "display_name",
            "address",
            "pincode",
            "phone",
            "active",
        )
        read_only_fields = ("id", "city_name", "city_state", "school_name", "display_name")


class SchoolSerializer(serializers.ModelSerializer):
    def get_fields(self):
        fields = super().get_fields()
        if not can_view_commissions(getattr(self.context.get("request"), "user", None)):
            fields.pop("commission_rate", None)
        return fields

    city_name = serializers.CharField(source="city.name", read_only=True)
    # Classes this school has, by name ("Nursery", "Class 1", ...). Empty: every class.
    grades = serializers.SlugRelatedField(
        slug_field="name",
        many=True,
        required=False,
        queryset=Grade.objects.all(),
    )

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # Always in school order (Nursery first), whatever order they were saved in.
        order = {g.name: g.sort_order for g in instance.grades.all()}
        data["grades"] = sorted(data["grades"], key=lambda name: order.get(name, 0))
        return data

    class Meta:
        model = School
        fields = (
            "id",
            "city",
            "city_name",
            "name",
            "code",
            "active",
            "is_public_store",
            "commission_rate",
            "home_delivery_enabled",
            "school_pickup_enabled",
            "address",
            "contact_email",
            "contact_phone",
            "logo_url",
            "show_logo_public",
            "grades",
            "created_at",
        )
        read_only_fields = ("id", "city_name", "created_at")

    def validate(self, attrs):
        user = self.context["request"].user
        delivery_enabled = attrs.get(
            "home_delivery_enabled",
            getattr(self.instance, "home_delivery_enabled", True),
        )
        pickup_enabled = attrs.get(
            "school_pickup_enabled",
            getattr(self.instance, "school_pickup_enabled", True),
        )
        if not (delivery_enabled or pickup_enabled):
            raise ValidationError(
                "A school must offer home delivery, school pickup, or both."
            )
        city = attrs.get("city") or getattr(self.instance, "city", None)
        if user.role == "ADMIN":
            if city and not user.manages_city(city.id):
                raise PermissionDenied(
                    "Admins can only manage schools in their own state."
                )
            if not city and user.city_id:
                attrs["city"] = user.city
        return attrs


class StudentSerializer(serializers.ModelSerializer):
    """School roster and staff-only ID card fields."""

    father_mobile = serializers.RegexField(r"^[0-9]{10}\Z", required=False, allow_blank=True)
    mother_mobile = serializers.RegexField(r"^[0-9]{10}\Z", required=False, allow_blank=True)
    government_proof_last4 = serializers.RegexField(r"^[0-9]{4}\Z", required=False, allow_blank=True)
    card_number = serializers.RegexField(r"^[a-zA-Z0-9][a-zA-Z0-9/-]{0,31}\Z", required=False, allow_blank=True)

    def get_fields(self):
        fields = super().get_fields()
        user = getattr(self.context.get("request"), "user", None)
        in_list = isinstance(self.parent, serializers.ListSerializer)
        if in_list or getattr(self.context.get("view"), "action", None) == "list":
            fields.pop("government_proof_last4", None)
        if getattr(user, "role", None) not in ("TEACHER", "SCHOOL_ADMIN", "BOSS", "ADMIN"):
            for key in ("government_proof_last4", "remark", "father_mobile", "mother_mobile", "father_name", "mother_name"):
                fields.pop(key, None)
        return fields

    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)
    branch_name = serializers.CharField(source="branch.display_name", read_only=True, default=None)
    parent_name = serializers.CharField(source="parent.get_full_name", read_only=True)
    parent_phone = serializers.CharField(source="parent.phone", read_only=True)
    grade_name = serializers.CharField(source="grade.name", read_only=True)
    city_name = serializers.CharField(source="city.name", read_only=True, default=None)
    photo_url = serializers.SerializerMethodField()
    id_card_status = serializers.SerializerMethodField()
    # Optional: school staff get it filled from their JWT scope, Admins must pass
    # a school inside their state.
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.all(), required=False, allow_null=True
    )

    class Meta:
        model = Student
        fields = (
            "id",
            "name",
            "gr_number",
            "grade",
            "grade_name",
            "class_name",
            "section",
            "gender",
            "date_of_birth",
            "school",
            "school_name",
            "school_code",
            "branch",
            "branch_name",
            "city",
            "city_name",
            "parent",
            "parent_name",
            "parent_phone",
            "roster_phone",
            "photo_url",
            "photo_consent_at",
            "blood_group",
            "father_name", "mother_name", "father_mobile", "mother_mobile",
            "government_proof_last4", "remark", "card_number",
            "father_or_guardian_name",
            "address",
            "approval_status",
            "source",
            "active",
            "id_card_sent_at",
            "id_card_status",
            "created_at",
        )
        read_only_fields = (
            "id",
            "grade_name",
            "school_name",
            "school_code",
            "branch_name",
            "city",
            "parent",
            "parent_name",
            "parent_phone",
            "photo_url",
            "photo_consent_at",
            "approval_status",
            "source",
            "id_card_sent_at",
            "id_card_status",
            "created_at",
        )
        # The auto-generated UniqueTogetherValidator for (school, gr_number)
        # would demand `school` even when the JWT scope supplies it, so
        # uniqueness is checked explicitly below with one indexed lookup.
        validators = []

    def get_id_card_status(self, obj):
        """SENT once the teacher sent the card to the ID office, NOT_SENT until then."""
        return "SENT" if getattr(obj, "id_card_sent_at", None) else "NOT_SENT"

    def get_photo_url(self, obj):
        # Private: served only through the scoped API (StudentViewSet.photo), never /media/.
        if not getattr(obj, "photo", None):
            return None
        stamp = int(obj.updated_at.timestamp()) if getattr(obj, "updated_at", None) else 0
        return f"/api/students/{obj.pk}/photo/?v={stamp}"

    def validate(self, attrs):
        """
        Requirement 2: Teachers and School Admins add a student by form
        (name, GR number, class, section, gender). Staff can only create
        students for their own school; Admins only for schools inside their
        city. Parents never create through this endpoint (they use the
        claim / manual-add endpoints).
        """
        request = self.context["request"]
        user = request.user
        school = attrs.get("school") or getattr(self.instance, "school", None)

        if user.role in ("SCHOOL_ADMIN", "TEACHER"):
            if user.role == "TEACHER" and getattr(user, "all_schools_access", False):
                if not school:
                    if user.school_id:
                        attrs["school_id"] = user.school_id
                    else:
                        raise ValidationError({"school": "School is required."})
            else:
                if school and school.id != user.school_id:
                    raise PermissionDenied(
                        "You can only manage students within your own school."
                    )
                if not school:
                    attrs["school_id"] = user.school_id
                if user.role == "TEACHER" and getattr(user, "branch_id", None):
                    branch = attrs.get("branch") or getattr(self.instance, "branch", None)
                    if branch and branch.id != user.branch_id:
                        raise PermissionDenied(
                            "You can only manage students within your assigned branch."
                        )
                    attrs["branch_id"] = user.branch_id
        elif user.role in ("ADMIN", "BOSS") or getattr(user, "is_superuser", False):
            if not school:
                raise ValidationError({"school": "School is required."})
            if user.role == "ADMIN" and not user.manages_city(school.city_id):
                raise PermissionDenied(
                    "Admins can only manage students in schools within their state."
                )
        else:
            raise PermissionDenied(
                "Only school staff can add students. Parents use the claim endpoint."
            )

        if school:
            attrs["city_id"] = school.city_id

        # One indexed lookup on uniq_student_school_gr (no scan, no N+1).
        gr_number = attrs.get("gr_number") or getattr(self.instance, "gr_number", None)
        school_id = attrs.get("school_id") or getattr(school, "id", None)
        if "card_number" in attrs:
            attrs["card_number"] = attrs["card_number"].upper()
        number = attrs.get("card_number", getattr(self.instance, "card_number", ""))
        if number and school_id and Student.objects.filter(
            school_id=school_id, card_number=number
        ).exclude(pk=getattr(self.instance, "pk", None)).exists():
            raise ValidationError({"card_number": "This ID is already used at this school."})
        if gr_number and school_id:
            duplicates = Student.objects.filter(
                school_id=school_id, gr_number=gr_number
            )
            if self.instance is not None:
                duplicates = duplicates.exclude(pk=self.instance.pk)
            if duplicates.exists():
                raise ValidationError(
                    {
                        "gr_number": (
                            "A student with this GR number already exists in this school."
                        )
                    }
                )
        return attrs

    def create(self, validated_data):
        validated_data["source"] = Student.Source.STAFF
        validated_data["approval_status"] = Student.ApprovalStatus.APPROVED
        return super().create(validated_data)

    def update(self, instance, validated_data):
        # A card already sent goes back to "Not sent" when anything printed on it changes.
        # Compared after saving: Student.save() normalises the class ("1" -> "Class 1").
        before = card_values(instance)
        instance = super().update(instance, validated_data)
        if instance.id_card_sent_at and card_values(instance) != before:
            Student.objects.filter(pk=instance.pk).update(id_card_sent_at=None)
            instance.id_card_sent_at = None
        return instance


class SchoolClassSerializer(serializers.ModelSerializer):
    school_name = serializers.CharField(source="school.name", read_only=True)
    branch_name = serializers.CharField(source="branch.display_name", read_only=True, default=None)
    label = serializers.CharField(read_only=True)
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.all(), required=False, allow_null=True
    )

    class Meta:
        model = SchoolClass
        fields = (
            "id",
            "school",
            "school_name",
            "branch",
            "branch_name",
            "class_name",
            "section",
            "label",
            "active",
            "created_at",
        )
        read_only_fields = ("id", "school_name", "branch_name", "label", "created_at")
        validators = []

    def validate(self, attrs):
        user = self.context["request"].user
        school = attrs.get("school") or getattr(self.instance, "school", None)
        branch = attrs.get("branch") or getattr(self.instance, "branch", None)
        if user.role in ("SCHOOL_ADMIN", "TEACHER"):
            if user.role == "TEACHER" and getattr(user, "all_schools_access", False):
                if not school:
                    if user.school_id:
                        attrs["school_id"] = user.school_id
                    else:
                        raise ValidationError({"school": "School is required."})
            else:
                if school and school.id != user.school_id:
                    raise PermissionDenied("You can only add classes for your own school.")
                if not school:
                    attrs["school_id"] = user.school_id
                if user.role == "TEACHER" and getattr(user, "branch_id", None):
                    if branch and branch.id != user.branch_id:
                        raise PermissionDenied("You can only add classes for your assigned branch.")
                    attrs["branch_id"] = user.branch_id
        elif not school:
            raise ValidationError({"school": "School is required."})

        cls_name = (attrs.get("class_name") or getattr(self.instance, "class_name", "")).strip()
        sec = (attrs.get("section") if "section" in attrs else getattr(self.instance, "section", "A")).strip().upper()
        if not cls_name:
            raise ValidationError({"class_name": "Class is required."})
        attrs["class_name"] = cls_name
        attrs["section"] = sec

        school_id = attrs.get("school_id") or getattr(school, "id", None)
        branch_id = attrs.get("branch_id") or getattr(branch, "id", None)
        qs = SchoolClass.objects.filter(
            school_id=school_id, branch_id=branch_id, class_name=cls_name, section=sec, active=True
        )
        if self.instance is not None:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise ValidationError({"section": f"Class {cls_name}{sec} already exists."})
        return attrs

    def create(self, validated_data):
        validated_data["created_by"] = self.context["request"].user
        return super().create(validated_data)


class StudentImportJobSerializer(serializers.ModelSerializer):
    """Job status + capped preview returned to the polling frontend (Rule P2)."""

    school_code = serializers.CharField(source="school.code", read_only=True, default=None)
    uploaded_by_name = serializers.CharField(
        source="uploaded_by.username", read_only=True, default=None
    )
    progress = serializers.SerializerMethodField()

    class Meta:
        model = ImportJob
        fields = (
            "id",
            "job_type",
            "status",
            "school",
            "school_code",
            "uploaded_by_name",
            "original_filename",
            "total_rows",
            "valid_count",
            "duplicate_count",
            "error_count",
            "preview",
            "result",
            "error_message",
            "progress",
            "created_at",
            "completed_at",
        )
        read_only_fields = fields

    def get_progress(self, obj):
        return {
            "PENDING": 0,
            "VALIDATING": 25,
            "PREVIEW_READY": 60,
            "IMPORTING": 80,
            "COMPLETED": 100,
            "FAILED": 100,
            "CANCELLED": 100,
        }.get(obj.status, 0)


class StudentImportUploadSerializer(serializers.Serializer):
    """
    Upload validation for the bulk import (requirement 3):
    .xlsx / .csv only, capped at 5 MB (row cap is enforced by the validation job).
    """

    file = serializers.FileField()
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.select_related("city").all(),
        required=False,
        allow_null=True,
    )

    def validate_file(self, value):
        from django.conf import settings

        max_bytes = int(getattr(settings, "STUDENT_IMPORT_MAX_BYTES", 5 * 1024 * 1024))
        name = (value.name or "").lower()
        if not name.endswith((".xlsx", ".csv")):
            raise ValidationError("Upload an .xlsx or .csv file.")
        if value.size > max_bytes:
            raise ValidationError(
                f"File is too large ({value.size / 1024 / 1024:.1f} MB). "
                f"Maximum allowed is {max_bytes / 1024 / 1024:.0f} MB."
            )
        return value


class StudentClaimSerializer(serializers.Serializer):
    """
    Requirement 4: a parent claims a child by choosing the school, entering the
    GR number, plus ONE more check - date of birth or class + section.
    The lookup is a single indexed query on unique (school, GR number).
    """

    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.select_related("city").all()
    )
    gr_number = serializers.CharField(max_length=50)
    date_of_birth = serializers.DateField(required=False, allow_null=True)
    class_name = serializers.CharField(max_length=30, required=False, allow_blank=True)
    section = serializers.CharField(max_length=20, required=False, allow_blank=True)

    def validate(self, attrs):
        if not attrs.get("date_of_birth") and not (
            attrs.get("class_name") and attrs.get("section")
        ):
            raise ValidationError(
                "Provide either the date of birth or the class and section to verify."
            )
        return attrs

    def save(self, **kwargs):
        user = self.context["request"].user
        school = self.validated_data["school"]
        gr_number = self.validated_data["gr_number"].strip()

        # ONE indexed lookup on the unique (school, GR number) index.
        student = (
            Student.objects.select_related("school", "grade")
            .filter(school_id=school.id, gr_number=gr_number, active=True)
            .first()
        )
        # Generic message: never reveal whether a GR number exists.
        not_found = ValidationError(
            {"detail": "We could not match your child with those details."}
        )
        if student is None:
            raise not_found

        dob = self.validated_data.get("date_of_birth")
        if dob and student.date_of_birth:
            if student.date_of_birth != dob:
                raise not_found
        elif dob and not student.date_of_birth:
            raise ValidationError(
                {
                    "date_of_birth": (
                        "This student has no date of birth on record. "
                        "Verify with class and section instead."
                    )
                }
            )
        else:
            class_name = (self.validated_data.get("class_name") or "").strip()
            section = (self.validated_data.get("section") or "").strip()
            # Stored classes are canonical ("Class 5"); parents may type "5" or "V"
            from common.constants import normalize_class_name

            stored = (student.grade.name if student.grade_id else student.class_name).strip()
            given = normalize_class_name(class_name) or class_name
            if (
                (normalize_class_name(stored) or stored).lower() != given.lower()
                or student.section.strip().lower() != section.lower()
            ):
                raise not_found

        # Requirement 5: one parent per child unless the School Admin overrides.
        if student.parent_id and student.parent_id != user.id:
            raise Conflict(
                "This student is already linked to another parent. "
                "Please contact the school admin to update the link."
            )

        with transaction.atomic():
            student.parent_id = user.id
            if not student.city_id:
                student.city_id = student.school.city_id
            student.save(update_fields=["parent", "city", "updated_at"])
        return student


class StudentManualAddSerializer(serializers.Serializer):
    """
    Requirement 4: if the school has no roster entry yet, the parent adds the
    child manually and the record stays PENDING until the School Admin approves.
    """

    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.select_related("city").all()
    )
    name = serializers.CharField(max_length=150)
    gr_number = serializers.CharField(max_length=50)
    class_name = serializers.CharField(max_length=30)
    section = serializers.CharField(max_length=20)
    gender = serializers.CharField(max_length=16)
    date_of_birth = serializers.DateField(required=False, allow_null=True)

    def validate(self, attrs):
        school = attrs["school"]
        gr_number = attrs["gr_number"].strip()
        attrs["gr_number"] = gr_number

        # One indexed lookup - if the roster already has this GR the parent must claim it.
        if Student.objects.filter(school_id=school.id, gr_number=gr_number).exists():
            raise ValidationError(
                {
                    "gr_number": (
                        "This GR number already exists in the school roster. "
                        "Use 'claim child' to link it to your account."
                    )
                }
            )
        return attrs

    def create(self, validated_data):
        user = self.context["request"].user
        school = validated_data["school"]
        return Student.objects.create(
            name=validated_data["name"],
            gr_number=validated_data["gr_number"],
            class_name=validated_data["class_name"],
            section=validated_data["section"],
            gender=validated_data["gender"],
            date_of_birth=validated_data.get("date_of_birth"),
            school=school,
            city_id=school.city_id,
            parent=user,
            approval_status=Student.ApprovalStatus.PENDING,
            source=Student.Source.PARENT_MANUAL,
        )


QUICK_ADD_MAX_CHILDREN = 10


class StudentQuickAddSerializer(serializers.Serializer):
    """
    Checkout "Skip": the parent does not pick a child from the school's list and
    only types the name. School, class and gender come from what was chosen in
    the shop, so the order is priced exactly as the bag was filled. The child is
    saved PENDING (like a manual add) without a GR number; the School Admin can
    approve it and fill the GR later. Typing the same name again for the same
    school and class reuses that child instead of adding a copy.
    """

    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.select_related("city").all()
    )
    name = serializers.CharField(max_length=150)
    # The shop sends its own class id, which is not always a Grade uuid: use it only when it is one.
    grade = serializers.CharField(max_length=64, required=False, allow_blank=True, allow_null=True)
    class_name = serializers.CharField(max_length=30, required=False, allow_blank=True)
    gender = serializers.ChoiceField(choices=["boy", "girl", "MALE", "FEMALE"])
    branch = serializers.PrimaryKeyRelatedField(
        queryset=SchoolBranch.objects.all(), required=False, allow_null=True
    )

    def validate(self, attrs):
        name = " ".join(attrs["name"].split())
        if len(name) < 2:
            raise ValidationError({"name": ["Please type your child's name."]})
        attrs["name"] = name
        attrs["gender"] = (
            Student.Gender.FEMALE if attrs["gender"] in ("girl", "FEMALE") else Student.Gender.MALE
        )
        grade = None
        raw_grade = (attrs.get("grade") or "").strip()
        if raw_grade:
            try:
                grade = Grade.objects.filter(id=uuid.UUID(raw_grade)).first()
            except ValueError:
                grade = None
        attrs["grade"] = grade
        class_name = (attrs.get("class_name") or "").strip()
        if grade is None and not class_name:
            raise ValidationError({"class_name": ["Choose the class in the shop first."]})
        if not class_name and grade is not None:
            class_name = grade.name
        attrs["class_name"] = normalize_class_name(class_name) or class_name
        branch = attrs.get("branch")
        if branch is not None and branch.school_id != attrs["school"].id:
            attrs["branch"] = None
        return attrs

    def create(self, validated_data):
        user = self.context["request"].user
        school = validated_data["school"]
        grade = validated_data.get("grade")
        mine = Student.objects.filter(parent_id=user.id, school_id=school.id)
        existing = (
            mine.filter(name__iexact=validated_data["name"], class_name=validated_data["class_name"])
            .order_by("created_at")
            .first()
        )
        if existing is not None:
            return existing
        if Student.objects.filter(parent_id=user.id).count() >= QUICK_ADD_MAX_CHILDREN:
            raise ValidationError(
                {"name": ["Too many children on this account. Please contact the store."]}
            )
        branch = validated_data.get("branch")
        for _ in range(5):
            gr_number = "NO-GR-" + uuid.uuid4().hex[:8].upper()
            if not Student.objects.filter(school_id=school.id, gr_number=gr_number).exists():
                break
        return Student.objects.create(
            name=validated_data["name"],
            gr_number=gr_number,
            grade=grade,
            class_name=validated_data["class_name"],
            section="",
            gender=validated_data["gender"],
            school=school,
            branch=branch,
            city_id=(branch.city_id if branch is not None and getattr(branch, "city_id", None) else school.city_id),
            parent=user,
            approval_status=Student.ApprovalStatus.PENDING,
            source=Student.Source.PARENT_MANUAL,
        )


class StudentApproveSerializer(serializers.Serializer):
    """School Admin approval of a parent-added (pending) student."""

    parent = serializers.UUIDField(required=False, allow_null=True)
    name = serializers.CharField(max_length=150, required=False, allow_blank=True)
    gr_number = serializers.CharField(max_length=50, required=False, allow_blank=True)
    class_name = serializers.CharField(max_length=30, required=False, allow_blank=True)
    section = serializers.CharField(max_length=20, required=False, allow_blank=True)
    gender = serializers.CharField(max_length=16, required=False, allow_blank=True)
    date_of_birth = serializers.DateField(required=False, allow_null=True)


class StudentAssignParentSerializer(serializers.Serializer):
    """
    Requirement 5 override: the School Admin may re-link a child to a
    different parent account (or unlink with `null`).
    """

    parent = serializers.UUIDField(required=False, allow_null=True, default=None)


__all__ = [
    "CitySerializer",
    "SchoolSerializer",
    "StudentSerializer",
    "StudentImportJobSerializer",
    "StudentImportUploadSerializer",
    "StudentClaimSerializer",
    "StudentManualAddSerializer",
    "StudentApproveSerializer",
    "StudentAssignParentSerializer",
]


class StudentMeasurementSerializer(serializers.ModelSerializer):
    """
    A child's height, weight and shoulder width (Prompt 20). Height and weight
    use the same limits as the size check (shared/fit_limits.json). A shoulder
    width from the camera carries the phone's confidence; one typed by hand
    has none.
    """

    class Meta:
        model = StudentMeasurement
        fields = (
            "id",
            "student",
            "height_cm",
            "weight_kg",
            "shoulder_cm",
            "shoulder_confidence",
            "source",
            "shoulder_edited",
            "measured_by_role",
            "measured_at",
        )
        read_only_fields = ("id", "student", "measured_by_role", "measured_at")
        extra_kwargs = {
            "height_cm": {"coerce_to_string": False},
            "weight_kg": {"coerce_to_string": False},
            "shoulder_cm": {"coerce_to_string": False},
            "shoulder_confidence": {"coerce_to_string": False},
        }

    def to_internal_value(self, data):
        # Range checks below give the parent one clear code per field instead
        # of DecimalField's digit-count messages.
        from catalog.sizing import SHOULDER_MAX, SHOULDER_MIN, validate_fit

        errors = {}
        check = validate_fit(data.get("height_cm"), data.get("weight_kg"))
        errors.update({key: [code] for key, code in check.errors.items()})

        source = data.get("source") or StudentMeasurement.Source.MANUAL
        if source not in StudentMeasurement.Source.values:
            errors["source"] = ["INVALID"]
        shoulder = data.get("shoulder_cm")
        confidence = data.get("shoulder_confidence")
        shoulder_value = confidence_value = None
        if shoulder not in (None, ""):
            shoulder_value = _decimal_or_none(shoulder)
            if shoulder_value is None:
                errors["shoulder_cm"] = ["NOT_A_NUMBER"]
            elif not SHOULDER_MIN <= shoulder_value <= SHOULDER_MAX:
                errors["shoulder_cm"] = ["OUT_OF_RANGE"]
        if confidence not in (None, ""):
            confidence_value = _decimal_or_none(confidence)
            if confidence_value is None or not 0 <= confidence_value <= 1:
                errors["shoulder_confidence"] = ["OUT_OF_RANGE"]
        if source == StudentMeasurement.Source.CAMERA and shoulder_value is None and "shoulder_cm" not in errors:
            errors["shoulder_cm"] = ["REQUIRED"]
        shoulder_edited = data.get("shoulder_edited") in (True, "true", "True", "1", 1)
        if shoulder_edited and source != StudentMeasurement.Source.CAMERA:
            # Only a camera reading can be "edited"; a typed number is the parent's own.
            shoulder_edited = False
        if errors:
            raise ValidationError(errors)

        q1 = Decimal("0.1")
        return {
            "height_cm": check.height_cm,
            "weight_kg": check.weight_kg,
            "shoulder_cm": shoulder_value.quantize(q1, rounding=ROUND_HALF_UP) if shoulder_value is not None else None,
            "shoulder_confidence": (
                confidence_value.quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
                if confidence_value is not None and shoulder_value is not None
                else None
            ),
            "source": source,
            "shoulder_edited": shoulder_edited,
        }


def _decimal_or_none(value):
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None
