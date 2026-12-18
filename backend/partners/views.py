from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import permissions, serializers, status, viewsets
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import PasswordSetupToken, User
from accounts.revocation import revoke_sessions
from accounts.serializers import build_tokens_for_user
from common.phone import normalize_in_mobile
from orders.models import Order
from schools.models import City, School, SchoolBranch
from .analytics import (
    get_class_wise_sales,
    get_product_wise_sales,
    get_returns_and_cancellations,
    get_sales_trend,
    get_school_dashboard_summary,
    resolve_date_range,
)
from .commission import (
    apply_backfill,
    get_school_commission_balances,
    preview_backfill,
    resolve_rule_for_date,
)
from .exports import build_csv_bytes, build_pdf_bytes, build_xlsx_bytes, format_inr_paise
from .models import (
    PartnerAdminGrant,
    SchoolCommissionLedger,
    SchoolCommissionRule,
    SchoolCommissionRuleItem,
    SchoolPartnerAuditLog,
    SchoolPartnerProfile,
    SchoolSettlement,
    SchoolSettlementAllocation,
    generate_temporary_password,
)


def _is_boss(user) -> bool:
    return bool(user and user.is_authenticated and (user.role == User.Role.BOSS or getattr(user, "is_superuser", False)))


def _require_boss_or_admin(user):
    if not user or not user.is_authenticated:
        raise PermissionDenied("Authentication required.")
    if _is_boss(user):
        return
    if user.role == User.Role.ADMIN and user.city_id:
        return
    raise PermissionDenied("Only Boss or city-assigned Admins may manage school partner accounts.")


def _admin_grant(user) -> PartnerAdminGrant | None:
    if not user or not user.is_authenticated or user.role != User.Role.ADMIN:
        return None
    return PartnerAdminGrant.objects.filter(admin_id=user.id).first()


def _can_manage_commission(user) -> bool:
    if _is_boss(user):
        return True
    grant = _admin_grant(user)
    return bool(grant and grant.can_manage_commission and user.city_id)


def _can_record_settlements(user) -> bool:
    if _is_boss(user):
        return True
    grant = _admin_grant(user)
    return bool(grant and grant.can_record_settlements and user.city_id)


def _scope_to_admin(user, qs, school_field: str = "school"):
    """Limit a queryset to the schools an Admin is assigned: their city, and their school if set."""
    if _is_boss(user):
        return qs
    qs = qs.filter(**{f"{school_field}__city_id": user.city_id})
    if getattr(user, "school_id", None):
        qs = qs.filter(**{f"{school_field}_id": user.school_id})
    return qs


def _check_school_scope(actor, school: School):
    if _is_boss(actor):
        return
    if actor.role == User.Role.ADMIN:
        if not actor.city_id or school.city_id != actor.city_id:
            raise PermissionDenied("Admins can only manage schools in their own city.")
        if getattr(actor, "school_id", None) and actor.school_id != school.id:
            raise PermissionDenied("Admins can only manage their assigned school.")
        return
    if actor.role == User.Role.SCHOOL_PARTNER:
        profile = getattr(actor, "partner_profile", None)
        if not profile or profile.school_id != school.id:
            raise PermissionDenied("You can only access your own school.")
        return
    raise PermissionDenied("You do not have permission to access this school.")


def _resolve_authorized_school(request, school_param: str | None = None) -> School:
    user = request.user
    if not user or not user.is_authenticated:
        raise PermissionDenied("Authentication required.")

    if user.role == User.Role.SCHOOL_PARTNER:
        if user.must_change_password:
            raise PermissionDenied("Password change is required before accessing the dashboard.")
        profile = SchoolPartnerProfile.objects.select_related("school", "school__city").filter(user=user).first()
        if not profile:
            raise PermissionDenied("School partner profile is not configured.")
        if school_param and str(profile.school_id) != str(school_param):
            raise PermissionDenied("You cannot access another school's data.")
        return profile.school

    if not (_is_boss(user) or user.role == User.Role.ADMIN):
        raise PermissionDenied("You do not have permission to access School Partner analytics.")

    if not school_param:
        raise ValidationError({"school": "Select a school."})
    school = School.objects.select_related("city").filter(pk=school_param).first()
    if not school:
        raise ValidationError({"school": "School not found."})
    _check_school_scope(user, school)
    return school


def _audit(action_name: str, *, actor, school=None, target_user=None, details=None):
    SchoolPartnerAuditLog.objects.create(
        action=action_name,
        actor=actor if getattr(actor, "is_authenticated", False) else None,
        school=school,
        target_user=target_user,
        details=details or {},
    )


# --------------------------------------------------------------------------- #
# Serializers
# --------------------------------------------------------------------------- #

class PartnerAccountSerializer(serializers.ModelSerializer):
    username = serializers.CharField(source="user.username", read_only=True)
    is_active = serializers.BooleanField(source="user.is_active", read_only=True)
    must_change_password = serializers.BooleanField(source="user.must_change_password", read_only=True)
    last_login = serializers.DateTimeField(source="user.last_login", read_only=True)
    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)
    city_id = serializers.SerializerMethodField()
    city_name = serializers.SerializerMethodField()

    def get_city_id(self, obj):
        cid = obj.user.city_id or obj.school.city_id
        return str(cid) if cid else None

    def get_city_name(self, obj):
        if obj.user.city_id and obj.user.city:
            return obj.user.city.name
        if obj.school.city_id and obj.school.city:
            return obj.school.city.name
        return ""

    class Meta:
        model = SchoolPartnerProfile
        read_only_fields = ("user", "school")
        fields = (
            "id",
            "user",
            "username",
            "school",
            "school_name",
            "school_code",
            "city_id",
            "city_name",
            "contact_person",
            "designation",
            "mobile",
            "email",
            "is_active",
            "must_change_password",
            "last_login",
            "temp_password_expires_at",
            "created_at",
            "updated_at",
        )


