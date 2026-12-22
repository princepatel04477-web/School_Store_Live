"""
Google Workspace SMTP relay transactional confirmation emails for ID card requests (Prompt 5).

Docs: https://support.google.com/a/answer/2956491
- Uses Django email facilities configured for smtp-relay.gmail.com:587 (STARTTLS).
- Persists one IdCardNotificationEvent per (request, recipient_email) atomically with request creation.
- Enqueues delivery only after transaction commit via transaction.on_commit().
- Tracks QUEUED / SENDING / SENT / FAILED / AMBIGUOUS / SKIPPED states, bounded retries, and configurable throttling.
- Never includes student portraits or sensitive personal fields in email bodies.
"""

from datetime import timedelta
import logging
import re
import smtplib
import time

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives, get_connection
from django.core.validators import validate_email
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.db.models import F, Q
from django.utils import timezone

from .models import IdCardNotificationEvent, IdCardRequest

logger = logging.getLogger(__name__)

_SPLIT_RE = re.compile(r"[\s,;]+")
# Longer than EMAIL_TIMEOUT allows one message to take.
SENDING_TIMEOUT = timedelta(minutes=10)


def parse_notification_emails(raw: str) -> list[str]:
    """Parse and validate a comma/newline separated list of recipient emails."""
    seen = set()
    out = []
    for part in _SPLIT_RE.split(raw or ""):
        addr = part.strip().lower()
        if not addr or addr in seen:
            continue
        try:
            validate_email(addr)
        except DjangoValidationError:
            continue
        seen.add(addr)
        out.append(addr)
    return out


