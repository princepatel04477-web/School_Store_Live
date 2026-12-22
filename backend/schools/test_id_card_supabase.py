"""
Requests saved by Supabase: the plain SQL insert, the pickup by Django, and the SQL functions themselves.

The first class runs on any database. The second loads supabase/store_idcards.sql and compares it with
Django, so it needs PostgreSQL (USE_POSTGRES_FOR_TESTS=1).
"""

import json
import shutil
import tempfile
import unittest
import uuid
from datetime import date
from pathlib import Path
from unittest.mock import patch

from django.conf import settings
from django.core import mail
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User

from .id_card_intake import intake_request, intake_waiting
from .id_card_printing import purge_student_portraits
from .models import (
    City,
    IdCardPrintArtifact,
    IdCardRequest,
    IdCardRequestStudent,
    IdCardTemplate,
    School,
    SchoolBranch,
    Student,
)
from .test_teacher_portal import jpeg

MEDIA = Path(tempfile.mkdtemp(prefix="id-supabase-media-"))
SQL_FILE = Path(settings.BASE_DIR).parent / "supabase" / "store_idcards.sql"
Print = IdCardRequest.PrintStatus


def png():
    import io

    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (700, 1060), (20, 80, 140)).save(out, "PNG")
    return SimpleUploadedFile("design.png", out.getvalue(), content_type="image/png")


class Base(TestCase):
    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def setUp(self):
        cache.clear()
        self.city = City.objects.create(name="Vadodara", code="VAD", state="Gujarat")
        self.near = City.objects.create(name="Surat", code="SUR", state="gujarat")
        self.far = City.objects.create(name="Pune", code="PUN", state="Maharashtra")
        self.school = School.objects.create(
            name="Sunrise", code="SUN", city=self.city, id_card_notification_emails="cards@sunrise.example"
        )
        self.branch = SchoolBranch.objects.create(school=self.school, city=self.city, name="North")
        self.other = School.objects.create(name="Moon", code="MOO", city=self.far)

        def user(name, role, **kw):
            return User.objects.create(username=f"sb_{name}", role=role, first_name=name.title(),
                                       last_name="Tester", email=f"{name}@example.com", **kw)

        self.users = {
            "boss": user("boss", "BOSS"),
            "office": user("office", "ID_OFFICE"),
            "teacher": user("teacher", "TEACHER", school=self.school, city=self.city),
            "colleague": user("colleague", "TEACHER", school=self.school, city=self.city),
            "branch_teacher": user("branchy", "TEACHER", school=self.school, city=self.city, branch=self.branch),
            "far_teacher": user("farry", "TEACHER", school=self.other, city=self.far),
            "school_admin": user("sadmin", "SCHOOL_ADMIN", school=self.school, city=self.city),
            "admin": user("admin", "ADMIN", city=self.city),
            "near_admin": user("nearadmin", "ADMIN", city=self.near),
            "far_admin": user("faradmin", "ADMIN", city=self.far),
        }

    def student(self, name, gr, photo=False, **kw):
        s = Student.objects.create(
            name=name, gr_number=gr, class_name="1", section="A", school=self.school, city=self.city,
            blood_group="B+", father_name=f"Father {name}", mother_name=f"Mother {name}", father_mobile="9800000001",
            mother_mobile="9800000002", roster_phone="9811111111", address="12, Ring Road", remark="=1+1",
            date_of_birth=date(2015, 4, 3), **kw)
        if photo:
            s.photo.save("a.jpg", jpeg(), save=True)
        return s

    def template(self):
        tpl = IdCardTemplate.objects.create(
            school=self.school, card_type="STUDENT", name="Student card", version=1, status="ACTIVE", is_active=True,
            front_content_type="image/png", front_width_px=700, front_height_px=1060)
        tpl.front_artwork.save("design.png", png(), save=True)
        return tpl

    def live_sql_send(self, students, note="", details=None):
        """The two INSERTs of the version now on the live database, which knows no print columns."""
        rid = uuid.uuid4()
        teacher = self.users["teacher"]
        now = timezone.now()
        q = (lambda v: v.hex) if connection.vendor == "sqlite" else (lambda v: v)
        with connection.cursor() as cur:
            cur.execute(
                "INSERT INTO schools_idcardrequest (id, request_number, school_id, branch_id, city_id, sent_by_id,"
                " sent_by_name, note, status, office_note, student_count, created_at, updated_at)"
                " VALUES (%s,%s,%s,NULL,%s,%s,%s,%s,'NEW','',%s,%s,%s)",
                [q(rid), f"ID-261222-{rid.hex[:4].upper()}", q(self.school.pk), q(self.city.pk), q(teacher.pk),
                 "Teacher Tester", note, len(students), now, now])
            for s in students:
                cur.execute(
                    "INSERT INTO schools_idcardrequeststudent (id, request_id, student_id, details) VALUES (%s,%s,%s,%s)",
                    [q(uuid.uuid4()), q(rid), q(s.pk),
                     json.dumps({"name": s.name, "class_name": "1", "section": "A", "has_photo": bool(s.photo),
                                 **(details or {})})])
        Student.objects.filter(pk__in=[s.pk for s in students]).update(id_card_sent_at=now)
        return IdCardRequest.objects.get(pk=rid)


