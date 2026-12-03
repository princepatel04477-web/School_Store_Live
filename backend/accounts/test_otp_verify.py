from unittest import mock

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from accounts.models import User
from accounts.views import OTPRateThrottle

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
# DRF copies DEFAULT_THROTTLE_RATES onto the throttle class at import time, so
# override_settings(REST_FRAMEWORK=...) does not change the rate. Patch the class.
HIGH_OTP_RATES = {**OTPRateThrottle.THROTTLE_RATES, "otp": "1000/min"}


@override_settings(
    CACHES=LOCMEM,
    DEBUG=False,
    SMS_PROVIDER="console",
    OTP_DEMO_MODE=False,
)
class OTPVerifyContractTests(TestCase):
    """Contract tests for /api/auth/otp/send/ and /api/auth/otp/verify/."""

    def setUp(self):
        cache.clear()
        self.client = APIClient()

    def _send(self, phone):
        res = self.client.post("/api/auth/otp/send/", {"phone": phone}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        return cache.get(f"otp:{phone}")

    def test_a_wrong_code_gives_400_no_tokens_and_no_new_user(self):
        phone = "9876500001"
        code = self._send(phone)
        wrong = "000000" if code != "000000" else "111111"

        users_before = User.objects.count()
        res = self.client.post("/api/auth/otp/verify/", {"phone": phone, "otp": wrong}, format="json")

        self.assertEqual(res.status_code, 400)
        self.assertIn("detail", res.data)
        self.assertNotIn("code", res.data)
        self.assertNotIn("access", res.data)
        self.assertNotIn("refresh", res.data)
        self.assertEqual(User.objects.count(), users_before)

    @mock.patch.object(OTPRateThrottle, "THROTTLE_RATES", HIGH_OTP_RATES)
    def test_b_five_wrong_tries_burn_the_code(self):
        # 7 requests in a minute: lift only the rate limit so the code limit is what is tested.
        phone = "9876500002"
        code = self._send(phone)
        wrong = "000000" if code != "000000" else "111111"

        for _ in range(5):
            res = self.client.post("/api/auth/otp/verify/", {"phone": phone, "otp": wrong}, format="json")
            self.assertEqual(res.status_code, 400)

        res_right = self.client.post("/api/auth/otp/verify/", {"phone": phone, "otp": code}, format="json")
        self.assertEqual(res_right.status_code, 400)
        self.assertNotIn("access", res_right.data)

    def test_c_expired_code_gives_400(self):
        phone = "9876500003"
        code = self._send(phone)
        cache.delete(f"otp:{phone}")

        res = self.client.post("/api/auth/otp/verify/", {"phone": phone, "otp": code}, format="json")
        self.assertEqual(res.status_code, 400)
        self.assertIn("detail", res.data)
        self.assertNotIn("code", res.data)

    def test_d_resend_invalidates_old_code(self):
        phone = "9876500004"
        old_code = self._send(phone)
        new_code = self._send(phone)
        self.assertNotEqual(old_code, new_code)

        res_old = self.client.post("/api/auth/otp/verify/", {"phone": phone, "otp": old_code}, format="json")
        self.assertEqual(res_old.status_code, 400)

        # Freshly resend so the 1 wrong try above hasn't burned anything, then verify new code works
        new_code_2 = self._send(phone)
        res_new = self.client.post("/api/auth/otp/verify/", {"phone": phone, "otp": new_code_2}, format="json")
        self.assertEqual(res_new.status_code, 200, res_new.content)
        self.assertIn("access", res_new.data)
        self.assertIn("refresh", res_new.data)

    def test_e_staff_number_creates_separate_parent_and_keeps_staff_unchanged(self):
        phone = "9876500005"
        staff = User.objects.create_user(
            username="staff_otp_check",
            password="StaffPassword123!",
            role=User.Role.TEACHER,
            phone=phone,
        )
        password_hash_before = staff.password

        code = self._send(phone)
        res = self.client.post("/api/auth/otp/verify/", {"phone": phone, "otp": code}, format="json")
        self.assertEqual(res.status_code, 200, res.content)
        self.assertTrue(res.data["created"])
        self.assertEqual(res.data["user"]["role"], User.Role.PARENT)
        self.assertNotEqual(res.data["user"]["id"], str(staff.id))

        staff.refresh_from_db()
        self.assertEqual(staff.role, User.Role.TEACHER)
        self.assertEqual(staff.password, password_hash_before)
        self.assertTrue(staff.check_password("StaffPassword123!"))

    def test_f_send_for_registered_and_unknown_return_same_status_and_keys(self):
        registered_phone = "9876500006"
        unknown_phone = "9876500007"
        User.objects.create_user(
            username="parent_registered_otp",
            password="ParentPassword123!",
            role=User.Role.PARENT,
            phone=registered_phone,
        )

        res_reg = self.client.post("/api/auth/otp/send/", {"phone": registered_phone}, format="json")
        res_unk = self.client.post("/api/auth/otp/send/", {"phone": unknown_phone}, format="json")

        self.assertEqual(res_reg.status_code, 200)
        self.assertEqual(res_unk.status_code, 200)
        self.assertEqual(set(res_reg.data.keys()), set(res_unk.data.keys()))

    def test_g_wrong_code_for_registered_and_unknown_return_byte_identical_bodies(self):
        registered_phone = "9876500008"
        unknown_phone = "9876500009"
        User.objects.create_user(
            username="parent_registered_verify",
            password="ParentPassword123!",
            role=User.Role.PARENT,
            phone=registered_phone,
        )

        code_reg = self._send(registered_phone)
        code_unk = self._send(unknown_phone)
        wrong_reg = "000000" if code_reg != "000000" else "111111"
        wrong_unk = "000000" if code_unk != "000000" else "111111"

        res_reg = self.client.post(
            "/api/auth/otp/verify/", {"phone": registered_phone, "otp": wrong_reg}, format="json"
        )
        res_unk = self.client.post(
            "/api/auth/otp/verify/", {"phone": unknown_phone, "otp": wrong_unk}, format="json"
        )

        self.assertEqual(res_reg.status_code, 400)
        self.assertEqual(res_unk.status_code, 400)
        self.assertEqual(res_reg.content, res_unk.content)

    def test_h_sixth_otp_request_in_a_minute_gives_429(self):
        # Real limit (5/min, scope "otp"); the phone maps 429 to signin.tooMany.
        self.assertEqual(OTPRateThrottle().get_rate(), "5/min")
        statuses = [
            self.client.post("/api/auth/otp/send/", {"phone": "9876500010"}, format="json").status_code
            for _ in range(6)
        ]
        self.assertEqual(statuses[:5], [200] * 5, statuses)
        self.assertEqual(statuses[5], 429, statuses)
