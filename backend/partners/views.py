from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q, Sum
from common.permissions import CommissionAccess, can_view_commissions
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
    raise PermissionDenied("Only Boss or State Admins may manage school partner accounts.")


def _check_school_scope(actor, school: School):
    if _is_boss(actor):
        return
    if actor.role == User.Role.ADMIN:
        if not actor.city_id or not actor.manages_city(school.city_id):
            raise PermissionDenied("Admins can only manage schools in their own state.")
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

    def validate(self, attrs):
        ef = attrs.get("effective_from", getattr(self.instance, "effective_from", None))
        et = attrs.get("effective_to", getattr(self.instance, "effective_to", None))
        if ef and et and ef > et:
            raise serializers.ValidationError({"effective_to": "End date must be on or after start date."})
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
            qs = qs.filter(Q(user__city_id__in=user.state_city_ids) | Q(school__city_id__in=user.state_city_ids))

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
            if target_city and not request.user.manages_city(target_city.id):
                raise PermissionDenied("Admins can only create accounts in their own state.")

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

def _sales_response(request, data):
    if can_view_commissions(request.user):
        return Response(data)

    def sales_only(value):
        if isinstance(value, list):
            return [sales_only(item) for item in value]
        if isinstance(value, dict):
            return {
                key: sales_only(item) for key, item in value.items()
                if "commission" not in key and "settlement" not in key
                and key != "period_refund_adjustments_paise"
            }
        return value

    return Response(sales_only(data))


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
        return _sales_response(request, summary)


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
        return _sales_response(request, {
            "period": {"date_from": d_from.isoformat(), "date_to": d_to.isoformat(), "preset": preset},
            "trend": get_sales_trend(school.id, d_from, d_to, branch_id=branch_id),
            "products": products,
            "best_sellers": products[:5],
            "classes": get_class_wise_sales(school.id, d_from, d_to, branch_id=branch_id),
            "returns": get_returns_and_cancellations(school.id, d_from, d_to, branch_id=branch_id),
        })


class PartnerMyCommissionView(APIView):
    permission_classes = [CommissionAccess]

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

        financial = can_view_commissions(request.user)
        if not financial and report_type in ("commission", "settlements"):
            raise PermissionDenied("Commission reports require an admin or boss account.")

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
                ["Lifetime Commission Earned", format_inr_paise(kpis["commission_earned_paise"])],
                ["Lifetime Commission Paid", format_inr_paise(kpis["commission_paid_paise"])],
                ["Pending Commission Balance", format_inr_paise(kpis["pending_commission_paise"])],
            ]

        if not financial:
            if report_type in ("products", "classes"):
                index = columns.index("Commission")
                columns.pop(index)
                for row in rows:
                    row.pop(index)
                if totals_row:
                    totals_row.pop(index)
            else:
                rows = [row for row in rows if row[0] in (
                    "Uniforms Sold (units)", "Total Orders", "Total Net Sales",
                )]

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
    permission_classes = [CommissionAccess]
    serializer_class = CommissionRuleSerializer

    def get_queryset(self):
        user = self.request.user
        if not user or not user.is_authenticated:
            raise PermissionDenied("Authentication required.")
        qs = SchoolCommissionRule.objects.select_related("school").prefetch_related("items__category", "items__product")
        if _is_boss(user):
            pass
        elif user.role == User.Role.ADMIN and user.city_id:
            qs = qs.filter(school__city_id__in=user.state_city_ids)
        else:
            raise PermissionDenied("You do not have permission to view commission rules.")

        school_id = self.request.query_params.get("school")
        if school_id:
            qs = qs.filter(school_id=school_id)
        return qs

    def perform_create(self, serializer):
        if not _is_boss(self.request.user):
            raise PermissionDenied("Only Boss may create or modify commission rules.")
        rule = serializer.save(created_by=self.request.user)
        _audit(
            "COMMISSION_RULE_CREATED",
            actor=self.request.user,
            school=rule.school,
            details={"rule_id": str(rule.id), "method": rule.method, "effective_from": rule.effective_from.isoformat()},
        )

    def perform_update(self, serializer):
        if not _is_boss(self.request.user):
            raise PermissionDenied("Only Boss may modify commission rules.")
        rule = serializer.save()
        _audit(
            "COMMISSION_RULE_UPDATED",
            actor=self.request.user,
            school=rule.school,
            details={"rule_id": str(rule.id), "method": rule.method, "active": rule.active},
        )

    def perform_destroy(self, instance):
        if not _is_boss(self.request.user):
            raise PermissionDenied("Only Boss may deactivate commission rules.")
        instance.active = False
        instance.save(update_fields=["active", "updated_at"])
        _audit("COMMISSION_RULE_DEACTIVATED", actor=self.request.user, school=instance.school, details={"rule_id": str(instance.id)})

    @action(detail=False, methods=["post"], url_path="backfill")
    def backfill(self, request):
        if not _is_boss(request.user):
            raise PermissionDenied("Only Boss may run commission backfill.")
        school_id = request.data.get("school")
        if not school_id:
            return Response({"school": ["School is required."]}, status=status.HTTP_400_BAD_REQUEST)
        d_from, d_to, _ = resolve_date_range(None, request.data.get("date_from"), request.data.get("date_to"))
        preview = bool(request.data.get("preview", True))
        if preview:
            return Response({"preview": True, **preview_backfill(school_id, d_from, d_to)})
        res = apply_backfill(school_id, d_from, d_to)
        _audit(
            "COMMISSION_BACKFILL_APPLIED",
            actor=request.user,
            school_id=school_id,
            details={"date_from": d_from.isoformat(), "date_to": d_to.isoformat(), **res},
        )
        return Response({"preview": False, **res})