@override_settings(
    MEDIA_ROOT=MEDIA, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", EMAIL_NOTIFICATIONS_ENABLED=True,
    CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True, ID_CARD_OFFICE_EMAIL="",
    DEFAULT_FROM_EMAIL="idcards@example.org", APP_PUBLIC_URL="https://app.example.org",
)
class SupabaseIntakeTests(Base):
    def run_pickup(self):
        with self.captureOnCommitCallbacks(execute=True):
            return intake_waiting()

    def test_the_live_insert_becomes_a_pdf_and_emails_once(self):
        self.template()
        asha, ravi = self.student("Asha", "1", photo=True), self.student("Ravi", "2")
        req = self.live_sql_send([asha, ravi], note="Please hurry", details={"father_name": "As sent"})
        self.assertEqual(req.print_status, Print.INTAKE)

        self.assertEqual(self.run_pickup(), 1)
        self.assertEqual(self.run_pickup(), 0)
        req.refresh_from_db()
        self.assertEqual((req.print_status, req.print_version, req.template.version), (Print.READY, 1, 1))
        rows = {r.details["name"]: r for r in req.students.all()}
        self.assertTrue(rows["Asha"].photo_pinned and rows["Asha"].portrait_snapshot)
        self.assertTrue(rows["Ravi"].photo_pinned and not rows["Ravi"].portrait_snapshot)
        self.assertEqual(rows["Asha"].details["father_name"], "As sent")
        self.assertEqual(rows["Asha"].details["mother_name"], "Mother Asha")
        event = req.status_events.get()
        self.assertEqual((event.from_status, event.to_status, event.note, event.created_at),
                         ("", "NEW", "Please hurry", req.created_at))
        self.assertEqual(sorted(m.to[0] for m in mail.outbox), ["cards@sunrise.example", "teacher@example.com"])

    def test_no_template_older_and_cancelled_requests(self):
        old = IdCardRequest.objects.create(request_number="ID-OLD", school=self.school, student_count=0)
        waiting = self.live_sql_send([self.student("Asha", "1")])
        cancelled = self.live_sql_send([self.student("Ravi", "2")])
        IdCardRequest.objects.filter(pk=cancelled.pk).update(status="CANCELLED")
        self.assertEqual(self.run_pickup(), 2)
        for r in (old, waiting, cancelled):
            r.refresh_from_db()
        self.assertEqual((old.print_status, old.status_events.count()), (Print.LEGACY, 0))
        self.assertEqual(waiting.print_status, Print.NEEDS_TEMPLATE)
        self.assertEqual(cancelled.print_status, Print.FAILED)
        self.assertFalse(cancelled.notifications.exists())

    def test_a_photo_removed_before_pickup_is_not_copied(self):
        self.template()
        asha = self.student("Asha", "1", photo=True)
        req = self.live_sql_send([asha])
        purge_student_portraits(asha.pk)
        self.run_pickup()
        row = req.students.get()
        self.assertFalse(row.portrait_snapshot)
        self.assertFalse(row.details["has_photo"])

    def test_one_failure_does_not_stop_the_others_and_is_retried(self):
        self.live_sql_send([self.student("Asha", "1")])
        self.live_sql_send([self.student("Ravi", "2")])
        real, calls = intake_request, []

        def flaky(pk):
            calls.append(pk)
            if len(calls) == 1:
                raise OSError("disk")
            return real(pk)

        with patch("schools.id_card_intake.intake_request", flaky), self.assertLogs("schools.id_card_intake", "ERROR"):
            self.assertEqual(self.run_pickup(), 1)
        self.assertEqual(self.run_pickup(), 1)

    def test_the_office_can_generate_or_cancel_before_pickup(self):
        self.template()
        office = APIClient()
        office.force_authenticate(self.users["office"])
        first = self.live_sql_send([self.student("Asha", "1", photo=True)])
        res = office.post(f"/api/id-card-requests/{first.pk}/status/", {"status": "PRINTING"}, format="json")
        self.assertEqual(res.status_code, 400)
        with self.captureOnCommitCallbacks(execute=True):
            res = office.post(f"/api/id-card-requests/{first.pk}/generate-pdf/", {}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        first.refresh_from_db()
        self.assertEqual(first.print_status, Print.READY)
        self.assertTrue(first.students.get().portrait_snapshot)
        second = self.live_sql_send([self.student("Ravi", "2")])
        office.post(f"/api/id-card-requests/{second.pk}/status/", {"status": "CANCELLED"}, format="json")
        self.assertEqual(self.run_pickup(), 0)


# What store_idcards.sql uses from store_pay.sql and store_checkout.sql on the live database.
SHARED_SQL = r"""
CREATE SCHEMA IF NOT EXISTS store_pay;
CREATE SCHEMA IF NOT EXISTS extensions;
CREATE EXTENSION IF NOT EXISTS pgcrypto WITH SCHEMA extensions;
CREATE FUNCTION store_pay._iso_utc(ts timestamptz) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN ts IS NULL THEN NULL ELSE to_char(ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS')
    || CASE WHEN extract(microseconds FROM ts)::bigint % 1000000 = 0 THEN ''
            ELSE '.' || lpad((extract(microseconds FROM ts)::bigint % 1000000)::text, 6, '0') END || 'Z' END $$;
CREATE FUNCTION store_pay._iso_local(ts timestamptz) RETURNS text LANGUAGE sql STABLE AS $$
  SELECT CASE WHEN ts IS NULL THEN NULL ELSE to_char(ts AT TIME ZONE 'Asia/Kolkata', 'YYYY-MM-DD"T"HH24:MI:SS')
    || CASE WHEN extract(microseconds FROM ts)::bigint % 1000000 = 0 THEN ''
            ELSE '.' || lpad((extract(microseconds FROM ts)::bigint % 1000000)::text, 6, '0') END || '+05:30' END $$;
CREATE FUNCTION store_pay._ret(status int, body jsonb) RETURNS json LANGUAGE sql IMMUTABLE AS $$
  SELECT json_build_object('status', status, 'body', body) $$;
CREATE FUNCTION store_pay._to_django() RETURNS json LANGUAGE sql IMMUTABLE AS $$
  SELECT json_build_object('status', 0, 'body', '{}'::json) $$;
CREATE TYPE store_pay.caller AS (id uuid, username text, role text, city_id uuid, school_id uuid, branch_id uuid,
                                 all_schools boolean, iat bigint);
CREATE FUNCTION store_pay._caller() RETURNS store_pay.caller LANGUAGE plpgsql STABLE AS $$
DECLARE m jsonb := current_setting('request.jwt.claims')::jsonb; r store_pay.caller;
BEGIN
  r.id := (m ->> 'id')::uuid; r.username := m ->> 'username'; r.role := m ->> 'role';
  r.city_id := (m ->> 'city_id')::uuid; r.school_id := (m ->> 'school_id')::uuid;
  r.branch_id := (m ->> 'branch_id')::uuid; r.all_schools := (m ->> 'all_schools')::boolean;
  RETURN r;
END $$;
CREATE FUNCTION store_pay._uuid_ok(v jsonb) RETURNS boolean LANGUAGE sql IMMUTABLE AS $$
  SELECT jsonb_typeof(v) = 'string'
     AND (v #>> '{}') ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$' $$;
CREATE FUNCTION store_pay._page_size(p text, dflt int, top int) RETURNS int LANGUAGE sql IMMUTABLE AS $$ SELECT dflt $$;
CREATE FUNCTION store_pay._page_links(p_base text, p_page text, size int, total bigint, OUT pg int, OUT body jsonb)
LANGUAGE sql IMMUTABLE AS $$ SELECT 1, jsonb_build_object('count', total, 'next', NULL, 'previous', NULL) $$;
"""


@unittest.skipUnless(connection.vendor == "postgresql", "compares SQL functions, needs PostgreSQL")
@override_settings(
    MEDIA_ROOT=MEDIA, EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend", EMAIL_NOTIFICATIONS_ENABLED=True,
    CELERY_TASK_ALWAYS_EAGER=True, CELERY_TASK_EAGER_PROPAGATES=True, ID_CARD_OFFICE_EMAIL="office@example.com",
)
class SupabaseSqlTests(Base):
    @classmethod
    def setUpTestData(cls):
        sql = SQL_FILE.read_text(encoding="utf-8")
        sql = sql[sql.index("-- ---- shared pieces ----"):sql.index("\nRESET ROLE;")]
        with connection.cursor() as cur:
            cur.execute(SHARED_SQL)
            cur.execute(sql)

    def call(self, who, fn, *args):
        u = self.users[who]
        claims = {"id": str(u.pk), "username": u.username, "role": u.role, "all_schools": u.all_schools_access,
                  **{k: str(v) if v else None for k, v in
                     (("city_id", u.city_id), ("school_id", u.school_id), ("branch_id", u.branch_id))}}
        marks = ", ".join("%s::jsonb" if isinstance(a, dict) else "%s" for a in args)
        with connection.cursor() as cur:
            cur.execute("select set_config('request.jwt.claims', %s, true)", [json.dumps(claims)])
            cur.execute(f"select store_pay.{fn}({marks})", [json.dumps(a) if isinstance(a, dict) else a for a in args])
            out = cur.fetchone()[0]
        out = out if isinstance(out, dict) else json.loads(out)
        return out["status"], out["body"]

    def django(self, who, method, path, data=None):
        c = APIClient()
        c.force_authenticate(self.users[who])
        res = getattr(c, method)(path, data, format="json") if data is not None else getattr(c, method)(path)
        return res

    def same(self, who, rid):
        dj = self.django(who, "get", f"/api/id-card-requests/{rid}/")
        status, body = self.call(who, "idcard_get", str(rid))
        if dj.status_code == 404:
            self.assertEqual(status, 0, who)  # handed to Django, which answers 404
            return None
        self.assertEqual((status, body), (dj.status_code, json.loads(dj.content)), who)
        return body

    def send(self, *students, note=""):
        status, body = self.call("teacher", "idcard_send", {"student_ids": [str(s.pk) for s in students], "note": note})
        self.assertEqual(status, 201, body)
        return IdCardRequest.objects.get(pk=body["id"])

    def test_the_whole_way_and_every_answer_matches_django(self):
        self.template()
        asha = self.student("Asha", "1", photo=True)
        req = self.send(asha, self.student("Ravi", "2", card_number="C-9"), note="Hi")
        self.assertEqual(req.print_status, Print.INTAKE)
        for who in self.users:
            self.same(who, req.pk)
        status, body = self.call("office", "idcard_set_status", str(req.pk), {"status": "PRINTING"})
        self.assertEqual((status, body), (400, {"status": "Generate the print-ready PDF before moving this request to Printing."}))

        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(intake_waiting(), 1)
        req.refresh_from_db()
        self.assertEqual(req.print_status, Print.READY)
        self.assertEqual(req.status_events.count(), 1)
        self.assertEqual(len(mail.outbox), 3)
        for who in self.users:
            self.same(who, req.pk)
        office = self.same("office", req.pk)
        self.assertEqual((len(office["notifications"]), len(office["print_versions"])), (3, 1))
        self.assertEqual(self.same("teacher", req.pk)["notifications"], [])

        status, body = self.call("office", "idcard_set_status", str(req.pk), {"status": "PRINTING", "office_note": " Go "})
        self.assertEqual((status, body["status"], body["office_note"]), (200, "PRINTING", "Go"))
        self.assertIsNotNone(IdCardPrintArtifact.objects.get(request=req).printed_at)
        self.same("office", req.pk)

    def test_details_match_django(self):
        from .id_cards import _card_details

        a, b = self.student("Asha", "1", photo=True), self.student("Ravi", "2", card_number="C-9")
        req = self.send(a, b)
        for row in req.students.all():
            self.assertEqual(row.details, _card_details(row.student))

    def test_every_status_move_matches_django(self):
        n = 0
        for old in IdCardRequest.Status.values:
            for new in IdCardRequest.Status.values:
                for pdf in Print.values:
                    results = []
                    for engine in ("django", "sql"):
                        n += 1
                        s = self.student("Asha", f"g{n}", id_card_sent_at=timezone.now())
                        r = IdCardRequest.objects.create(
                            request_number=f"M-{n}", school=self.school, city=self.city, status=old, print_status=pdf,
                            print_token="busy", student_count=1, office_note="Keep")
                        IdCardRequestStudent.objects.create(request=r, student=s, details={"name": "Asha"})
                        if engine == "django":
                            res = self.django("office", "post", f"/api/id-card-requests/{r.pk}/status/", {"status": new})
                            code, body = res.status_code, json.loads(res.content)
                        else:
                            code, body = self.call("office", "idcard_set_status", str(r.pk), {"status": new})
                        r.refresh_from_db()
                        s.refresh_from_db()
                        results.append((
                            code, body if code != 200 else None, r.status, r.print_status, r.print_token, r.print_error,
                            r.office_note, r.status_changed_by_id, bool(r.status_changed_at), bool(s.id_card_sent_at),
                            list(r.status_events.values_list("from_status", "to_status", "note", "changed_by_name"))))
                    self.assertEqual(results[0], results[1], (old, new, pdf))

    def test_staff_cards_stay_with_their_teacher_and_the_office(self):
        r = IdCardRequest.objects.create(request_number="T-1", school=self.school, city=self.city, teacher_card=True,
                                         sent_by=self.users["teacher"], student_count=1)
        IdCardRequestStudent.objects.create(request=r, details={"name": "T"}, teacher_portrait=b"x")
        seen = {who for who in self.users if self.same(who, r.pk)}
        self.assertEqual(seen, {"boss", "office", "teacher"})
        for who in self.users:
            dj = json.loads(self.django(who, "get", "/api/id-card-requests/").content)
            self.assertEqual(self.call(who, "idcard_list"), (200, dj), who)

    def test_admins_see_their_state(self):
        r = self.send(self.student("Asha", "1"))
        self.assertTrue(self.same("near_admin", r.pk))
        self.assertIsNone(self.same("far_admin", r.pk))

    def test_the_list_file_matches_django(self):
        r = self.send(self.student("Asha", "1", photo=True), self.student('Ra"vi, K', "2"))
        dj = self.django("office", "get", f"/api/id-card-requests/{r.pk}/csv/").content.decode("utf-8")
        status, body = self.call("office", "idcard_csv", str(r.pk))
        self.assertEqual((status, body["text"]), (200, dj))
        self.assertIn("'=1+1", dj)
