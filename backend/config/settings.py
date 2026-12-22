"""
Django settings for School Store.

Performance Architecture (P1–P8):
- Target load (P1): ~500 concurrent users, 200 RPS peak on a single modest server.
- Network budget (P2): 200 RPS * 30 KB * 8 bits = 48 Mbps. All list APIs are paginated
  with PAGE_SIZE=25 and MAX_PAGE_SIZE=50.
- Indexed lookups (P3): Every request-path query uses composite B-tree indexes.
- UUID v4 PKs (P4): Generated in application memory via uuid.uuid4.
- Background jobs (P5): Slow tasks (imports, exports, reports, emails) run in Celery over Redis.
- Synchronous transactions (P6): Orders, payments, and stock updates run in atomic DB transactions.
- Bounded DB Connection Pool (P7):
    PostgreSQL max_connections = 100
    Web workers (4 Gunicorn workers) x Pool max_size (10) = 40 connections
    Celery workers (4 processes)     x Pool max_size (2)  =  8 connections
    Admin / maintenance headroom                          = 10 connections
    ----------------------------------------------------------------------
    Total maximum connections                             = 58 << 100 (max_connections)
  Set DB_POOL_MAX_SIZE per process group (10 for web, 2 for Celery). Django's
  persistent connection wrappers have a 60-second age; psycopg's bounded pool
  limits the number of PostgreSQL connections. PgBouncer is an optional alternative
  (see infra/pgbouncer.ini), not an additional pool to stack on top of this pool.
- Redis caching (P8): Read-heavy catalogue & school lists cached in Redis with explicit invalidation.
"""

import os
import sys
from datetime import timedelta
from pathlib import Path

from celery.schedules import crontab
from urllib.parse import parse_qs, unquote, urlparse

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ.get(
    "DJANGO_SECRET_KEY",
    "django-insecure-school-store-high-throughput-secret-key-2026",
)

DEBUG = os.environ.get("DJANGO_DEBUG", "1") == "1"
INDIA_STOCK = os.environ.get("STOCK_SCOPE", "india").lower() == "india"


def _env_list(name):
    return [v.strip() for v in os.environ.get(name, "").split(",") if v.strip()]


ALLOWED_HOSTS = _env_list("DJANGO_ALLOWED_HOSTS") or ["*"]
# Render injects the service's public hostname.
if os.environ.get("RENDER_EXTERNAL_HOSTNAME") and ALLOWED_HOSTS != ["*"]:
    ALLOWED_HOSTS.append(os.environ["RENDER_EXTERNAL_HOSTNAME"])

# Production: set CORS_ALLOWED_ORIGINS to the frontend origin(s), comma separated.
# Unset (local dev) keeps the old allow-all behaviour. Always allows https://localhost for the Android app.
_cors_env = _env_list("CORS_ALLOWED_ORIGINS")
CORS_ALLOWED_ORIGINS = list(dict.fromkeys([
    "https://localhost",
    "capacitor://localhost",
    *_cors_env,
])) if _cors_env else []
CORS_ALLOW_ALL_ORIGINS = not _cors_env
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS = [
    "https://*.e2b.app",
    "http://localhost:5173",
    "http://localhost:8000",
    "http://127.0.0.1:5173",
    "http://127.0.0.1:8000",
    "https://localhost",
    "capacitor://localhost",
    *CORS_ALLOWED_ORIGINS,
    *_env_list("DJANGO_CSRF_TRUSTED_ORIGINS"),
]

if not DEBUG:
    # Render terminates TLS and forwards the original scheme.
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    # Postgres features (trigram indexes powering indexed `?search=`)
    "django.contrib.postgres",
    # Third-party
    "corsheaders",
    "rest_framework",
    "rest_framework_simplejwt",
    # School Store domain apps
    "common",
    "schools",
    "accounts",
    "catalog",
    "inventory",
    "orders",
    "partners",
    "analytics",
    "panel",
    "retail",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

# Custom User Model (UUID v4 PK)
AUTH_USER_MODEL = "accounts.User"

