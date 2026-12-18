import re
import secrets
import string
from datetime import timedelta
from django.conf import settings
from django.db import models, transaction
from django.db.models import Q
from django.utils import timezone
from common.models import UUIDModel


def generate_temporary_password(length: int = 12) -> str:
    """Generate a strong, readable temporary password without ambiguous characters."""
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    special = "@#$%&*!"
    all_chars = upper + lower + digits + special
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(special),
        *(secrets.choice(all_chars) for _ in range(max(length - 4, 8))),
    ]
    secrets.SystemRandom().shuffle(chars)
    return "".join(chars)


class SchoolPartnerProfile(UUIDModel):
    """
    Authorized read-only portal profile for a School Partner (principal, trustee,
    administrator, or accountant). Linked 1:1 to a User with role=SCHOOL_PARTNER.
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="partner_profile",
    )
    school = models.ForeignKey(
        "schools.School",
        on_delete=models.PROTECT,
        related_name="partner_accounts",
    )
    contact_person = models.CharField(max_length=150)
    designation = models.CharField(max_length=120, blank=True, default="")
    mobile = models.CharField(max_length=20, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    temp_password_expires_at = models.DateTimeField(null=True, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_partner_profiles",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["school", "user"], name="idx_partner_school_user"),
        ]

    @classmethod
    def generate_login_id(cls, school) -> str:
        from accounts.models import User

        raw_code = re.sub(r"[^A-Z0-9]", "", (school.code or "SCH").upper())[:8] or "SCH"
        prefix = f"SCH-{raw_code}-"
        existing = set(
            User.objects.filter(username__startswith=prefix).values_list("username", flat=True)
        )
        seq = 1
        while True:
            candidate = f"{prefix}{seq:03d}"
            if candidate not in existing:
                return candidate
            seq += 1

    def is_temp_password_expired(self) -> bool:
        if not self.user.must_change_password:
            return False
        if self.temp_password_expires_at is None:
            return False
        return self.temp_password_expires_at <= timezone.now()

    def __str__(self) -> str:
        return f"{self.user.username} -> {self.school.code}"


class SchoolCommissionRule(UUIDModel):
    """
    Effective-dated commission configuration for a school.
    Changing a school's rate creates or updates rules with effective dates without
    silently altering historical SchoolCommissionLedger entries.
    """

    class Method(models.TextChoices):
        PERCENTAGE = "PERCENTAGE", "Percentage of Net Eligible Sales"
        FIXED_PER_UNIT = "FIXED_PER_UNIT", "Fixed Amount Per Unit"
        PRODUCT_SPECIFIC = "PRODUCT_SPECIFIC", "Product / Category Specific"
        DEFAULT_WITH_OVERRIDES = "DEFAULT_WITH_OVERRIDES", "School Default with Overrides"

    school = models.ForeignKey(
        "schools.School",
        on_delete=models.CASCADE,
        related_name="commission_rules",
    )
    method = models.CharField(max_length=32, choices=Method.choices)
    default_rate_percent = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    fixed_amount_paise = models.BigIntegerField(default=0)
    effective_from = models.DateField(db_index=True)
    effective_to = models.DateField(null=True, blank=True, db_index=True)
    active = models.BooleanField(default=True, db_index=True)
    notes = models.TextField(blank=True, default="")
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_commission_rules",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-effective_from", "-created_at"]
        indexes = [
            models.Index(fields=["school", "active", "effective_from"], name="idx_comm_rule_school_eff"),
        ]

    def __str__(self) -> str:
        return f"{self.school.code} ({self.method}) from {self.effective_from}"


class SchoolCommissionRuleItem(UUIDModel):
    """Category- or product-level override (or exclusion) inside a SchoolCommissionRule."""

    class OverrideType(models.TextChoices):
        PERCENTAGE = "PERCENTAGE", "Percentage"
        FIXED_PER_UNIT = "FIXED_PER_UNIT", "Fixed Per Unit"
        EXCLUDED = "EXCLUDED", "Excluded (0%)"

    rule = models.ForeignKey(
        SchoolCommissionRule,
        on_delete=models.CASCADE,
        related_name="items",
    )
    category = models.ForeignKey(
        "catalog.Category",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="commission_rule_items",
    )
    product = models.ForeignKey(
        "catalog.Product",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="commission_rule_items",
    )
    override_type = models.CharField(max_length=24, choices=OverrideType.choices)
    rate_percent = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    fixed_amount_paise = models.BigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["rule", "category"],
                condition=Q(category__isnull=False),
                name="uniq_comm_rule_category",
            ),
            models.UniqueConstraint(
                fields=["rule", "product"],
                condition=Q(product__isnull=False),
                name="uniq_comm_rule_product",
            ),
        ]


class SchoolCommissionLedger(UUIDModel):
    """
    Immutable-by-default financial ledger of earned commissions, refund reversals,
    and exchange adjustments. All amounts are integer paise.
    """

    class EntryType(models.TextChoices):
        EARNED = "EARNED", "Earned"
        REFUND_REVERSAL = "REFUND_REVERSAL", "Refund Reversal"
        EXCHANGE_ADJUSTMENT = "EXCHANGE_ADJUSTMENT", "Exchange Adjustment"
        MANUAL_ADJUSTMENT = "MANUAL_ADJUSTMENT", "Manual Adjustment"

    class Status(models.TextChoices):
        ELIGIBLE = "ELIGIBLE", "Eligible"
        SETTLED = "SETTLED", "Settled"
        REVERSED = "REVERSED", "Reversed"

    school = models.ForeignKey(
        "schools.School",
        on_delete=models.PROTECT,
        related_name="commission_ledger",
    )
    order = models.ForeignKey(
        "orders.Order",
        on_delete=models.PROTECT,
        related_name="commission_entries",
    )
    order_item = models.ForeignKey(
        "orders.OrderItem",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="commission_entries",
    )
    product = models.ForeignKey(
        "catalog.Product",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="commission_entries",
    )
    entry_type = models.CharField(max_length=24, choices=EntryType.choices, default=EntryType.EARNED)
    eligible_quantity = models.IntegerField(default=0)
    eligible_amount_paise = models.BigIntegerField(default=0)
    rule = models.ForeignKey(
        SchoolCommissionRule,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ledger_entries",
    )
    applied_rate_label = models.CharField(max_length=64, blank=True, default="")
    # Snapshot of the policy used for this line, so later refunds, returns and
    # exchanges are priced with the same rate even if the rule is edited or a
    # new rate takes effect. Exactly one of the two is set (both null = 0%).
    rate_percent = models.DecimalField(max_digits=6, decimal_places=2, null=True, blank=True)
    fixed_per_unit_paise = models.BigIntegerField(null=True, blank=True)
    commission_paise = models.BigIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.ELIGIBLE, db_index=True)
    idempotency_key = models.CharField(max_length=128, unique=True)
    transaction_date = models.DateField(db_index=True)
    notes = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-transaction_date", "-created_at"]
        indexes = [
            models.Index(fields=["school", "transaction_date"], name="idx_comm_ledger_school_dt"),
            models.Index(fields=["school", "status"], name="idx_comm_ledger_school_st"),
            models.Index(fields=["order", "entry_type"], name="idx_comm_ledger_order_type"),
        ]


class SchoolSettlement(UUIDModel):
    """Auditable settlement payout or reversal record for a school."""

    class PaymentMethod(models.TextChoices):
        BANK_TRANSFER = "BANK_TRANSFER", "Bank Transfer"
        UPI = "UPI", "UPI"
        CHEQUE = "CHEQUE", "Cheque"
        CASH = "CASH", "Cash"
        OTHER = "OTHER", "Other"

    class Status(models.TextChoices):
        PENDING = "PENDING", "Pending"
        COMPLETED = "COMPLETED", "Completed"
        FAILED = "FAILED", "Failed"
        REJECTED = "REJECTED", "Rejected"
        REVERSED = "REVERSED", "Reversed"

    settlement_number = models.CharField(max_length=32, unique=True, db_index=True)
    school = models.ForeignKey(
        "schools.School",
        on_delete=models.PROTECT,
        related_name="settlements",
    )
    period_from = models.DateField()
    period_to = models.DateField()
    amount_paise = models.BigIntegerField()
    payment_method = models.CharField(max_length=24, choices=PaymentMethod.choices, default=PaymentMethod.BANK_TRANSFER)
    transaction_reference = models.CharField(max_length=120, blank=True, default="")
    payment_date = models.DateField(db_index=True)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.COMPLETED, db_index=True)
    is_partial = models.BooleanField(default=False)
    notes = models.TextField(blank=True, default="")
    receipt_file = models.FileField(upload_to="settlement-receipts/%Y/%m/", blank=True, default="")
    idempotency_key = models.CharField(max_length=128, unique=True, null=True, blank=True)
    reversed_settlement = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="reversal_entries",
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_settlements",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-payment_date", "-created_at"]
        indexes = [
            models.Index(fields=["school", "status"], name="idx_settlement_school_status"),
        ]

    @classmethod
    def next_number(cls) -> str:
        year = timezone.now().year
        prefix = f"STL-{year}-"
        count = cls.objects.filter(settlement_number__startswith=prefix).count() + 1
        while cls.objects.filter(settlement_number=f"{prefix}{count:04d}").exists():
            count += 1
        return f"{prefix}{count:04d}"


class SchoolSettlementAllocation(UUIDModel):
    settlement = models.ForeignKey(
        SchoolSettlement,
        on_delete=models.CASCADE,
        related_name="allocations",
    )
    ledger_entry = models.ForeignKey(
        SchoolCommissionLedger,
        on_delete=models.PROTECT,
        related_name="allocations",
    )
    allocated_paise = models.BigIntegerField()
    created_at = models.DateTimeField(auto_now_add=True)


class PartnerAdminGrant(UUIDModel):
    """
    Extra School Partner powers the Boss gives one Admin. Without a grant an
    Admin can manage partner logins and read figures for schools in their city,
    but cannot change commission rules or record settlements.
    """

    admin = models.OneToOneField(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="partner_grant",
    )
    can_manage_commission = models.BooleanField(default=False)
    can_record_settlements = models.BooleanField(default=False)
    granted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="partner_grants_given",
    )
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.admin_id} commission={self.can_manage_commission} settlements={self.can_record_settlements}"


class SchoolPartnerAuditLog(UUIDModel):
    """Audit trail for partner accounts, commission rules, and settlements (no secrets)."""

    action = models.CharField(max_length=64, db_index=True)
    school = models.ForeignKey(
        "schools.School",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="partner_audit_logs",
    )
    target_user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="partner_target_logs",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="partner_actor_logs",
    )
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["school", "created_at"], name="idx_partner_audit_school"),
        ]
