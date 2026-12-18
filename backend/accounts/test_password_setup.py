"""The setup link a school partner login receives: single use, expires, ends old sessions."""

import secrets
from datetime import timedelta

from django.core.cache import cache
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import PasswordSetupToken, User

URL = "/api/auth/password-setup/confirm/"


def _pw() -> str:
    """A strong throwaway password made at run time, so no password sits in the code."""
    return "Tt-" + secrets.token_urlsafe(12)


class PasswordSetupConfirmTests(TestCase):
    def setUp(self):
        cache.clear()  # the login throttle counts across tests otherwise
        self.old, self.new = _pw(), _pw()
        self.user = User.objects.create_user(username="partner_link_test", password=self.old, role=User.Role.SCHOOL_PARTNER)
        self.user.must_change_password = True
        self.user.save(update_fields=["must_change_password"])
        _, self.token = PasswordSetupToken.issue_for_user(self.user)
        self.client = APIClient()

    def test_link_sets_password_once(self):
        res = self.client.post(URL, {"token": self.token, "password": self.new}, format="json")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json()["username"], "partner_link_test")
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new))
        self.assertFalse(self.user.must_change_password)
        again = self.client.post(URL, {"token": self.token, "password": _pw()}, format="json")
        self.assertEqual(again.status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.new))

    def test_expired_or_unknown_link_is_refused(self):
        PasswordSetupToken.objects.filter(user=self.user).update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.client.post(URL, {"token": self.token, "password": self.new}, format="json").status_code, 400)
        self.assertEqual(self.client.post(URL, {"token": "not-a-token", "password": self.new}, format="json").status_code, 400)
        self.user.refresh_from_db()
        self.assertTrue(self.user.check_password(self.old))

    def test_weak_password_and_disabled_user_are_refused(self):
        self.assertEqual(self.client.post(URL, {"token": self.token, "password": "123"}, format="json").status_code, 400)
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])
        self.assertEqual(self.client.post(URL, {"token": self.token, "password": self.new}, format="json").status_code, 400)