# Database & Bounded Connection Pool (Rule P7)
# Web workers (4) x Pool max_size (10) + Job workers (4) x Pool max_size (2) = 48 connections < 100 max_connections
DB_POOL_MIN_SIZE = int(os.environ.get("DB_POOL_MIN_SIZE", "2"))
DB_POOL_MAX_SIZE = int(os.environ.get("DB_POOL_MAX_SIZE", "10"))
DB_CONN_MAX_AGE = int(os.environ.get("DB_CONN_MAX_AGE", "60"))
USE_DB_POOL = (
    os.environ.get("USE_DB_POOL", "1") == "1"
    and "test" not in sys.argv
)

def _database_from_url(url):
    """Parse DATABASE_URL (e.g. Neon's postgresql://user:pass@host/db?sslmode=require)."""
    u = urlparse(url)
    query = {k: v[0] for k, v in parse_qs(u.query).items()}
    options = {"sslmode": query.get("sslmode", "require")}
    return {
        "NAME": unquote(u.path.lstrip("/")),
        "USER": unquote(u.username or ""),
        "PASSWORD": unquote(u.password or ""),
        "HOST": u.hostname or "",
        "PORT": str(u.port or 5432),
        "OPTIONS": options,
    }


_pool_options = (
    {
        "min_size": DB_POOL_MIN_SIZE,
        "max_size": DB_POOL_MAX_SIZE,
        "timeout": 30,
        # Neon suspends idle computes; drop idle connections before that happens.
        "max_idle": int(os.environ.get("DB_POOL_MAX_IDLE", "120")),
    }
    if USE_DB_POOL
    else None
)

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "school_store"),
        "USER": os.environ.get("POSTGRES_USER", "postgres"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
        "HOST": os.environ.get("POSTGRES_HOST", "127.0.0.1"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 0 if ("test" in sys.argv or USE_DB_POOL) else DB_CONN_MAX_AGE,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {},
    }
}
USE_SQLITE_MODE = os.environ.get("USE_SQLITE") == "1" or (
    not os.environ.get("DATABASE_URL") and not os.environ.get("POSTGRES_HOST")
)

if USE_SQLITE_MODE and "test" not in sys.argv:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "dev_db.sqlite3",
        }
    }
elif "test" in sys.argv and not os.environ.get("USE_POSTGRES_FOR_TESTS"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": BASE_DIR / "test_db.sqlite3",
        }
    }
elif os.environ.get("DATABASE_URL"):
    DATABASES["default"].update(_database_from_url(os.environ["DATABASE_URL"]))
if _pool_options and "test" not in sys.argv and not USE_SQLITE_MODE:
    DATABASES["default"]["OPTIONS"]["pool"] = _pool_options

# Redis Cache (Rule P8 - catalogue and school lists with explicit invalidation)
REDIS_URL = os.environ.get("REDIS_URL", "redis://127.0.0.1:6379")

# --------------------------------------------------------------------------- #
# Catalogue read path (hottest endpoint)
#   - Catalogue lists are cached in Redis keyed by (school, category) with a
#     short TTL *and* explicit invalidation (version bump) whenever a product,
#     variant, category, or price changes.
#   - Stock is NEVER stored in that key: availability is returned as an
#     in-stock / low / out flag fetched fresh on every request.
# --------------------------------------------------------------------------- #
CATALOG_CACHE_TTL = int(os.environ.get("CATALOG_CACHE_TTL", "60"))

# Product images live in object storage behind a CDN. The API stores and
# returns URLs only — Django never serves image bytes. Thumbnails are produced
# by the CDN's on-the-fly resize parameters; the template receives the original
# object URL ({url}) and the correct query separator ({sep}).
# Works out of the box with Cloudflare Images / imgix / Supabase-style CDNs.
CATALOG_THUMBNAIL_TEMPLATE = os.environ.get(
    "CATALOG_THUMBNAIL_TEMPLATE", "{url}{sep}width=320&quality=70"
)
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")

if "test" in sys.argv:
    if not RAZORPAY_KEY_ID:
        RAZORPAY_KEY_ID = "rzp_test_placeholder"
    if not RAZORPAY_KEY_SECRET:
        RAZORPAY_KEY_SECRET = "placeholder_secret"
    if not RAZORPAY_WEBHOOK_SECRET:
        RAZORPAY_WEBHOOK_SECRET = "placeholder_webhook_secret"

