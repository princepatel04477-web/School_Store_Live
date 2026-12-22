"""Print output, versions, sheets, privacy and email safety for ID card requests. Synthetic data only."""

import io
import shutil
import smtplib
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from unittest import skipUnless
from unittest.mock import patch

import pypdfium2
from django.core import mail
from django.core.cache import cache
from django.core.files.base import ContentFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image
from pypdf import PdfReader
from reportlab.lib.units import mm

from accounts.models import User
from orders.photo_files import delete_student_photos

from . import id_card_printing as printing
from .id_card_notifications import (
    _build_confirmation_email,
    create_notification_events_for_request,
    due_notifications,
    send_notification_event,
)
from .id_card_templates import render_pdf_page
from .models import (
    City,
    IdCardNotificationEvent,
    IdCardPrintArtifact,
    IdCardRequest,
    IdCardRequestStudent,
    IdCardTemplate,
    School,
    Student,
)
from .tasks import generate_id_card_pdf, purge_id_card_print_files, recover_id_card_prints
from .test_teacher_portal import jpeg, login

MEDIA = Path(tempfile.mkdtemp(prefix="id-printing-media-"))


def png(color, size=(685, 1058)):
    buf = io.BytesIO()
    Image.new("RGB", size, color).save(buf, "PNG")
    return ContentFile(buf.getvalue(), "art.png")


