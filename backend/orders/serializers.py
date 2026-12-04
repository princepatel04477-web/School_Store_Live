from django.utils import timezone
from .payment_view import HOLD_DURATION, payment_view
import uuid
from decimal import Decimal
from typing import NamedTuple

from django.db import IntegrityError, transaction
from django.db.models import F
from django.db.models.functions import Now
from rest_framework import exceptions, serializers
from rest_framework.exceptions import PermissionDenied

from catalog.models import ProductVariant
from inventory.models import StockBalance, StockMovement
from inventory.services import sales_stock_city
from schools.models import Student

from .models import Order, OrderItem, OrderStatusEvent, PaymentAttempt, PaymentReview


class PaymentAttemptSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentAttempt
        fields = (
            "id",
            "razorpay_payment_id",
            "status",
            "method",
            "amount_paise",
            "currency",
            "error_code",
            "error_reason",
            "first_seen_at",
            "updated_at",
            "last_source",
        )
        read_only_fields = fields


class PaymentReviewSerializer(serializers.ModelSerializer):
    class Meta:
        model = PaymentReview
        fields = (
            "id",
            "order",
            "payment_id",
            "reason",
            "created_at",
            "resolved_at",
            "notes",
        )
        read_only_fields = fields


class OrderItemSerializer(serializers.ModelSerializer):
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    variant_size = serializers.CharField(source="variant.size", read_only=True)
    product_name = serializers.CharField(source="variant.product.name", read_only=True)
    customisation_display = serializers.SerializerMethodField()
    measurement = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = (
            "id",
            "variant",
            "variant_sku",
            "variant_size",
            "product_name",
            "category",
            "quantity",
            "unit_price_snapshot",
            "customisation_data",
            "customisation_display",
            "measurement",
            "chosen_size",
            "recommended_size",
            "fit_feedback",
            "fit_feedback_answered_at",
        )
        read_only_fields = (
            "id",
            "variant_sku",
            "variant_size",
            "product_name",
            "category",
            "unit_price_snapshot",
            "customisation_display",
            "fit_feedback",
            "fit_feedback_answered_at",
        )

    def get_measurement(self, obj):
        """The measurement this line was sized from (copied at order time), or None."""
        if obj.fit_height_cm is None:
            return None

        def number(value):
            return float(value) if value is not None else None

        return {
            "height_cm": number(obj.fit_height_cm),
            "weight_kg": number(obj.fit_weight_kg),
            "shoulder_cm": number(obj.fit_shoulder_cm),
            "source": obj.fit_source,
            "shoulder_edited": obj.fit_shoulder_edited,
            "recommended_size": obj.recommended_size,
            "recommendation_status": obj.recommendation_status,
            "chosen_size": obj.chosen_size,
        }

    def get_customisation_display(self, obj):
        """
        Returns customisation details formatted for viewing with signed expiring URLs
        for private images. Only authorized actors (order's parent, student, or staff)
        can receive signed URLs.
        """
        if not obj.customisation_data:
            return {}

        from .storage import generate_presigned_download

        display = {}
        schema_fields = []
        schema = getattr(obj.variant.product, "customisation_schema", None)
        if isinstance(schema, list):
            schema_fields = schema
        elif isinstance(schema, dict) and "fields" in schema:
            schema_fields = schema["fields"]

        field_types = {f["key"]: f.get("type", "text") for f in schema_fields if isinstance(f, dict) and "key" in f}

        for k, v in obj.customisation_data.items():
            if k.endswith(("_print", "_thumb", "_status", "_error", "_width", "_height")):
                continue
            ftype = field_types.get(k, "image" if ("photo" in k or "image" in k or "cover" in k) else "text")
            if ftype in ("image", "image_url") and isinstance(v, str) and v.startswith("customisations/"):
                # Generate signed expiring download URL
                thumb_key = obj.customisation_data.get(f"{k}_thumb") or v
                print_key = obj.customisation_data.get(f"{k}_print") or v
                display[k] = {
                    "type": "image",
                    "file_key": v,
                    "url": generate_presigned_download(thumb_key),
                    "full_url": generate_presigned_download(print_key),
                    "original_url": generate_presigned_download(v),
                    "status": obj.customisation_data.get(f"{k}_status", "PENDING"),
                }
            else:
                display[k] = {"type": ftype, "value": v}

        return display


class OrderStatusEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = OrderStatusEvent
        fields = ("id", "status", "timestamp", "changed_by", "note")
        read_only_fields = fields


class OrderListSerializer(serializers.ModelSerializer):
    """Lightweight order list payload without nested arrays."""

    student_name = serializers.CharField(source="student.name", read_only=True)
    student_gr = serializers.CharField(source="student.gr_number", read_only=True)
    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)
    city_name = serializers.CharField(source="city.name", read_only=True)

    payment_view = serializers.SerializerMethodField()

    def get_payment_view(self, obj):
        return payment_view(obj)

    class Meta:
        model = Order
        fields = (
            "id",
            "order_number",
            "student",
            "student_name",
            "student_gr",
            "school_code",
            "school_name",
            "city_name",
            "placed_by_role",
            "status",
            "payment_view",
            "payment_status",
            "fulfillment_type",
            "payment_method",
            "subtotal",
            "total",
            "created_at",
        )
        read_only_fields = fields


class OrderDetailSerializer(serializers.ModelSerializer):
    """Full order payload (single-object endpoint only)."""

    student_name = serializers.CharField(source="student.name", read_only=True)
    student_gr = serializers.CharField(source="student.gr_number", read_only=True)
    school_name = serializers.CharField(source="school.name", read_only=True)
    school_code = serializers.CharField(source="school.code", read_only=True)
    city_name = serializers.CharField(source="city.name", read_only=True)
    items = OrderItemSerializer(many=True, read_only=True)
    status_events = OrderStatusEventSerializer(many=True, read_only=True)
    payment_attempts = PaymentAttemptSerializer(many=True, read_only=True)
    payment_reviews = PaymentReviewSerializer(many=True, read_only=True)
    last_attempt_failed = serializers.SerializerMethodField()

    payment_view = serializers.SerializerMethodField()

    def get_payment_view(self, obj):
        return payment_view(obj)

    class Meta:
        model = Order
        fields = (
            "id",
            "order_number",
            "placed_by",
            "placed_by_role",
            "payer",
            "student",
            "student_name",
            "student_gr",
            "parent",
            "school",
            "school_name",
            "school_code",
            "city",
            "city_name",
            "status",
            "payment_view",
            "payment_status",
            "fulfillment_type",
            "payment_method",
            "subtotal",
            "total",
            "delivery_details",
            "razorpay_order_id",
            "razorpay_payment_id",
            "items",
            "status_events",
            "payment_attempts",
            "payment_reviews",
            "last_attempt_failed",
            "created_at",
            "updated_at",
        )
        read_only_fields = fields

    def get_last_attempt_failed(self, obj):
        last = obj.payment_attempts.order_by("-first_seen_at").first()
        if last and last.status == PaymentAttempt.Status.FAILED:
            return last.error_reason or last.error_code or "Payment attempt failed"
        return None


class ParentOrderStatusEventSerializer(OrderStatusEventSerializer):
    class Meta(OrderStatusEventSerializer.Meta):
        fields = ("status", "timestamp")
        read_only_fields = fields


class ParentOrderDetailSerializer(OrderDetailSerializer):
    status_events = ParentOrderStatusEventSerializer(many=True, read_only=True)
    tracking = serializers.SerializerMethodField()

    class Meta(OrderDetailSerializer.Meta):
        fields = (
            "id", "order_number", "student", "student_name", "school_name", "status", "payment_view",
            "payment_status", "fulfillment_type", "payment_method", "subtotal", "total",
            "items", "status_events", "tracking", "created_at", "updated_at",
        )
        read_only_fields = fields

    def get_tracking(self, order):
        if order.fulfillment_type != Order.FulfillmentType.HOME_DELIVERY:
            return None
        shipment = getattr(order, "shipment", None)
        if shipment is None:
            return None
        return {"article_number": shipment.article_number, "booked_at": shipment.booked_at}


