from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import m2m_changed
from django.dispatch import receiver
from django.db.models import Q
from django.utils import timezone
from common.models import UUIDModel
from common.scoping import ScopedManager
from common.cache_utils import invalidate_school_cache


class City(UUIDModel):
    # Unique within a state only: Hamirpur and Pratapgarh are each in two states.
    name = models.CharField(max_length=120)
    code = models.CharField(max_length=20, unique=True)
    state = models.CharField(max_length=100, blank=True, default="Gujarat")
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "Cities"
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["state", "name"], name="uniq_city_state_name"),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        invalidate_school_cache()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        invalidate_school_cache()

    def __str__(self) -> str:
        return f"{self.name} ({self.code})"


class Grade(UUIDModel):
    """
    Fixed, ordered list of grades (sort_order):
    Nursery, Junior KG, Senior KG, Class 1 to Class 12.
    Always sorted by sort_order, never alphabetically.
    """
    name = models.CharField(max_length=50, unique=True)
    sort_order = models.PositiveSmallIntegerField(unique=True, db_index=True)

    class Meta:
        ordering = ["sort_order"]

    def __str__(self) -> str:
        return self.name


class Board(models.TextChoices):
    CBSE = "CBSE", "CBSE"
    ICSE = "ICSE", "ICSE"
    GSEB = "GSEB", "GSEB (Gujarat Board)"
    OTHER = "OTHER", "Other"


class School(UUIDModel):
    city = models.ForeignKey(
        City,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="schools",
    )
    name = models.CharField(max_length=200)
    code = models.CharField(max_length=40, unique=True)
    active = models.BooleanField(default=True)
    is_public_store = models.BooleanField(
        default=True,
        help_text="If False, this school is hidden from the public storefront and only visible in the Teacher/ID-Card & Admin portals.",
    )
    commission_rate = models.DecimalField(
        max_digits=5,
        decimal_places=2,
        null=True,
        blank=True,
        help_text="Optional commission percentage for the school (e.g. 10.00)",
    )
    home_delivery_enabled = models.BooleanField(
        default=True,
        help_text="Whether parents may choose home delivery at checkout.",
    )
    school_pickup_enabled = models.BooleanField(
        default=True,
        help_text="Whether parents may choose pickup at this school at checkout.",
    )
    address = models.TextField(blank=True, default="")
    contact_email = models.EmailField(blank=True, default="")
    contact_phone = models.CharField(max_length=20, blank=True, default="")
    id_card_notification_emails = models.TextField(
        blank=True,
        default="",
        db_default="",
        help_text="Comma or newline separated email addresses that receive ID card request confirmations.",
    )
    udise_code = models.CharField(
        max_length=11,
        unique=True,
        null=True,
        blank=True,
        help_text="The school's 11-digit UDISE+ code from the government register. Empty for schools added before it was asked.",
    )
    board = models.CharField(max_length=10, choices=Board.choices, blank=True, default="")
    pincode = models.CharField(max_length=6, blank=True, default="")
    logo = models.ImageField(upload_to="school-logos/%Y/%m/", blank=True, default="")
    logo_url = models.TextField(
        blank=True,
        null=True,
        help_text="Direct public URL for the school logo",
    )
    show_logo_public = models.BooleanField(
        default=False,
        help_text="Show logo on About page (the school has given written permission)",
    )
    grades = models.ManyToManyField(
        "Grade",
        blank=True,
        related_name="offering_schools",
        help_text="Classes this school has, chosen in the uniform portal. None chosen: the shop shows every class.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.CheckConstraint(
                condition=Q(home_delivery_enabled=True) | Q(school_pickup_enabled=True),
                name="school_has_fulfillment_option",
            ),
        ]
        indexes = [
            models.Index(fields=["city", "active"], name="idx_school_city_active"),
        ]

    def save(self, *args, **kwargs):
        if self.logo and not self.logo_url:
            try:
                self.logo_url = self.logo.url
            except Exception:
                pass
        was_active = None
        if self.pk and not self._state.adding:
            was_active = (
                School.objects.filter(pk=self.pk).values_list("active", flat=True).first()
            )
        super().save(*args, **kwargs)
        if was_active is not None and was_active != self.active:
            # A school's uniforms follow the school: off with it, back on with it.
            from catalog.models import sync_school_catalog

            sync_school_catalog(self.pk, self.active)
        invalidate_school_cache()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        invalidate_school_cache()

    def __str__(self) -> str:
        return f"{self.name} [{self.code}]"


