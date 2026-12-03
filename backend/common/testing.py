"""Helpers for the test suite."""

import unittest

from django.db import connection

# The project targets PostgreSQL. A handful of tests exercise Postgres-only behaviour
# (query plans, COPY, ON CONFLICT batching, GROUPING SETS rollups, real row locks) and
# cannot run on the SQLite used by a plain `manage.py test`. Run them with:
#     USE_POSTGRES_FOR_TESTS=1 POSTGRES_USER=postgres POSTGRES_PASSWORD=... python manage.py test
requires_postgres = unittest.skipUnless(
    connection.vendor == "postgresql",
    "requires PostgreSQL (set USE_POSTGRES_FOR_TESTS=1 to run it)",
)


def seed_sellable_stock(variant, city, quantity, *, reason="INITIAL_STOCK"):
    """Seed stock into the city row that checkout and availability read."""
    from inventory.models import StockBalance
    from inventory.services import (
        INDIA_STOCK_ID,
        apply_stock_movement,
        india_stock_city,
        sales_stock_city,
    )

    stock_city_id = sales_stock_city(getattr(city, "id", city))
    if stock_city_id == INDIA_STOCK_ID:
        # The shared India row is a City that only exists once something creates it.
        india_stock_city()
    apply_stock_movement(
        variant=variant,
        city_id=stock_city_id,
        quantity_change=quantity,
        reason=reason,
    )
    return StockBalance.objects.get(city_id=stock_city_id, variant=variant)