class OrderFitInputSerializer(serializers.Serializer):
    """The child's measurement from the size page (optional)."""

    height_cm = serializers.CharField(max_length=10)
    weight_kg = serializers.CharField(max_length=10)
    # Optional. From the camera (numbers only, with the phone's confidence) or typed.
    shoulder_cm = serializers.CharField(max_length=10, required=False, allow_null=True)
    shoulder_confidence = serializers.CharField(max_length=10, required=False, allow_null=True)
    source = serializers.ChoiceField(
        choices=("CAMERA", "MANUAL", "ESTIMATE"), required=False, allow_blank=True
    )
    shoulder_edited = serializers.BooleanField(required=False, default=False)
    model_version = serializers.CharField(max_length=40, required=False, allow_blank=True)


class OrderCreateItemInputSerializer(serializers.Serializer):
    variant = serializers.PrimaryKeyRelatedField(
        queryset=ProductVariant.objects.select_related("product").all()
    )
    quantity = serializers.IntegerField(min_value=1, max_value=100)
    customisation_data = serializers.JSONField(required=False, default=dict)
    # The measurement this line was sized from, copied onto the order line (Prompt 23).
    fit = OrderFitInputSerializer(required=False, allow_null=True)


class LineFit(NamedTuple):
    """A checked measurement plus where the shoulder width came from."""

    check: object  # catalog.sizing.FitCheck
    source: str
    shoulder_edited: bool
    model_version: str = ""


def _checked_fit(raw: dict, field: str) -> LineFit:
    from catalog.sizing import validate_fit

    check = validate_fit(
        raw["height_cm"],
        raw["weight_kg"],
        shoulder_cm=raw.get("shoulder_cm"),
        shoulder_confidence=raw.get("shoulder_confidence"),
    )
    if not check.ok:
        raise serializers.ValidationError({field: {key: [code] for key, code in check.errors.items()}})
    source = raw.get("source") or ""
    if not source and check.shoulder_cm is not None:
        source = "CAMERA" if check.shoulder_confidence is not None else "MANUAL"
    # Only a camera reading can have been changed by the parent.
    edited = bool(raw.get("shoulder_edited")) and source == "CAMERA"
    model_version = raw.get("model_version") or ""
    return LineFit(check, source, edited, model_version)


class PriceChanged(exceptions.APIException):
    status_code = 409
    default_detail = {"code": "price_changed"}
    default_code = "price_changed"

    def __init__(self, quote_data):
        clean_quote = {k: v for k, v in quote_data.items() if not k.startswith("_")}
        self.detail = {"code": "price_changed", "quote": clean_quote}


