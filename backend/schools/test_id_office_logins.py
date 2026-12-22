"""The ID office's teacher logins: one-time setup links, never a readable password."""

import time
from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import PasswordSetupToken, User

from .models import City, School, SchoolBranch
from .test_teacher_portal import login

URL = "/api/id-office/teachers/"
PASSWORD = "Chalk-Board-731"


class IdOfficeLoginTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)  # sign-in attempts count across tests
        self.city = City.objects.create(name="Surat", code="SUR")
        self.school = School.objects.create(city=self.city, name="Alpha School", code="ALPHA")
        self.other_school = School.objects.create(city=self.city, name="Beta School", code="BETA")
        self.branch = SchoolBranch.objects.create(school=self.school, city=self.city, name="North")

        def user(name, role, **extra):
            return User.objects.create_user(username=f"lg_{name}", password="x", role=role, **extra)

        self.teacher = user("teacher", User.Role.TEACHER, school=self.school, city=self.city, first_name="Ritu")
        self.other = user("other", User.Role.TEACHER, school=self.other_school, city=self.city)
        self.admin = user("admin", User.Role.SCHOOL_ADMIN, school=self.school, branch=self.branch)
        self.roaming = user("roaming", User.Role.TEACHER, all_schools_access=True)
        self.office = login(user("office", User.Role.ID_OFFICE))

    def confirm(self, token, password=PASSWORD):
        return APIClient().post(
            "/api/auth/password-setup/confirm/", {"token": token, "password": password}, format="json"
        )

    def sign_in(self, username, password=PASSWORD):
        return APIClient().post("/api/auth/token/", {"username": username, "password": password}, format="json")

    def rows(self):
        res = self.office.get(f"{URL}?school={self.school.id}")
        self.assertEqual(res.status_code, 200, res.data)
        return {r["username"]: r for r in res.data["results"]}

    def test_new_login_is_set_up_with_the_link_once(self):
        res = self.office.post(
            URL,
            {"school": str(self.school.id), "branch": str(self.branch.id), "first_name": "Meena", "phone": "98765 43210"},
            format="json",
        )
        self.assertEqual(res.status_code, 201, res.data)
        self.assertRegex(res.data["username"], r"^\d{6}$")
        self.assertEqual((res.data["phone"], res.data["branch_name"]), ("9876543210", self.branch.display_name))
        self.assertNotIn("issued_password", res.data)
        self.assertFalse(self.rows()[res.data["username"]]["password_set"])

        token = res.data["setup_token"]
        self.assertFalse(PasswordSetupToken.objects.filter(token_hash=token).exists())
        self.assertEqual(self.confirm(token).status_code, 200)
        self.assertEqual(self.sign_in(res.data["username"]).status_code, 200)
        self.assertEqual(self.confirm(token, "Another-Word-52").status_code, 400)

        row = self.rows()[res.data["username"]]
        self.assertTrue(row["password_set"])
        self.assertNotIn("setup_token", row)

    def test_list_shows_every_login_but_only_own_teachers_can_change(self):
        rows = self.rows()
        self.assertEqual(set(rows), {"lg_teacher", "lg_admin", "lg_roaming"})
        self.assertEqual([u for u, r in rows.items() if r["office_can_change"]], ["lg_teacher"])
        for user in (self.admin, self.roaming):
            self.assertEqual(self.office.post(f"{URL}{user.id}/setup-link/").status_code, 404)
            self.assertEqual(
                self.office.patch(f"{URL}{user.id}/", {"is_active": False}, format="json").status_code, 404
            )

    def test_new_link_retires_the_old_password_session_and_link(self):
        old_client = login(self.teacher)
        self.assertEqual(old_client.get("/api/auth/me/").status_code, 200)
        # Sign-out works to the second, so make the link a moment after the sign-in.
        with patch("accounts.revocation.time.time", return_value=time.time() + 2):
            first = self.office.post(f"{URL}{self.teacher.id}/setup-link/").data["setup_token"]
        self.assertEqual(old_client.get("/api/auth/me/").status_code, 401)
        self.assertEqual(self.sign_in("lg_teacher", "x").status_code, 401)
        second = self.office.post(f"{URL}{self.teacher.id}/setup-link/").data["setup_token"]
        self.assertEqual(self.confirm(first).status_code, 400)
        self.assertEqual(self.confirm(second).status_code, 200)

    def test_expired_link_is_refused(self):
        token = self.office.post(f"{URL}{self.teacher.id}/setup-link/").data["setup_token"]
        PasswordSetupToken.objects.filter(user=self.teacher).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.confirm(token).status_code, 400)

    def test_paused_login_cannot_use_or_get_a_link(self):
        token = self.office.post(f"{URL}{self.teacher.id}/setup-link/").data["setup_token"]
        paused = self.office.patch(f"{URL}{self.teacher.id}/", {"is_active": False}, format="json")
        self.assertFalse(paused.data["is_active"])
        self.assertEqual(self.confirm(token).status_code, 400)
        self.assertEqual(self.office.post(f"{URL}{self.teacher.id}/setup-link/").status_code, 400)
        on = self.office.patch(f"{URL}{self.teacher.id}/", {"is_active": True}, format="json")
        self.assertTrue(on.data["is_active"])

    def test_bad_input_and_other_roles_are_refused(self):
        school = str(self.school.id)
        other_branch = SchoolBranch.objects.create(school=self.other_school, city=self.city, name="East")
        self.assertEqual(self.office.get(URL).status_code, 400)
        self.assertEqual(self.office.get(f"{URL}?school=nope").status_code, 400)
        self.assertEqual(self.office.post(URL, {"school": school}, format="json").status_code, 400)
        self.assertEqual(self.office.post(URL, {"first_name": "A"}, format="json").status_code, 400)
        wrong = {"school": school, "first_name": "A", "branch": str(other_branch.id)}
        self.assertEqual(self.office.post(URL, wrong, format="json").status_code, 404)
        self.assertEqual(self.office.patch(f"{URL}{self.teacher.id}/", {}, format="json").status_code, 400)
        for client in (login(self.teacher), login(self.admin)):
            self.assertEqual(client.get(f"{URL}?school={school}").status_code, 403)
            self.assertEqual(client.post(URL, {"school": school, "first_name": "A"}, format="json").status_code, 403)
            self.assertEqual(client.post(f"{URL}{self.teacher.id}/setup-link/").status_code, 403)
        self.assertEqual(APIClient().get(f"{URL}?school={school}").status_code, 401)
