"""Copy the catalogue rules that live in Python into the Supabase catalogue API.

The Supabase functions in supabase/store_api.sql answer the public catalogue like
catalog/public.py does, but two rules are Python code, not data:

* photo thumbnails and alt text (catalog/kv_photos.py, catalog/images.py)
* class name aliases such as "5" -> "Class 5" (common/constants.py)

This command writes Python's answer for every stored product photo URL and every class
alias into store_api.photo_meta and store_api.class_alias. Run it after a deploy and after
photos change. It does nothing when the database has no store_api schema (local SQLite,
tests, or a database that is not on Supabase).
"""

from django.core.management.base import BaseCommand
from django.db import connection, transaction

from catalog.images import cdn_thumbnail_url
from catalog.kv_photos import alt_for_url, thumbnail_for_url
from catalog.models import Product
from common.constants import CLASS_ALIASES


class Command(BaseCommand):
    help = "Refresh store_api.photo_meta and store_api.class_alias on Supabase."

    def handle(self, *args, **options):
        if connection.vendor != "postgresql":
            self.stdout.write("Not PostgreSQL; nothing to do.")
            return
        self._sync_payment_config()
        with connection.cursor() as cursor:
            cursor.execute("select to_regclass('store_api.photo_meta') is not null")
            if not cursor.fetchone()[0]:
                self.stdout.write("No store_api schema here; nothing to do.")
                return

        urls = set()
        for images in Product.objects.values_list("images", flat=True):
            for url in images or []:
                if isinstance(url, str) and url:
                    urls.add(url)
        photo_rows = [
            (url, thumbnail_for_url(url) or cdn_thumbnail_url(url), alt_for_url(url))
            for url in sorted(urls)
        ]
        alias_rows = sorted(CLASS_ALIASES.items())

        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("delete from store_api.photo_meta")
            cursor.executemany(
                "insert into store_api.photo_meta (url, thumbnail, alt) values (%s, %s, %s)", photo_rows
            )
            cursor.execute("delete from store_api.class_alias")
            cursor.executemany(
                "insert into store_api.class_alias (alias, name) values (%s, %s)", alias_rows
            )
        self.stdout.write(f"store_api: {len(photo_rows)} photo URLs, {len(alias_rows)} class aliases.")

    def _sync_payment_config(self):
        """Copy the Razorpay webhook secret from settings into store_pay.config (supabase/store_pay.sql).

        The secret lives in the server's .env; this keeps Supabase's copy in step without it ever
        being typed or shown anywhere. Nothing happens without the store_pay schema or a secret.
        """
        from django.conf import settings

        values = {
            "razorpay_webhook_secret": getattr(settings, "RAZORPAY_WEBHOOK_SECRET", ""),
            "razorpay_key_id": getattr(settings, "RAZORPAY_KEY_ID", ""),
            "razorpay_key_secret": getattr(settings, "RAZORPAY_KEY_SECRET", ""),
            # inventory.services.sales_stock_city: one India stock, or each city's own (supabase/store_orders.sql)
            "stock_scope": "india" if getattr(settings, "INDIA_STOCK", True) else "city",
            # catalog.sizing.suggest: whether a sure camera shoulder reading refines the size
            "fit_use_shoulder": "1" if getattr(settings, "FIT_USE_SHOULDER", False) else "0",
            "fit_shoulder_min_confidence": str(getattr(settings, "FIT_SHOULDER_MIN_CONFIDENCE", 0.6)),
        }
        # Photo download links (orders.storage): only the dedicated link key is ever copied, never
        # SECRET_KEY. Without it, or with S3 storage, orders with photos stay on Django.
        from django.urls import reverse

        from orders.storage import get_storage_mode

        local = get_storage_mode() == "local"
        values["photo_link_key"] = getattr(settings, "PHOTO_LINK_KEY", "") if local else ""
        values["photo_link_path"] = reverse("local-storage-download") if local else ""
        with connection.cursor() as cursor:
            cursor.execute("select to_regclass('store_pay.config') is not null")
            if not cursor.fetchone()[0]:
                return
            for key, value in values.items():
                if value:
                    cursor.execute(
                        "insert into store_pay.config (key, value) values (%s, %s) "
                        "on conflict (key) do update set value = excluded.value",
                        [key, value],
                    )
                else:
                    cursor.execute("delete from store_pay.config where key = %s", [key])
        self.stdout.write("store_pay: Razorpay keys in step.")