class SchoolBranch(UUIDModel):
    """
    One campus of a school in a city. The school owns the uniform and the
    catalogue; a chain with one uniform (Kendriya Vidyalaya) is one school with
    a branch for every campus, so a city can hold several branches of it.

    Parents pick state, then city, then branch. `name` is the campus name
    ("Kendriya Vidyalaya Aliganj"); empty means the school's own name.
    """
    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name="branches",
    )
    city = models.ForeignKey(
        City,
        on_delete=models.PROTECT,
        related_name="school_branches",
    )
    name = models.CharField(max_length=200, blank=True, default="")
    address = models.TextField(blank=True, default="")
    pincode = models.CharField(max_length=6, blank=True, default="")
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    phone = models.CharField(max_length=20, blank=True, default="")
    website = models.URLField(max_length=300, blank=True, default="")
    photo = models.ImageField(upload_to="branch-photos/%Y/%m/", blank=True, default="")
    maps_place_id = models.CharField(
        max_length=80,
        unique=True,
        null=True,
        blank=True,
        help_text="Google Maps place id the branch was imported from. Re-imports update this row.",
    )
    udise_code = models.CharField(
        max_length=20,
        unique=True,
        null=True,
        blank=True,
        help_text="The campus's UDISE+ code from the government register (usually 11 digits). "
        "Empty for campuses not on UDISE+, such as standalone preschools.",
    )
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name_plural = "School Branches"
        ordering = ["school", "city", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "city", "name"],
                name="uniq_schoolbranch_school_city_name",
            ),
        ]
        indexes = [
            models.Index(fields=["city"], name="idx_schoolbranch_city"),
            models.Index(fields=["city", "active", "name"], name="idx_branch_city_active_name"),
        ]

    def save(self, *args, **kwargs):
        super().save(*args, **kwargs)
        invalidate_school_cache()

    def delete(self, *args, **kwargs):
        super().delete(*args, **kwargs)
        invalidate_school_cache()

    @property
    def display_name(self) -> str:
        return self.name or self.school.name

    def __str__(self) -> str:
        return f"{self.display_name} - {self.city.name}"


def student_photo_path(instance, filename):
    """Random file name: a child's name or GR number never appears in a photo path."""
    import uuid as _uuid
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "jpg").lower()
    if ext not in ("jpg", "jpeg", "png", "webp"):
        ext = "jpg"
    now = timezone.now()
    return f"student-photos/{now:%Y/%m}/{_uuid.uuid4().hex}.{ext}"


