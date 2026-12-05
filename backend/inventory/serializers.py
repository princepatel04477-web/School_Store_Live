import hashlib
import json

from django.db import IntegrityError, transaction
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied

from catalog.models import ProductVariant
from orders.models import Order
from schools.models import City

from .models import StockBalance, StockMovement, StockReceipt
from .services import INDIA_STOCK_ID, InsufficientStockError, apply_stock_movement, india_stock_city


class StockBalanceSerializer(serializers.ModelSerializer):
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)
    product_name = serializers.CharField(source="variant.product.name", read_only=True)
    product_category = serializers.CharField(source="variant.product.category.name", read_only=True)
    product_type = serializers.CharField(source="variant.product.product_type", read_only=True)
    variant_size = serializers.CharField(source="variant.size", read_only=True)

    class Meta:
        model = StockBalance
        fields = (
            "id",
            "city",
            "variant",
            "variant_sku",
            "product_name",
            "product_category",
            "product_type",
            "variant_size",
            "stock_quantity",
            "low_stock_threshold",
            "is_low_stock",
            "updated_at",
        )
        read_only_fields = fields


class StockMovementSerializer(serializers.ModelSerializer):
    variant_sku = serializers.CharField(source="variant.sku", read_only=True)

    class Meta:
        model = StockMovement
        fields = (
            "id",
            "city",
            "school",
            "variant",
            "variant_sku",
            "quantity_change",
            "reason",
            "reference_order",
            "created_by",
            "created_at",
        )
        read_only_fields = fields


class StockMovementCreateSerializer(serializers.Serializer):
    variant = serializers.PrimaryKeyRelatedField(
        queryset=ProductVariant.objects.select_related("product").all()
    )
    city = serializers.PrimaryKeyRelatedField(
        queryset=City.objects.exclude(pk=INDIA_STOCK_ID), required=False
    )
    scope = serializers.ChoiceField(choices=("india", "city"), default="city")
    quantity_change = serializers.IntegerField()
    reason = serializers.ChoiceField(
        choices=(
            # Stock-in
            StockMovement.Reason.INITIAL_STOCK,
            StockMovement.Reason.RESTOCK,
            # Customer return (stock back in)
            StockMovement.Reason.RETURN,
            # Manual adjustments
            StockMovement.Reason.ADJUSTMENT,
            StockMovement.Reason.DAMAGE,
        )
    )
    reference_order = serializers.PrimaryKeyRelatedField(
        queryset=Order.objects.all(), required=False, allow_null=True
    )

    def validate_quantity_change(self, value):
        if value == 0:
            raise serializers.ValidationError("Stock movement must change quantity.")
        return value

    def validate(self, attrs):
        request = self.context["request"]
        actor = request.user
        city = attrs.get("city")
        if attrs["scope"] == "india":
            if actor.role != "BOSS":
                raise PermissionDenied("Only the Boss can change India stock.")
            if city or attrs.get("reference_order"):
                raise serializers.ValidationError({"scope": "India stock does not take a city or order."})
            attrs["city"] = india_stock_city()
        elif actor.role == "ADMIN":
            if actor.city_id:
                if city and city.pk != actor.city_id:
                    raise PermissionDenied("Admins can only adjust stock in their own city.")
                attrs["city"] = City.objects.get(pk=actor.city_id)
            elif not city:
                raise serializers.ValidationError({"city": "City is required for this stock movement."})
        elif not city:
            raise serializers.ValidationError({"city": "City is required for this stock movement."})

        if attrs["reason"] == StockMovement.Reason.INITIAL_STOCK and attrs["quantity_change"] < 1:
            raise serializers.ValidationError({"quantity_change": "Initial stock must be at least one unit."})

        variant = attrs["variant"]
        variant_city_id = variant.city_id or variant.product.city_id
        if attrs["scope"] == "city" and variant_city_id and variant_city_id != attrs["city"].pk:
            product = variant.product
            home = City.objects.filter(pk=variant_city_id).values_list("name", flat=True).first() or "another city"
            school = product.school.name if product.school_id else product.name
            raise serializers.ValidationError(
                {
                    "city": f"{product.name} is sold only by {school} in {home}. "
                    f"Choose {home} at the top to add its stock."
                }
            )

        order = attrs.get("reference_order")
        if order and order.city_id != attrs["city"].pk:
            raise serializers.ValidationError(
                {"reference_order": "The order must belong to the selected stock city."}
            )
        return attrs

    def create(self, validated_data):
        """Every change goes through the stock service: a StockMovement row
        plus an atomic conditional UPDATE (never read-modify-write)."""
        try:
            return apply_stock_movement(
                variant=validated_data["variant"],
                city_id=validated_data["city"].pk,
                quantity_change=validated_data["quantity_change"],
                reason=validated_data["reason"],
                reference_order=validated_data.get("reference_order"),
                created_by=self.context["request"].user,
            )
        except InsufficientStockError:
            raise serializers.ValidationError(
                {"quantity_change": "This movement would make city stock negative."}
            )