if (
    "test" in sys.argv
    or os.environ.get("USE_LOCMEM_CACHE") == "1"
    or (USE_SQLITE_MODE and not os.environ.get("REDIS_URL"))
):
    CACHES = {
        "default": {
            "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "LOCATION": "unique-snowflake",
        }
    }
else:
    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": f"{REDIS_URL}/1",
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
                "CONNECTION_POOL_KWARGS": {"max_connections": 20},
            },
            "KEY_PREFIX": "school_store",
            "TIMEOUT": 300,
        }
    }

# Celery Background Job Runner (Rule P5)
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", f"{REDIS_URL}/0")
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", f"{REDIS_URL}/2")
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "Asia/Kolkata"
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 600
# Tests run background jobs inline so HTTP + job behaviour can be asserted together.
CELERY_TASK_ALWAYS_EAGER = (
    os.environ.get("CELERY_TASK_ALWAYS_EAGER", "0") == "1"
    or ("test" in sys.argv)
    or (USE_SQLITE_MODE and not os.environ.get("REDIS_URL"))
)
CELERY_TASK_EAGER_PROPAGATES = CELERY_TASK_ALWAYS_EAGER
# Needs a Celery beat process. Without one, the task exists but nothing calls it.
CELERY_BEAT_SCHEDULE = {
    "purge-delivered-child-photos": {
        "task": "orders.purge_delivered_child_photos",
        "schedule": crontab(hour=2, minute=15),
    },
    # Child photos uploaded for a bag that never became an order (3 days old).
    "purge-unclaimed-child-photos": {
        "task": "orders.purge_unclaimed_photos",
        "schedule": crontab(hour=2, minute=25),
    },
    # Rebuild the last 7 days of dashboard rollups from the orders, so late
    # cancellations and status changes never leave a chart out of date.
    "nightly-sales-recompute": {
        "task": "analytics.nightly_sales_recompute",
        "schedule": crontab(hour=2, minute=40),
    },
    "reprocess-payment-events": {
        "task": "orders.reprocess_payment_events",
        "schedule": crontab(minute="*"),  # every minute
    },
    "run-store-outbox": {
        "task": "orders.run_store_outbox",
        "schedule": crontab(minute="*"),  # every minute; jobs queued by Supabase payment functions
    },
    "sweep-expired-reservations": {
        "task": "orders.sweep_expired_reservations",
        "schedule": crontab(minute="*/5"),  # every 5 minutes
    },
    "retrain-shoulder-model": {
        "task": "catalog.retrain_shoulder_model",
        "schedule": crontab(hour=3, minute=0, day_of_week=0),  # Sunday 03:00 IST
    },
    "send-post-delivery-fit-prompts": {
        "task": "orders.send_post_delivery_fit_prompts",
        "schedule": crontab(hour=10, minute=30),  # Daily 10:30 IST
    },
    "recover-id-card-notifications": {
        "task": "schools.recover_id_card_notifications",
        "schedule": crontab(minute="*/2"),  # Every 2 minutes
    },
    "intake-id-card-requests": {
        "task": "schools.intake_id_card_requests",
        "schedule": crontab(),  # Every minute: requests saved by Supabase
    },
    "recover-id-card-prints": {
        "task": "schools.recover_id_card_prints",
        "schedule": crontab(minute="*/2"),
    },
    "purge-id-card-print-files": {
        "task": "schools.purge_id_card_print_files",
        "schedule": crontab(hour=3, minute=50),  # Daily, after the other photo purges
    },
}