class SettlementViewSet(viewsets.ModelViewSet):
    permission_classes = [CommissionAccess]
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
            qs = qs.filter(school__city_id__in=user.state_city_ids)
        else:
            raise PermissionDenied("You do not have permission to view settlements.")
        school_id = self.request.query_params.get("school")
        if school_id:
            qs = qs.filter(school_id=school_id)
        return qs

    @action(detail=False, methods=["get"], url_path="summary")
    def summary(self, request):
        user = request.user
        _require_boss_or_admin(user)
        schools = School.objects.select_related("city").filter(active=True).order_by("name")
        if not _is_boss(user):
            schools = schools.filter(city_id__in=user.state_city_ids)

        rows = []
        for s in schools:
            bal = get_school_commission_balances(s.id)
            sales = (
                Order.objects.filter(
                    school_id=s.id,
                    status=Order.Status.DELIVERED,
                    payment_status=Order.PaymentStatus.PAID,
                ).aggregate(t=Sum("subtotal"))["t"]
                or Decimal("0")
            )
            sales_paise = int((sales * Decimal(100)).quantize(Decimal("1")))
            pending = bal["pending_commission_paise"]
            if bal["lifetime_earned_paise"] == 0 and bal["lifetime_paid_paise"] == 0:
                st = "NO_COMMISSION"
            elif pending <= 0:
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
                "total_sales_paise": sales_paise,
                "commission_earned_paise": bal["lifetime_earned_paise"],
                "commission_paid_paise": bal["lifetime_paid_paise"],
                "pending_commission_paise": pending,
                "last_settlement_date": bal["last_settlement_date"],
                "settlement_status": st,
            })
        return Response({"results": rows})

    def create(self, request, *args, **kwargs):
        if not _is_boss(request.user):
            raise PermissionDenied("Only Boss may record settlements.")

        school_id = request.data.get("school")
        school = School.objects.filter(pk=school_id).first() if school_id else None
        if not school:
            return Response({"school": ["School is required."]}, status=status.HTTP_400_BAD_REQUEST)

        try:
            amount_paise = int(request.data.get("amount_paise") or 0)
        except (TypeError, ValueError):
            return Response({"amount_paise": ["Enter a valid integer paise amount."]}, status=status.HTTP_400_BAD_REQUEST)
        if amount_paise <= 0:
            return Response({"amount_paise": ["Settlement amount must be greater than zero."]}, status=status.HTTP_400_BAD_REQUEST)

        idem_key = (request.data.get("idempotency_key") or "").strip() or None
        if idem_key:
            existing = SchoolSettlement.objects.filter(idempotency_key=idem_key).first()
            if existing:
                return Response(SettlementSerializer(existing).data, status=status.HTTP_200_OK)

        allow_overpay = bool(request.data.get("allow_overpay_adjustment", False))
        period_from = date.fromisoformat(str(request.data.get("period_from") or timezone.localdate().isoformat()))
        period_to = date.fromisoformat(str(request.data.get("period_to") or timezone.localdate().isoformat()))
        payment_date = date.fromisoformat(str(request.data.get("payment_date") or timezone.localdate().isoformat()))
        payment_method = request.data.get("payment_method") or SchoolSettlement.PaymentMethod.BANK_TRANSFER
        tx_ref = str(request.data.get("transaction_reference") or "").strip()
        stl_status = request.data.get("status") or SchoolSettlement.Status.COMPLETED
        notes = str(request.data.get("notes") or "").strip()

        with transaction.atomic():
            # Lock school row to serialize concurrent settlement creation for the same school
            School.objects.select_for_update().get(pk=school.pk)
            bal = get_school_commission_balances(school.id)
            pending = bal["pending_commission_paise"]
            if stl_status == SchoolSettlement.Status.COMPLETED and not allow_overpay and amount_paise > pending:
                return Response(
                    {"amount_paise": [f"Settlement exceeds pending commission balance ({format_inr_paise(pending)})."]},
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
                is_partial=(stl_status == SchoolSettlement.Status.COMPLETED and amount_paise < pending),
                notes=notes,
                idempotency_key=idem_key,
                created_by=request.user,
            )

            if stl_status == SchoolSettlement.Status.COMPLETED:
                remaining = amount_paise
                eligible_entries = (
                    SchoolCommissionLedger.objects.select_for_update()
                    .filter(school=school, status=SchoolCommissionLedger.Status.ELIGIBLE, commission_paise__gt=0)
                    .order_by("transaction_date", "created_at")
                )
                for entry in eligible_entries:
                    if remaining <= 0:
                        break
                    already_alloc = entry.allocations.aggregate(s=Sum("allocated_paise"))["s"] or 0
                    unallocated = entry.commission_paise - already_alloc
                    if unallocated <= 0:
                        continue
                    take = min(remaining, unallocated)
                    SchoolSettlementAllocation.objects.create(
                        settlement=settlement,
                        ledger_entry=entry,
                        allocated_paise=take,
                    )
                    remaining -= take
                    if take == unallocated:
                        entry.status = SchoolCommissionLedger.Status.SETTLED
                        entry.save(update_fields=["status"])

            _audit(
                "SETTLEMENT_RECORDED",
                actor=request.user,
                school=school,
                details={"settlement_number": settlement.settlement_number, "amount_paise": amount_paise, "status": stl_status},
            )

        return Response(SettlementSerializer(settlement).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["post"], url_path="reverse")
    def reverse(self, request, pk=None):
        if not _is_boss(request.user):
            raise PermissionDenied("Only Boss may reverse a settlement.")
        original = self.get_object()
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
