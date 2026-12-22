"""ID card requests from teachers, the Sent / Not sent marker and the ID office panel."""

import shutil
import tempfile
from pathlib import Path

from django.core.management import call_command
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User

from .models import City, IdCardRequest, School, SchoolBranch, SchoolClass, Student
from .test_teacher_portal import jpeg, login

MEDIA = Path(tempfile.mkdtemp(prefix="id-cards-media-"))


@override_settings(MEDIA_ROOT=MEDIA)
class IdCardRequestTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.city = City.objects.create(name="Surat", code="SUR")
        cls.school = School.objects.create(city=cls.city, name="Alpha School", code="ALPHA")
        cls.other_school = School.objects.create(city=cls.city, name="Beta School", code="BETA")
        cls.branch = SchoolBranch.objects.create(school=cls.school, city=cls.city, name="North")

        def user(username, role, **extra):
            return User.objects.create_user(username=f"id_{username}", password="x", role=role, **extra)

        cls.office = user("office", User.Role.ID_OFFICE)
        cls.boss = user("boss", User.Role.BOSS)
        cls.teacher = user("teacher", User.Role.TEACHER, school=cls.school, city=cls.city, first_name="Ritu")
        cls.other_teacher = user("other", User.Role.TEACHER, school=cls.other_school, city=cls.city)
        cls.parent = user("parent", User.Role.PARENT)

        def kid(name, gr, school=None, section="A"):
            return Student.objects.create(
                name=name, gr_number=gr, class_name="1", section=section,
                school=school or cls.school, city=cls.city,
            )

        cls.a = kid("Aarav", "GR1")
        cls.b = kid("Bina", "GR2")
        cls.c = kid("Chirag", "GR3", section="B")
        cls.outsider = kid("Dev", "GR4", school=cls.other_school)

    @classmethod
    def tearDownClass(cls):
        super().tearDownClass()
        shutil.rmtree(MEDIA, ignore_errors=True)

    def send(self, client, *students, note=""):
        return client.post(
            "/api/id-card-requests/",
            {"student_ids": [str(s.id) for s in students], "note": note},
            format="json",
        )

    def status_of(self, client, student):
        return client.get(f"/api/students/{student.id}/").data["id_card_status"]

    # ---- teacher side ------------------------------------------------- #

    def test_new_student_is_not_sent_and_sending_marks_sent(self):
        teacher = login(self.teacher)
        self.assertEqual(self.status_of(teacher, self.a), "NOT_SENT")
        res = self.send(teacher, self.a, self.b, note="Urgent for annual day")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["student_count"], 2)
        self.assertEqual(res.data["status"], "NEW")
        self.assertEqual(res.data["sent_by_name"], "Ritu")
        self.assertTrue(res.data["request_number"].startswith("ID-"))
        self.assertEqual(self.status_of(teacher, self.a), "SENT")
        self.assertEqual(self.status_of(teacher, self.c), "NOT_SENT")

    def test_roster_filter_lists_only_not_sent_students(self):
        teacher = login(self.teacher)
        self.send(teacher, self.a)
        names = [s["name"] for s in teacher.get("/api/students/?id_card=not_sent").data["results"]]
        self.assertEqual(names, ["Bina", "Chirag"])
        sent = [s["name"] for s in teacher.get("/api/students/?id_card=sent").data["results"]]
        self.assertEqual(sent, ["Aarav"])
        everyone = teacher.get("/api/students/?id_card=all").data["results"]
        self.assertEqual({s["name"]: s["id_card_status"] for s in everyone},
                         {"Aarav": "SENT", "Bina": "NOT_SENT", "Chirag": "NOT_SENT"})

    def test_branch_teacher_can_send_on_postgres(self):
        # Live 2026-12-11: on Postgres the send locked the student rows through an optional
        # (outer) join to the class and failed with "FOR UPDATE cannot be applied to the nullable side of an
        # outer join". SQLite ignores row locks, so run this file on Postgres too.
        teacher_user = User.objects.create_user(
            username="id_branch_teacher", password="x", role=User.Role.TEACHER,
            school=self.school, city=self.city, branch=self.branch,
        )
        kid = Student.objects.create(
            name="Esha", gr_number="GR5", class_name="6", section="A",
            school=self.school, city=self.city, branch=self.branch,
        )
        res = self.send(login(teacher_user), kid, note="ID Card Needed")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual(res.data["student_count"], 1)
        kid.refresh_from_db()
        self.assertIsNotNone(kid.id_card_sent_at)

    def test_sending_a_student_twice_is_refused(self):
        teacher = login(self.teacher)
        self.send(teacher, self.a)
        again = self.send(teacher, self.a, self.b)
        self.assertEqual(again.status_code, 400)
        self.assertIn("Aarav", str(again.data))
        self.assertEqual(IdCardRequest.objects.count(), 1)
        self.assertEqual(self.status_of(teacher, self.b), "NOT_SENT")

    def test_teacher_cannot_send_another_schools_student(self):
        res = self.send(login(self.teacher), self.a, self.outsider)
        self.assertEqual(res.status_code, 400)
        self.assertEqual(IdCardRequest.objects.count(), 0)

    def test_parent_cannot_send(self):
        self.assertEqual(self.send(login(self.parent), self.a).status_code, 403)

    def test_editing_card_details_after_sending_puts_it_back_to_not_sent(self):
        teacher = login(self.teacher)
        self.send(teacher, self.a, self.b)
        # Saving the same class again ("1" is stored as it was) keeps it sent.
        teacher.patch(f"/api/students/{self.a.id}/", {"class_name": "1", "section": "A"}, format="json")
        self.assertEqual(self.status_of(teacher, self.a), "SENT")
        teacher.patch(f"/api/students/{self.a.id}/", {"blood_group": "O+"}, format="json")
        self.assertEqual(self.status_of(teacher, self.a), "NOT_SENT")
        # A new photo is printed on the card too.
        res = teacher.post(f"/api/students/{self.b.id}/photo/", {"photo": jpeg(), "consent": "1"}, format="multipart")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(self.status_of(teacher, self.b), "NOT_SENT")
        # The request still shows what was sent, and flags the change.
        req = IdCardRequest.objects.get()
        detail = teacher.get(f"/api/id-card-requests/{req.id}/").data
        rows = {r["details"]["name"]: r for r in detail["students"]}
        self.assertEqual(rows["Aarav"]["details"]["blood_group"], "")
        self.assertTrue(rows["Aarav"]["changed_since"])
        # And it can be sent again.
        self.assertEqual(self.send(teacher, self.a).status_code, 201)

    def test_teacher_sees_only_their_schools_requests(self):
        self.send(login(self.teacher), self.a)
        self.send(login(self.other_teacher), self.outsider)
        mine = login(self.teacher).get("/api/id-card-requests/").data["results"]
        self.assertEqual([r["school_name"] for r in mine], ["Alpha School"])
        self.assertEqual(len(login(self.office).get("/api/id-card-requests/").data["results"]), 2)

    def test_teacher_cannot_change_status(self):
        req_id = self.send(login(self.teacher), self.a).data["id"]
        res = login(self.teacher).post(f"/api/id-card-requests/{req_id}/status/", {"status": "DELIVERED"}, format="json")
        self.assertEqual(res.status_code, 403)

    # ---- ID office side ----------------------------------------------- #

    def test_office_moves_request_through_and_cancel_resets_students(self):
        teacher = login(self.teacher)
        req_id = self.send(teacher, self.a, self.b).data["id"]
        office = login(self.office)
        blocked = office.post(f"/api/id-card-requests/{req_id}/status/", {"status": "PRINTING"}, format="json")
        self.assertEqual(blocked.status_code, 400)
        IdCardRequest.objects.filter(pk=req_id).update(print_status=IdCardRequest.PrintStatus.LEGACY)
        res = office.post(f"/api/id-card-requests/{req_id}/status/", {"status": "PRINTING", "office_note": "Ready Friday"}, format="json")
        self.assertEqual(res.status_code, 200, res.data)
        self.assertEqual(res.data["status_label"], "Printing")
        self.assertEqual(teacher.get(f"/api/id-card-requests/{req_id}/").data["office_note"], "Ready Friday")
        office.post(f"/api/id-card-requests/{req_id}/status/", {"status": "CANCELLED"}, format="json")
        self.assertEqual(self.status_of(teacher, self.a), "NOT_SENT")
        self.assertEqual(self.status_of(teacher, self.b), "NOT_SENT")

    def test_cancelling_an_old_request_keeps_a_newer_one_sent(self):
        teacher = login(self.teacher)
        old = self.send(teacher, self.a).data["id"]
        teacher.patch(f"/api/students/{self.a.id}/", {"blood_group": "A+"}, format="json")
        self.send(teacher, self.a)
        login(self.office).post(f"/api/id-card-requests/{old}/status/", {"status": "CANCELLED"}, format="json")
        self.assertEqual(self.status_of(teacher, self.a), "SENT")

    def test_office_can_only_fill_missing_photo_for_active_submission(self):
        teacher, office = login(self.teacher), login(self.office)
        batch = self.send(teacher, self.a, self.b).data["id"]

        def upload(client, student, consent="1"):
            return client.post(f"/api/id-office/students/{student.pk}/photo/",
                               {"request_id": batch, "photo": jpeg(), "consent": consent}, format="multipart")

        self.assertEqual(upload(teacher, self.a).status_code, 403)
        self.assertEqual(upload(office, self.outsider).status_code, 404)
        self.assertEqual(upload(office, self.a, "").status_code, 400)
        self.assertEqual(upload(office, self.a).status_code, 200)
        self.a.refresh_from_db()
        self.assertEqual(self.a.photo_consent_by_id, self.office.pk)
        self.assertIsNotNone(self.a.id_card_sent_at)
        self.assertTrue(self.a.id_card_request_rows.get().details["has_photo"])
        self.assertEqual(upload(office, self.a).status_code, 400)
        for state in ["DELIVERED", "CANCELLED"]:
            IdCardRequest.objects.filter(pk=batch).update(status=state)
            self.assertEqual(upload(office, self.b).status_code, 404)

    def test_office_gets_csv_and_photo_of_requested_student(self):
        teacher = login(self.teacher)
        teacher.post(f"/api/students/{self.a.id}/photo/", {"photo": jpeg(), "consent": "1"}, format="multipart")
        office = login(self.office)
        # Not requested yet: the office cannot open the child's photo.
        self.assertEqual(office.get(f"/api/id-office/students/{self.a.id}/photo/").status_code, 404)
        req_id = self.send(teacher, self.a).data["id"]
        detail = office.get(f"/api/id-card-requests/{req_id}/").data
        photo_url = detail["students"][0]["photo_url"]
        self.assertTrue(
            photo_url.startswith(f"/api/id-card-requests/{req_id}/rows/")
            or photo_url.startswith(f"/api/id-office/students/{self.a.id}/photo/"),
            photo_url,
        )
        snap = office.get(photo_url)
        self.assertEqual(snap.status_code, 200)
        self.assertEqual(snap["Cache-Control"], "private, no-store, max-age=0")
        photo = office.get(f"/api/id-office/students/{self.a.id}/photo/")
        self.assertEqual(photo.status_code, 200)
        self.assertEqual(photo["Cache-Control"], "private, no-store, max-age=0")
        csv_text = office.get(f"/api/id-card-requests/{req_id}/csv/").content.decode("utf-8-sig")
        self.assertIn("Aarav", csv_text)
        self.assertIn("GR1", csv_text)

    def test_office_cannot_reach_other_panels(self):
        office = login(self.office)
        self.assertIn(office.get("/api/students/").status_code, (200, 403))
        if office.get("/api/students/").status_code == 200:
            self.assertEqual(office.get("/api/students/").data["results"], [])
        self.assertEqual(login(self.teacher).get("/api/id-office/schools/").status_code, 403)
        self.assertEqual(login(self.parent).get("/api/id-office/classes/?school=x").status_code, 403)

    def test_office_adds_divisions_and_teacher_sees_them(self):
        office = login(self.office)
        res = office.post(
            "/api/id-office/classes/",
            {"school": str(self.school.id), "class_name": "1", "sections": ["A", "b", "B"]},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertEqual([c["label"] for c in res.data["added"]], ["1A", "1B"])
        again = office.post(
            "/api/id-office/classes/",
            {"school": str(self.school.id), "class_name": "1", "sections": "A, C"},
            format="json",
        )
        self.assertEqual(again.data["skipped"], ["1A"])
        self.assertEqual([c["label"] for c in again.data["added"]], ["1C"])
        rows = {r["label"]: r for r in office.get(f"/api/id-office/classes/?school={self.school.id}").data["results"]}
        self.assertEqual(rows["1A"]["student_count"], 2)
        self.assertEqual(rows["1B"]["not_sent_count"], 1)
        teacher_labels = [r["label"] for r in login(self.teacher).get("/api/classes/").data["results"]]
        self.assertEqual(teacher_labels, ["1A", "1B", "1C"])

    def test_office_removes_only_empty_classes_and_can_add_it_back(self):
        office = login(self.office)
        full = SchoolClass.objects.create(school=self.school, class_name="1", section="A")
        empty = SchoolClass.objects.create(school=self.school, class_name="3", section="C")
        self.assertEqual(office.delete(f"/api/id-office/classes/{full.id}/").status_code, 400)
        self.assertEqual(office.delete(f"/api/id-office/classes/{empty.id}/").status_code, 204)
        back = office.post(
            "/api/id-office/classes/",
            {"school": str(self.school.id), "class_name": "3", "sections": ["C"]},
            format="json",
        )
        self.assertEqual(back.status_code, 201, back.data)
        self.assertEqual(back.data["added"][0]["id"], str(empty.id))

    def test_office_school_list_counts_new_requests(self):
        self.send(login(self.teacher), self.a)
        rows = {r["name"]: r for r in login(self.office).get("/api/id-office/schools/").data["results"]}
        self.assertEqual(rows["Alpha School"]["new_request_count"], 1)
        self.assertEqual(rows["Beta School"]["new_request_count"], 0)

    def test_create_id_office_login_command(self):
        call_command("create_id_office_login", "desk1", "--name", "ID desk", stdout=open("nul" if Path("nul").exists() else "/dev/null", "w"))
        user = User.objects.get(username="desk1")
        self.assertEqual(user.role, User.Role.ID_OFFICE)
        self.assertEqual(user.first_name, "ID desk")

    def test_teacher_self_card_is_private_and_not_a_student(self):
        route = "/api/id-card-requests/teacher/"
        client = login(self.teacher)
        data = dict(name="Ritu", designation="Science", phone="9000000000", school=str(self.school.pk))
        count = Student.objects.count()
        denied = login(self.other_teacher).post(route, {**data, "photo": jpeg()}, format="multipart")
        self.assertEqual(denied.status_code, 403)
        res = client.post(route, {**data, "photo": jpeg()}, format="multipart")
        self.assertEqual(res.status_code, 201, res.data)
        self.assertTrue(res.data["teacher_card"])
        self.assertEqual(Student.objects.count(), count)
        url = f"/api/id-card-requests/{res.data['id']}/"
        office = login(self.office)
        row = office.get(url).data["students"][0]
        self.assertIsNone(row["student"])
        self.assertEqual(row["details"]["designation"], "Science")
        self.assertEqual(office.get(row["photo_url"]).status_code, 200)
        peer = User.objects.create_user(username="peer", role="TEACHER", school=self.school)
        self.assertEqual(login(peer).get(row["photo_url"]).status_code, 404)
        self.assertContains(office.get(url + "csv/"), "Science")
        self.assertEqual(client.post(route, {**data, "photo": jpeg()}, format="multipart").status_code, 400)

    def test_teacher_card_extended_fields_and_validation(self):
        route = "/api/id-card-requests/teacher/"
        client = login(self.teacher)
        # Invalid joining date (too far in future / bad format) rejected.
        bad_future = client.post(
            route,
            dict(name="Ritu", designation="Science", phone="9000000000", school=str(self.school.pk),
                 joining_date="2099-01-01", photo=jpeg()),
            format="multipart",
        )
        self.assertEqual(bad_future.status_code, 400)
        self.assertIn("joining_date", bad_future.data)

        bad_old = client.post(
            route,
            dict(name="Ritu", designation="Science", phone="9000000000", school=str(self.school.pk),
                 joining_date="1900-01-01", photo=jpeg()),
            format="multipart",
        )
        self.assertEqual(bad_old.status_code, 400)
        self.assertIn("joining_date", bad_old.data)

        # Valid submission with all extended fields.
        res = client.post(
            route,
            dict(
                name="Ritu Sharma",
                designation="Senior Teacher",
                employee_id="EMP-07",
                phone="9000000000",
                school=str(self.school.pk),
                blood_group="O+",
                joining_date="2020-06-15",
                qualification="M.Sc., B.Ed.",
                father_name="Mahesh Sharma",
                husband_name="",
                remark="Morning shift",
                photo=jpeg(),
            ),
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        office = login(self.office)
        url = f"/api/id-card-requests/{res.data['id']}/"
        details = office.get(url).data["students"][0]["details"]
        self.assertEqual(details["joining_date"], "2020-06-15")
        self.assertEqual(details["qualification"], "M.Sc., B.Ed.")
        self.assertEqual(details["father_name"], "Mahesh Sharma")
        self.assertEqual(details["husband_name"], "")
        csv_resp = office.get(url + "csv/")
        for value in ("Joining date", "Qualification", "Husband name", "2020-06-15", "M.Sc., B.Ed.", "Mahesh Sharma"):
            self.assertContains(csv_resp, value)

    def test_teacher_card_legacy_payload_without_optional_fields(self):
        route = "/api/id-card-requests/teacher/"
        client = login(self.teacher)
        res = client.post(
            route,
            dict(name="Ritu Legacy", designation="Math", phone="9000000001", school=str(self.school.pk),
                 joining_date="", photo=jpeg()),
            format="multipart",
        )
        self.assertEqual(res.status_code, 201, res.data)
        details = login(self.office).get(f"/api/id-card-requests/{res.data['id']}/").data["students"][0]["details"]
        self.assertEqual(details["joining_date"], "")
        self.assertEqual(details["qualification"], "")
        self.assertEqual(details["father_name"], "")
        self.assertEqual(details["husband_name"], "")

    def test_student_contacts_and_proof(self):
        teacher = login(self.teacher)
        url = f"/api/students/{self.a.pk}/"
        fields = dict(father_name="Raj", mother_name="Priya", father_mobile="9111111111",
                      mother_mobile="9222222222", remark="Bus 4", card_number="s-123",
                      government_proof_last4="0017")
        saved = teacher.patch(url, fields, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["government_proof_last4"], "0017")
        self.assertEqual(teacher.patch(url, {"government_proof_last4": "123456789012"}, format="json").status_code, 400)
        other = teacher.patch(f"/api/students/{self.b.pk}/", {"card_number": "S-123"}, format="json")
        self.assertEqual(other.status_code, 400)
        req = self.send(teacher, self.a).data
        details = req["students"][0]["details"]
        self.assertEqual(details["mother_mobile"], "9222222222")
        self.assertNotIn("government_proof_last4", details)
        export = login(self.office).get(f"/api/id-card-requests/{req['id']}/csv/")
        for value in ("Raj", "Priya", "Bus 4", "S-123", "9111111111", "9222222222"):
            self.assertContains(export, value)
        self.assertNotContains(export, "government_proof_last4")