class PartnerAccountCreateSerializer(serializers.Serializer):
    school = serializers.PrimaryKeyRelatedField(
        queryset=School.objects.select_related("city").filter(active=True, is_public_store=True)
    )
    city = serializers.PrimaryKeyRelatedField(queryset=City.objects.all(), required=False, allow_null=True)
    branch = serializers.PrimaryKeyRelatedField(queryset=SchoolBranch.objects.filter(active=True, city__active=True, school__active=True), required=False)
    contact_person = serializers.CharField(max_length=150)
    designation = serializers.CharField(max_length=120, required=False, allow_blank=True, default="")
    mobile = serializers.CharField(max_length=20, required=False, allow_blank=True, default="")
    email = serializers.EmailField(required=False, allow_blank=True, default="")
    username = serializers.CharField(max_length=64, required=False, allow_blank=True, default="")
    is_active = serializers.BooleanField(required=False, default=True)

    def validate_mobile(self, value):
        v = (value or "").strip()
        if not v:
            return ""
        norm = normalize_in_mobile(v)
        if not norm:
            raise serializers.ValidationError("Enter a valid 10-digit Indian mobile number.")
        return norm

    def validate_username(self, value):
        v = (value or "").strip().upper()
        if v and User.objects.filter(username__iexact=v).exists():
            raise serializers.ValidationError("This Login ID is already in use.")
        return v


class CommissionRuleItemSerializer(serializers.ModelSerializer):
    category_name = serializers.CharField(source="category.name", read_only=True, default=None)
    product_name = serializers.CharField(source="product.name", read_only=True, default=None)

    class Meta:
        model = SchoolCommissionRuleItem
        fields = (
            "id",
            "category",
            "category_name",
            "product",
            "product_name",
            "override_type",
            "rate_percent",
            "fixed_amount_paise",
        )


class CommissionRuleSerializer(serializers.ModelSerializer):
    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)
    items = CommissionRuleItemSerializer(many=True, required=False)

    class Meta:
        model = SchoolCommissionRule
        fields = (
            "id",
            "school",
            "school_name",
            "school_code",
            "method",
            "default_rate_percent",
            "fixed_amount_paise",
            "effective_from",
            "effective_to",
            "active",
            "notes",
            "items",
            "created_at",
            "updated_at",
        )

    FROZEN_FIELDS = ("school", "method", "default_rate_percent", "fixed_amount_paise", "effective_from", "items")

    def validate(self, attrs):
        ef = attrs.get("effective_from", getattr(self.instance, "effective_from", None))
        et = attrs.get("effective_to", getattr(self.instance, "effective_to", None))
        if ef and et and ef > et:
            raise serializers.ValidationError({"effective_to": "End date must be on or after start date."})
        rate = attrs.get("default_rate_percent")
        if rate is not None and not (Decimal("0") <= rate <= Decimal("100")):
            raise serializers.ValidationError({"default_rate_percent": "Enter a rate between 0 and 100."})
        if attrs.get("fixed_amount_paise") is not None and attrs["fixed_amount_paise"] < 0:
            raise serializers.ValidationError({"fixed_amount_paise": "Amount cannot be negative."})
        for item in attrs.get("items") or []:
            if not item.get("category") and not item.get("product"):
                raise serializers.ValidationError({"items": "Each override needs a category or a product."})
            r = item.get("rate_percent")
            if r is not None and not (Decimal("0") <= r <= Decimal("100")):
                raise serializers.ValidationError({"items": "Override rates must be between 0 and 100."})
            if (item.get("fixed_amount_paise") or 0) < 0:
                raise serializers.ValidationError({"items": "Override amounts cannot be negative."})
        if self.instance is not None and self.instance.ledger_entries.exists():
            changed = []
            for f in self.FROZEN_FIELDS:
                if f not in attrs:
                    continue
                if f == "items":
                    changed.append(f)
                elif getattr(self.instance, f) != attrs[f]:
                    changed.append(f)
            if changed:
                raise serializers.ValidationError({
                    "detail": (
                        "This rule has already been used for commission, so its rates and start date "
                        "are kept as they were. To change the rate, set an end date here and add a new "
                        "rule from the date the new rate applies."
                    )
                })
        return attrs

    def create(self, validated_data):
        items_data = validated_data.pop("items", [])
        with transaction.atomic():
            rule = SchoolCommissionRule.objects.create(**validated_data)
            for item in items_data:
                SchoolCommissionRuleItem.objects.create(rule=rule, **item)
        return rule

    def update(self, instance, validated_data):
        items_data = validated_data.pop("items", None)
        with transaction.atomic():
            for k, v in validated_data.items():
                setattr(instance, k, v)
            instance.save()
            if items_data is not None:
                instance.items.all().delete()
                for item in items_data:
                    SchoolCommissionRuleItem.objects.create(rule=instance, **item)
        return instance


class SettlementSerializer(serializers.ModelSerializer):
    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)

    class Meta:
        model = SchoolSettlement
        fields = (
            "id",
            "settlement_number",
            "school",
            "school_name",
            "school_code",
            "period_from",
            "period_to",
            "amount_paise",
            "payment_method",
            "transaction_reference",
            "payment_date",
            "status",
            "is_partial",
            "notes",
            "reversed_settlement",
            "created_at",
        )


# --------------------------------------------------------------------------- #
# Account Management ViewSet (Boss + City Admin)
# --------------------------------------------------------------------------- #