class Student(UUIDModel):
    class Gender(models.TextChoices):
        MALE = "MALE", "Male"
        FEMALE = "FEMALE", "Female"

    class ApprovalStatus(models.TextChoices):
        PENDING = "PENDING", "Pending School Admin approval"
        APPROVED = "APPROVED", "Approved"

    class Source(models.TextChoices):
        STAFF = "STAFF", "Added by school staff"
        IMPORT = "IMPORT", "Bulk import"
        PARENT_MANUAL = "PARENT_MANUAL", "Added manually by parent"

    name = models.CharField(max_length=150)
    gr_number = models.CharField(max_length=50)
    grade = models.ForeignKey(
        Grade,
        on_delete=models.PROTECT,
        related_name="students",
        null=True,
        blank=True,
    )
    class_name = models.CharField(max_length=30, db_column="class", blank=True, default="")
    section = models.CharField(max_length=20)
    gender = models.CharField(
        max_length=16,
        choices=Gender.choices,
        default=Gender.MALE,
    )
    date_of_birth = models.DateField(
        null=True,
        blank=True,
        help_text="Optional. Used as the second check when a parent claims a child.",
    )
    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name="students",
    )
    branch = models.ForeignKey(
        SchoolBranch,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="students",
    )
    # Denormalised city_id so Admin scope filter is a single WHERE on Student.city_id
    city = models.ForeignKey(
        City,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="students",
    )
    parent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="children",
    )
    roster_phone = models.CharField(
        max_length=10,
        blank=True,
        default="",
        db_index=True,
        help_text="Parent's mobile number from the school's records (10 digits). "
        "A parent who verifies this number by OTP is linked automatically.",
    )
    photo = models.ImageField(upload_to=student_photo_path, blank=True, default="")
    # Who confirmed the parent agreed to the ID card photo, and when (school staff upload).
    photo_consent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    photo_consent_at = models.DateTimeField(null=True, blank=True)
    blood_group = models.CharField(max_length=10, blank=True, default="")
    father_name = models.CharField(max_length=150, blank=True, default="")
    mother_name = models.CharField(max_length=150, blank=True, default="")
    father_mobile = models.CharField(max_length=10, blank=True, default="")
    mother_mobile = models.CharField(max_length=10, blank=True, default="")
    government_proof_last4 = models.CharField(max_length=4, blank=True, default="")
    remark = models.CharField(max_length=500, blank=True, default="")
    card_number = models.CharField(max_length=32, blank=True, default="")
    father_or_guardian_name = models.CharField(max_length=150, blank=True, default="")
    address = models.TextField(blank=True, default="")
    approval_status = models.CharField(
        max_length=16,
        choices=ApprovalStatus.choices,
        default=ApprovalStatus.APPROVED,
    )
    # Set when the teacher sends this child's ID card to the ID office; cleared when
    # anything printed on the card changes afterwards, so it is sent again.
    id_card_sent_at = models.DateTimeField(null=True, blank=True)
    source = models.CharField(
        max_length=24,
        choices=Source.choices,
        default=Source.STAFF,
    )
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        # Columns on this row only: ordering through grade__sort_order would add
        # a JOIN to every scoped Student query (Rule 3 / Prompt 3 Requirement 2).
        ordering = ["school_id", "class_name", "section", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "gr_number"],
                name="uniq_student_school_gr",
            ),
            models.UniqueConstraint(
                fields=["school", "card_number"], condition=~models.Q(card_number=""),
                name="unique_school_card_number",
            ),
        ]
        indexes = [
            models.Index(
                fields=["school", "grade", "gender"],
                name="idx_stud_sch_grd_gen",
            ),
            models.Index(
                fields=["school", "class_name", "gender"],
                name="idx_stud_sch_cls_gen",
            ),
            # Student list: WHERE school, class, section ORDER BY name, streamed
            # straight from the index with no sort node (Rule P3).
            models.Index(
                fields=["school", "class_name", "section", "name", "id"],
                name="idx_student_school_roster",
            ),
            models.Index(
                fields=["school", "grade", "section"],
                name="idx_student_school_grd_sec",
            ),
            models.Index(
                fields=["parent"],
                name="idx_student_parent",
            ),
            models.Index(
                fields=["city", "school"],
                name="idx_student_city_school",
            ),
            models.Index(
                fields=["school", "approval_status"],
                name="idx_student_school_approval",
            ),
            models.Index(
                fields=["branch"],
                name="idx_student_branch",
            ),
        ]

    @property
    def student_class(self) -> str:
        if self.grade:
            return self.grade.name
        return self.class_name

    @student_class.setter
    def student_class(self, value: str) -> None:
        self.class_name = value

    def save(self, *args, **kwargs):
        if self.branch_id:
            self.city_id = self.branch.city_id
            self.school_id = self.branch.school_id
        elif self.school_id and not self.city_id:
            self.city_id = self.school.city_id

        if self.grade and not self.class_name:
            self.class_name = self.grade.name
        elif self.class_name and not self.grade_id:
            # Match existing grade by name or normalized name if available
            from common.constants import normalize_class_name
            norm_name = normalize_class_name(self.class_name) or self.class_name
            gr = Grade.objects.filter(Q(name__iexact=self.class_name) | Q(name__iexact=norm_name)).first()
            if gr:
                self.grade = gr
                self.class_name = gr.name

        update_fields = kwargs.get("update_fields")
        parent_may_have_changed = update_fields is None or bool(
            {"parent", "parent_id"} & set(update_fields)
        )
        with transaction.atomic():
            super().save(*args, **kwargs)
            if self.pk:
                from orders.models import Order

                if parent_may_have_changed:
                    Order.objects.filter(student_id=self.pk).exclude(
                        parent_id=self.parent_id
                    ).update(parent_id=self.parent_id)
                    # A new parent sees the child's measurements; the old one no longer does.
                    StudentMeasurement.objects.filter(student_id=self.pk).exclude(
                        parent_id=self.parent_id
                    ).update(parent_id=self.parent_id)
                effective_class = self.grade.name if self.grade else self.class_name
                Order.objects.filter(student_id=self.pk).exclude(
                    student_class=effective_class
                ).update(student_class=effective_class)

    def __str__(self) -> str:
        return f"{self.name} (GR: {self.gr_number} - {self.school.code})"


