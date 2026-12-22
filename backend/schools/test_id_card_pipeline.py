"""Comprehensive tests for ID card templates (Prompt 3), PDF printing (Prompt 4),
and Google Workspace SMTP confirmation outbox (Prompt 5).
"""

import io
import shutil
import smtplib
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from PIL import Image
from pypdf import PdfReader, PdfWriter
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

from accounts.models import User

from .id_card_notifications import send_notification_event
from .models import (
    City,
    IdCardNotificationEvent,
    IdCardRequest,
    IdCardTemplate,
    School,
    Student,
)
from .tasks import recover_id_card_notifications
from .test_teacher_portal import jpeg, login

MEDIA = Path(tempfile.mkdtemp(prefix="id-pipeline-media-"))


def _make_png(size=(700, 1060), color=(20, 80, 140)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, format="PNG")
    return SimpleUploadedFile("design.png", buf.getvalue(), content_type="image/png")


def _make_multipage_pdf(pages=2):
    buf = io.BytesIO()
    c = canvas.Canvas(buf, pagesize=(58 * mm, 90 * mm))
    for i in range(pages):
        c.setFont("Helvetica", 12)
        c.drawString(10, 40, f"Template page {i + 1}")
        c.showPage()
    c.save()
    return SimpleUploadedFile("card.pdf", buf.getvalue(), content_type="application/pdf")


