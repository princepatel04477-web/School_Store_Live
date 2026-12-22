from datetime import timedelta
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from accounts.models import User
from common.models import AuditLog
from orders.models import WhatsAppOrderReference
from schools.models import City, School


class WhatsAppOrderReferenceTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.city1 = City.objects.create(name="Vadodara", code="BRC", state="Gujarat")
        cls.city2 = City.objects.create(name="Pune", code="PNQ", state="Maharashtra")
        cls.school1 = School.objects.create(name="Alpha School", code="ALP1", city=cls.city1)
        cls.school2 = School.objects.create(name="Beta School", code="BET1", city=cls.city1)
        cls.school_other_city = School.objects.create(name="Gamma School", code="GAM1", city=cls.city2)

        cls.boss = User.objects.create_user(
            username="boss_wa", password="StrongPassword123!", role=User.Role.BOSS, is_superuser=True
        )
        cls.admin1 = User.objects.create_user(
            username="admin_wa1", password="StrongPassword123!", role=User.Role.ADMIN, city=cls.city1
        )
        cls.admin2 = User.objects.create_user(
            username="admin_wa2", password="StrongPassword123!", role=User.Role.ADMIN, city=cls.city2
        )
        cls.admin_unassigned = User.objects.create_user(
            username="admin_wa_none", password="StrongPassword123!", role=User.Role.ADMIN, city=None
        )
        cls.sa1 = User.objects.create_user(
            username="sa_wa1", password="StrongPassword123!", role=User.Role.SCHOOL_ADMIN, city=cls.city1, school=cls.school1
        )
        cls.sa2 = User.objects.create_user(
            username="sa_wa2", password="StrongPassword123!", role=User.Role.SCHOOL_ADMIN, city=cls.city1, school=cls.school2
        )
        cls.sa_unassigned = User.objects.create_user(
            username="sa_wa_none", password="StrongPassword123!", role=User.Role.SCHOOL_ADMIN, city=cls.city1, school=None
        )
        cls.retailer = User.objects.create_user(
            username="retailer_wa", password="StrongPassword123!", role=User.Role.RETAILER, city=cls.city1
        )
        cls.teacher = User.objects.create_user(
            username="teacher_wa", password="StrongPassword123!", role=User.Role.TEACHER, city=cls.city1, school=cls.school1
        )
        cls.parent = User.objects.create_user(
            username="parent_wa", password="StrongPassword123!", role=User.Role.PARENT
        )

    def _create_ref(self, school_id=None):
        anon = APIClient()
        body = {
            "student_name": "Riya Shah",
            "student_class": "Class 4",
            "parent_name": "Meera Shah",
            "parent_mobile": "+91 98765 43210",
            "delivery_type": "HOME",
            "address": "12 MG Road, Vadodara",
            "items": [{"name": "White Shirt", "size": "30", "quantity": 2, "pricePaise": 45000}],
            "total_paise": 90000,
        }
        if school_id:
            body["school_id"] = str(school_id)
        return anon.post("/api/orders/whatsapp-references/", body, format="json")

    def test_school_scoped_resolution_and_fail_closed_roles(self):
        create_resp = self._create_ref(self.school1.id)
        self.assertEqual(create_resp.status_code, 201)
        ref_code = create_resp.json()["reference"]
        self.assertTrue(ref_code.startswith("WA-"))

        anon = APIClient()
        self.assertEqual(anon.get(f"/api/orders/whatsapp-references/{ref_code}/").status_code, 401)

        client = APIClient()
        for denied_user in (self.parent, self.teacher, self.retailer, self.sa2, self.sa_unassigned, self.admin2, self.admin_unassigned):
            client.force_authenticate(user=denied_user)
            self.assertEqual(
                client.get(f"/api/orders/whatsapp-references/{ref_code}/").status_code,
                403,
                f"Expected 403 for {denied_user.username}",
            )

        # Same-city ADMIN and owning SCHOOL_ADMIN are permitted
        for allowed_user in (self.admin1, self.sa1, self.boss):
            client.force_authenticate(user=allowed_user)
            ok_resp = client.get(f"/api/orders/whatsapp-references/{ref_code}/")
            self.assertEqual(ok_resp.status_code, 200)
            self.assertEqual(ok_resp.json()["parent_mobile"], "9876543210")

        # Audit log must not contain PII
        log = AuditLog.objects.filter(target_type="WhatsAppOrderReference").latest("created_at")
        serialized = str(log.details)
        self.assertNotIn("Riya Shah", serialized)
        self.assertNotIn("9876543210", serialized)
        self.assertNotIn("12 MG Road", serialized)

    def test_unassigned_reference_is_boss_only_and_expired_purges(self):
        create_resp = self._create_ref(None)
        self.assertEqual(create_resp.status_code, 201)
        ref_code = create_resp.json()["reference"]

        client = APIClient()
        for non_boss in (self.admin1, self.sa1, self.retailer):
            client.force_authenticate(user=non_boss)
            self.assertEqual(client.get(f"/api/orders/whatsapp-references/{ref_code}/").status_code, 403)

        client.force_authenticate(user=self.boss)
        self.assertEqual(client.get(f"/api/orders/whatsapp-references/{ref_code}/").status_code, 200)

        # Expire and verify 404 + purge
        WhatsAppOrderReference.objects.filter(reference_code=ref_code).update(
            expires_at=timezone.now() - timedelta(minutes=1)
        )
        self.assertEqual(client.get(f"/api/orders/whatsapp-references/{ref_code}/").status_code, 404)
        self.assertEqual(WhatsAppOrderReference.purge_expired(), 1)
        self.assertFalse(WhatsAppOrderReference.objects.filter(reference_code=ref_code).exists())