@override_settings(
    MEDIA_ROOT=MEDIA, DEFAULT_FROM_EMAIL="idcards@example.org", APP_PUBLIC_URL="https://app.example.org",
    ID_CARD_OFFICE_EMAIL="", EMAIL_NOTIFICATIONS_ENABLED=True,
)
class IdCardPrintingTests(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        self.city = City.objects.create(name="Surat", code="SUR")
        self.alpha = School.objects.create(city=self.city, name="Alpha School", code="ALPHA")
        self.beta = School.objects.create(city=self.city, name="Beta School", code="BETA")
        self.office = login(User.objects.create_user(username="pr_office", password="x", role=User.Role.ID_OFFICE))
        self.teacher = self._teacher("pr_alpha", self.alpha)
        self.other_teacher = self._teacher("pr_beta", self.beta)

    def _teacher(self, name, school):
        return login(User.objects.create_user(username=name, password="x", role=User.Role.TEACHER,
                                              school=school, city=self.city))

    def template(self, school=None, card_type="STUDENT", back=True, **extra):
        from .id_card_templates import default_layout

        school = school or self.alpha
        layout = default_layout(card_type)
        if not back:
            layout["back"] = []
        version = IdCardTemplate.objects.filter(school=school, card_type=card_type).count() + 1
        values = dict(status="ACTIVE", is_active=True, layout=layout, version=version, name=f"Design {version}")
        values.update(extra)
        tpl = IdCardTemplate(school=school, card_type=card_type, **values)
        tpl.front_artwork.save("f.png", png((250, 240, 200)), save=False)
        tpl.front_content_type, tpl.front_width_px, tpl.front_height_px = "image/png", 685, 1058
        tpl.save()
        return tpl

    def student(self, name="Aarav", school=None, klass="1", section="A", photo=True, **extra):
        student = Student.objects.create(name=name, gr_number=f"GR{Student.objects.count() + 1}", class_name=klass,
                                         section=section, school=school or self.alpha, city=self.city, **extra)
        if photo:
            student.photo.save("p.jpg", jpeg(), save=False)
            student.photo_consent_at = timezone.now()
            student.save()
        return student

    def send(self, *students, client=None):
        with self.captureOnCommitCallbacks(execute=True):
            res = (client or self.teacher).post(
                "/api/id-card-requests/", {"student_ids": [str(s.pk) for s in students]}, format="json")
        self.assertEqual(res.status_code, 201, res.data)
        return IdCardRequest.objects.get(pk=res.data["id"])

    def move(self, req, status, client=None):
        with self.captureOnCommitCallbacks(execute=True):
            return (client or self.office).post(f"/api/id-card-requests/{req.pk}/status/", {"status": status}, format="json")

    def generate(self, req, **body):
        return self.office.post(f"/api/id-card-requests/{req.pk}/generate-pdf/", body, format="json")

    def batch(self, *reqs, **body):
        return self.office.post("/api/id-card-requests/batch-pdf/",
                                {"request_ids": [str(r.pk) for r in reqs], **body}, format="json")

    # ---- output ------------------------------------------------------- #

    def test_page_boxes_embedded_fonts_and_repeatable_bytes(self):
        self.template()
        req = self.send(self.student())
        self.assertEqual(req.print_status, "READY", req.print_error)
        raw = req.print_artifact.read()
        page = PdfReader(io.BytesIO(raw)).pages[0]
        self.assertAlmostEqual(float(page.mediabox.width), 57.98 * mm, delta=0.2)
        self.assertAlmostEqual(float(page.mediabox.height), 89.6 * mm, delta=0.2)
        self.assertAlmostEqual(float(page.trimbox.width), 53.98 * mm, delta=0.2)
        self.assertAlmostEqual(float(page.trimbox.left), 2 * mm, delta=0.1)
        if printing._fonts(False):
            fonts = [f.get_object() for f in page["/Resources"]["/Font"].values()]
            embedded = [f for f in fonts if "FontDescriptor" in str(f) or "DescendantFonts" in str(f)]
            self.assertTrue(embedded)
        req.refresh_from_db()
        again, _meta = printing._render(req, 300)
        self.assertEqual(raw, again)

    def test_landscape_teacher_card_and_missing_optional_fields(self):
        self.template(card_type="TEACHER", orientation="LANDSCAPE", width_mm="85.60", height_mm="53.98")
        with self.captureOnCommitCallbacks(execute=True):
            res = self.teacher.post("/api/id-card-requests/teacher/", dict(
                name="Ritu", designation="Science", phone="9000000000", school=str(self.alpha.pk), photo=jpeg(),
            ), format="multipart")
        req = IdCardRequest.objects.get(pk=res.data["id"])
        page = PdfReader(req.print_artifact.open()).pages[0]
        self.assertGreater(page.mediabox.width, page.mediabox.height)
        text = "".join(p.extract_text() for p in PdfReader(req.print_artifact.open()).pages)
        self.assertNotIn("None", text)

    def test_problems_with_the_data_are_reported(self):
        self.template()
        req = self.send(self.student(name="Very" + "long" * 36, photo=False))
        warnings = " ".join(req.print_metadata["warnings"])
        self.assertIn("Missing photo", warnings)
        self.assertIn("is blank for Verylong", warnings)
        self.assertIn("Text truncated in field 'name'", warnings)

    def test_parent_phone_uses_whichever_number_the_form_has(self):
        self.assertEqual(printing._format_value("phone", {"phone": "", "mother_mobile": "9000000002"}, "", ""), "9000000002")
        self.assertEqual(printing._format_value("phone", {"phone": "9000000001", "father_mobile": "9"}, "", ""), "9000000001")

    def test_missing_artwork_file_fails_visibly_and_can_be_retried(self):
        tpl = self.template()
        name = tpl.front_artwork.name
        data = tpl.front_artwork.read()
        tpl.front_artwork.close()
        tpl.front_artwork.storage.delete(name)
        with self.assertLogs("schools.id_card_printing", "ERROR"):
            req = self.send(self.student())
        self.assertEqual(req.print_status, "FAILED")
        self.assertIn("artwork file", req.print_error)
        self.assertEqual(self.move(req, "PRINTING").status_code, 400)
        tpl.front_artwork.storage.save(name, ContentFile(data))
        res = self.generate(req)
        self.assertEqual((res.data["print_status"], res.data["print_version"]), ("READY", 1))
        self.assertEqual(IdCardPrintArtifact.objects.filter(request=req).count(), 1)

    def test_previews_can_be_opened_at_the_same_time(self):
        self.template()
        raw = self.send(self.student()).print_artifact.read()
        with ThreadPoolExecutor(8) as pool:
            pages = list(pool.map(lambda n: render_pdf_page(raw, n % 2 + 1, 150), range(40)))
        self.assertEqual({count for _png, count in pages}, {2})
        self.assertEqual(len({png for png, _count in pages}), 2)

    # ---- worker ------------------------------------------------------- #

    def test_running_the_job_twice_makes_one_pdf(self):
        self.template()
        req = self.send(self.student())
        generate_id_card_pdf(str(req.pk))
        req.refresh_from_db()
        self.assertEqual(req.print_version, 1)
        self.assertEqual(req.print_versions.count(), 1)

    def test_only_one_worker_can_claim_and_a_stale_result_is_dropped(self):
        self.template()
        req = self.send(self.student())
        printing.request_print(req.pk)
        _req, token = printing._claim(req.pk)
        self.assertTrue(token)
        self.assertEqual(printing._claim(req.pk)[1], "")
        # A request cancelled while its PDF is being made does not become ready afterwards.
        printing.request_print(req.pk)
        real = printing._render

        def cancel_meanwhile(r, dpi):
            self.move(req, "CANCELLED")
            return real(r, dpi)

        with patch.object(printing, "_render", side_effect=cancel_meanwhile):
            printing.run_print(req.pk)
        req.refresh_from_db()
        self.assertEqual((req.status, req.print_status, req.print_version), ("CANCELLED", "FAILED", 1))

    def test_recovery_runs_lost_jobs_but_not_forever(self):
        self.template()
        with patch("schools.tasks.generate_id_card_pdf.delay", side_effect=ConnectionError("queue down")):
            req = self.send(self.student())
        self.assertEqual(req.print_status, "PENDING")
        self.assertEqual(recover_id_card_prints()["queued"], 0)  # too fresh
        IdCardRequest.objects.filter(pk=req.pk).update(updated_at=timezone.now() - timedelta(minutes=5))
        self.assertEqual(recover_id_card_prints()["queued"], 1)
        req.refresh_from_db()
        self.assertEqual(req.print_status, "READY")
        old = timezone.now() - timedelta(hours=1)
        IdCardRequest.objects.filter(pk=req.pk).update(print_status="GENERATING", print_started_at=old, print_attempts=3)
        recover_id_card_prints()
        req.refresh_from_db()
        self.assertEqual(req.print_status, "FAILED")

    # ---- template choice, versions and status --------------------------- #

    def test_office_can_only_pick_a_locked_template_of_the_right_kind(self):
        used = self.template()
        req = self.send(self.student())
        draft = self.template(status="DRAFT", is_active=False)
        staff = self.template(card_type="TEACHER")
        foreign = self.template(school=self.beta)
        for bad in (draft, staff, foreign):
            self.assertEqual(self.generate(req, template_id=str(bad.pk)).status_code, 400)
        self.assertEqual(self.generate(req, template_id="nonsense").status_code, 400)
        # Activating a newer design leaves a sent request on the version it was sent with.
        IdCardTemplate.objects.filter(pk=used.pk).update(is_active=False, status="ARCHIVED")
        newer = self.template()
        self.assertEqual(self.generate(req).data["template"], used.pk)
        self.assertEqual(self.generate(req, template_id=str(newer.pk)).data["template"], newer.pk)

    def test_old_request_without_template_stays_usable(self):
        req = IdCardRequest.objects.create(request_number="ID-OLD", school=self.alpha, student_count=1)
        IdCardRequestStudent.objects.create(request=req, student=self.student(), details={"name": "Aarav"})
        self.assertEqual(self.generate(req).data["print_status"], "LEGACY")
        self.assertEqual(self.move(req, "PRINTING").status_code, 200)
        self.move(req, "NEW")
        tpl = self.template()
        res = self.generate(req, template_id=str(tpl.pk))
        self.assertEqual(res.data["print_status"], "READY")

    def test_printed_version_is_kept_when_a_new_one_is_made(self):
        self.template()
        req = self.send(self.student())
        first = req.print_artifact.read()
        self.assertEqual(self.move(req, "PRINTING").status_code, 200)
        self.assertEqual(self.generate(req).status_code, 400)
        res = self.generate(req, reason="Wrong colour")
        self.assertEqual([v["version"] for v in res.data["print_versions"]], [2, 1])
        self.assertIsNotNone(res.data["print_versions"][1]["printed_at"])
        old = self.office.get(f"/api/id-card-requests/{req.pk}/pdf/?version=1")
        self.assertEqual(b"".join(old.streaming_content), first)
        self.assertIn("Wrong colour", res.data["status_events"][0]["note"])

    def test_status_order_and_cancelled_is_final_and_locked(self):
        self.template()
        req = self.send(self.student())
        self.assertEqual(self.move(req, "DELIVERED").status_code, 400)
        self.assertEqual(self.move(req, "CANCELLED").status_code, 200)
        for status in ("NEW", "PRINTING", "DELIVERED"):
            self.assertEqual(self.move(req, status).status_code, 400)
        self.assertEqual(self.office.get(f"/api/id-card-requests/{req.pk}/pdf/").status_code, 400)
        self.assertEqual(self.batch(req).status_code, 400)
        self.assertEqual(req.print_versions.count(), 1)  # the record stays

    def test_print_files_are_for_the_office_only(self):
        self.template()
        req = self.send(self.student())
        for path in ("pdf/", "preview/"):
            url = f"/api/id-card-requests/{req.pk}/{path}"
            self.assertEqual(self.office.get(url).status_code, 200)
            self.assertEqual(self.teacher.get(url).status_code, 403)
            self.assertEqual(self.other_teacher.get(url).status_code, 403)
        self.assertEqual(self.teacher.get("/api/id-card-requests/print-classes/").status_code, 403)
        self.assertEqual(self.teacher.post("/api/id-card-requests/batch-pdf/", {}, format="json").status_code, 403)
        self.assertEqual(self.teacher.get(f"/api/id-card-requests/{req.pk}/").data["print_versions"], [])

    # ---- batches ------------------------------------------------------ #

    def test_batch_by_class_and_refusing_what_is_not_ready(self):
        self.template()
        self.template(school=self.beta, back=False)
        one = self.send(self.student("A1"), self.student("B1", section="B"), self.student("B2", section="B"))
        two = self.send(self.student("C1", school=self.beta, section="B"), client=self.other_teacher)
        everything = self.batch(one, two)
        self.assertEqual((everything["X-Print-Page-Count"], everything["X-Print-Card-Count"]), ("7", "4"))
        only_b = self.batch(one, two, class_name="Class 1", section="B")
        self.assertEqual(only_b.status_code, 200, (getattr(only_b, "data", ""), one.print_metadata["cards"], two.print_metadata["cards"]))
        self.assertEqual((only_b["X-Print-Page-Count"], only_b["X-Print-Card-Count"]), ("5", "3"))
        self.assertNotIn("A1", "".join(p.extract_text() for p in PdfReader(io.BytesIO(only_b.content)).pages))
        self.assertEqual(self.batch(one, class_name="Class 9").status_code, 400)
        listed = self.office.get("/api/id-card-requests/?class_name=Class 1&section=A&print_queue=1").data["results"]
        self.assertEqual([r["id"] for r in listed], [str(one.pk)])
        IdCardRequest.objects.filter(pk=two.pk).update(print_status="PENDING")
        classes = self.office.get(f"/api/id-card-requests/print-classes/?school={self.beta.pk}").data["results"]
        self.assertEqual(classes, [{"class_name": "Class 1", "section": "B"}])
        refused = self.batch(one, two)
        self.assertEqual(refused.status_code, 400)
        self.assertIn(two.request_number, str(refused.data))
        self.assertEqual(self.office.post("/api/id-card-requests/batch-pdf/", {"request_ids": ["x"]}, format="json").status_code, 400)

    def test_a4_backs_line_up_behind_their_fronts(self):
        self.template()
        req = self.send(*[self.student(f"Kid{i:02d}", father_name=f"Dad{i:02d}") for i in range(11)])
        res = self.batch(req, layout="a4")
        reader = PdfReader(io.BytesIO(res.content))
        self.assertEqual(len(reader.pages), 4)  # 9 to a sheet: two sheets, both sides
        self.assertAlmostEqual(float(reader.pages[0].mediabox.width), 210 * mm, delta=0.5)
        doc = pypdfium2.PdfDocument(res.content)

        def centres(page, word):
            found = {}
            text = doc[page].get_textpage()
            search = text.search(word)
            while (hit := search.get_next()) is not None:
                left, bottom, right, top = text.get_charbox(hit[0])
                found[text.get_text_range(hit[0], 5)[3:]] = (left, bottom)
            return found

        width = float(reader.pages[0].mediabox.width)
        for front_page in (0, 2):
            fronts, backs = centres(front_page, "Kid"), centres(front_page + 1, "Dad")
            self.assertEqual(set(fronts), set(backs))
            card, gap = 57.98 * mm, 2 * mm
            left = (width - 3 * card - 2 * gap) / 2
            for key in fronts:
                front_col = int((fronts[key][0] - left) // (card + gap))
                back_col = int((backs[key][0] - left) // (card + gap))
                self.assertEqual(back_col, 2 - front_col, key)
            self.assertEqual(
                [k for k in sorted(fronts, key=lambda k: (-round(fronts[k][1]), k))],
                [k for k in sorted(backs, key=lambda k: (-round(backs[k][1]), k))],
            )
        doc.close()

    # ---- privacy ------------------------------------------------------ #

    def test_new_photo_does_not_change_a_sent_card(self):
        self.template()
        kid = self.student(photo=False)
        req = self.send(kid)
        self.teacher.post(f"/api/students/{kid.pk}/photo/", {"photo": jpeg(), "consent": "1"}, format="multipart")
        self.assertIsNone(printing._load_row_portrait(req.students.get(), False))
        self.assertIsNone(self.office.get(f"/api/id-card-requests/{req.pk}/").data["students"][0]["photo_url"])

    def test_office_photo_is_pinned_and_printed(self):
        self.template()
        kid = self.student(photo=False)
        req = self.send(kid)
        with self.captureOnCommitCallbacks(execute=True):
            res = self.office.post(f"/api/id-office/students/{kid.pk}/photo/",
                                   {"request_id": str(req.pk), "photo": jpeg(), "consent": "1"}, format="multipart")
        self.assertEqual(res.status_code, 200, res.data)
        req.refresh_from_db()
        self.assertTrue(req.students.get().portrait_snapshot)
        self.assertEqual(req.print_version, 2)
        self.assertNotIn("Missing photo", str(req.print_metadata["warnings"]))

    def test_removing_a_photo_removes_every_copy(self):
        self.template()
        for remove in ("teacher", "parent", "student"):
            with self.subTest(remove):
                kid, friend = self.student("Kid"), self.student("Friend")
                req = self.send(kid, friend)
                row = req.students.get(student=kid)
                files = [row.portrait_snapshot.name, req.print_artifact.name]
                with self.captureOnCommitCallbacks(execute=True):
                    if remove == "teacher":
                        self.teacher.delete(f"/api/students/{kid.pk}/photo/")
                    elif remove == "parent":
                        delete_student_photos(kid.pk)
                    else:
                        self.teacher.delete(f"/api/students/{kid.pk}/")
                for name in files:
                    self.assertFalse(row.portrait_snapshot.storage.exists(name), name)
                req.refresh_from_db()
                self.assertEqual((req.print_status, req.print_version), ("READY", 2))
                self.assertIn("Missing photo for Kid", str(req.print_metadata["warnings"]))
                self.assertTrue(req.students.get(student=friend).portrait_snapshot)
                self.assertIsNotNone(req.print_versions.get(version=1).purged_at)

    def test_files_are_deleted_after_the_retention_days(self):
        self.template()
        done, fresh = self.send(self.student("Done")), self.send(self.student("Fresh"))
        for req in (done, fresh):
            self.move(req, "PRINTING")
            self.move(req, "DELIVERED")
        IdCardRequest.objects.filter(pk=done.pk).update(status_changed_at=timezone.now() - timedelta(days=31))
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(purge_id_card_print_files()["removed"], 2)
        done.refresh_from_db()
        self.assertEqual(done.print_status, "PURGED")
        self.assertFalse(done.students.get().portrait_snapshot)
        fresh.refresh_from_db()
        self.assertEqual(fresh.print_status, "READY")
        self.assertEqual(purge_id_card_print_files()["removed"], 0)

    # ---- email -------------------------------------------------------- #

    def event(self, **extra):
        req = IdCardRequest.objects.create(request_number=f"ID-{IdCardRequest.objects.count()}", school=self.alpha)
        return IdCardNotificationEvent.objects.create(
            request=req, event_key=str(req.pk), recipient_email="office@example.org", **extra)

    def test_two_workers_send_one_email(self):
        evt = self.event()
        real = mail.EmailMultiAlternatives.send

        def second_worker_meanwhile(message, **kwargs):
            send_notification_event(str(evt.pk))
            return real(message, **kwargs)

        with patch("django.core.mail.EmailMultiAlternatives.send", autospec=True, side_effect=second_worker_meanwhile):
            send_notification_event(str(evt.pk))
        self.assertEqual(len(mail.outbox), 1)
        evt.refresh_from_db()
        self.assertEqual((evt.status, evt.attempts), ("SENT", 1))
        send_notification_event(str(evt.pk), force=True)
        self.assertEqual(len(mail.outbox), 1)

    def test_no_connection_is_retried_but_a_lost_one_is_not(self):
        evt = self.event()
        with patch("django.core.mail.backends.locmem.EmailBackend.open", side_effect=TimeoutError("port closed"), create=True):
            self.assertEqual(send_notification_event(str(evt.pk)).status, "FAILED")
        self.assertIsNotNone(IdCardNotificationEvent.objects.get(pk=evt.pk).next_retry_at)
        lost = self.event()
        with patch("django.core.mail.EmailMultiAlternatives.send", side_effect=smtplib.SMTPServerDisconnected("gone")):
            self.assertEqual(send_notification_event(str(lost.pk)).status, "AMBIGUOUS")
        self.assertNotIn(lost.pk, due_notifications().values_list("pk", flat=True))

    def test_worker_that_died_while_sending_is_reported_as_uncertain(self):
        evt = self.event(status="SENDING", attempts=1)
        self.assertFalse(due_notifications().exists())
        IdCardNotificationEvent.objects.filter(pk=evt.pk).update(updated_at=timezone.now() - timedelta(minutes=11))
        self.assertTrue(due_notifications().exists())
        self.assertEqual(send_notification_event(str(evt.pk)).status, "AMBIGUOUS")
        self.assertEqual(mail.outbox, [])

    @override_settings(EMAIL_RATE_LIMIT_PER_MINUTE=1)
    def test_rate_limit_waits_and_keeps_an_operator_retry(self):
        send_notification_event(str(self.event().pk))
        evt = self.event(status="FAILED", attempts=3, max_attempts=3)
        waiting = send_notification_event(str(evt.pk), force=True)
        self.assertEqual((waiting.status, waiting.attempts), ("QUEUED", 3))
        self.assertFalse(due_notifications().exists())
        IdCardNotificationEvent.objects.filter(pk=evt.pk).update(next_retry_at=timezone.now())
        cache.clear()
        self.assertEqual(send_notification_event(str(evt.pk)).status, "SENT")

    @override_settings(EMAIL_BACKEND="django.core.mail.backends.smtp.EmailBackend", DEFAULT_FROM_EMAIL="x@schoolstore.local")
    def test_missing_sender_is_explained(self):
        evt = send_notification_event(str(self.event().pk))
        self.assertEqual(evt.status, "FAILED")
        self.assertIn("Sender address is not set up", evt.last_error)

    def test_tracking_link_opens_for_the_person_who_gets_it(self):
        evt = self.event(recipient_role="TEACHER")
        self.assertIn(f"https://app.example.org/teacher/cards/request/{evt.request_id}", _build_confirmation_email(evt).body)
        evt.recipient_role = "OFFICE"
        self.assertIn(f"https://app.example.org/id-office/request/{evt.request_id}", _build_confirmation_email(evt).body)

    def test_event_key_fits_the_longest_address(self):
        label = "a" * 60
        address = f"{label}@{label}.{label}.{label}.org"
        self.alpha.id_card_notification_emails = address
        req = IdCardRequest.objects.create(request_number="ID-L", school=self.alpha)
        evt = create_notification_events_for_request(req)[0]
        evt.full_clean()


class IndicTextTests(SimpleTestCase):
    @skipUnless(printing._fonts(False), "no embeddable font on this host")
    def test_joined_letters_are_measured_as_drawn(self):
        """A centred name with joined letters must have equal room on both sides."""
        from reportlab.pdfgen import canvas

        out = io.BytesIO()
        c = canvas.Canvas(out, pagesize=(300, 60))
        printing._draw_text(c, 0, 20, 300, "\u0aaa\u0a9f\u0ac7\u0ab2 \u0a95\u0acd\u0ab0\u0abf\u0ab7\u0acd\u0aa8\u0abe", True, 24, "center")
        c.save()
        page = pypdfium2.PdfDocument(out.getvalue())[0].render(scale=2).to_pil().convert("L")
        left, _, right, _ = page.point(lambda v: 255 if v < 128 else 0).getbbox()
        self.assertAlmostEqual(left, page.width - right, delta=10)

    @skipUnless(printing._fonts(False), "no embeddable font on this host")
    def test_local_scripts_are_covered_and_shaped(self):
        for text in ("ક્ષિતિજ પટેલ", "श्रीमती प्रिया", "Aarav પટેલ 5 A"):
            self.assertFalse(printing._unprintable(text, False), text)
            self.assertGreater(printing._width(text, True, 9), 0)
        self.assertTrue(printing._unprintable("漢字", False))