# Django REST Framework & JWT Authentication
REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": (
        "accounts.authentication.ZeroQueryJWTAuthentication",
        "rest_framework.authentication.SessionAuthentication",
    ),
    "DEFAULT_PERMISSION_CLASSES": (
        "rest_framework.permissions.IsAuthenticated",
    ),
    "DEFAULT_PAGINATION_CLASS": "common.pagination.BoundedPageNumberPagination",
    "PAGE_SIZE": 25,
    # Keep `?format=` free for our own endpoints (?format=csv on the import
    # template); DRF would otherwise treat it as a renderer override.
    "URL_FORMAT_OVERRIDE": None,
    # Rate limits for brute-force-sensitive endpoints (Prompt 4, requirement 6)
    "DEFAULT_THROTTLE_RATES": {
        "login": os.environ.get("LOGIN_THROTTLE_RATE", "5/min"),
        "otp": os.environ.get("OTP_THROTTLE_RATE", "5/min"),
        "student_claim_user": os.environ.get("STUDENT_CLAIM_USER_RATE", "10/hour"),
        "student_claim_ip": os.environ.get("STUDENT_CLAIM_IP_RATE", "30/hour"),
        "public_catalog": os.environ.get("PUBLIC_CATALOG_RATE", "120/min"),
    },
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=2),
    "REFRESH_TOKEN_LIFETIME": timedelta(days=7),
    "ROTATE_REFRESH_TOKENS": True,
    "BLACKLIST_AFTER_ROTATION": False,
    "UPDATE_LAST_LOGIN": False,
    "ALGORITHM": "HS256",
    "SIGNING_KEY": SECRET_KEY,
    "AUTH_HEADER_TYPES": ("Bearer",),
    "USER_ID_FIELD": "id",
    "USER_ID_CLAIM": "user_id",
}

# Supabase Auth issues sign-in tokens (accounts/supabase_auth.py). Off unless the URL and the
# service key are set; then password sign-ins get Supabase access tokens and Django accepts them.
# SUPABASE_AUTH_URL: GoTrue through the Supabase gateway, e.g. http://<db-server>:8100/auth/v1
SUPABASE_AUTH_URL = os.environ.get("SUPABASE_AUTH_URL", "")
SUPABASE_ANON_KEY = os.environ.get("SUPABASE_ANON_KEY", "")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY", "")
# Must equal GOTRUE_JWT_ISSUER on the Supabase side.
SUPABASE_AUTH_ISSUER = os.environ.get("SUPABASE_AUTH_ISSUER", SUPABASE_AUTH_URL)
# Accounts sign in to Supabase as <user id>@<this domain>; .invalid can never receive mail.
SUPABASE_AUTH_EMAIL_DOMAIN = os.environ.get("SUPABASE_AUTH_EMAIL_DOMAIN", "users.schoolstore.invalid")

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {
        "NAME": "django.contrib.auth.password_validation.MinimumLengthValidator",
        "OPTIONS": {"min_length": 8},
    },
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

if not DEBUG:
    SECURE_SSL_REDIRECT = os.environ.get("SECURE_SSL_REDIRECT", "1") == "1"
    SECURE_HSTS_SECONDS = int(os.environ.get("SECURE_HSTS_SECONDS", "31536000"))
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
    SECURE_BROWSER_XSS_FILTER = True
    SECURE_CONTENT_TYPE_NOSNIFF = True
    X_FRAME_OPTIONS = "DENY"

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
# Optional single-origin "local server" mode: serve the built React app from Django.
# Set FRONTEND_DIST to the Vite build folder (see scripts/start-local.ps1).
FRONTEND_DIST = os.environ.get("FRONTEND_DIST", "")
if FRONTEND_DIST:
    WHITENOISE_ROOT = FRONTEND_DIST

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# --------------------------------------------------------------------------- #
# Bulk import limits (Prompt 4, requirement 3)
#   - uploads capped at 5 MB and 5,000 rows
#   - inserts run in batches of 500 with ON CONFLICT (school, gr_number) DO NOTHING
# --------------------------------------------------------------------------- #
STUDENT_IMPORT_MAX_BYTES = int(os.environ.get("STUDENT_IMPORT_MAX_BYTES", 5 * 1024 * 1024))
STUDENT_IMPORT_MAX_ROWS = int(os.environ.get("STUDENT_IMPORT_MAX_ROWS", 5000))
STUDENT_IMPORT_BATCH_SIZE = int(os.environ.get("STUDENT_IMPORT_BATCH_SIZE", 500))
STUDENT_IMPORT_PREVIEW_LIMIT = int(os.environ.get("STUDENT_IMPORT_PREVIEW_LIMIT", 50))

