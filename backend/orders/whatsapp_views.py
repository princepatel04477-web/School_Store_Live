from django.utils import timezone
from rest_framework import permissions, serializers, status
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle
from rest_framework.views import APIView

from accounts.models import User
from common.audit import log_audit_event
from common.models import AuditLog
from common.phone import normalize_in_mobile
from schools.models import School
from .models import WhatsAppOrderReference


class WhatsAppReferenceThrottle(AnonRateThrottle):
    scope = "otp"


class WhatsAppReferenceCreateSerializer(serializers.Serializer):
    school_id = serializers.UUIDField(required=False, allow_null=True)
    student_name = serializers.CharField(max_length=150)
    student_class = serializers.CharField(max_length=64)
    parent_name = serializers.CharField(max_length=150)
    parent_mobile = serializers.CharField(max_length=20)
    delivery_type = serializers.ChoiceField(choices=["HOME", "SCHOOL"])
    address = serializers.CharField(max_length=500, required=False, allow_blank=True, default="")
    items = serializers.ListField(child=serializers.DictField(), min_length=1, max_length=50)
    total_paise = serializers.IntegerField(min_value=0)

    def validate_parent_mobile(self, value):
        normalized = normalize_in_mobile(value)
        if not normalized:
            raise serializers.ValidationError("Enter a valid 10-digit Indian mobile number.")
        return normalized

    def validate(self, attrs):
        if attrs["delivery_type"] == "HOME" and not attrs.get("address", "").strip():
            raise serializers.ValidationError({"address": "Delivery address is required for home delivery."})
        return attrs


class WhatsAppOrderReferenceCreateView(APIView):
    """
    Create a short-lived opaque order reference for guest WhatsApp handoff.
    Stores PII server-side instead of embedding it in wa.me URL parameters.
    """

    permission_classes = [permissions.AllowAny]
    throttle_classes = [WhatsAppReferenceThrottle]

    def post(self, request):
        serializer = WhatsAppReferenceCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        school = None
        school_id = data.get("school_id")
        if school_id:
            school = School.objects.filter(pk=school_id, active=True).first()
            if school is None:
                return Response(
                    {"school_id": ["Selected school was not found or is inactive."]},
                    status=status.HTTP_400_BAD_REQUEST,
                )

        payload = {
            "student_name": data["student_name"].strip(),
            "student_class": data["student_class"].strip(),
            "parent_name": data["parent_name"].strip(),
            "parent_mobile": data["parent_mobile"],
            "delivery_type": data["delivery_type"],
            "address": data.get("address", "").strip(),
            "items": data["items"],
            "total_paise": data["total_paise"],
        }
        ref = WhatsAppOrderReference.create_reference(school=school, payload=payload, ttl_hours=24)
        return Response(
            {
                "reference": ref.reference_code,
                "expires_at": ref.expires_at.isoformat(),
            },
            status=status.HTTP_201_CREATED,
        )


class WhatsAppOrderReferenceResolveView(APIView):
    """
    Resolve a short-lived WhatsApp order reference for authorized store staff only.
    Fail-closed scoping:
    - BOSS / superuser: permitted for any valid, non-expired reference.
    - ADMIN: must have a city_id AND reference must belong to a school in that city.
    - SCHOOL_ADMIN: must have a school_id AND reference must belong to that exact school.
    - RETAILER, TEACHER, PARENT, and unassigned references for non-BOSS: denied (403).
    """

    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, reference_code: str):
        actor = request.user
        is_boss = actor.role == User.Role.BOSS or getattr(actor, "is_superuser", False)
        if not is_boss and actor.role not in (User.Role.ADMIN, User.Role.SCHOOL_ADMIN):
            raise PermissionDenied("Only authorized store administrators can resolve WhatsApp order references.")

        ref = (
            WhatsAppOrderReference.objects.select_related("school", "school__city")
            .filter(reference_code=reference_code.strip().upper())
            .first()
        )
        if ref is None or ref.expires_at <= timezone.now():
            return Response(
                {"detail": "Order reference not found or has expired."},
                status=status.HTTP_404_NOT_FOUND,
            )

        if not is_boss:
            if actor.role == User.Role.ADMIN:
                if not actor.city_id or not ref.school or not actor.manages_city(ref.school.city_id):
                    raise PermissionDenied("You do not have permission to resolve this order reference.")
            elif actor.role == User.Role.SCHOOL_ADMIN:
                if not actor.school_id or not ref.school_id or ref.school_id != actor.school_id:
                    raise PermissionDenied("You do not have permission to resolve this order reference.")

        if ref.resolved_at is None:
            ref.resolved_at = timezone.now()
            ref.resolved_by = actor
            ref.save(update_fields=["resolved_at", "resolved_by", "updated_at"])

        log_audit_event(
            action=AuditLog.Action.ORDER_STATUS_CHANGED,
            target_type="WhatsAppOrderReference",
            target_id=ref.id,
            request=request,
            details={
                "event": "whatsapp_reference_resolved",
                "reference_code": ref.reference_code,
                "school_id": str(ref.school_id) if ref.school_id else None,
            },
        )

        return Response(
            {
                "reference": ref.reference_code,
                "school_id": str(ref.school_id) if ref.school_id else None,
                "school_name": ref.school.name if ref.school else None,
                "expires_at": ref.expires_at.isoformat(),
                "resolved_at": ref.resolved_at.isoformat() if ref.resolved_at else None,
                **ref.payload,
            },
            status=status.HTTP_200_OK,
        )
