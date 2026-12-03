from django.test import SimpleTestCase, override_settings

from orders.payment import RazorpayGateway


class EnvironmentGuardTests(SimpleTestCase):
    @override_settings(
        RAZORPAY_KEY_ID="rzp_test_env_guard",
        RAZORPAY_KEY_SECRET="env_guard_secret",
        RAZORPAY_WEBHOOK_SECRET="env_guard_webhook_secret",
    )
    def test_razorpay_sdk_is_installed_and_gateway_is_usable(self):
        self.assertTrue(
            RazorpayGateway().is_usable(),
            "razorpay is not installed: pip install -r requirements.txt",
        )