class BulkStockReceiptSerializer(serializers.Serializer):
    variants = serializers.ListField(child=serializers.UUIDField(), min_length=1, max_length=100)
    quantity_per_size = serializers.IntegerField(min_value=1, max_value=2147483647)

    @transaction.atomic
    def create(self, validated_data):
        ids = set(validated_data["variants"])
        if len(ids) != len(validated_data["variants"]):
            raise serializers.ValidationError({"variants": "Select each size once."})
        variants = list(ProductVariant.objects.filter(pk__in=ids, active=True).order_by("id"))
        if len(variants) != len(ids) or len({variant.product_id for variant in variants}) != 1:
            raise serializers.ValidationError({"variants": "Select active sizes from one product."})
        city = india_stock_city()
        actor = self.context["request"].user
        return [
            apply_stock_movement(
                variant=variant,
                city_id=city.pk,
                quantity_change=validated_data["quantity_per_size"],
                reason=StockMovement.Reason.RESTOCK,
                created_by=actor,
            )
            for variant in variants
        ]


class ReceiptConflictError(Exception):
    """Raised when a receipt_id is reused with different line contents or location."""


class ReceiptLineSerializer(serializers.Serializer):
    variant = serializers.UUIDField()
    quantity = serializers.IntegerField(min_value=1, max_value=2147483647)


class ProductReceiptSerializer(serializers.Serializer):
    city = serializers.UUIDField(required=False)
    scope = serializers.ChoiceField(choices=("india", "city"), default="city")
    receipt_id = serializers.CharField(max_length=128, required=False, allow_blank=True, default="")
    lines = ReceiptLineSerializer(many=True, allow_empty=False, max_length=100)

    @staticmethod
    def _canonical_hash(scope: str, city_id, lines: list[dict]) -> str:
        # Shared canonical format with store_pay.stock_product_receipt:
        # "{scope}|{city_lower}|{variant_lower}:{qty},{variant_lower}:{qty}"
        city_part = str(city_id).lower() if city_id else ""
        lines_part = ",".join(
            f"{str(line['variant']).lower()}:{int(line['quantity'])}"
            for line in sorted(lines, key=lambda item: str(item["variant"]).lower())
        )
        canonical = f"{scope}|{city_part}|{lines_part}"
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    def validate(self, attrs):
        lines = attrs.get("lines") or []
        if len({line["variant"] for line in lines}) != len(lines):
            raise serializers.ValidationError({"detail": "Enter each size only once."})

        request = self.context.get("request")
        actor = request.user if request else None
        scope = attrs.get("scope", "city")
        city_id = attrs.get("city")

        if scope == "india":
            if actor and getattr(actor, "role", None) != "BOSS":
                raise PermissionDenied("Only the Boss can change India stock.")
            if city_id is not None:
                raise serializers.ValidationError({"detail": "India stock does not take a city or order."})
        elif actor and getattr(actor, "role", None) == "ADMIN" and getattr(actor, "city_id", None) is not None:
            if city_id is not None and city_id != actor.city_id:
                raise PermissionDenied("Admins can only adjust stock in their own city.")
        elif city_id is None:
            raise serializers.ValidationError({"detail": "City is required for this stock movement."})
        return attrs

    def create(self, validated_data):
        location = validated_data.copy()
        receipt_id = (location.pop("receipt_id", "") or "").strip()
        lines = sorted(location.pop("lines"), key=lambda line: str(line["variant"]).lower())

        scope = location.get("scope", "city")
        city_id = location.get("city")
        request = self.context.get("request")
        actor = request.user if request else None
        request_hash = self._canonical_hash(scope, city_id, lines)

        if receipt_id:
            try:
                with transaction.atomic():
                    StockReceipt.objects.create(
                        receipt_id=receipt_id,
                        request_hash=request_hash,
                        scope=scope,
                        city_id=city_id,
                        movement_count=len(lines),
                        created_by=actor,
                    )
            except IntegrityError as exc:
                existing = StockReceipt.objects.select_for_update().filter(receipt_id=receipt_id).first()
                if existing is not None:
                    if existing.request_hash != request_hash:
                        raise ReceiptConflictError("This receipt ID was already used for different stock lines.") from exc
                    self.replayed = True
                    self.receipt_id = existing.receipt_id
                    return [None] * existing.movement_count
                # Winner rolled back before committing; retry claim once.
                StockReceipt.objects.create(
                    receipt_id=receipt_id,
                    request_hash=request_hash,
                    scope=scope,
                    city_id=city_id,
                    movement_count=len(lines),
                    created_by=actor,
                )

        # For a new receipt, validate every product and size is active before committing stock.
        validated_movements = []
        for line in lines:
            movement = StockMovementCreateSerializer(
                context=self.context,
                data={**location, "variant": line["variant"], "quantity_change": line["quantity"],
                      "reason": StockMovement.Reason.RESTOCK},
            )
            movement.is_valid(raise_exception=True)
            variant = movement.validated_data["variant"]
            if not variant.active or not variant.product.active:
                raise serializers.ValidationError({"detail": "Choose active products and sizes."})
            validated_movements.append(movement)

        movements = [movement.save() for movement in validated_movements]

        self.replayed = False
        self.receipt_id = receipt_id
        return movements