class PartnerAccountViewSet(viewsets.ModelViewSet):
    serializer_class = PartnerAccountSerializer
    http_method_names = ["get", "post", "patch", "head", "options"]

    def get_queryset(self):
        user = self.request.user
        _require_boss_or_admin(user)
        qs = SchoolPartnerProfile.objects.select_related("user", "user__city", "school", "school__city").order_by("-created_at")
        if not _is_boss(user):
            # Campus logins carry their own city, so match the login's city or the school's.
            qs = qs.filter(Q(user__city_id=user.city_id) | Q(school__city_id=user.city_id))
            if getattr(user, "school_id", None):
                qs = qs.filter(school_id=user.school_id)

        params = self.request.query_params
        if params.get("school"):
            qs = qs.filter(school_id=params["school"])
        if params.get("city"):
            qs = qs.filter(Q(user__city_id=params["city"]) | Q(school__city_id=params["city"]))
        if params.get("is_active") in ("true", "false", "1", "0"):
            qs = qs.filter(user__is_active=params["is_active"] in ("true", "1"))
        search = (params.get("search") or "").strip()
        if search:
            qs = qs.filter(
                Q(user__username__icontains=search)
                | Q(contact_person__icontains=search)
                | Q(school__name__icontains=search)
                | Q(school__code__icontains=search)
            )
        return qs

    @action(detail=False, methods=["get"], url_path="generate-login-id")
    def generate_login_id(self, request):
        _require_boss_or_admin(request.user)
        school_id = request.query_params.get("school")
        if not school_id:
            return Response({"school": ["Select a school."]}, status=status.HTTP_400_BAD_REQUEST)
        school = School.objects.select_related("city").filter(pk=school_id).first()
        if not school:
            return Response({"school": ["School not found."]}, status=status.HTTP_404_NOT_FOUND)
        _check_school_scope(request.user, school)
        return Response({"login_id": SchoolPartnerProfile.generate_login_id(school), "school_code": school.code})

    def create(self, request, *args, **kwargs):
        _require_boss_or_admin(request.user)
        ser = PartnerAccountCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        data = ser.validated_data
        school = data["school"]
        branch = data.get("branch")
        target_city = data.get("city") or school.city
        if school.city_id and target_city.id != school.city_id:
            raise serializers.ValidationError({"city": "Choose the city assigned to this school."})
        if not school.city_id and not branch:
            raise serializers.ValidationError({"branch": "Choose a campus for this school."})
        if branch and (branch.school_id != school.id or branch.city_id != getattr(target_city, "id", None)):
            raise serializers.ValidationError({"branch": "Choose a campus in the selected school and city."})
        if not _is_boss(request.user):
            _check_school_scope(request.user, school)
            if target_city and target_city.id != request.user.city_id:
                raise PermissionDenied("Admins can only create accounts in their own city.")

        login_id = data.get("username") or SchoolPartnerProfile.generate_login_id(school)
        temp_password = generate_temporary_password(12)
        expires_at = timezone.now() + timedelta(hours=72)

        try:
            with transaction.atomic():
                user = User(
                    username=login_id,
                    email=data.get("email", ""),
                    first_name=data["contact_person"][:150],
                    phone=data.get("mobile", ""),
                    role=User.Role.SCHOOL_PARTNER,
                    school=school,
                    city=target_city,
                    branch=branch,
                    is_active=data.get("is_active", True),
                    must_change_password=True,
                )
                user.set_password(temp_password)
                user.save()

                profile = SchoolPartnerProfile.objects.create(
                    user=user,
                    school=school,
                    contact_person=data["contact_person"],
                    designation=data.get("designation", ""),
                    mobile=data.get("mobile", ""),
                    email=data.get("email", ""),
                    temp_password_expires_at=expires_at,
                    created_by=request.user,
                )
                _, setup_token = PasswordSetupToken.issue_for_user(
                    user,
                    created_by=request.user,
                    purpose=PasswordSetupToken.Purpose.INVITE,
                    ttl_hours=72,
                )
        except IntegrityError:
            raise ValidationError({"username": ["Could not create account: Login ID or user details already exist."]})
            _audit(
                "PARTNER_ACCOUNT_CREATED",
                actor=request.user,
                school=school,
                target_user=user,
                details={"login_id": user.username, "designation": profile.designation},
            )

        out = PartnerAccountSerializer(profile).data
        out["temporary_password"] = temp_password
        out["setup_token"] = setup_token
        out["credential_expires_at"] = expires_at.isoformat()
        return Response(out, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="reset-credentials")
    def reset_credentials(self, request, pk=None):
        _require_boss_or_admin(request.user)
        profile = self.get_object()
        _check_school_scope(request.user, profile.school)

        temp_password = generate_temporary_password(12)
        expires_at = timezone.now() + timedelta(hours=24)

        with transaction.atomic():
            user = profile.user
            user.set_password(temp_password)
            user.must_change_password = True
            user.save(update_fields=["password", "must_change_password", "updated_at"])
            profile.temp_password_expires_at = expires_at
            profile.save(update_fields=["temp_password_expires_at", "updated_at"])
            revoke_sessions(user.id)
            _, setup_token = PasswordSetupToken.issue_for_user(
                user,
                created_by=request.user,
                purpose=PasswordSetupToken.Purpose.RESET,
                ttl_hours=24,
            )
            _audit(
                "PARTNER_CREDENTIALS_RESET",
                actor=request.user,
                school=profile.school,
                target_user=user,
                details={"login_id": user.username},
            )

        return Response({
            "id": str(profile.id),
            "username": profile.user.username,
            "school_name": profile.school.name,
            "temporary_password": temp_password,
            "setup_token": setup_token,
            "credential_expires_at": expires_at.isoformat(),
        })

    @action(detail=True, methods=["post"], url_path="toggle-active")
    def toggle_active(self, request, pk=None):
        _require_boss_or_admin(request.user)
        profile = self.get_object()
        _check_school_scope(request.user, profile.school)
        user = profile.user
        new_state = not user.is_active if "is_active" not in request.data else bool(request.data["is_active"])
        user.is_active = new_state
        user.save(update_fields=["is_active", "updated_at"])
        if not new_state:
            revoke_sessions(user.id)
        _audit(
            "PARTNER_ACCOUNT_ACTIVATED" if new_state else "PARTNER_ACCOUNT_DEACTIVATED",
            actor=request.user,
            school=profile.school,
            target_user=user,
            details={"login_id": user.username, "is_active": new_state},
        )
        return Response(PartnerAccountSerializer(profile).data)

    @action(detail=True, methods=["post"], url_path="revoke-sessions")
    def revoke_user_sessions(self, request, pk=None):
        _require_boss_or_admin(request.user)
        profile = self.get_object()
        _check_school_scope(request.user, profile.school)
        revoke_sessions(profile.user_id)
        _audit(
            "PARTNER_SESSIONS_REVOKED",
            actor=request.user,
            school=profile.school,
            target_user=profile.user,
            details={"login_id": profile.user.username},
        )
        return Response({"detail": f"Active sessions revoked for {profile.user.username}."})