def calculate_order_pricing_and_validate(student, items_data, user=None):
    from catalog.catalogue import validate_product_match
    from catalog.models import ProductCityPrice
    from .payment import RazorpayGateway

    city_id = student.city_id or student.school.city_id
    stock_city_id = sales_stock_city(city_id)
    variant_ids = sorted({item["variant"].id for item in items_data}, key=str)
    variants = {
        variant.id: variant
        for variant in ProductVariant.objects.select_related(
            "product", "product__category"
        )
        .prefetch_related("product__grades")
        .filter(id__in=variant_ids)
        .order_by("id")
    }
    if len(variants) != len(variant_ids):
        raise serializers.ValidationError(
            {"items": "One or more variants do not exist."}
        )

    for variant in variants.values():
        if not variant.active:
            raise serializers.ValidationError(
                {"items": f"SKU {variant.sku} is not available."}
            )
        try:
            validate_product_match(
                product=variant.product,
                school_id=student.school_id,
                class_name_or_grade=student.grade or student.class_name,
                gender=student.gender,
            )
        except serializers.ValidationError as err:
            msg = err.detail[0] if isinstance(err.detail, list) else str(err.detail)
            raise serializers.ValidationError({"items": msg})

    quantities = {}
    for item in items_data:
        variant_id = item["variant"].id
        quantities[variant_id] = quantities.get(variant_id, 0) + item["quantity"]
        OrderCreateSerializer._validate_customisation(
            variants[variant_id].product.customisation_schema,
            item.get("customisation_data") or {},
        )

    balances = {
        balance.variant_id: balance
        for balance in StockBalance.objects.filter(
            city_id=stock_city_id, variant_id__in=variant_ids
        ).order_by("variant_id")
    }
    if len(balances) != len(variant_ids):
        missing = [str(variant_id) for variant_id in variant_ids if variant_id not in balances]
        raise serializers.ValidationError(
            {"items": f"No stock balance is configured for this city's variant(s): {', '.join(missing)}."}
        )

    for variant_id in variant_ids:
        if balances[variant_id].stock_quantity < quantities[variant_id]:
            raise serializers.ValidationError(
                {"items": f"Insufficient stock for SKU {variants[variant_id].sku} in this city."}
            )

    city_prices = {
        cp.product_id: cp.selling_price
        for cp in ProductCityPrice.objects.filter(
            city_id=city_id,
            active=True,
            product_id__in=[v.product_id for v in variants.values()],
        )
    }

    lines = []
    subtotal = Decimal("0.00")
    for item in items_data:
        variant = variants[item["variant"].id]
        quantity = item["quantity"]
        unit_price = city_prices.get(variant.product_id, variant.product.selling_price)
        line_total = unit_price * quantity
        subtotal += line_total
        lines.append({
            "variant": str(variant.id),
            "sku": variant.sku,
            "name": variant.product.name,
            "size": variant.size,
            "quantity": quantity,
            "unit_price": str(unit_price),
            "line_total": str(line_total),
        })

    total = subtotal
    total_paise = int(total * 100)

    gateway = RazorpayGateway()
    payment_methods = []
    if gateway.is_usable():
        payment_methods.append("ONLINE")
    payment_methods.append("COD")

    return {
        "lines": lines,
        "subtotal": str(subtotal),
        "total": str(total),
        "total_paise": total_paise,
        "currency": "INR",
        "payment_methods": payment_methods,
        "reservation_minutes": 15,
        "_variants": variants,
        "_quantities": quantities,
        "_city_prices": city_prices,
        "_subtotal": subtotal,
        "_total": total,
        "_variant_ids": variant_ids,
    }


