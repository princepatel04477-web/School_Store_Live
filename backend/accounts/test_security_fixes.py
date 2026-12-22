from datetime import timedelta
from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import PasswordSetupToken, User
from schools.models import City, School


class TeacherInviteAndScopingTests(TestCase):
    def setUp(self):
        cache.clear()  # sign-in attempts count across tests

    @classmethod
    def setUpTestData(cls):
        cls.city1 = City.objects.create(name="Surat", code="SRT", state="Gujarat")
        cls.city2 = City.objects.create(name="Ahmedabad", code="AMD", state="Gujarat")
        cls.school1 = School.objects.create(name="School One", code="SCH1", city=cls.city1)
        cls.school2 = School.objects.create(name="School Two", code="SCH2", city=cls.city2)

        cls.boss = User.objects.create_user(
            username="boss_sec",
            password="StrongPassword123!",
            role=User.Role.BOSS,
            is_superuser=True,
            is_staff=True,
        )
        cls.admin1 = User.objects.create_user(
            username="admin_sec1",
            password="StrongPassword123!",
            role=User.Role.ADMIN,
            city=cls.city1,
            is_staff=True,
        )
        cls.school_admin1 = User.objects.create_user(
            username="sa_sec1",
            password="StrongPassword123!",
            role=User.Role.SCHOOL_ADMIN,
            city=cls.city1,
            school=cls.school1,
        )

    def test_teacher_invite_token_is_single_use_and_never_exposes_passwords(self):
        client = APIClient()
        client.force_authenticate(user=self.school_admin1)

        resp = client.post(
            "/api/auth/users/create-teacher/",
            {"first_name": "Asha", "last_name": "Patel", "school": str(self.school1.id)},
            format="json",
        )
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertNotIn("issued_password", data)
        self.assertTrue(data.get("setup_token"))

        teacher = User.objects.get(pk=data["id"])
        self.assertFalse(teacher.has_usable_password())

        # List and detail endpoints must never return passwords
        list_resp = client.get("/api/auth/users/?role=TEACHER")
        self.assertEqual(list_resp.status_code, 200)
        for row in list_resp.json()["results"]:
            self.assertNotIn("issued_password", row)
            self.assertNotIn("issued_password_token", row)

        # Redeem invite token anonymously
        anon = APIClient()
        confirm_resp = anon.post(
            "/api/auth/password-setup/confirm/",
            {"token": data["setup_token"], "password": "TeacherNewPass99!"},
            format="json",
        )
        self.assertEqual(confirm_resp.status_code, 200)
        teacher.refresh_from_db()
        self.assertTrue(teacher.check_password("TeacherNewPass99!"))
        self.assertFalse(teacher.must_change_password)

        # Single-use: second redemption must fail
        replay_resp = anon.post(
            "/api/auth/password-setup/confirm/",
            {"token": data["setup_token"], "password": "AnotherPassword99!"},
            format="json",
        )
        self.assertEqual(replay_resp.status_code, 400)

    def test_regenerate_password_retires_old_credentials_and_blocks_expired_token(self):
        teacher = User.objects.create_user(
            username="654321",
            password="OldPassword123!",
            role=User.Role.TEACHER,
            city=self.city1,
            school=self.school1,
        )
        client = APIClient()
        client.force_authenticate(user=self.school_admin1)

        resp = client.post(f"/api/auth/users/{teacher.id}/regenerate-password/")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertNotIn("issued_password", payload)
        self.assertTrue(payload.get("reset_token"))

        teacher.refresh_from_db()
        self.assertFalse(teacher.has_usable_password())

        # Expire the token and verify redemption fails
        PasswordSetupToken.objects.filter(user=teacher).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        anon = APIClient()
        expired_resp = anon.post(
            "/api/auth/password-setup/confirm/",
            {"token": payload["reset_token"], "password": "ValidPassword99!"},
            format="json",
        )
        self.assertEqual(expired_resp.status_code, 400)

    def test_only_boss_can_grant_all_schools_access(self):
        client = APIClient()
        client.force_authenticate(user=self.admin1)
        resp_admin = client.post(
            "/api/auth/users/create-teacher/",
            {"first_name": "Ravi", "school": str(self.school1.id), "all_schools_access": True},
            format="json",
        )
        self.assertEqual(resp_admin.status_code, 403)

        client.force_authenticate(user=self.school_admin1)
        resp_sa = client.post(
            "/api/auth/users/create-teacher/",
            {"first_name": "Ravi", "all_schools_access": True},
            format="json",
        )
        self.assertEqual(resp_sa.status_code, 403)

        client.force_authenticate(user=self.boss)
        resp_boss = client.post(
            "/api/auth/users/create-teacher/",
            {"first_name": "Ravi", "all_schools_access": True},
            format="json",
        )
        self.assertEqual(resp_boss.status_code, 201)
        self.assertTrue(resp_boss.json()["all_schools_access"])
