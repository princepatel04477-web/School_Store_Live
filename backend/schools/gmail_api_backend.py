"""Django email backend using Gmail's HTTPS API with a dedicated OAuth sender."""

import base64
import json
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.mail.backends.base import BaseEmailBackend
from django.core.exceptions import ImproperlyConfigured


class GmailApiEmailBackend(BaseEmailBackend):
    """Send Django MIME messages through Gmail without an SMTP connection."""

    def _access_token(self):
        credentials = {
            "client_id": settings.GMAIL_OAUTH_CLIENT_ID,
            "client_secret": settings.GMAIL_OAUTH_CLIENT_SECRET,
            "refresh_token": settings.GMAIL_OAUTH_REFRESH_TOKEN,
            "grant_type": "refresh_token",
        }
        if not all(credentials.values()):
            raise ImproperlyConfigured("Gmail API OAuth credentials are incomplete.")
        request = Request(
            "https://oauth2.googleapis.com/token",
            data=urlencode(credentials).encode("ascii"),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        try:
            with urlopen(request, timeout=settings.EMAIL_TIMEOUT) as response:
                token = json.load(response).get("access_token")
        except (HTTPError, URLError, TimeoutError) as exc:
            raise RuntimeError("Gmail API OAuth token refresh failed.") from exc
        if not token:
            raise RuntimeError("Gmail API OAuth response omitted the access token.")
        return token

    def send_messages(self, email_messages):
        if not email_messages:
            return 0
        sent = 0
        try:
            token = self._access_token()
            for message in email_messages:
                if not message.recipients():
                    continue
                raw = base64.urlsafe_b64encode(message.message().as_bytes()).decode("ascii")
                request = Request(
                    "https://gmail.googleapis.com/gmail/v1/users/me/messages/send",
                    data=json.dumps({"raw": raw}).encode("utf-8"),
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                )
                try:
                    with urlopen(request, timeout=settings.EMAIL_TIMEOUT) as response:
                        result = json.load(response)
                except HTTPError as exc:
                    if exc.code >= 500:
                        raise TimeoutError("Gmail API delivery outcome is uncertain.") from exc
                    raise RuntimeError(f"Gmail API rejected the message (HTTP {exc.code}).") from exc
                except (URLError, TimeoutError, ValueError) as exc:
                    raise TimeoutError("Gmail API delivery outcome is uncertain.") from exc
                if not result.get("id"):
                    raise TimeoutError("Gmail API response did not confirm delivery.")
                sent += 1
        except Exception:
            if not self.fail_silently:
                raise
        return sent