class StudentMeasurement(UUIDModel):
    """
    One measurement of a child for uniform sizing (Prompt 20).

    History is kept: every measurement is a new row and the newest one is the
    child's current measurement. Rows are never edited; a parent who corrects a
    number saves a new row. Order lines copy the numbers they were sized from,
    so a later measurement never changes a past order.

    school, city and parent are copied from the student (and kept in step by
    Student.save) so each role's scope is one WHERE on an indexed column of
    this row. Deleted MEASUREMENT_RETENTION_DAYS after they were taken
    (`manage.py clear_fit_data`).
    """

    class Source(models.TextChoices):
        CAMERA = "CAMERA", "Camera"
        MANUAL = "MANUAL", "Entered by hand"
        ESTIMATE = "ESTIMATE", "Estimate"

    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name="measurements",
    )
    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name="+",
    )
    city = models.ForeignKey(
        City,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    parent = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    height_cm = models.DecimalField(max_digits=4, decimal_places=1)
    weight_kg = models.DecimalField(max_digits=4, decimal_places=1)
    shoulder_cm = models.DecimalField(max_digits=4, decimal_places=1, null=True, blank=True)
    shoulder_confidence = models.DecimalField(
        max_digits=4,
        decimal_places=3,
        null=True,
        blank=True,
        help_text="How sure the phone was of the camera shoulder width, 0 to 1.",
    )
    source = models.CharField(max_length=10, choices=Source.choices, default=Source.MANUAL)
    shoulder_edited = models.BooleanField(
        default=False,
        help_text="The parent changed the shoulder width the camera measured.",
    )
    measured_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    measured_by_role = models.CharField(max_length=20, blank=True, default="")
    measured_at = models.DateTimeField(default=timezone.now)

    objects = ScopedManager()
    SCOPE_FIELDS = {"city_field": "city_id", "school_field": "school_id", "parent_field": "parent_id"}

    class Meta:
        ordering = ["-measured_at"]
        indexes = [
            models.Index(fields=["student", "measured_at"], name="idx_measure_student_at"),
            models.Index(fields=["school", "measured_at"], name="idx_measure_school_at"),
            models.Index(fields=["parent"], name="idx_measure_parent"),
            models.Index(fields=["measured_at"], name="idx_measure_at"),
        ]

    def save(self, *args, **kwargs):
        student = self.student
        self.school_id = student.school_id
        self.city_id = student.city_id or student.school.city_id
        self.parent_id = student.parent_id
        super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.student.name}: {self.height_cm} cm, {self.weight_kg} kg ({self.measured_at:%Y-%m-%d})"


@receiver(m2m_changed, sender=School.grades.through)
def _school_grades_changed(sender, **kwargs):
    # grades.set() never calls School.save(), so the shop's cached school list
    # would keep the old classes until it expired.
    if kwargs.get("action") in {"post_add", "post_remove", "post_clear"}:
        invalidate_school_cache()