# --------------------------------------------------------------------------- #
# School Admin panel background exports (Prompt 5, requirement 4)
#   - the workbook is built by a Celery worker in streaming (write-only) mode
#   - the finished file is kept for EXPORT_FILE_TTL_DAYS days, then the link
#     stops working (purge_expired_exports deletes the bytes)
# --------------------------------------------------------------------------- #
EXPORT_MAX_ROWS = int(os.environ.get("EXPORT_MAX_ROWS", 200_000))
EXPORT_FILE_TTL_DAYS = int(os.environ.get("EXPORT_FILE_TTL_DAYS", 7))

# --------------------------------------------------------------------------- #
# Size check: a child's height and weight stay on the order line until
# FIT_DATA_RETENTION_DAYS after the order is delivered, cancelled or returned
# (well past the 7-day exchange window), or FIT_DATA_BACKSTOP_DAYS after the
# order was placed if it never ends. Then `manage.py clear_fit_data` keeps only
# an unlinked SizingSample and blanks the numbers on the order line.
# --------------------------------------------------------------------------- #
FIT_DATA_RETENTION_DAYS = int(os.environ.get("FIT_DATA_RETENTION_DAYS", 90))
FIT_DATA_BACKSTOP_DAYS = int(os.environ.get("FIT_DATA_BACKSTOP_DAYS", 180))
# A child's saved measurements (schools.StudentMeasurement) are deleted this
# long after they were taken: by then the child has grown and needs measuring again.
MEASUREMENT_RETENTION_DAYS = int(os.environ.get("MEASUREMENT_RETENTION_DAYS", 365))
# The shoulder width measured on the phone is always logged, but only changes
# the suggested size once the A4 calibration shows it helps.
FIT_USE_SHOULDER = os.environ.get("FIT_USE_SHOULDER", "0") == "1"
FIT_SHOULDER_MIN_CONFIDENCE = float(os.environ.get("FIT_SHOULDER_MIN_CONFIDENCE", 0.6))
# The phone multiplies the camera's shoulder width by this. MediaPipe marks the
# shoulder joints, a little inside the shoulder edge. Set it from the average
# difference once 20 to 30 children are measured with a tape and the app.
SHOULDER_CALIBRATION_FACTOR = float(os.environ.get("SHOULDER_CALIBRATION_FACTOR", 1.0))

# Uploaded files must never be held in memory for a 5 MB spreadsheet cap.
FILE_UPLOAD_MAX_MEMORY_SIZE = 2 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 6 * 1024 * 1024

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# --------------------------------------------------------------------------- #
# Customised / Personalised Product Storage Settings
# --------------------------------------------------------------------------- #
CUSTOMISATION_STORAGE_BUCKET = os.environ.get("CUSTOMISATION_STORAGE_BUCKET", "")
CUSTOMISATION_LOCAL_DIR = BASE_DIR / "media" / "customisations"
# Signs the short-lived photo download links of local storage. Kept apart from SECRET_KEY (which also
# signs sign-in tokens) so Supabase can be given a copy to sign the same links (sync_store_api).
# Empty: SECRET_KEY signs them, and orders with photos stay on Django.
PHOTO_LINK_KEY = os.environ.get("PHOTO_LINK_KEY", "")
CUSTOMISATION_MAX_IMAGE_BYTES = int(os.environ.get("CUSTOMISATION_MAX_IMAGE_BYTES", 1_500_000))  # ~1.5 MB client max
# Child photos: consent text version, and how long original + print files stay after delivery.
PHOTO_CONSENT_POLICY_VERSION = os.environ.get("PHOTO_CONSENT_POLICY_VERSION", "2026-10-13")
PHOTO_RETENTION_DAYS = int(os.environ.get("PHOTO_RETENTION_DAYS", "30"))

# --------------------------------------------------------------------------- #
# SMS (sign-in codes and order confirmations), see accounts/sms.py
# --------------------------------------------------------------------------- #
# Development only: with no SMS provider, parents still sign in or create an
# account by mobile number. The code is shown on screen instead of sent by SMS,
# so anyone can open any parent account. Turn it off before real launch.
OTP_DEMO_MODE = os.environ.get("OTP_DEMO_MODE", "0") == "1"
SMS_PROVIDER = os.environ.get("SMS_PROVIDER", "")  # "msg91", or "console" to only log
MSG91_AUTH_KEY = os.environ.get("MSG91_AUTH_KEY", "")
MSG91_OTP_TEMPLATE_ID = os.environ.get("MSG91_OTP_TEMPLATE_ID", "")
MSG91_ORDER_TEMPLATE_ID = os.environ.get("MSG91_ORDER_TEMPLATE_ID", "")