def _check_throttle() -> bool:
    """Simple minute-window rate limiter protecting Google Workspace relay quotas."""
    limit = int(getattr(settings, "EMAIL_RATE_LIMIT_PER_MINUTE", 30))
    if limit <= 0:
        return True
    bucket = int(time.time() // 60)
    key = f"id_card_email_rate:{bucket}"
    try:
        cache.add(key, 0, timeout=75)
        return cache.incr(key) <= limit  # one step, so parallel workers cannot both take the last slot
    except Exception:
        # Cache outage should not lose confirmation emails
        return True


def create_notification_events_for_request(req: IdCardRequest, teacher_email: str = "") -> list[IdCardNotificationEvent]:
    """Persist outbox events atomically with the newly created ID card request."""
    recipients: list[tuple[str, str]] = []
    raw_school_emails = getattr(req.school, "id_card_notification_emails", "") or ""
    for addr in parse_notification_emails(raw_school_emails):
        recipients.append((addr, IdCardNotificationEvent.RecipientRole.SCHOOL))

    # Fallback to school contact_email when no explicit ID card notification list is configured
    if not recipients and req.school.contact_email:
        for addr in parse_notification_emails(req.school.contact_email):
            recipients.append((addr, IdCardNotificationEvent.RecipientRole.SCHOOL))

    if teacher_email:
        for addr in parse_notification_emails(teacher_email):
            if all(existing != addr for existing, _ in recipients):
                recipients.append((addr, IdCardNotificationEvent.RecipientRole.TEACHER))

    for addr in parse_notification_emails(getattr(settings, "ID_CARD_OFFICE_EMAIL", "")):
        if all(existing != addr for existing, _ in recipients):
            recipients.append((addr, IdCardNotificationEvent.RecipientRole.OFFICE))

    events = []
    max_attempts = int(getattr(settings, "EMAIL_MAX_RETRIES", 3))
    for addr, role in recipients:
        event_key = f"idreq:{req.pk}:{role.lower()}:{addr}"
        try:
            with transaction.atomic():
                evt, created = IdCardNotificationEvent.objects.get_or_create(
                    event_key=event_key,
                    defaults={
                        "request": req,
                        "recipient_email": addr,
                        "recipient_role": role,
                        "status": IdCardNotificationEvent.Status.QUEUED,
                        "max_attempts": max_attempts,
                    },
                )
                if created:
                    events.append(evt)
        except IntegrityError:
            pass
    return events


def _sender_problem() -> str:
    """The relay only accepts a real sender, so say what is missing instead of trying."""
    if settings.EMAIL_BACKEND.endswith("smtp.EmailBackend") and (
        "@" not in settings.DEFAULT_FROM_EMAIL or settings.DEFAULT_FROM_EMAIL.rstrip("> ").endswith(".local")
    ):
        return "Sender address is not set up. Set DEFAULT_FROM_EMAIL to an address the relay allows."
    return ""


def _build_confirmation_email(evt: IdCardNotificationEvent) -> EmailMultiAlternatives:
    req = evt.request
    card_type = "Teacher ID card" if req.teacher_card else "Student ID card"
    card_label = f"{req.student_count} {card_type}{'s' if req.student_count != 1 else ''}"
    base_url = getattr(settings, "APP_PUBLIC_URL", "http://localhost:5173").rstrip("/")
    office = evt.recipient_role == IdCardNotificationEvent.RecipientRole.OFFICE
    tracking_url = f"{base_url}/{'id-office' if office else 'teacher/cards'}/request/{req.pk}"
    date_text = timezone.localtime(req.created_at).strftime("%d %b %Y, %I:%M %p")
    from_email = getattr(settings, "DEFAULT_FROM_EMAIL", "idcards@schoolstore.local")
    reply_to = getattr(settings, "EMAIL_REPLY_TO", "")

    subject = f"ID Card Request Received - {req.request_number} ({req.school.name})"
    text_body = (
        f"Hello,\n\n"
        f"A new ID card request has been received.\n\n"
        f"School: {req.school.name}\n"
        f"Request Number: {req.request_number}\n"
        f"Date: {date_text}\n"
        f"Cards: {card_label}\n"
        f"Status: Received\n\n"
        f"Track this request (sign-in required):\n{tracking_url}\n\n"
        f"Note: Student portraits and personal card details are never sent by email.\n"
    )
    headers = {"X-Id-Card-Request": req.request_number}
    msg = EmailMultiAlternatives(
        subject=subject,
        body=text_body,
        from_email=from_email,
        to=[evt.recipient_email],
        reply_to=[reply_to] if reply_to else None,
        headers=headers,
    )
    return msg


def send_notification_event(event_id: str, *, force: bool = False) -> IdCardNotificationEvent | None:
    """Send one persisted outbox event with throttling and honest error classification."""
    if not getattr(settings, "EMAIL_NOTIFICATIONS_ENABLED", True):
        IdCardNotificationEvent.objects.filter(pk=event_id, status=IdCardNotificationEvent.Status.QUEUED).update(
            status=IdCardNotificationEvent.Status.SKIPPED,
            last_error="Email notifications are disabled by configuration.",
            updated_at=timezone.now(),
        )
        return IdCardNotificationEvent.objects.filter(pk=event_id).first()

    with transaction.atomic():
        evt = (
            IdCardNotificationEvent.objects.select_for_update()
            .select_related("request", "request__school")
            .filter(pk=event_id)
            .first()
        )
        if not evt:
            return None
        Status = IdCardNotificationEvent.Status
        if evt.status == Status.SENT:
            return evt
        if evt.status == Status.SENDING:
            # Another worker holds it. If that worker died, nobody knows whether the relay took it.
            if evt.updated_at < timezone.now() - SENDING_TIMEOUT:
                evt.status = Status.AMBIGUOUS
                evt.last_error = "Sending was interrupted. Check the inbox before resending."
                evt.save(update_fields=["status", "last_error", "updated_at"])
            return evt
        if evt.status in (Status.AMBIGUOUS, Status.SKIPPED) and not force:
            return evt
        if evt.attempts >= evt.max_attempts:
            if not force:
                evt.status = Status.FAILED
                evt.save(update_fields=["status", "updated_at"])
                return evt
            evt.max_attempts = evt.attempts + 1  # the operator asked for one more try
        if not _check_throttle():
            evt.status = Status.QUEUED
            evt.next_retry_at = timezone.now() + timedelta(seconds=60)
            evt.last_error = "Waiting: the email limit per minute was reached."
            evt.save(update_fields=["status", "max_attempts", "next_retry_at", "last_error", "updated_at"])
            return evt
        # Claimed before sending, so a second worker or the recovery task cannot send it too.
        evt.status = Status.SENDING
        evt.attempts += 1
        evt.save(update_fields=["status", "attempts", "max_attempts", "updated_at"])

    connection = None
    handed_over = False
    try:
        problem = _sender_problem()
        if problem:
            raise RuntimeError(problem)
        # Connect first: a failure here means nothing was sent, so it is safe to try again.
        connection = get_connection(fail_silently=False)
        connection.open()
        msg = _build_confirmation_email(evt)
        msg.connection = connection
        handed_over = True
        if not msg.send(fail_silently=False):
            raise RuntimeError("The mail server accepted 0 messages.")
        evt.status = Status.SENT
        evt.sent_at = timezone.now()
        evt.last_error = ""
        evt.next_retry_at = None
    except Exception as exc:
        # A connection lost while handing over: the relay may already have accepted the message.
        if handed_over and isinstance(exc, (smtplib.SMTPServerDisconnected, TimeoutError, ConnectionError)):
            logger.warning("Ambiguous SMTP result for event %s: %s", evt.pk, exc)
            evt.status = Status.AMBIGUOUS
            evt.last_error = f"Uncertain result, check the inbox before resending: {exc}"[:500]
            evt.next_retry_at = None
        else:
            logger.warning("SMTP send failed for event %s: %s", evt.pk, exc)
            evt.status = Status.FAILED
            evt.last_error = (str(exc) or exc.__class__.__name__)[:500]
            retry = evt.attempts < evt.max_attempts
            evt.next_retry_at = timezone.now() + timedelta(minutes=2 * evt.attempts) if retry else None
    finally:
        if connection is not None:
            try:
                connection.close()
            except Exception as exc:
                logger.info("Closing the mail connection failed: %s", exc)

    evt.save(update_fields=["status", "sent_at", "last_error", "next_retry_at", "updated_at"])
    return evt


def due_notifications():
    """Events the worker missed, plus failed ones whose retry time has come."""
    now = timezone.now()
    Status = IdCardNotificationEvent.Status
    return IdCardNotificationEvent.objects.filter(
        Q(status=Status.QUEUED) & (Q(next_retry_at=None) | Q(next_retry_at__lte=now))
        | Q(status=Status.FAILED, attempts__lt=F("max_attempts")) & (Q(next_retry_at=None) | Q(next_retry_at__lte=now))
        | Q(status=Status.SENDING, updated_at__lt=now - SENDING_TIMEOUT)
    ).order_by("created_at")


def enqueue_notification_events(events: list[IdCardNotificationEvent]) -> None:
    """Enqueue Celery delivery after DB transaction commits."""
    if not events:
        return
    ids = [str(e.pk) for e in events]

    def _dispatch():
        from .tasks import send_id_card_notification

        for eid in ids:
            try:
                send_id_card_notification.delay(eid)
            except Exception as exc:
                logger.warning("Could not enqueue notification %s (recovery task will pick it up): %s", eid, exc)

    transaction.on_commit(_dispatch)