class PartnerChangePasswordView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if request.user.role != User.Role.SCHOOL_PARTNER:
            raise PermissionDenied("Only School Partner accounts use this endpoint.")
        user = User.objects.get(pk=request.user.id)

        current_pw = str(request.data.get("current_password") or "")
        new_pw = str(request.data.get("new_password") or "")
        if not current_pw or not new_pw:
            return Response(
                {"detail": "Current password and new password are required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not user.check_password(current_pw):
            return Response({"current_password": ["Current password is incorrect."]}, status=status.HTTP_400_BAD_REQUEST)
        if current_pw == new_pw:
            return Response({"new_password": ["New password must be different from temporary password."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            validate_password(new_pw, user=user)
        except DjangoValidationError as exc:
            return Response({"new_password": list(exc.messages)}, status=status.HTTP_400_BAD_REQUEST)

        user.set_password(new_pw)
        user.must_change_password = False
        user.save(update_fields=["password", "must_change_password", "updated_at"])
        SchoolPartnerProfile.objects.filter(user=user).update(temp_password_expires_at=None)
        revoke_sessions(user.id)
        _audit("PARTNER_PASSWORD_CHANGED", actor=user, school=user.school, target_user=user, details={"login_id": user.username})

        tokens = build_tokens_for_user(user)
        return Response({
            "detail": "Password updated successfully.",
            "access": tokens["access"],
            "refresh": tokens["refresh"],
            "must_change_password": False,
        })


# --------------------------------------------------------------------------- #
# School Partner Dashboard, Analytics & Exports
# --------------------------------------------------------------------------- #

class PartnerDashboardView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        school = _resolve_authorized_school(request, request.query_params.get("school"))
        branch_id = request.user.branch_id if request.user.role == User.Role.SCHOOL_PARTNER else None
        d_from, d_to, preset = resolve_date_range(
            request.query_params.get("preset"),
            request.query_params.get("date_from"),
            request.query_params.get("date_to"),
        )
        summary = get_school_dashboard_summary(school, d_from, d_to, branch_id=branch_id)
        summary["period"]["preset"] = preset
        return Response(summary)


class PartnerAnalyticsView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        school = _resolve_authorized_school(request, request.query_params.get("school"))
        branch_id = request.user.branch_id if request.user.role == User.Role.SCHOOL_PARTNER else None
        d_from, d_to, preset = resolve_date_range(
            request.query_params.get("preset"),
            request.query_params.get("date_from"),
            request.query_params.get("date_to"),
        )
        products = get_product_wise_sales(school.id, d_from, d_to, branch_id=branch_id)
        return Response({
            "period": {"date_from": d_from.isoformat(), "date_to": d_to.isoformat(), "preset": preset},
            "trend": get_sales_trend(school.id, d_from, d_to, branch_id=branch_id),
            "products": products,
            "best_sellers": [p for p in products if p["net_quantity_sold"] > 0][:5],
            "classes": get_class_wise_sales(school.id, d_from, d_to, branch_id=branch_id),
            "returns": get_returns_and_cancellations(school.id, d_from, d_to, branch_id=branch_id),
        })


class PartnerMyCommissionView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        school = _resolve_authorized_school(request, request.query_params.get("school"))
        branch_id = request.user.branch_id if request.user.role == User.Role.SCHOOL_PARTNER else None
        d_from, d_to, preset = resolve_date_range(
            request.query_params.get("preset"),
            request.query_params.get("date_from"),
            request.query_params.get("date_to"),
        )
        summary = get_school_dashboard_summary(school, d_from, d_to, branch_id=branch_id)
        ledger = SchoolCommissionLedger.objects.filter(**({"order__branch_id": branch_id} if branch_id else {}),
            school_id=school.id,
            transaction_date__gte=d_from,
            transaction_date__lte=d_to,
        ).select_related("order", "product").order_by("-transaction_date", "-created_at")[:100]
        settlements = SchoolSettlement.objects.none() if branch_id else SchoolSettlement.objects.filter(school_id=school.id).order_by("-payment_date", "-created_at")[:50]

        return Response({
            "school": summary["school"],
            "period": {**summary["period"], "preset": preset},
            "kpis": summary["kpis"],
            "active_commission_rule": summary["active_commission_rule"],
            "ledger": [
                {
                    "id": str(e.id),
                    "order_number": e.order.order_number,
                    "product_name": e.product.name if e.product else "Item",
                    "entry_type": e.entry_type,
                    "eligible_quantity": e.eligible_quantity,
                    "eligible_amount_paise": e.eligible_amount_paise,
                    "applied_rate_label": e.applied_rate_label,
                    "commission_paise": e.commission_paise,
                    "status": e.status,
                    "transaction_date": e.transaction_date.isoformat(),
                }
                for e in ledger
            ],
            "settlements": SettlementSerializer(settlements, many=True).data,
        })


class PartnerProfileView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        school = _resolve_authorized_school(request, request.query_params.get("school"))
        branch_id = request.user.branch_id if request.user.role == User.Role.SCHOOL_PARTNER else None
        profile = SchoolPartnerProfile.objects.filter(user=request.user).first()
        return Response({
            "school": {
                "id": str(school.id),
                "name": school.name,
                "code": school.code,
                "city": school.city.name if school.city else "",
                "state": school.city.state if school.city else "",
                "board": school.board,
                "address": school.address,
                "pincode": school.pincode,
                "logo_url": school.logo_url or "",
            },
            "account": PartnerAccountSerializer(profile).data if profile else None,
        })


class PartnerReportDownloadView(APIView):
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        school = _resolve_authorized_school(request, request.query_params.get("school"))
        branch_id = request.user.branch_id if request.user.role == User.Role.SCHOOL_PARTNER else None
        d_from, d_to, _ = resolve_date_range(
            request.query_params.get("preset"),
            request.query_params.get("date_from"),
            request.query_params.get("date_to"),
        )
        report_type = (request.query_params.get("report_type") or "sales").strip().lower()
        fmt = (request.query_params.get("format") or "xlsx").strip().lower()
        if fmt not in ("pdf", "xlsx", "csv"):
            raise ValidationError({"format": "Use pdf, xlsx, or csv."})

        period_label = f"{d_from.isoformat()} to {d_to.isoformat()}"
        totals_row = None

        if report_type == "products":
            title = "Product-Wise Sales Report"
            columns = ["Product", "Category", "Qty Sold", "Returned", "Net Qty", "Net Sales", "Commission"]
            data = get_product_wise_sales(school.id, d_from, d_to, branch_id=branch_id)
            rows = [
                [
                    r["product_name"],
                    r["category"],
                    r["quantity_sold"],
                    r["returned_quantity"],
                    r["net_quantity_sold"],
                    format_inr_paise(r["net_sales_paise"]),
                    format_inr_paise(r["commission_paise"]),
                ]
                for r in data
            ]
            totals_row = [
                "TOTAL",
                "",
                sum(r["quantity_sold"] for r in data),
                sum(r["returned_quantity"] for r in data),
                sum(r["net_quantity_sold"] for r in data),
                format_inr_paise(sum(r["net_sales_paise"] for r in data)),
                format_inr_paise(sum(r["commission_paise"] for r in data)),
            ]
        elif report_type == "classes":
            title = "Class-Wise Sales Report"
            columns = ["Class", "Units Sold", "Orders", "Net Sales", "Commission"]
            data = get_class_wise_sales(school.id, d_from, d_to, branch_id=branch_id)
            rows = [
                [
                    r["class_name"],
                    r["units_sold"],
                    r["orders"],
                    format_inr_paise(r["net_sales_paise"]),
                    format_inr_paise(r["commission_paise"]),
                ]
                for r in data
            ]
            totals_row = [
                "TOTAL",
                sum(r["units_sold"] for r in data),
                sum(r["orders"] for r in data),
                format_inr_paise(sum(r["net_sales_paise"] for r in data)),
                format_inr_paise(sum(r["commission_paise"] for r in data)),
            ]
        elif report_type == "settlements":
            title = "Settlement History Report"
            columns = ["Settlement #", "Date", "Period", "Method", "Reference", "Status", "Amount"]
            settlements = SchoolSettlement.objects.none() if branch_id else SchoolSettlement.objects.filter(school_id=school.id).order_by("-payment_date")
            rows = [
                [
                    s.settlement_number,
                    s.payment_date.isoformat(),
                    f"{s.period_from.isoformat()}..{s.period_to.isoformat()}",
                    s.payment_method,
                    s.transaction_reference or "-",
                    s.status,
                    format_inr_paise(s.amount_paise),
                ]
                for s in settlements
            ]
            totals_row = [
                "TOTAL SETTLED",
                "",
                "",
                "",
                "",
                "",
                format_inr_paise(sum(s.amount_paise for s in settlements if s.status in ("COMPLETED", "REVERSED"))),
            ]
        elif report_type == "commission":
            title = "Commission Statement"
            columns = ["Date", "Order #", "Product", "Type", "Qty", "Eligible Sales", "Rate", "Commission"]
            entries = (
                SchoolCommissionLedger.objects.filter(**({"order__branch_id": branch_id} if branch_id else {}),
                    school_id=school.id,
                    transaction_date__gte=d_from,
                    transaction_date__lte=d_to,
                )
                .select_related("order", "product")
                .order_by("-transaction_date")
            )
            rows = [
                [
                    e.transaction_date.isoformat(),
                    e.order.order_number,
                    e.product.name if e.product else "Item",
                    e.entry_type,
                    e.eligible_quantity,
                    format_inr_paise(e.eligible_amount_paise),
                    e.applied_rate_label,
                    format_inr_paise(e.commission_paise),
                ]
                for e in entries
            ]
            totals_row = [
                "TOTAL",
                "",
                "",
                "",
                sum(e.eligible_quantity for e in entries),
                format_inr_paise(sum(e.eligible_amount_paise for e in entries)),
                "",
                format_inr_paise(sum(e.commission_paise for e in entries)),
            ]
        else:
            title = "Sales Summary Report"
            summary = get_school_dashboard_summary(school, d_from, d_to, branch_id=branch_id)
            kpis = summary["kpis"]
            columns = ["Metric", "Value"]
            rows = [
                ["Uniforms Sold (units)", kpis["total_uniforms_sold"]],
                ["Total Orders", kpis["total_orders"]],
                ["Total Net Sales", format_inr_paise(kpis["total_net_sales_paise"])],
                ["Period Gross Commission", format_inr_paise(kpis["period_gross_commission_paise"])],
                ["Period Refund Adjustments", format_inr_paise(kpis["period_refund_adjustments_paise"])],
                ["Period Net Commission", format_inr_paise(kpis["period_net_commission_paise"])],
                ["Commission Paid in Period", format_inr_paise(kpis["period_paid_paise"])],
                ["Lifetime Commission Earned", format_inr_paise(kpis["commission_earned_paise"])],
                ["Lifetime Commission Paid", format_inr_paise(kpis["commission_paid_paise"])],
                ["Pending Commission Balance", format_inr_paise(kpis["pending_commission_paise"])],
            ]

        filename_base = f"{school.code.lower()}-{report_type}-{d_from.isoformat()}-to-{d_to.isoformat()}"
        if fmt == "csv":
            content = build_csv_bytes(columns, rows + ([totals_row] if totals_row else []))
            resp = HttpResponse(content, content_type="text/csv; charset=utf-8")
            resp["Content-Disposition"] = f'attachment; filename="{filename_base}.csv"'
            return resp
        if fmt == "pdf":
            content = build_pdf_bytes(
                title=title,
                school_name=school.name,
                school_code=school.code,
                period_label=period_label,
                columns=columns,
                rows=rows,
                totals_row=totals_row,
            )
            resp = HttpResponse(content, content_type="application/pdf")
            resp["Content-Disposition"] = f'attachment; filename="{filename_base}.pdf"'
            return resp

        content = build_xlsx_bytes(
            title=title,
            school_name=school.name,
            school_code=school.code,
            period_label=period_label,
            columns=columns,
            rows=rows,
            totals_row=totals_row,
        )
        resp = HttpResponse(
            content,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = f'attachment; filename="{filename_base}.xlsx"'
        return resp


# --------------------------------------------------------------------------- #
# Boss Commission Rule & Settlement Management
# --------------------------------------------------------------------------- #

class CommissionRuleViewSet(viewsets.ModelViewSet):
    serializer_class = CommissionRuleSerializer

    def get_queryset(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            raise PermissionDenied("Authentication required.")
        qs = SchoolCommissionRule.objects.select_related("school").prefetch_related("items__category", "items__product")
        if _is_boss(user):
            pass
        elif user.role == User.Role.ADMIN and user.city_id:
            qs = _scope_to_admin(user, qs)
        elif user.role == User.Role.SCHOOL_PARTNER:
            if user.branch_id or user.must_change_password:
                return qs.none()
            profile = getattr(user, "partner_profile", None)
            if not profile:
                return qs.none()
            qs = qs.filter(school_id=profile.school_id)
        else:
            raise PermissionDenied("You do not have permission to view commission rules.")

        school_id = self.request.query_params.get("school")
        if school_id:
            qs = qs.filter(school_id=school_id)
        return qs

    def check_permissions(self, request):
        # Refuse writes before the body is validated, so a read-only user learns nothing from error text.
        super().check_permissions(request)
        if request.method not in permissions.SAFE_METHODS and not _can_manage_commission(request.user):
            raise PermissionDenied("Only Boss, or an Admin the Boss has allowed, may change commission rules.")

    def perform_create(self, serializer):
        if not _can_manage_commission(self.request.user):
            raise PermissionDenied("Only Boss, or an Admin the Boss has allowed, may set commission rules.")
        _check_school_scope(self.request.user, serializer.validated_data["school"])
        rule = serializer.save(created_by=self.request.user)
        _audit(
            "COMMISSION_RULE_CREATED",
            actor=self.request.user,
            school=rule.school,
            details={"rule_id": str(rule.id), "method": rule.method, "effective_from": rule.effective_from.isoformat()},
        )

    def perform_update(self, serializer):
        if not _can_manage_commission(self.request.user):
            raise PermissionDenied("Only Boss, or an Admin the Boss has allowed, may change commission rules.")
        _check_school_scope(self.request.user, serializer.instance.school)
        rule = serializer.save()
        _audit(
            "COMMISSION_RULE_UPDATED",
            actor=self.request.user,
            school=rule.school,
            details={"rule_id": str(rule.id), "method": rule.method, "active": rule.active},
        )

    def perform_destroy(self, instance):
        if not _can_manage_commission(self.request.user):
            raise PermissionDenied("Only Boss, or an Admin the Boss has allowed, may switch off commission rules.")
        _check_school_scope(self.request.user, instance.school)
        instance.active = False
        instance.save(update_fields=["active", "updated_at"])
        _audit("COMMISSION_RULE_DEACTIVATED", actor=self.request.user, school=instance.school, details={"rule_id": str(instance.id)})

    @action(detail=False, methods=["post"], url_path="backfill")
    def backfill(self, request):
        if not _can_manage_commission(request.user):
            raise PermissionDenied("Only Boss, or an Admin the Boss has allowed, may run commission backfill.")
        school_id = request.data.get("school")
        if not school_id:
            return Response({"school": ["School is required."]}, status=status.HTTP_400_BAD_REQUEST)
        school = School.objects.filter(pk=school_id).first()
        if not school:
            return Response({"school": ["School not found."]}, status=status.HTTP_404_NOT_FOUND)
        _check_school_scope(request.user, school)
        d_from, d_to, _ = resolve_date_range(None, request.data.get("date_from"), request.data.get("date_to"))
        preview = bool(request.data.get("preview", True))
        if preview:
            return Response({"preview": True, **preview_backfill(school_id, d_from, d_to)})
        res = apply_backfill(school_id, d_from, d_to)
        _audit(
            "COMMISSION_BACKFILL_APPLIED",
            actor=request.user,
            school=school,
            details={"date_from": d_from.isoformat(), "date_to": d_to.isoformat(), **res},
        )
        return Response({"preview": False, **res})


class _Overpaid(Exception):
    def __init__(self, pending):
        super().__init__("overpaid")
        self.pending = pending


def _allocate_settlement(settlement: SchoolSettlement, school: School) -> None:
    """Mark the oldest unpaid commission entries as covered by this payment (FIFO)."""
    remaining = settlement.amount_paise
    entries = (
        SchoolCommissionLedger.objects.select_for_update()
        .filter(school=school, status=SchoolCommissionLedger.Status.ELIGIBLE, commission_paise__gt=0)
        .order_by("transaction_date", "created_at")
    )
    for entry in entries:
        if remaining <= 0:
            break
        already = entry.allocations.filter(
            settlement__status=SchoolSettlement.Status.COMPLETED
        ).aggregate(s=Sum("allocated_paise"))["s"] or 0
        unallocated = entry.commission_paise - already
        if unallocated <= 0:
            continue
        take = min(remaining, unallocated)
        SchoolSettlementAllocation.objects.create(settlement=settlement, ledger_entry=entry, allocated_paise=take)
        remaining -= take
        if take == unallocated:
            entry.status = SchoolCommissionLedger.Status.SETTLED
            entry.save(update_fields=["status"])


class SettlementViewSet(viewsets.ModelViewSet):
    serializer_class = SettlementSerializer
    http_method_names = ["get", "post", "head", "options"]

    def get_queryset(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            raise PermissionDenied("Authentication required.")
        qs = SchoolSettlement.objects.select_related("school", "school__city")
        if _is_boss(user):
            pass
        elif user.role == User.Role.ADMIN and user.city_id:
            qs = _scope_to_admin(user, qs)
        elif user.role == User.Role.SCHOOL_PARTNER:
            if user.branch_id or user.must_change_password:
                return qs.none()
            profile = getattr(user, "partner_profile", None)
            if not profile:
                return qs.none()
            qs = qs.filter(school_id=profile.school_id)
        else:
            raise PermissionDenied("You do not have permission to view settlements.")
        school_id = self.request.query_params.get("school")
        if school_id:
            qs = qs.filter(school_id=school_id)
        return qs

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        """Per-school sales, commission earned, paid and outstanding (Boss: all; Admin: assigned)."""
        from .analytics import school_sales_totals

        user = request.user
        _require_boss_or_admin(user)
        schools = School.objects.select_related("city").filter(active=True).order_by("name")
        if not _is_boss(user):
            schools = schools.filter(city_id=user.city_id)
            if getattr(user, "school_id", None):
                schools = schools.filter(pk=user.school_id)
        if request.query_params.get("city"):
            schools = schools.filter(city_id=request.query_params["city"])
        if request.query_params.get("school"):
            schools = schools.filter(pk=request.query_params["school"])

        rows = []
        for s in schools:
            bal = get_school_commission_balances(s.id)
            sales = school_sales_totals(s.id)
            configured = SchoolCommissionRule.objects.filter(school_id=s.id, active=True).exists()
            pending = bal["pending_commission_paise"]
            if not configured and bal["lifetime_earned_paise"] == 0 and bal["lifetime_paid_paise"] == 0:
                st = "NOT_CONFIGURED"
            elif bal["lifetime_earned_paise"] == 0 and bal["lifetime_paid_paise"] == 0:
                st = "NO_COMMISSION"
            elif pending < 0:
                st = "OVERPAID"
            elif pending == 0:
                st = "SETTLED"
            elif bal["lifetime_paid_paise"] > 0:
                st = "PARTIAL"
            else:
                st = "PENDING"
            rows.append({
                "school_id": str(s.id),
                "school_name": s.name,
                "school_code": s.code,
                "city_name": s.city.name if s.city else "",
                "total_orders": sales["orders"],
                "total_units": sales["units"],
                "total_sales_paise": sales["net_sales_paise"],
                "commission_earned_paise": bal["lifetime_earned_paise"],
                "commission_paid_paise": bal["lifetime_paid_paise"],
                "pending_commission_paise": pending,
                "last_settlement_date": bal["last_settlement_date"],
                "settlement_status": st,
                "commission_configured": configured,
            })
        return Response({
            "results": rows,
            "permissions": {
                "can_manage_commission": _can_manage_commission(user),
                "can_record_settlements": _can_record_settlements(user),
            },
        })

    def create(self, request, *args, **kwargs):
        if not _can_record_settlements(request.user):
            raise PermissionDenied("Only Boss, or an Admin the Boss has allowed, may record settlements.")

        school_id = request.data.get("school")
        school = School.objects.filter(pk=school_id).first() if school_id else None
        if not school:
            return Response({"school": ["School is required."]}, status=status.HTTP_400_BAD_REQUEST)
        _check_school_scope(request.user, school)

        try:
            amount_paise = int(request.data.get("amount_paise") or 0)
        except (TypeError, ValueError):
            return Response({"amount_paise": ["Enter a valid integer paise amount."]}, status=status.HTTP_400_BAD_REQUEST)
        if amount_paise <= 0:
            return Response({"amount_paise": ["Settlement amount must be greater than zero."]}, status=status.HTTP_400_BAD_REQUEST)

        payment_method = request.data.get("payment_method") or SchoolSettlement.PaymentMethod.BANK_TRANSFER
        if payment_method not in SchoolSettlement.PaymentMethod.values:
            return Response({"payment_method": ["Choose a valid payment method."]}, status=status.HTTP_400_BAD_REQUEST)
        stl_status = request.data.get("status") or SchoolSettlement.Status.COMPLETED
        if stl_status not in (SchoolSettlement.Status.COMPLETED, SchoolSettlement.Status.PENDING):
            return Response({"status": ["A new settlement is COMPLETED or PENDING."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            today = timezone.localdate().isoformat()
            period_from = date.fromisoformat(str(request.data.get("period_from") or today))
            period_to = date.fromisoformat(str(request.data.get("period_to") or today))
            payment_date = date.fromisoformat(str(request.data.get("payment_date") or today))
        except ValueError:
            return Response({"detail": "Dates must be YYYY-MM-DD."}, status=status.HTTP_400_BAD_REQUEST)
        if period_from > period_to:
            return Response({"period_to": ["Period end must be on or after the start."]}, status=status.HTTP_400_BAD_REQUEST)

        idem_key = (request.data.get("idempotency_key") or "").strip() or None
        allow_overpay = bool(request.data.get("allow_overpay_adjustment", False)) and _is_boss(request.user)
        tx_ref = str(request.data.get("transaction_reference") or "").strip()[:120]
        notes = str(request.data.get("notes") or "").strip()

        def existing_for_key():
            found = SchoolSettlement.objects.filter(idempotency_key=idem_key).first() if idem_key else None
            if found and found.school_id != school.id:
                raise ValidationError({"idempotency_key": "This key was already used for another school."})
            return found

        found = existing_for_key()
        if found:
            return Response(SettlementSerializer(found).data, status=status.HTTP_200_OK)

        for attempt in range(3):
            try:
                with transaction.atomic():
                    # One settlement per school at a time: the school row lock queues
                    # a second request until the first has committed (PostgreSQL).
                    School.objects.select_for_update().get(pk=school.pk)
                    found = existing_for_key()
                    if found:
                        return Response(SettlementSerializer(found).data, status=status.HTTP_200_OK)
                    pending_before = get_school_commission_balances(school.id)["pending_commission_paise"]
                    if stl_status == SchoolSettlement.Status.COMPLETED and not allow_overpay and amount_paise > pending_before:
                        return Response(
                            {"amount_paise": [f"Settlement exceeds pending commission balance ({format_inr_paise(pending_before)})."]},
                            status=status.HTTP_400_BAD_REQUEST,
                        )
                    settlement = SchoolSettlement.objects.create(
                        settlement_number=SchoolSettlement.next_number(),
                        school=school,
                        period_from=period_from,
                        period_to=period_to,
                        amount_paise=amount_paise,
                        payment_method=payment_method,
                        transaction_reference=tx_ref,
                        payment_date=payment_date,
                        status=stl_status,
                        is_partial=(stl_status == SchoolSettlement.Status.COMPLETED and amount_paise < pending_before),
                        notes=notes,
                        idempotency_key=idem_key,
                        created_by=request.user,
                    )
                    if stl_status == SchoolSettlement.Status.COMPLETED:
                        # Re-check after writing: on a database without row locks two
                        # requests could both have read the old balance. Never overpay.
                        after = get_school_commission_balances(school.id)["pending_commission_paise"]
                        if after < 0 and not allow_overpay:
                            raise _Overpaid(pending_before)
                        _allocate_settlement(settlement, school)
                    _audit(
                        "SETTLEMENT_RECORDED",
                        actor=request.user,
                        school=school,
                        details={"settlement_number": settlement.settlement_number, "amount_paise": amount_paise, "status": stl_status},
                    )
                return Response(SettlementSerializer(settlement).data, status=status.HTTP_201_CREATED)
            except _Overpaid as exc:
                return Response(
                    {"amount_paise": [f"Settlement exceeds pending commission balance ({format_inr_paise(exc.pending)})."]},
                    status=status.HTTP_409_CONFLICT,
                )
            except IntegrityError:
                found = existing_for_key()
                if found:
                    return Response(SettlementSerializer(found).data, status=status.HTTP_200_OK)
                if attempt == 2:
                    raise
                # Two settlements took the same number at once: try the next number.
                continue

    @action(detail=True, methods=["post"], url_path="reverse")
    def reverse(self, request, pk=None):
        if not _is_boss(request.user):
            raise PermissionDenied("Only Boss may reverse a settlement.")
        original = self.get_object()
        if original.status != SchoolSettlement.Status.COMPLETED:
            return Response({"detail": "Only a completed settlement can be reversed."}, status=status.HTTP_400_BAD_REQUEST)
        if original.status == SchoolSettlement.Status.REVERSED or original.amount_paise <= 0:
            return Response({"detail": "This settlement is already reversed."}, status=status.HTTP_400_BAD_REQUEST)

        reason = str(request.data.get("notes") or "Settlement reversed").strip()
        with transaction.atomic():
            School.objects.select_for_update().get(pk=original.school_id)
            original.status = SchoolSettlement.Status.REVERSED
            original.save(update_fields=["status", "updated_at"])

            # Restore allocated ledger entries back to ELIGIBLE
            for alloc in original.allocations.select_related("ledger_entry").all():
                entry = alloc.ledger_entry
                if entry.status == SchoolCommissionLedger.Status.SETTLED:
                    entry.status = SchoolCommissionLedger.Status.ELIGIBLE
                    entry.save(update_fields=["status"])

            reversal = SchoolSettlement.objects.create(
                settlement_number=SchoolSettlement.next_number(),
                school=original.school,
                period_from=original.period_from,
                period_to=original.period_to,
                amount_paise=-original.amount_paise,
                payment_method=original.payment_method,
                transaction_reference=original.transaction_reference,
                payment_date=timezone.localdate(),
                status=SchoolSettlement.Status.REVERSED,
                notes=reason,
                reversed_settlement=original,
                created_by=request.user,
            )
            _audit(
                "SETTLEMENT_REVERSED",
                actor=request.user,
                school=original.school,
                details={"original": original.settlement_number, "reversal": reversal.settlement_number},
            )
        return Response(SettlementSerializer(reversal).data, status=status.HTTP_201_CREATED)


# --------------------------------------------------------------------------- #
# Boss-granted Admin powers, refunds
# --------------------------------------------------------------------------- #

class PartnerAdminGrantView(APIView):
    """Boss: see every Admin and switch their commission / settlement powers on or off."""

    permission_classes = [permissions.IsAuthenticated]

    def _rows(self):
        grants = {g.admin_id: g for g in PartnerAdminGrant.objects.all()}
        out = []
        for a in User.objects.filter(role=User.Role.ADMIN).select_related("city", "school").order_by("username"):
            g = grants.get(a.id)
            out.append({
                "admin_id": str(a.id),
                "username": a.username,
                "name": a.get_full_name() or a.username,
                "city_name": a.city.name if a.city_id else "",
                "school_name": a.school.name if a.school_id else "",
                "is_active": a.is_active,
                "can_manage_commission": bool(g and g.can_manage_commission),
                "can_record_settlements": bool(g and g.can_record_settlements),
            })
        return out

    def get(self, request):
        if not _is_boss(request.user):
            raise PermissionDenied("Only Boss can see Admin permissions.")
        return Response({"results": self._rows()})

    def post(self, request):
        if not _is_boss(request.user):
            raise PermissionDenied("Only Boss can change Admin permissions.")
        admin = User.objects.filter(pk=request.data.get("admin_id"), role=User.Role.ADMIN).first()
        if not admin:
            return Response({"admin_id": ["Choose an Admin."]}, status=status.HTTP_400_BAD_REQUEST)
        grant, _ = PartnerAdminGrant.objects.get_or_create(admin=admin)
        for field in ("can_manage_commission", "can_record_settlements"):
            if field in request.data:
                setattr(grant, field, bool(request.data[field]))
        grant.granted_by = request.user
        grant.save()
        _audit(
            "PARTNER_ADMIN_GRANT_CHANGED",
            actor=request.user,
            target_user=admin,
            details={
                "can_manage_commission": grant.can_manage_commission,
                "can_record_settlements": grant.can_record_settlements,
            },
        )
        return Response({"results": self._rows()})


class OrderRefundView(APIView):
    """
    Record money returned to a family (partial refund, or units returned).
    The school's commission is adjusted automatically. Boss, or an Admin
    allowed to record settlements, for orders of their assigned schools.
    """

    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        from orders.models import OrderItem, OrderRefund
        from orders.refunds import RefundError, record_refund

        if not _can_record_settlements(request.user):
            raise PermissionDenied("Only Boss, or an Admin the Boss has allowed, may record refunds.")
        order = None
        order_number = str(request.data.get("order_number") or "").strip()
        if order_number:
            order = Order.objects.select_related("school").filter(order_number__iexact=order_number).first()
        elif request.data.get("order"):
            try:
                order = Order.objects.select_related("school").filter(pk=request.data.get("order")).first()
            except (ValueError, DjangoValidationError):
                order = None
        if not order or not order.school_id:
            return Response({"order": ["Order not found."]}, status=status.HTTP_404_NOT_FOUND)
        _check_school_scope(request.user, order.school)
        item = None
        if request.data.get("order_item"):
            item = OrderItem.objects.filter(pk=request.data["order_item"], order=order).first()
            if not item:
                return Response({"order_item": ["That item is not part of this order."]}, status=status.HTTP_400_BAD_REQUEST)
        try:
            refund, created = record_refund(
                order,
                amount_paise=int(request.data.get("amount_paise") or 0),
                quantity=int(request.data.get("quantity") or 0),
                order_item=item,
                reason=str(request.data.get("reason") or ""),
                idempotency_key=(str(request.data.get("idempotency_key") or "").strip() or None),
                user=request.user,
            )
        except (TypeError, ValueError) as exc:
            return Response({"detail": str(exc) or "Enter whole numbers."}, status=status.HTTP_400_BAD_REQUEST)
        except RefundError as exc:
            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        if created:
            _audit(
                "ORDER_REFUND_RECORDED",
                actor=request.user,
                school=order.school,
                details={"order": order.order_number, "amount_paise": refund.amount_paise, "quantity": refund.quantity},
            )
        return Response(
            {
                "id": str(refund.id),
                "order": str(order.id),
                "order_item": str(refund.order_item_id) if refund.order_item_id else None,
                "amount_paise": refund.amount_paise,
                "quantity": refund.quantity,
                "reason": refund.reason,
                "source": refund.source,
                "created": created,
            },
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )
