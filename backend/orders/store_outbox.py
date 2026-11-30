"""Follow-up jobs queued by the Supabase payment functions (supabase/store_pay.sql).

When Supabase processes a payment it cannot start Celery tasks, so it writes the same jobs
Django would have queued after commit into store_pay.outbox. This runs them with the existing
Python code, oldest first. It does nothing on a database without the store_pay schema.
"""

import json
import logging

from django.db import connection, transaction

logger = logging.getLogger(__name__)

BATCH = 50
MAX_TRIES = 5


def has_outbox() -> bool:
    if connection.vendor != "postgresql":
        return False
    with connection.cursor() as cur:
        cur.execute("select to_regclass('store_pay.outbox') is not null")
        return bool(cur.fetchone()[0])


def run_job(kind: str, order_id: str, data: dict) -> None:
    from . import tasks

    if kind == "refresh_order_summary":
        tasks.refresh_order_summary(order_id)
    elif kind == "send_order_status_push":
        tasks.send_order_status_push(order_id, data.get("status", ""))
    elif kind == "send_order_confirmation":
        tasks.send_order_confirmation(order_id)
    elif kind == "release_expired_reservation":
        # Django queues this with countdown=15 minutes; Supabase gives the time it is due.
        from django.utils.dateparse import parse_datetime

        run_at = parse_datetime(data.get("run_at") or "")
        if run_at:
            tasks.release_expired_reservation.apply_async(args=[order_id], eta=run_at)
        else:
            tasks.release_expired_reservation.delay(order_id)
    elif kind == "invalidate_catalog_cache":
        # A catalogue edit made on Supabase (supabase/store_writes.sql): Django's cached lists go stale otherwise.
        from common.cache_utils import invalidate_catalog_cache

        invalidate_catalog_cache()
    elif kind == "process_customisation_image":
        # Django queues this after commit for every uploaded photo on a new order line.
        from .image_tasks import process_customisation_image

        process_customisation_image.delay(data["item"], data["key"])
    else:
        raise ValueError(f"unknown outbox job {kind!r}")


def run_outbox(batch: int = BATCH) -> dict:
    """Run up to `batch` pending jobs. Each job is locked while it runs, so two workers never share one."""
    if not has_outbox():
        return {"done": 0, "failed": 0}
    done = failed = 0
    last_id = 0  # each job is tried at most once per run; a failed one waits for the next run
    for _ in range(batch):
        with transaction.atomic():
            with connection.cursor() as cur:
                cur.execute(
                    "select id, kind, order_id, data from store_pay.outbox "
                    "where done_at is null and tries < %s and id > %s order by id limit 1 for update skip locked",
                    [MAX_TRIES, last_id],
                )
                row = cur.fetchone()
                if row is None:
                    break
                job_id, kind, order_id, data = row
                last_id = job_id
                if isinstance(data, (str, bytes)):  # jsonb arrives as text through Django's connection
                    data = json.loads(data)
                try:
                    with transaction.atomic():
                        run_job(kind, str(order_id), data or {})
                except Exception as exc:  # noqa: BLE001  (recorded and retried next run)
                    failed += 1
                    logger.warning("store outbox job %s (%s) failed: %s", job_id, kind, exc)
                    cur.execute(
                        "update store_pay.outbox set tries = tries + 1, last_error = %s where id = %s",
                        [str(exc)[:500], job_id],
                    )
                else:
                    done += 1
                    cur.execute("update store_pay.outbox set done_at = now(), tries = tries + 1 where id = %s", [job_id])
    return {"done": done, "failed": failed}
