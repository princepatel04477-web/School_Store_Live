# Gmail SMTP and Google Workspace receiving (ID Card Confirmations)

## Render Free demo using the Gmail API

Render Free blocks direct SMTP. The Gmail HTTPS backend uses OAuth credentials for the Workspace sender with only the gmail.send scope.

```env
EMAIL_BACKEND=schools.gmail_api_backend.GmailApiEmailBackend
GMAIL_OAUTH_CLIENT_ID=
GMAIL_OAUTH_CLIENT_SECRET=
GMAIL_OAUTH_REFRESH_TOKEN=
DEFAULT_FROM_EMAIL=info@colorbenz.com
EMAIL_REPLY_TO=info@colorbenz.com
ID_CARD_OFFICE_EMAIL=info@colorbenz.com
EMAIL_NOTIFICATIONS_ENABLED=1
EMAIL_RATE_LIMIT_PER_MINUTE=5
```

Configure these environment settings wherever the API and background delivery worker run. Keep OAuth secrets in the deployment secret store. For SMTP on a host that permits outbound port 587, select Django's SMTP backend instead and use the SMTP settings below.

## Current sending and receiving configuration

The sender and ID Office notification mailbox are both the Google Workspace account info@colorbenz.com. Authenticate to Gmail's SMTP service with that account; the ID Office receives a copy of each request. School and teacher confirmations continue to use their configured recipient addresses.

```env
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=1
EMAIL_USE_SSL=0
EMAIL_HOST_USER=info@colorbenz.com
EMAIL_HOST_PASSWORD=
DEFAULT_FROM_EMAIL=info@colorbenz.com
EMAIL_REPLY_TO=info@colorbenz.com
ID_CARD_OFFICE_EMAIL=info@colorbenz.com
EMAIL_NOTIFICATIONS_ENABLED=1
EMAIL_RATE_LIMIT_PER_MINUTE=5
```

Generate a dedicated app password while signed in to the Workspace account at https://myaccount.google.com/apppasswords (two-step verification required). Enter the app password directly into the local ignored .env or the deployment secret store. Configure the same environment settings on both the API and delivery worker, and restart them after adding the credential. Django expects the environment variables in the running process; simply editing .env does not automatically configure a hosted service. Confirm the actual production URL for APP_PUBLIC_URL when deploying to enable tracking links.

See https://support.google.com/accounts/answer/185833 for Google's app password guidance.

Alternatively, configure the Workspace SMTP relay using the instructions below.


Official reference: https://support.google.com/a/answer/2956491

SchoolStore sends one transactional confirmation email per newly created student or teacher ID card request to the school's configured recipient list and (when available) the submitting teacher's email on their account. The app has no email verification step: staff enter that address, so check it before relying on it. No student portraits or sensitive personal card fields are ever included in emails.

## 1. Google Workspace Admin Console Configuration

1. Sign in to **Google Admin Console** -> **Apps** -> **Google Workspace** -> **Gmail** -> **Routing**.
2. Under **SMTP relay service**, click **Configure** (or **Add another rule**).
3. Enter a description, e.g. `SchoolStore ID Card Notifications`.
4. **Allowed senders**: Select **Only addresses in my domains** (recommended).
5. **Authentication**:
   - Either add your server's static outbound IP address under **Only accept mail from the specified IP addresses** (recommended if running behind a static egress IP), **and/or**
   - Enable **Require SMTP Authentication** and use a dedicated Workspace service account or App Password.
6. **Encryption**: Check **Require TLS encryption**.
7. Save the rule and allow up to 15 minutes for propagation.
8. Confirm SPF (`include:_spf.google.com`), DKIM, and DMARC records are active for the sending domain.

## 2. Backend Environment Variables

Set these in the server secret store / `.env` (never commit secrets):

```env
EMAIL_BACKEND=django.core.mail.backends.smtp.EmailBackend
EMAIL_HOST=smtp-relay.gmail.com
EMAIL_PORT=587
EMAIL_USE_TLS=1
EMAIL_USE_SSL=0
EMAIL_TIMEOUT=15
DEFAULT_FROM_EMAIL=idcards@your-schoolstore-domain.com
EMAIL_REPLY_TO=support@your-schoolstore-domain.com
# Optional if SMTP Authentication is enabled in the relay rule:
EMAIL_HOST_USER=
EMAIL_HOST_PASSWORD=
# Feature flag and throttling (adjust to match your Google Workspace relay quota)
EMAIL_NOTIFICATIONS_ENABLED=1
EMAIL_RATE_LIMIT_PER_MINUTE=30
EMAIL_MAX_RETRIES=3
# Base URL used in authenticated tracking links
APP_PUBLIC_URL=https://your-production-domain.com
```

For local/automated tests, Django defaults to `django.core.mail.backends.locmem.EmailBackend` (in tests) and `console.EmailBackend` (in local DEBUG without `EMAIL_HOST`).

## 3. Per-School Recipients

Authorized Boss / ID Office staff can configure recipient addresses per school inside:
**Teachers & ID Office -> Schools -> [School] -> Requests -> Confirmation email recipients**.

Separate multiple addresses with commas or spaces. If left blank, the school's `contact_email` is used as a fallback when set.

## 4. Reliability, Recovery & Failure Handling

- Confirmation events are persisted atomically (`IdCardNotificationEvent`) in the same DB transaction as request creation, keyed uniquely by `(request, role, email)`.
- Delivery is enqueued only after transaction commit via `transaction.on_commit()`.
- Celery Beat runs `schools.recover_id_card_notifications` every 2 minutes to pick up any `QUEUED` or retryable `FAILED` events missed by the worker.
- One worker claims an event by moving it to **SENDING** before it connects, so two workers never send the same email.
- If the relay cannot be reached at all (blocked port, wrong host, refused login), nothing was handed over. The event is **FAILED** and retried up to `EMAIL_MAX_RETRIES`. After that, staff can press **Retry** for one more attempt.
- If the connection is lost while the message is being handed over, or a worker dies while SENDING (noticed after 10 minutes), the event is **AMBIGUOUS**. It is never resent automatically. Staff check the inbox first, then press **Resend anyway**.
- With the SMTP backend, sending is refused with a clear message while `DEFAULT_FROM_EMAIL` is missing or a placeholder address.
- `EMAIL_RATE_LIMIT_PER_MINUTE` is shared by all workers through the cache. Events over the limit stay queued.
- The tracking link opens `/id-office/request/<id>` for the office and `/teacher/cards/request/<id>` for the school and teacher. A person who is signed out signs in first and is then taken to the request.
- Mail failures never lose an ID card request or block printing.

## 5. Verifying Connectivity (Non-Production)

From the deployment host, verify TCP egress to port 587:

```bash
python -c "import smtplib; s = smtplib.SMTP('smtp-relay.gmail.com', 587, timeout=10); print(s.ehlo()); print(s.starttls()); s.quit()"
```

Only send a live test email to an explicitly approved recipient address.
