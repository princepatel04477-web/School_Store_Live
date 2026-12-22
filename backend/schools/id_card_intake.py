"""
Finish ID card requests that Supabase saved.

On the live store a teacher's request is written by SQL (supabase/store_idcards.sql: store_pay.idcard_send),
which cannot copy photos, make PDFs or send email. Those rows start as INTAKE, the database default of
print_status. This does the rest of what IdCardRequestViewSet.create does: fix the template and photos,
record the submission, queue the emails and queue the PDF.

Older requests are LEGACY and are never touched.
"""

import logging

from django.db import transaction

from .models import IdCardRequest, IdCardRequestStatusEvent, IdCardRequestStudent, IdCardTemplate

logger = logging.getLogger(__name__)

SUBMITTED_NOTE = "Student ID card request submitted."
CANCELLED_NOTE = "Cancelled before the PDF was made."


def intake_request(req_id) -> bool:
    """Returns True when this call did the work. Safe to run twice, or in two workers at once."""
    from .id_card_notifications import create_notification_events_for_request, enqueue_notification_events
    from .id_card_printing import enqueue_print, snapshot_student_portrait
    from .id_cards import _card_details

    with transaction.atomic():
        req = (
            IdCardRequest.objects.select_for_update(of=("self",), skip_locked=True)
            .filter(pk=req_id, print_status=IdCardRequest.PrintStatus.INTAKE)
            .select_related("school")
            .first()
        )
        if req is None:
            return False

        if not req.status_events.filter(from_status="").exists():
            event = IdCardRequestStatusEvent.objects.create(
                request=req, from_status="", to_status=IdCardRequest.Status.NEW,
                note=req.note or SUBMITTED_NOTE, changed_by_id=req.sent_by_id, changed_by_name=req.sent_by_name,
            )
            # It happened when the teacher sent it, before any later status change.
            IdCardRequestStatusEvent.objects.filter(pk=event.pk).update(created_at=req.created_at)
        if req.status_changed_at is None:
            req.status_changed_by_id = req.sent_by_id
            req.status_changed_at = req.created_at

        changed = ["print_status", "print_error", "template", "status_changed_by", "status_changed_at", "updated_at"]
        if req.status == IdCardRequest.Status.CANCELLED:
            req.print_status = IdCardRequest.PrintStatus.FAILED
            req.print_error = CANCELLED_NOTE
            req.save(update_fields=changed)
            return True

        rows = IdCardRequestStudent.objects.filter(request=req).defer("teacher_portrait")
        for row in rows.select_related("student", "student__grade"):
            row.photo_pinned = True
            if row.student is not None:
                # What was sent wins; this only adds card fields the SQL did not write.
                row.details = {**_card_details(row.student), **(row.details or {})}
            row.save(update_fields=["photo_pinned", "details"])
            if (row.details or {}).get("has_photo"):
                snapshot_student_portrait(row)

        req.template = IdCardTemplate.objects.filter(
            school_id=req.school_id, card_type=IdCardTemplate.CardType.STUDENT, is_active=True
        ).first()
        req.print_status = (
            IdCardRequest.PrintStatus.PENDING if req.template else IdCardRequest.PrintStatus.NEEDS_TEMPLATE
        )
        req.save(update_fields=changed)

        sender = req.sent_by
        enqueue_notification_events(
            create_notification_events_for_request(req, teacher_email=(sender.email if sender else "") or "")
        )
        if req.template:
            transaction.on_commit(lambda pk=req.pk: enqueue_print(pk))
    return True


def intake_waiting(limit: int = 50) -> int:
    """Pick up waiting requests, oldest first. One that fails is logged and tried again next time."""
    waiting = IdCardRequest.objects.filter(print_status=IdCardRequest.PrintStatus.INTAKE)
    done = 0
    for pk in list(waiting.order_by("created_at").values_list("pk", flat=True)[:limit]):
        try:
            done += intake_request(pk)
        except Exception:
            logger.exception("Could not pick up ID card request %s; it will be tried again", pk)
    return done