class SchoolClass(UUIDModel):
    """A class + section (e.g. 1A, 1B, 10A) managed by a teacher for their school/branch."""

    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name="school_classes",
    )
    branch = models.ForeignKey(
        SchoolBranch,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="school_classes",
    )
    class_name = models.CharField(max_length=30)
    section = models.CharField(max_length=20, blank=True, default="A")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_classes",
    )
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = ScopedManager()
    SCOPE_FIELDS = {"city_field": None, "school_field": "school_id", "branch_field": "branch_id", "parent_field": None}

    class Meta:
        ordering = ["class_name", "section"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "branch", "class_name", "section"],
                name="uniq_school_branch_class_section",
            ),
        ]

    @property
    def label(self) -> str:
        return f"{self.class_name}{self.section}".strip()

    def __str__(self) -> str:
        return f"{self.school.name} - {self.label}"


# Everything printed on an ID card. Changing one of these after the card was sent
# puts the student back to "Not sent".
ID_CARD_FIELDS = (
    "name", "gr_number", "grade_id", "class_name", "section", "gender", "date_of_birth",
    "father_name", "mother_name", "father_mobile", "mother_mobile", "card_number", "remark",
    "blood_group", "father_or_guardian_name", "address", "roster_phone",
)



def card_values(student) -> tuple:
    """The card's details, with the class compared the way it prints ("1" and "Class 1" match)."""
    values = []
    for f in ID_CARD_FIELDS:
        v = getattr(student, f)
        if f == "class_name":
            v = (v or "").strip()
            for prefix in ("Class ", "class ", "Std ", "std "):
                v = v.removeprefix(prefix)
            v = v.strip().lower()
        elif f == "grade_id":
            continue  # the class name above already says which class it is
        values.append(v)
    return tuple(values)


def template_artwork_path(instance, filename):
    import uuid as _uuid
    ext = (filename.rsplit(".", 1)[-1] if "." in filename else "png").lower()
    if ext not in ("png", "jpg", "jpeg", "pdf"):
        ext = "bin"
    return f"id-templates/{instance.school_id}/{_uuid.uuid4().hex}.{ext}"


def print_artifact_path(instance, filename):
    import uuid as _uuid
    return f"id-print-artifacts/{instance.school_id}/{_uuid.uuid4().hex}.pdf"


def portrait_snapshot_path(instance, filename):
    import uuid as _uuid
    return f"id-portrait-snapshots/{instance.request_id}/{_uuid.uuid4().hex}.jpg"


class IdCardTemplate(UUIDModel):
    """Versioned, school-specific student or teacher ID card template."""

    class CardType(models.TextChoices):
        STUDENT = "STUDENT", "Student"
        TEACHER = "TEACHER", "Teacher"

    class Orientation(models.TextChoices):
        PORTRAIT = "PORTRAIT", "Portrait"
        LANDSCAPE = "LANDSCAPE", "Landscape"

    class Status(models.TextChoices):
        DRAFT = "DRAFT", "Draft"
        ACTIVE = "ACTIVE", "Active"
        ARCHIVED = "ARCHIVED", "Archived"

    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="id_card_templates")
    card_type = models.CharField(max_length=12, choices=CardType.choices, default=CardType.STUDENT)
    name = models.CharField(max_length=120)
    version = models.PositiveIntegerField(default=1)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    is_active = models.BooleanField(default=False)
    orientation = models.CharField(max_length=12, choices=Orientation.choices, default=Orientation.PORTRAIT)
    width_mm = models.DecimalField(max_digits=6, decimal_places=2, default=53.98)
    height_mm = models.DecimalField(max_digits=6, decimal_places=2, default=85.60)
    bleed_mm = models.DecimalField(max_digits=4, decimal_places=2, default=2.00)
    safe_margin_mm = models.DecimalField(max_digits=4, decimal_places=2, default=3.00)

    front_artwork = models.FileField(upload_to=template_artwork_path, blank=True, default="")
    front_content_type = models.CharField(max_length=60, blank=True, default="")
    front_page = models.PositiveIntegerField(default=1)
    front_page_count = models.PositiveIntegerField(default=1)
    front_width_px = models.PositiveIntegerField(null=True, blank=True)
    front_height_px = models.PositiveIntegerField(null=True, blank=True)

    back_artwork = models.FileField(upload_to=template_artwork_path, blank=True, default="")
    back_content_type = models.CharField(max_length=60, blank=True, default="")
    back_page = models.PositiveIntegerField(default=1)
    back_page_count = models.PositiveIntegerField(default=1)
    back_width_px = models.PositiveIntegerField(null=True, blank=True)
    back_height_px = models.PositiveIntegerField(null=True, blank=True)

    layout = models.JSONField(default=dict)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    activated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    activated_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["school_id", "card_type", "-version"]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "card_type", "version"],
                name="uniq_id_template_school_type_ver",
            ),
            models.UniqueConstraint(
                fields=["school", "card_type"],
                condition=Q(is_active=True),
                name="uniq_active_id_template_per_school_type",
            ),
        ]
        indexes = [
            models.Index(fields=["school", "card_type", "is_active"], name="idx_idtpl_school_type_act"),
        ]

    def __str__(self) -> str:
        return f"{self.school.code} {self.card_type} v{self.version} ({self.name})"


