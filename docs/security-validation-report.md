# Security Validation Report — `integration/final-school-store-release`

**Date:** 2026-12-18  
**Scope:** Teacher credential lifecycle, WhatsApp guest order reference privacy & authorization, role-based data isolation, and production environment hardening.

---

## 1. Teacher Credential & Onboarding Security

- **Removed Reversible Password Storage**:
  - Stopped using `User.issued_password_token` via `accounts/migrations/0014_retire_issued_password_token.py` (the column and its old data stay in the database until going back to the previous release is no longer needed, then a later migration must drop it) and removed `_password_keystream`, `set_issued_password()`, and `get_issued_password()` from `backend/accounts/models.py`.
  - Removed `issued_password` and `get_issued_password()` from `UserSerializer` (`backend/accounts/serializers.py`) so no list, detail, or `/api/auth/me/` endpoint ever returns plaintext or recoverable passwords.
- **Single-Use Hashed Setup & Reset Tokens**:
  - Added `PasswordSetupToken` (`backend/accounts/models.py`), storing only the SHA-256 hex digest (`token_hash`) of `secrets.token_urlsafe(32)`.
  - `POST /api/auth/users/create-teacher/` sets an unusable password (`must_change_password=True`) and issues a single-use `INVITE` token (24h TTL), returning `setup_token` once in the creation response.
  - `POST /api/auth/users/{id}/regenerate-password/` sets an unusable password (`must_change_password=True`), revokes active JWT sessions (`revoke_sessions()`), invalidates prior unused tokens, and issues a single-use `RESET` token (1h TTL).
  - `POST /api/auth/password-setup/confirm/` validates password strength (`validate_password`), redeems the token inside `transaction.atomic()` with `select_for_update()`, revokes prior sessions, and clears `must_change_password`.
- **Frontend Integration**:
  - `TeacherControlView.tsx` displays only the one-time setup link (`/login?setup_token=...`) in a dismissible notice; `Login.tsx` handles `?setup_token=...` redemption.
- **ID Office Logins** (`backend/schools/id_cards.py`, `/api/id-office/teachers/`):
  - New logins get a 24h `INVITE` link and `POST .../<id>/setup-link/` gives a 1h `RESET` link, ends old sessions and retires the old password. Responses carry `password_set` only, never a readable password.
  - Only `ID_OFFICE` and `BOSS` can call it, and only a school's own teachers can be changed. Paused logins cannot get or use a link.

---

## 2. WhatsApp Guest Order Reference Privacy & Authorization

- **PII Removal from `wa.me` URLs**:
  - `frontend/src/services/whatsappOrder.ts` and `frontend/src/pages/CheckoutPage.tsx` no longer embed student name, class, parent mobile, or home delivery address in `wa.me` query strings.
  - Before opening WhatsApp, `CheckoutPage.tsx` calls `POST /api/orders/whatsapp-references/` to store PII server-side for 24 hours behind an opaque `WA-XXXXXXXX` reference code. The cart is preserved if creation fails or the user cancels.
- **Fail-Closed Staff Authorization (`backend/orders/whatsapp_views.py`)**:
  - `BOSS` / superuser: permitted for any non-expired reference.
  - `ADMIN`: permitted **only** if `actor.city_id` is set AND `ref.school` exists with `ref.school.city_id == actor.city_id`.
  - `SCHOOL_ADMIN`: permitted **only** if `actor.school_id` is set AND `ref.school_id == actor.school_id`.
  - `RETAILER`, `TEACHER`, `PARENT`, unauthenticated callers, and unassigned (`school=None`) references for non-`BOSS` callers: **denied (`401`/`403`)**.
  - Expired references return `404 Not Found` and can be purged via `WhatsAppOrderReference.purge_expired()`.
  - Every authorized resolution records an `AuditLog` entry containing only `reference_code` and `school_id` (no PII).

---

## 3. Role Scoping, Auth & Production Hardening

- **Privilege Escalation Prevention**: `ManagedUserWriteSerializer.validate` (`backend/accounts/serializers.py`) restricts `all_schools_access=True` to `BOSS` / superusers only (`ADMIN` and `SCHOOL_ADMIN` receive `403 PermissionDenied`).
- **Rate Limiting & Phone Matching**: `ParentRegistrationView` is throttled with `OTPRateThrottle`; `OTPLoginView` matches exact normalized Indian mobile formats (`phone`, `+91{phone}`, `91{phone}`).
- **Production Config (`backend/config/settings.py`)**: When `DJANGO_DEBUG=0` (excluding `test` and `collectstatic`), insecure default `DJANGO_SECRET_KEY` values raise `ImproperlyConfigured`, `ALLOWED_HOSTS` does not default to `["*"]`, and `CORS_ALLOW_ALL_ORIGINS` is disabled.

---

## 4. Automated Security Regression Tests

- `backend/accounts/test_security_fixes.py`: 3 tests verifying single-use invite/reset tokens, expired token rejection, absence of `issued_password` on list/detail endpoints, and `BOSS`-only `all_schools_access` enforcement.
- `backend/orders/test_whatsapp_reference.py`: 2 tests verifying `RETAILER`/`TEACHER`/`PARENT`/cross-city/cross-school/unassigned denial (`403`), `401` for anonymous callers, PII-free `AuditLog` entries, `404` on expiry, and `purge_expired()`.
