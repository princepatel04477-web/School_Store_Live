import hashlib
import secrets
import uuid
from datetime import timedelta
from django.contrib.auth.models import AbstractUser
from django.db import models, transaction
from django.utils import timezone


class User(AbstractUser):
    class Role(models.TextChoices):
        BOSS = "BOSS", "Boss"
        ADMIN = "ADMIN", "Admin"
        ID_OFFICE = "ID_OFFICE", "ID Office"
        SCHOOL_ADMIN = "SCHOOL_ADMIN", "School Admin"
        TEACHER = "TEACHER", "Teacher"
        SCHOOL_PARTNER = "SCHOOL_PARTNER", "School Partner"
        PARENT = "PARENT", "Parent"
        RETAILER = "RETAILER", "Retailer"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    role = models.CharField(
        max_length=20,
        choices=Role.choices,
        default=Role.PARENT,
        db_index=True,
    )
    city = models.ForeignKey(
        "schools.City",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
    )
    school = models.ForeignKey(
        "schools.School",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
    )
    branch = models.ForeignKey(
        "schools.SchoolBranch",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="users",
    )
    teacher_profile_pending = models.BooleanField(default=False)
    teacher_photo = models.BinaryField(null=True, editable=False)

    @property
    def state_city_ids(self):
        """The existing city assignment anchors a state, including newly added cities."""
        from schools.models import City
        if not self.city_id:
            return ()
        if not self.city.state.strip():
            return (self.city_id,)
        return tuple(City.objects.filter(state__iexact=self.city.state).values_list("pk", flat=True))

    def manages_city(self, city_id):
        return bool(city_id and (self.city_id == city_id or city_id in self.state_city_ids))

    phone = models.CharField(max_length=20, blank=True, default="", db_index=True)
    phone_verified = models.BooleanField(
        default=False,
        help_text="True once the phone number has been confirmed by OTP. Only verified "
        "numbers are used to link a parent to children on the school roster.",
    )
    must_change_password = models.BooleanField(
        default=False,
        help_text="Set for staff accounts created by another staff member; cleared after first-login password change.",
    )
    all_schools_access = models.BooleanField(
        default=False,
        help_text="When True for a TEACHER, allows accessing all schools, branches, and classes.",
    )
    notify_order_updates = models.BooleanField(
        default=True,
        help_text="True if the user has enabled push notifications for order updates.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["role", "city"], name="idx_user_role_city"),
            models.Index(fields=["role", "school"], name="idx_user_role_school"),
            models.Index(fields=["role", "branch"], name="idx_user_role_branch"),
        ]

    def __str__(self) -> str:
        return f"{self.username} ({self.role})"


class PasswordSetupToken(models.Model):
    """Short-lived, single-use hashed token for staff onboarding and password resets."""

    class Purpose(models.TextChoices):
        INVITE = "INVITE", "Invite"
        RESET = "RESET", "Password Reset"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="password_setup_tokens",
    )
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    purpose = models.CharField(
        max_length=16,
        choices=Purpose.choices,
        default=Purpose.INVITE,
    )
    created_by = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="issued_setup_tokens",
    )
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "used_at"], name="idx_pw_setup_user_used"),
        ]

    @staticmethod
    def hash_token(raw_token: str) -> str:
        return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()

    @classmethod
    def issue_for_user(
        cls,
        user: User,
        *,
        created_by: User | None = None,
        purpose: str = Purpose.INVITE,
        ttl_hours: int = 24,
    ) -> tuple["PasswordSetupToken", str]:
        now = timezone.now()
        with transaction.atomic():
            cls.objects.filter(user=user, used_at__isnull=True).update(used_at=now)
            raw_token = secrets.token_urlsafe(32)
            token_obj = cls.objects.create(
                user=user,
                token_hash=cls.hash_token(raw_token),
                purpose=purpose,
                created_by=created_by,
                expires_at=now + timedelta(hours=ttl_hours),
            )
        return token_obj, raw_token

    @classmethod
    def redeem(cls, raw_token: str, new_password: str) -> User | None:
        if not raw_token:
            return None
        token_hash = cls.hash_token(raw_token.strip())
        now = timezone.now()
        with transaction.atomic():
            token_obj = (
                cls.objects.select_for_update()
                .select_related("user")
                .filter(token_hash=token_hash, used_at__isnull=True, expires_at__gt=now)
                .first()
            )
            if token_obj is None or not token_obj.user.is_active:
                return None
            token_obj.used_at = now
            token_obj.save(update_fields=["used_at"])
            user = token_obj.user
            user.set_password(new_password)
            user.must_change_password = False
            user.save(update_fields=["password", "must_change_password", "updated_at"])
            return user
