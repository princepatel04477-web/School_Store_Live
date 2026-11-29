"""Photo download links are signed with PHOTO_LINK_KEY, so Supabase can sign the same links
without ever holding SECRET_KEY (which also signs sign-in tokens)."""

import hashlib
import hmac
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from django.test import TestCase, override_settings

from orders.storage import generate_presigned_download


def _sign(secret: str, key: str, expires: int) -> str:
    return hmac.new(secret.encode(), f"get:{key}:{expires}".encode(), hashlib.sha256).hexdigest()


class PhotoLinkKeyTests(TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        self.key = "customisations/test/child photo+1.jpg"
        path = self.dir / "customisations" / "test" / "child photo+1.jpg"
        path.parent.mkdir(parents=True)
        path.write_bytes(b"\xff\xd8\xff photo")

    def _get(self, key, expires, signature):
        return self.client.get("/api/storage/local-download/",
                               {"key": key, "expires": expires, "signature": signature})

    def test_link_is_signed_with_the_photo_key(self):
        with override_settings(PHOTO_LINK_KEY="photo-only-key", CUSTOMISATION_LOCAL_DIR=self.dir):
            url = generate_presigned_download(self.key)
            q = parse_qs(urlparse(url).query)
            self.assertEqual(q["key"], [self.key])
            self.assertEqual(q["signature"], [_sign("photo-only-key", self.key, int(q["expires"][0]))])
            self.assertEqual(self.client.get(url).status_code, 200)

    def test_old_link_signed_with_secret_key_still_opens(self):
        from django.conf import settings

        expires = int(time.time()) + 60
        with override_settings(PHOTO_LINK_KEY="photo-only-key", CUSTOMISATION_LOCAL_DIR=self.dir):
            resp = self._get(self.key, expires, _sign(settings.SECRET_KEY, self.key, expires))
            self.assertEqual(resp.status_code, 200)

    def test_any_other_key_is_refused(self):
        expires = int(time.time()) + 60
        with override_settings(PHOTO_LINK_KEY="photo-only-key", CUSTOMISATION_LOCAL_DIR=self.dir):
            self.assertEqual(self._get(self.key, expires, _sign("guess", self.key, expires)).status_code, 403)

    def test_without_a_photo_key_secret_key_signs(self):
        from django.conf import settings

        with override_settings(PHOTO_LINK_KEY="", CUSTOMISATION_LOCAL_DIR=self.dir):
            q = parse_qs(urlparse(generate_presigned_download(self.key)).query)
            self.assertEqual(q["signature"], [_sign(settings.SECRET_KEY, self.key, int(q["expires"][0]))])