# --------------------------------------------------------------------------- #
# App versioning for native mobile updates
# --------------------------------------------------------------------------- #
APP_LATEST_VERSION = os.environ.get("APP_LATEST_VERSION", "1.0.0")
APP_LATEST_VERSION_CODE = int(os.environ.get("APP_LATEST_VERSION_CODE", "1"))
APP_MIN_SUPPORTED_VERSION = os.environ.get("APP_MIN_SUPPORTED_VERSION", "1.0.0")
APP_MIN_SUPPORTED_CODE = int(os.environ.get("APP_MIN_SUPPORTED_CODE", "1"))
PLAY_STORE_URL = os.environ.get(
    "PLAY_STORE_URL",
    "https://play.google.com/store/apps/details?id=com.colorbenz.schoolstore",
)

# --------------------------------------------------------------------------- #
# Firebase Cloud Messaging (FCM HTTP v1) for mobile push notifications
# --------------------------------------------------------------------------- #
FCM_CREDENTIALS_FILE = os.environ.get("FCM_CREDENTIALS_FILE", "")

# --------------------------------------------------------------------------- #
# Google Workspace SMTP Relay for ID Card Request Confirmations
# Docs: https://support.google.com/a/answer/2956491
# --------------------------------------------------------------------------- #
EMAIL_BACKEND = os.environ.get(
    "EMAIL_BACKEND",
    "django.core.mail.backends.locmem.EmailBackend"
    if "test" in sys.argv
    else "django.core.mail.backends.console.EmailBackend"
    if DEBUG and not os.environ.get("EMAIL_HOST")
    else "django.core.mail.backends.smtp.EmailBackend",
)
EMAIL_HOST = os.environ.get("EMAIL_HOST", "smtp-relay.gmail.com")
EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "1") == "1"
EMAIL_USE_SSL = os.environ.get("EMAIL_USE_SSL", "0") == "1"
EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
EMAIL_HOST_PASSWORD = os.environ.get("EMAIL_HOST_PASSWORD", "")
GMAIL_OAUTH_CLIENT_ID = os.environ.get("GMAIL_OAUTH_CLIENT_ID", "")
GMAIL_OAUTH_CLIENT_SECRET = os.environ.get("GMAIL_OAUTH_CLIENT_SECRET", "")
GMAIL_OAUTH_REFRESH_TOKEN = os.environ.get("GMAIL_OAUTH_REFRESH_TOKEN", "")
EMAIL_TIMEOUT = int(os.environ.get("EMAIL_TIMEOUT", "15"))
DEFAULT_FROM_EMAIL = os.environ.get("DEFAULT_FROM_EMAIL", "idcards@schoolstore.local")
SERVER_EMAIL = os.environ.get("SERVER_EMAIL", DEFAULT_FROM_EMAIL)
EMAIL_REPLY_TO = os.environ.get("EMAIL_REPLY_TO", "")
ID_CARD_OFFICE_EMAIL = os.environ.get("ID_CARD_OFFICE_EMAIL", "")
EMAIL_NOTIFICATIONS_ENABLED = os.environ.get("EMAIL_NOTIFICATIONS_ENABLED", "1") == "1"
EMAIL_RATE_LIMIT_PER_MINUTE = int(os.environ.get("EMAIL_RATE_LIMIT_PER_MINUTE", "30"))
EMAIL_MAX_RETRIES = int(os.environ.get("EMAIL_MAX_RETRIES", "3"))
APP_PUBLIC_URL = os.environ.get("APP_PUBLIC_URL", "http://localhost:5173").rstrip("/")
ID_CARD_TEMPLATE_MAX_BYTES = int(os.environ.get("ID_CARD_TEMPLATE_MAX_BYTES", 10 * 1024 * 1024))