class OrderCreateSerializer(serializers.Serializer):
    idempotency_key = serializers.CharField(max_length=128, write_only=True)
    expected_total_paise = serializers.IntegerField(required=False, allow_null=True, write_only=True)
    student = serializers.PrimaryKeyRelatedField(
        queryset=Student.objects.select_related("school", "school__city").all()
    )
    fulfillment_type = serializers.ChoiceField(
        choices=Order.FulfillmentType.choices,
        default=Order.FulfillmentType.HOME_DELIVERY,
    )
    payment_method = serializers.ChoiceField(
        choices=Order.PaymentMethod.choices,
        default=Order.PaymentMethod.ONLINE,
    )
    delivery_details = serializers.JSONField(required=False, default=dict)
    items = OrderCreateItemInputSerializer(many=True, allow_empty=False)
    fit = OrderFitInputSerializer(required=False, allow_null=True)

    def validate_student(self, student):
        user = self.context["request"].user
        if user.role == "BOSS" or getattr(user, "is_superuser", False):
            return student
        if user.role == "ADMIN":
            if student.city_id != user.city_id:
                raise PermissionDenied(
                    "Admins can only place orders for students in their city."
                )
            return student
        if user.role in ("SCHOOL_ADMIN", "TEACHER"):
            if user.role == "TEACHER" and getattr(user, "all_schools_access", False):
                return student
            if user.role == "TEACHER" and getattr(user, "branch_id", None):
                if student.branch_id != user.branch_id:
                    raise PermissionDenied(
                        "You can only place orders for students in your assigned branch."
                    )
                return student
            if student.school_id != user.school_id:
                raise PermissionDenied(
                    "You can only place orders for students in your own school."
                )
            return student
        if user.role == "PARENT":
            if student.parent_id != user.id:
                raise PermissionDenied(
                    "Parents can only place orders for their own children."
                )
            return student
        raise PermissionDenied("Invalid role for placing orders.")

    def validate(self, attrs):
        payment_method = attrs.get("payment_method", Order.PaymentMethod.ONLINE)
        if payment_method == Order.PaymentMethod.ONLINE:
            from django.conf import settings
            from .payment import RazorpayGateway
            if not RazorpayGateway().is_usable() and not getattr(settings, "DEBUG", False):
                raise serializers.ValidationError({"payment_method": ["Online payment is currently unavailable."]})
        return self.validate_order_details(attrs)

    def validate_order_details(self, attrs):
        school = attrs["student"].school
        fulfillment_type = attrs["fulfillment_type"]
        if (
            fulfillment_type == Order.FulfillmentType.HOME_DELIVERY
            and not school.home_delivery_enabled
        ):
            raise serializers.ValidationError(
                {"fulfillment_type": "This school does not offer home delivery."}
            )
        if (
            fulfillment_type == Order.FulfillmentType.SCHOOL_PICKUP
            and not school.school_pickup_enabled
        ):
            raise serializers.ValidationError(
                {"fulfillment_type": "This school does not offer school pickup."}
            )
        if attrs.get("fit"):
            attrs["fit"] = _checked_fit(attrs["fit"], "fit")
        for item in attrs["items"]:
            if item.get("fit"):
                item["fit"] = _checked_fit(item["fit"], "items")
        return attrs

    @transaction.atomic
    def create(self, validated_data):
        user = self.context["request"].user
        student = validated_data["student"]
        items_data = validated_data["items"]
        delivery_details = validated_data.get("delivery_details", {})
        fulfillment_type = validated_data["fulfillment_type"]
        idempotency_key = validated_data["idempotency_key"]
        city_id = student.city_id or student.school.city_id
        stock_city_id = sales_stock_city(city_id)

        existing = Order.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return self._existing_for_actor(existing, user)

        quote = calculate_order_pricing_and_validate(student, items_data, user)
        expected_total_paise = validated_data.get("expected_total_paise")
        if expected_total_paise is not None and expected_total_paise != quote["total_paise"]:
            raise PriceChanged(quote)

        variants = quote["_variants"]
        quantities = quote["_quantities"]
        city_prices = quote["_city_prices"]
        subtotal = quote["_subtotal"]
        variant_ids = quote["_variant_ids"]

        existing = Order.objects.filter(idempotency_key=idempotency_key).first()
        if existing:
            return self._existing_for_actor(existing, user)

        order_number = f"ORD-{uuid.uuid4().hex[:16].upper()}"
        try:
            # Savepoint lets an idempotent retry recover from a unique-key race.
            with transaction.atomic():
                order = Order.objects.create(
                    idempotency_key=idempotency_key,
                    order_number=order_number,
                    placed_by_id=user.id,
                    placed_by_role=user.role,
                    payer_id=user.id,
                    student=student,
                    parent_id=student.parent_id or (user.id if user.role == "PARENT" else None),
                    school_id=student.school_id,
                    branch_id=student.branch_id,
                    city_id=city_id,
                    fulfillment_type=fulfillment_type,
                    payment_method=validated_data["payment_method"],
                    hold_expires_at=(
                        timezone.now() + HOLD_DURATION
                        if validated_data["payment_method"] == Order.PaymentMethod.ONLINE else None
                    ),
                    status=Order.Status.PLACED,
                    payment_status=Order.PaymentStatus.PENDING,
                    subtotal=subtotal,
                    total=subtotal,
                    delivery_details=delivery_details,
                )
        except IntegrityError:
            existing = Order.objects.filter(idempotency_key=idempotency_key).first()
            if existing:
                return self._existing_for_actor(existing, user)
            raise

        # Debit stock per city/variant with an atomic conditional
        # UPDATE ... SET stock_quantity = stock_quantity - qty
        # WHERE stock_quantity >= qty  (never read-modify-write in Python).
        # Zero rows updated means a concurrent order won the remaining stock;
        # the surrounding transaction rolls the whole order back.
        for variant_id in variant_ids:
            quantity = quantities[variant_id]
            debited = StockBalance.objects.filter(
                city_id=stock_city_id,
                variant_id=variant_id,
                stock_quantity__gte=quantity,
            ).update(
                stock_quantity=F("stock_quantity") - quantity,
                updated_at=Now(),
            )
            if not debited:
                raise serializers.ValidationError(
                    {
                        "items": f"Insufficient stock for SKU "
                        f"{variants[variant_id].sku}."
                    }
                )

        # An older phone sends one fit for the whole order; it is used for the
        # items that have a size chart. A line's own fit (from the size page)
        # is always copied, chart or not, so the tailor has the numbers.
        order_fit = validated_data.get("fit")
        charts = self._charts(variants.values()) if (order_fit or any(i.get("fit") for i in items_data)) else {}

        order_items = []
        movements = []
        for item in items_data:
            variant_id = item["variant"].id
            variant = variants[variant_id]
            quantity = item["quantity"]
            order_item = OrderItem(
                order=order,
                variant=variant,
                category_id=variant.product.category_id,
                quantity=quantity,
                unit_price_snapshot=city_prices.get(variant.product_id, variant.product.selling_price),
                unit_cost_snapshot=variant.product.cost_price,
                customisation_data=item.get("customisation_data") or {},
                chosen_size=variant.size,
            )
            line_fit = item.get("fit") or (order_fit if variant.product_id in charts else None)
            if line_fit is not None:
                self._copy_fit(order_item, line_fit, charts.get(variant.product_id))
            order_items.append(order_item)
            movements.append(
                StockMovement(
                    variant=variant,
                    city_id=stock_city_id,
                    school_id=order.school_id,
                    quantity_change=-quantity,
                    reason=StockMovement.Reason.ORDER_PLACED,
                    reference_order=order,
                    created_by_id=user.id,
                )
            )
        OrderItem.objects.bulk_create(order_items)
        StockMovement.objects.bulk_create(movements)
        self._remember_measurement(student, user, [i.get("fit") for i in items_data] + [order_fit])
        OrderStatusEvent.objects.create(
            order=order,
            status=Order.Status.PLACED,
            changed_by_id=user.id,
            note="Order placed.",
        )

        # Dispatch image processing tasks for items with uploaded images
        from .image_tasks import process_customisation_image
        for oi in order_items:
            cdata = oi.customisation_data or {}
            for f_key, f_val in cdata.items():
                if isinstance(f_val, str) and f_val.startswith("customisations/"):
                    transaction.on_commit(
                        lambda item_id=str(oi.id), key=f_key: process_customisation_image.delay(item_id, key)
                    )

        # Slow side effects are dispatched after the transaction commits.
        from .tasks import (
            refresh_order_summary,
            release_expired_reservation,
            send_order_confirmation,
        )

        transaction.on_commit(lambda: send_order_confirmation.delay(str(order.id)))
        transaction.on_commit(lambda: refresh_order_summary.delay(str(order.id)))
        if order.payment_method == Order.PaymentMethod.ONLINE:
            transaction.on_commit(
                lambda: release_expired_reservation.apply_async(
                    args=[str(order.id)], countdown=15 * 60
                )
            )
        return order

    @staticmethod
    def _charts(variants) -> dict:
        """product_id -> chart rows, for the products in this order that have one."""
        from catalog.models import SizeChartRow
        from catalog.sizing import chart_rows_from_models

        product_ids = {variant.product_id for variant in variants}
        charts: dict = {}
        for row in SizeChartRow.objects.select_related("variant").filter(
            variant__product_id__in=product_ids, variant__active=True
        ):
            charts.setdefault(row.variant.product_id, []).append(row)
        return {product_id: chart_rows_from_models(rows) for product_id, rows in charts.items()}

    @staticmethod
    def _copy_fit(order_item, line_fit: LineFit, chart) -> None:
        """
        Copies the measurement onto the line, so a later measurement never
        changes this order. The suggestion is worked out again on the server
        from the chart as it is now, so the logged suggestion can be trusted.
        """
        from catalog.sizing import suggest

        check = line_fit.check
        order_item.fit_height_cm = check.height_cm
        order_item.fit_weight_kg = check.weight_kg
        order_item.fit_shoulder_cm = check.shoulder_cm
        order_item.fit_shoulder_confidence = check.shoulder_confidence
        order_item.fit_source = line_fit.source
        order_item.fit_shoulder_edited = line_fit.shoulder_edited
        order_item.fit_model_version = line_fit.model_version
        if chart:
            recommendation = suggest(chart, check)
            order_item.recommended_size = recommendation.size
            order_item.recommended_alt_size = recommendation.alt_size
            order_item.recommendation_status = recommendation.status

    @staticmethod
    def _remember_measurement(student, user, fits) -> None:
        """
        Saves the measurement the order was sized from on the child's record
        (Prompt 23), so the next item, or next visit, needs no new measuring.
        Skipped when it is the same as the child's newest one, which is the
        case when the phone already saved it before checkout.
        """
        from schools.models import StudentMeasurement

        line_fit = next((fit for fit in fits if fit is not None), None)
        if line_fit is None:
            return
        check = line_fit.check
        values = {
            "height_cm": check.height_cm,
            "weight_kg": check.weight_kg,
            "shoulder_cm": check.shoulder_cm,
            "shoulder_confidence": check.shoulder_confidence,
            "source": line_fit.source or StudentMeasurement.Source.MANUAL,
            "shoulder_edited": line_fit.shoulder_edited,
        }
        latest = (
            StudentMeasurement.objects.filter(student_id=student.id)
            .order_by("-measured_at")
            .values(*values)
            .first()
        )
        if latest == values:
            return
        StudentMeasurement.objects.create(
            student=student, measured_by=user, measured_by_role=user.role, **values
        )

    @staticmethod
    def _existing_for_actor(order, user):
        if order.placed_by_id != user.id:
            raise PermissionDenied("That idempotency key belongs to another account.")
        return order

    @staticmethod
    def _validate_customisation(schema, data):
        if not data:
            if not schema:
                return
            # Check if required in schema list or dict
            if isinstance(schema, list):
                if any(f.get("required") for f in schema if isinstance(f, dict)):
                    raise serializers.ValidationError(
                        {"customisation_data": "Required customisation is missing."}
                    )
            elif isinstance(schema, dict) and schema.get("required"):
                raise serializers.ValidationError(
                    {"customisation_data": "Required customisation is missing."}
                )
            return

        if not isinstance(data, dict):
            raise serializers.ValidationError(
                {"customisation_data": "Must be an object."}
            )

        # Enforce small payload size (keys and short text only, no raw bytes or base64)
        for key, val in data.items():
            if isinstance(val, str) and (val.startswith("data:image") or len(val) > 2000):
                raise serializers.ValidationError(
                    {"customisation_data": f"Field '{key}' is too large or contains base64 image data. Upload image via object storage URL."}
                )

        if not schema:
            return

        # Handle list format schema: [ { "key": "...", "label": "...", "type": "text"|"select"|"image", "required": true, ... } ]
        if isinstance(schema, list):
            fields_by_key = {f["key"]: f for f in schema if isinstance(f, dict) and "key" in f}
            # Check required fields
            missing = [
                f["key"]
                for f in schema
                if isinstance(f, dict) and f.get("required") and (f["key"] not in data or data[f["key"]] in (None, ""))
            ]
            if missing:
                raise serializers.ValidationError(
                    {"customisation_data": f"Missing required fields: {', '.join(missing)}"}
                )

            # Validate each field type and limits
            for key, val in data.items():
                rule = fields_by_key.get(key)
                if not rule:
                    continue
                ftype = rule.get("type", "text")
                if ftype == "text":
                    if not isinstance(val, str):
                        raise serializers.ValidationError({"customisation_data": f"Field '{key}' must be text."})
                    max_len = rule.get("max_length", 200)
                    if len(val) > max_len:
                        raise serializers.ValidationError({"customisation_data": f"Field '{key}' exceeds max length {max_len}."})
                elif ftype == "select":
                    options = rule.get("options", [])
                    if options and str(val) not in [str(o) for o in options]:
                        raise serializers.ValidationError({"customisation_data": f"Invalid option '{val}' for '{key}'. Valid options: {options}"})
                elif ftype in ("image", "image_url"):
                    if not isinstance(val, str) or not val.strip():
                        raise serializers.ValidationError({"customisation_data": f"Field '{key}' must be a valid image file key."})
                    if not val.startswith("customisations/"):
                        raise serializers.ValidationError({"customisation_data": f"Field '{key}' must be an uploaded object storage key."})
            return

        # Traditional JSON Schema format: { "type": "object", "properties": {...}, "required": [...] }
        if isinstance(schema, dict):
            if "fields" in schema and isinstance(schema["fields"], list):
                # Wrapped list format
                return OrderCreateSerializer._validate_customisation(schema["fields"], data)

            required = schema.get("required", [])
            missing = [key for key in required if key not in data or data[key] in (None, "")]
            if missing:
                raise serializers.ValidationError(
                    {"customisation_data": f"Missing fields: {', '.join(missing)}"}
                )
            properties = schema.get("properties", {})
            if schema.get("additionalProperties") is False:
                unknown = set(data) - set(properties)
                if unknown:
                    raise serializers.ValidationError(
                        {"customisation_data": f"Unknown fields: {', '.join(unknown)}"}
                    )
            for key, rules in properties.items():
                if key not in data:
                    continue
                expected = rules.get("type")
                valid = {
                    "string": isinstance(data[key], str),
                    "number": isinstance(data[key], (int, float)),
                    "integer": isinstance(data[key], int) and not isinstance(data[key], bool),
                    "boolean": isinstance(data[key], bool),
                    "array": isinstance(data[key], list),
                    "object": isinstance(data[key], dict),
                }
                if expected in valid and not valid[expected]:
                    raise serializers.ValidationError(
                        {"customisation_data": f"Invalid type for {key}."}
                    )


class OrderQuoteSerializer(serializers.Serializer):
    student = serializers.PrimaryKeyRelatedField(
        queryset=Student.objects.select_related("school", "school__city").all()
    )
    fulfillment_type = serializers.ChoiceField(
        choices=Order.FulfillmentType.choices,
        default=Order.FulfillmentType.HOME_DELIVERY,
    )
    payment_method = serializers.ChoiceField(
        choices=Order.PaymentMethod.choices,
        required=False,
        default=Order.PaymentMethod.ONLINE,
    )
    delivery_details = serializers.JSONField(required=False, default=dict)
    items = OrderCreateItemInputSerializer(many=True, allow_empty=False)
    fit = OrderFitInputSerializer(required=False, allow_null=True)

    validate_student = OrderCreateSerializer.validate_student
    validate = OrderCreateSerializer.validate_order_details

    def get_quote(self):
        user = self.context["request"].user
        student = self.validated_data["student"]
        items_data = self.validated_data["items"]
        quote = calculate_order_pricing_and_validate(student, items_data, user)
        return {k: v for k, v in quote.items() if not k.startswith("_")}