@override_settings(
    MEDIA_ROOT=MEDIA,
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    EMAIL_NOTIFICATIONS_ENABLED=True,
    CELERY_TASK_ALWAYS_EAGER=True,
    CELERY_TASK_EAGER_PROPAGATES=True,
    DEFAULT_FROM_EMAIL="idcards@example.org",
    APP_PUBLIC_URL="https://app.example.org",
)
class IdCardTemplatePrintingNotificationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.city = City.objects.create(name="Vadodara", code="VAD")
        cls.school_a = School.objects.create(
            city=cls.city,
            name="Sunrise Public School",
            code="SPS",
            id_card_notification_emails="cards@sunrise.edu, office@sunrise.edu",
        )
        cls.school_b = School.objects.create(
            city=cls.city,
            name="Riverdale Academy",
            code="RDA",
            contact_email="admin@riverdale.edu",
        )

        cls.boss = User.objects.create_user(username="p_boss", password="x", role=User.Role.BOSS)
        cls.office = User.objects.create_user(username="p_office", password="x", role=User.Role.ID_OFFICE)
        cls.rep_a = User.objects.create_user(
            username="p_rep_a", password="x", role=User.Role.SCHOOL_ADMIN, school=cls.school_a, city=cls.city
        )
        cls.teacher_a = User.objects.create_user(
            username="p_teacher_a", password="x", role=User.Role.TEACHER,
            school=cls.school_a, city=cls.city, first_name="Meera", email="meera@sunrise.edu"
        )
        cls.teacher_b = User.objects.create_user(
            username="p_teacher_b", password="x", role=User.Role.TEACHER,
            school=cls.school_b, city=cls.city, first_name="Kiran", email="kiran@riverdale.edu"
        )
        cls.parent = User.objects.create_user(username="p_parent", password="x", role=User.Role.PARENT)

        cls.student_a = Student.objects.create(
            name="Diya Patel",
            gr_number="SPS-101",
            class_name="Class 4",
            section="A",
            gender="FEMALE",
            blood_group="A+",
            father_name="Nitin Patel",
            roster_phone="9876543210",
            address="12 Park Lane, Vadodara",
            school=cls.school_a,
            city=cls.city,
        )
        cls.student_b = Student.objects.create(
            name="Aarav Mehta with a Very Long Name for Overflow Testing",
            gr_number="RDA-202",
            class_name="Class 8",
            section="B",
            gender="MALE",
            blood_group="B+",
            school=cls.school_b,
            city=cls.city,
        )

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        mail.outbox.clear()

    def _create_and_activate_template(self, client, school, card_type, name, artwork=None, back_artwork=None, orientation="PORTRAIT", page=1):
        dims = {"width_mm": "85.60", "height_mm": "53.98"} if orientation == "LANDSCAPE" else {"width_mm": "53.98", "height_mm": "85.60"}
        res = client.post(
            "/api/id-card-templates/",
            {
                "school": str(school.pk),
                "card_type": card_type,
                "name": name,
                "orientation": orientation,
                **dims,
                "bleed_mm": "2.00",
                "safe_margin_mm": "3.00",
            },
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        tid = res.data["id"]
        if artwork is not None:
            up = client.post(
                f"/api/id-card-templates/{tid}/artwork/",
                {"side": "front", "file": artwork, "page": page},
                format="multipart",
            )
            self.assertEqual(up.status_code, 200, up.data)
        if back_artwork is not None:
            up_b = client.post(
                f"/api/id-card-templates/{tid}/artwork/",
                {"side": "back", "file": back_artwork, "page": 2 if page == 1 else 1},
                format="multipart",
            )
            self.assertEqual(up_b.status_code, 200, up_b.data)
        act = client.post(f"/api/id-card-templates/{tid}/activate/")
        self.assertEqual(act.status_code, 200, act.data)
        return act.data

    def test_template_scoping_versioning_and_invalid_uploads(self):
        rep_a = login(self.rep_a)
        boss = login(self.boss)
        # School A rep cannot create template for School B
        denied = rep_a.post(
            "/api/id-card-templates/",
            {"school": str(self.school_b.pk), "card_type": "STUDENT", "name": "Intrude"},
            format="json",
        )
        self.assertEqual(denied.status_code, 403)
        # Parent cannot access templates at all
        self.assertEqual(login(self.parent).get("/api/id-card-templates/").status_code, 403)

        # Create draft v1 for School A with multi-page PDF and verify page count
        t1 = rep_a.post(
            "/api/id-card-templates/",
            {"school": str(self.school_a.pk), "card_type": "STUDENT", "name": "SPS Student 2026"},
            format="json",
        ).data
        self.assertEqual(t1["version"], 1)

        # Reject invalid non-image/non-PDF upload
        bad = rep_a.post(
            f"/api/id-card-templates/{t1['id']}/artwork/",
            {"side": "front", "file": SimpleUploadedFile("bad.txt", b"not artwork", content_type="text/plain")},
            format="multipart",
        )
        self.assertEqual(bad.status_code, 400)

        # Upload 2-page PDF and select page 2 for back
        up_front = rep_a.post(
            f"/api/id-card-templates/{t1['id']}/artwork/",
            {"side": "front", "file": _make_multipage_pdf(2), "page": 1},
            format="multipart",
        )
        self.assertEqual(up_front.status_code, 200, up_front.data)
        self.assertEqual(up_front.data["front_page_count"], 2)

        # Artwork preview serves private PNG with nosniff
        art = rep_a.get(f"/api/id-card-templates/{t1['id']}/artwork/front/")
        self.assertEqual(art.status_code, 200)
        self.assertEqual(art["Content-Type"], "image/png")
        self.assertEqual(art["X-Content-Type-Options"], "nosniff")
        self.assertEqual(login(self.teacher_b).get(f"/api/id-card-templates/{t1['id']}/artwork/front/").status_code, 404)

        # Sample PDF preview works
        prev = rep_a.get(f"/api/id-card-templates/{t1['id']}/preview-pdf/")
        self.assertEqual(prev.status_code, 200)
        self.assertEqual(prev["Content-Type"], "application/pdf")

        # Activate v1 -> locked from edits; clone creates draft v2; activating v2 archives v1
        self.assertEqual(rep_a.post(f"/api/id-card-templates/{t1['id']}/activate/").status_code, 200)
        self.assertEqual(rep_a.patch(f"/api/id-card-templates/{t1['id']}/", {"name": "Mutated"}, format="json").status_code, 400)
        t2 = boss.post(f"/api/id-card-templates/{t1['id']}/clone/").data
        self.assertEqual(t2["version"], 2)
        self.assertEqual(t2["status"], "DRAFT")
        boss.post(f"/api/id-card-templates/{t2['id']}/activate/")
        self.assertEqual(IdCardTemplate.objects.get(pk=t1["id"]).status, "ARCHIVED")
        self.assertTrue(IdCardTemplate.objects.get(pk=t2["id"]).is_active)

    @override_settings(ID_CARD_OFFICE_EMAIL="office@example.com", EMAIL_REPLY_TO="office@example.com")
    def test_end_to_end_pdf_generation_snapshot_batch_and_email_outbox(self):
        office = login(self.office)
        teacher_a = login(self.teacher_a)
        teacher_b = login(self.teacher_b)

        # Upload student photo for School A
        teacher_a.post(f"/api/students/{self.student_a.pk}/photo/", {"photo": jpeg(), "consent": "1"}, format="multipart")

        # Independent templates for School A (portrait student & landscape teacher) and School B (student)
        tpl_a_stu = self._create_and_activate_template(office, self.school_a, "STUDENT", "SPS Stu", artwork=_make_png(), orientation="PORTRAIT")
        tpl_a_tch = self._create_and_activate_template(office, self.school_a, "TEACHER", "SPS Staff", artwork=_make_png((1060, 700)), orientation="LANDSCAPE")
        tpl_b_stu = self._create_and_activate_template(office, self.school_b, "STUDENT", "RDA Stu", artwork=_make_png((700, 1060), (140, 20, 40)), orientation="PORTRAIT")

        # Submit Student A request
        with self.captureOnCommitCallbacks(execute=True):
            res_a = teacher_a.post("/api/id-card-requests/", {"student_ids": [str(self.student_a.pk)], "note": "Batch A"}, format="json")
        self.assertEqual(res_a.status_code, 201, res_a.data)
        req_a = IdCardRequest.objects.get(pk=res_a.data["id"])
        self.assertEqual(str(req_a.template_id), tpl_a_stu["id"])
        self.assertEqual(req_a.print_status, "READY")
        self.assertEqual(req_a.print_page_count, 2)  # front + back

        # A new photo on the student does not change what was submitted.
        row_a = req_a.students.first()
        pinned = row_a.portrait_snapshot.name
        teacher_a.post(f"/api/students/{self.student_a.pk}/photo/", {"photo": jpeg(), "consent": "1"}, format="multipart")
        row_a.refresh_from_db()
        self.assertEqual(row_a.portrait_snapshot.name, pinned)
        self.assertTrue(bool(row_a.portrait_snapshot))
        snap_resp = office.get(f"/api/id-card-requests/{req_a.pk}/rows/{row_a.pk}/photo/")
        self.assertEqual(snap_resp.status_code, 200)

        # Verify PDF physical page dimensions (53.98 + 4mm bleed = 57.98mm x 89.60mm)
        pdf_a = office.get(f"/api/id-card-requests/{req_a.pk}/pdf/")
        self.assertEqual(pdf_a.status_code, 200)
        self.assertEqual(pdf_a["Content-Type"], "application/pdf")
        reader_a = PdfReader(io.BytesIO(b"".join(pdf_a.streaming_content)))
        self.assertEqual(len(reader_a.pages), 2)
        w_mm = float(reader_a.pages[0].mediabox.width) * 25.4 / 72.0
        h_mm = float(reader_a.pages[0].mediabox.height) * 25.4 / 72.0
        self.assertAlmostEqual(w_mm, 57.98, delta=0.5)
        self.assertAlmostEqual(h_mm, 89.60, delta=0.5)

        # Verify confirmation email outbox sent to school recipients + submitting teacher,
        # and contains NO sensitive card fields (DOB, blood group, address, phone).
        self.assertEqual(req_a.notifications.filter(status="SENT").count(), 4)
        self.assertTrue(req_a.notifications.filter(recipient_role="OFFICE", recipient_email="office@example.com", status="SENT").exists())
        recipients = {m.to[0] for m in mail.outbox}
        self.assertEqual(recipients, {"cards@sunrise.edu", "office@sunrise.edu", "meera@sunrise.edu", "office@example.com"})
        self.assertTrue(all(message.reply_to == ["office@example.com"] for message in mail.outbox))
        sample_body = mail.outbox[0].body
        self.assertIn(req_a.request_number, sample_body)
        self.assertIn("Sunrise Public School", sample_body)
        self.assertNotIn("9876543210", sample_body)
        self.assertNotIn("12 Park Lane", sample_body)
        self.assertNotIn("A+", sample_body)

        # Submit Teacher A card (landscape template)
        with self.captureOnCommitCallbacks(execute=True):
            res_t = teacher_a.post(
                "/api/id-card-requests/teacher/",
                dict(
                    school=str(self.school_a.pk),
                    name="Meera Joshi",
                    designation="Physics Teacher",
                    phone="9898989898",
                    qualification="M.Sc.",
                    joining_date="2021-07-01",
                    photo=jpeg(),
                ),
                format="multipart",
            )
        self.assertEqual(res_t.status_code, 201, res_t.data)
        req_t = IdCardRequest.objects.get(pk=res_t.data["id"])
        self.assertEqual(str(req_t.template_id), tpl_a_tch["id"])
        self.assertEqual(req_t.print_status, "READY")

        # Submit Student B request
        with self.captureOnCommitCallbacks(execute=True):
            res_b = teacher_b.post("/api/id-card-requests/", {"student_ids": [str(self.student_b.pk)]}, format="json")
        self.assertEqual(res_b.status_code, 201, res_b.data)
        req_b = IdCardRequest.objects.get(pk=res_b.data["id"])
        self.assertEqual(str(req_b.template_id), tpl_b_stu["id"])
        self.assertEqual(req_b.print_status, "READY")

        # Batch PDF merges all three ready requests (2+2+2 = 6 pages)
        batch_resp = office.post(
            "/api/id-card-requests/batch-pdf/",
            {"request_ids": [str(req_a.pk), str(req_t.pk), str(req_b.pk)]},
            format="json",
        )
        self.assertEqual(batch_resp.status_code, 200)
        self.assertEqual(int(batch_resp["X-Print-Page-Count"]), 6)

        # Teachers cannot download print PDFs
        self.assertEqual(teacher_a.get(f"/api/id-card-requests/{req_a.pk}/pdf/").status_code, 403)

        # Status transition records actor and audit event
        st_resp = office.post(f"/api/id-card-requests/{req_a.pk}/status/", {"status": "PRINTING", "office_note": "On press"}, format="json")
        self.assertEqual(st_resp.status_code, 200, st_resp.data)
        self.assertEqual(st_resp.data["status_changed_by_name"], "p_office")
        self.assertGreaterEqual(len(st_resp.data["status_events"]), 2)

        # Already printing: a new version needs a reason, and the printed one stays available
        self.assertEqual(office.post(f"/api/id-card-requests/{req_a.pk}/generate-pdf/", {}, format="json").status_code, 400)
        regen = office.post(f"/api/id-card-requests/{req_a.pk}/generate-pdf/", {"reason": "Colour fix"}, format="json")
        self.assertEqual(regen.status_code, 200, regen.data)
        self.assertEqual(regen.data["print_version"], 2)

    def test_missing_template_blocks_printing_and_legacy_still_works(self):
        teacher_b = login(self.teacher_b)
        office = login(self.office)
        # No active template for School B
        with self.captureOnCommitCallbacks(execute=True):
            res = teacher_b.post("/api/id-card-requests/", {"student_ids": [str(self.student_b.pk)]}, format="json")
        self.assertEqual(res.status_code, 201)
        req_id = res.data["id"]
        self.assertEqual(res.data["print_status"], "NEEDS_TEMPLATE")

        # Non-legacy request cannot move to PRINTING until PDF is generated
        blocked = office.post(f"/api/id-card-requests/{req_id}/status/", {"status": "PRINTING"}, format="json")
        self.assertEqual(blocked.status_code, 400)

        # Legacy request (print_status=LEGACY) stays usable
        IdCardRequest.objects.filter(pk=req_id).update(print_status="LEGACY")
        ok = office.post(f"/api/id-card-requests/{req_id}/status/", {"status": "PRINTING"}, format="json")
        self.assertEqual(ok.status_code, 200)

    def test_smtp_failure_ambiguous_disconnect_and_operator_retry(self):
        teacher_a = login(self.teacher_a)
        office = login(self.office)

        # 1. Genuine SMTP failure does NOT lose the submitted request!
        with patch("django.core.mail.EmailMultiAlternatives.send", side_effect=smtplib.SMTPException("Relay rejected")):
            with self.captureOnCommitCallbacks(execute=True):
                res = teacher_a.post("/api/id-card-requests/", {"student_ids": [str(self.student_a.pk)]}, format="json")
        self.assertEqual(res.status_code, 201)
        req = IdCardRequest.objects.get(pk=res.data["id"])
        evt = req.notifications.first()
        self.assertEqual(evt.status, "FAILED")
        self.assertIn("Relay rejected", evt.last_error)

        # Operator retry succeeds
        retry_res = office.post(f"/api/id-card-requests/{req.pk}/notifications/{evt.pk}/retry/", {}, format="json")
        self.assertEqual(retry_res.status_code, 200, retry_res.data)
        self.assertEqual(retry_res.data["status"], "SENT")

        # 2. Ambiguous disconnect marks AMBIGUOUS and refuses silent resend unless forced
        evt2 = IdCardNotificationEvent.objects.create(
            request=req,
            event_key=f"ambig:{req.pk}",
            recipient_email="check@sunrise.edu",
            recipient_role="SCHOOL",
            status="QUEUED",
        )
        with patch("django.core.mail.EmailMultiAlternatives.send", side_effect=smtplib.SMTPServerDisconnected("Dropped")):
            send_notification_event(str(evt2.pk))
        evt2.refresh_from_db()
        self.assertEqual(evt2.status, "AMBIGUOUS")
        refused = office.post(f"/api/id-card-requests/{req.pk}/notifications/{evt2.pk}/retry/", {}, format="json")
        self.assertEqual(refused.status_code, 400)

        # 3. Recovery task sends missed QUEUED event
        evt3 = IdCardNotificationEvent.objects.create(
            request=req,
            event_key=f"missed:{req.pk}",
            recipient_email="recover@sunrise.edu",
            recipient_role="SCHOOL",
            status="QUEUED",
        )
        recover_id_card_notifications()
        evt3.refresh_from_db()
        self.assertEqual(evt3.status, "SENT")

    def test_school_notification_recipients_validation(self):
        office = login(self.office)
        bad = office.patch(
            f"/api/id-office/schools/{self.school_a.pk}/",
            {"id_card_notification_emails": "not-an-email"},
            format="json",
        )
        self.assertEqual(bad.status_code, 400)
        good = office.patch(
            f"/api/id-office/schools/{self.school_a.pk}/",
            {"id_card_notification_emails": "one@sunrise.edu, two@sunrise.edu"},
            format="json",
        )
        self.assertEqual(good.status_code, 200)
        self.assertEqual(good.data["id_card_notification_emails"], "one@sunrise.edu, two@sunrise.edu")