class IdCardRequest(UUIDModel):
    """A batch of students' ID cards a teacher sends to the ID office. No payment."""

    class Status(models.TextChoices):
        NEW = "NEW", "New"
        PRINTING = "PRINTING", "Printing"
        DELIVERED = "DELIVERED", "Delivered"
        CANCELLED = "CANCELLED", "Cancelled"

    class PrintStatus(models.TextChoices):
        LEGACY = "LEGACY", "Legacy (no template pinned)"
        INTAKE = "INTAKE", "Received, getting ready"
        PENDING = "PENDING", "Pending generation"
        GENERATING = "GENERATING", "Generating PDF"
        READY = "READY", "Ready to print"
        NEEDS_TEMPLATE = "NEEDS_TEMPLATE", "Missing template"
        FAILED = "FAILED", "Generation failed"
        PURGED = "PURGED", "Print file removed (photo privacy)"

    request_number = models.CharField(max_length=20, unique=True)
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name="id_card_requests")
    branch = models.ForeignKey(
        SchoolBranch, on_delete=models.SET_NULL, null=True, blank=True, related_name="id_card_requests"
    )
    city = models.ForeignKey(City, on_delete=models.PROTECT, null=True, blank=True, related_name="+")
    template = models.ForeignKey(
        IdCardTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="requests"
    )
    sent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    sent_by_name = models.CharField(max_length=150, blank=True, default="")
    note = models.TextField(blank=True, default="")
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.NEW)
    office_note = models.TextField(blank=True, default="")
    status_changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    status_changed_at = models.DateTimeField(null=True, blank=True)
    # The db_default values below are for Supabase (supabase/store_idcards.sql), which inserts requests
    # with plain SQL. A request that says nothing about printing starts as INTAKE, and the server then
    # pins the template and photos and sends the emails (id_card_intake.py).
    teacher_card = models.BooleanField(default=False, db_default=False)
    student_count = models.PositiveIntegerField(default=0)

    print_status = models.CharField(
        max_length=20, choices=PrintStatus.choices, default=PrintStatus.LEGACY, db_default=PrintStatus.INTAKE
    )
    print_error = models.TextField(blank=True, default="", db_default="")
    print_artifact = models.FileField(upload_to=print_artifact_path, blank=True, default="", db_default="")
    print_page_count = models.PositiveIntegerField(default=0, db_default=0)
    print_generated_at = models.DateTimeField(null=True, blank=True)
    print_version = models.PositiveIntegerField(default=0, db_default=0)
    print_metadata = models.JSONField(default=dict, db_default=models.Value({}, models.JSONField()), blank=True)
    # Claim held by the one worker that is generating; a result without it is dropped.
    print_token = models.CharField(max_length=32, blank=True, default="", db_default="")
    print_started_at = models.DateTimeField(null=True, blank=True)
    print_attempts = models.PositiveIntegerField(default=0, db_default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["school", "created_at"], name="idx_idreq_school_at"),
            models.Index(fields=["branch", "created_at"], name="idx_idreq_branch_at"),
            models.Index(fields=["status", "created_at"], name="idx_idreq_status_at"),
            models.Index(fields=["print_status", "created_at"], name="idx_idreq_print_at"),
        ]

    def __str__(self) -> str:
        return f"{self.request_number} ({self.school.name}, {self.student_count} cards)"


class IdCardRequestStudent(UUIDModel):
    """One child or teacher in a request, with a copy of the card details as they were when sent."""

    request = models.ForeignKey(IdCardRequest, on_delete=models.CASCADE, related_name="students")
    student = models.ForeignKey(
        Student, on_delete=models.SET_NULL, null=True, blank=True, related_name="id_card_request_rows"
    )
    # A teacher submission belongs to this request only, never to the student roster.
    teacher_portrait = models.BinaryField(null=True, editable=False)
    # Immutable private snapshot of the student portrait captured at submission time.
    portrait_snapshot = models.FileField(upload_to=portrait_snapshot_path, blank=True, default="", db_default="")
    # True when the photo was fixed at submission: the student's current photo is then never
    # used as a stand-in, even if there is no snapshot. Older requests keep following it.
    photo_pinned = models.BooleanField(default=False, db_default=False)
    details = models.JSONField(default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["request", "student"], name="uniq_idreq_student"),
        ]
        indexes = [models.Index(fields=["student"], name="idx_idreq_row_student")]


class IdCardPrintArtifact(UUIDModel):
    """One generated PDF of a request. Regenerating adds a version and never replaces one."""

    request = models.ForeignKey(IdCardRequest, on_delete=models.CASCADE, related_name="print_versions")
    version = models.PositiveIntegerField()
    file = models.FileField(upload_to=print_artifact_path, blank=True, default="")
    template = models.ForeignKey(IdCardTemplate, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    page_count = models.PositiveIntegerField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    printed_at = models.DateTimeField(null=True, blank=True)
    # The file is deleted for photo privacy or retention; the row stays as the audit record.
    purged_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-version"]
        constraints = [
            models.UniqueConstraint(fields=["request", "version"], name="uniq_idreq_print_version"),
        ]


class IdCardRequestStatusEvent(UUIDModel):
    """Audit trail of every status change on an ID card request."""

    request = models.ForeignKey(IdCardRequest, on_delete=models.CASCADE, related_name="status_events")
    from_status = models.CharField(max_length=12, blank=True, default="")
    to_status = models.CharField(max_length=12)
    note = models.TextField(blank=True, default="")
    changed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+"
    )
    changed_by_name = models.CharField(max_length=150, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["request", "created_at"], name="idx_idreq_evt_req_at")]


class IdCardNotificationEvent(UUIDModel):
    """Persistent outbox record for ID card request confirmation emails."""

    class Status(models.TextChoices):
        QUEUED = "QUEUED", "Queued"
        SENDING = "SENDING", "Sending"
        SENT = "SENT", "Sent"
        FAILED = "FAILED", "Failed"
        AMBIGUOUS = "AMBIGUOUS", "Delivery uncertain (check SMTP)"
        SKIPPED = "SKIPPED", "Skipped"

    class RecipientRole(models.TextChoices):
        SCHOOL = "SCHOOL", "School"
        TEACHER = "TEACHER", "Submitting teacher"
        OFFICE = "OFFICE", "ID Office"

    request = models.ForeignKey(IdCardRequest, on_delete=models.CASCADE, related_name="notifications")
    event_key = models.CharField(max_length=340, unique=True)
    recipient_email = models.EmailField()
    recipient_role = models.CharField(max_length=12, choices=RecipientRole.choices, default=RecipientRole.SCHOOL)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.QUEUED)
    attempts = models.PositiveIntegerField(default=0)
    max_attempts = models.PositiveIntegerField(default=3)
    last_error = models.TextField(blank=True, default="")
    sent_at = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["status", "next_retry_at"], name="idx_idnotif_status_retry"),
            models.Index(fields=["request", "status"], name="idx_idnotif_req_status"),
        ]

    def __str__(self) -> str:
        return f"{self.request.request_number} -> {self.recipient_email} [{self.status}]"
