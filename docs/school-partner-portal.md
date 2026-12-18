# School Partner Portal

| Page | Address |
|---|---|
| Sign-in | `/school/login` |
| Dashboard | `/school/dashboard` (Sales, Commission, Settlements, Reports, Profile, Change password) |

The role is `SCHOOL_PARTNER`. A partner can only read, and only their own school.

How the money is worked out: `docs/school-commission-policy.md`. Payments and refunds: `docs/school-settlement-guide.md`.

## Creating a school login (Boss or city Admin)

1. Open **School Partners**: `/boss/school-partners` for the Boss, `/portal/school-partners` for an Admin.
2. Press **+ Create School Login** and choose the school. An Admin sees only their own city's schools.
3. Enter the contact person, plus a designation, mobile and email if you have them.
4. Press **Generate Login ID**. The format is `SCH-<CODE>-NNN`, for example `SCH-DEMOSPS-001`.
5. Press **Create Account**.

A one-time card shows the login ID, a 12-character temporary password and when it expires (72 hours). Share both with the school by a private channel.

After **Dismiss** or a page reload, the password cannot be shown again. The server stores only its hash, and no list or detail response contains it (checked in the browser on 2026-12-18). Login IDs must be unique: a second account with the same ID is refused.

## First sign-in

On first sign-in the school must choose a new password of at least 8 characters, typed twice. Until they do, every partner data request answers 403 with "Password change is required before accessing the dashboard."

## Reset, sign-out and disable

| Action | Effect |
|---|---|
| **Reset credentials** | Issues a new temporary password, valid 24 hours. The old password stops working and existing sessions are signed out at once. |
| **Revoke sessions** | Signs the school out everywhere. |
| **Disable** | Sign-in is refused. **Enable** allows it again. |

An expired temporary password is refused (403). A wrong password and an unknown login ID return the same 401 message, so the response does not reveal which IDs exist.

## What a school sees

- **Dashboard.** Six figures for the chosen period: units sold, orders, net sales, commission earned, commission paid and pending balance. Also a sales trend chart, best sellers, and returns and cancellations.
- **Uniform Sales.** Sales by product and by class. Student and parent names are not shown.
- **My Commission.** The active arrangement; gross, refund adjustments and net for the period; the lifetime pending balance; and the ledger line by line.
- **Settlements.** Payments received.
- **Reports.** PDF, Excel and CSV files with the same totals as the dashboard.

Periods: today, yesterday, last 7 days, last 30 days, this month, previous month, academic session, financial year, or a custom range.

## Isolation

A partner asking for another school's dashboard or reports gets 403. Partners cannot create rules, record payments or record refunds; each answers 403.

## Local demo data

`python manage.py seed_partner_demo` creates synthetic demo data:

- cities "Demo Surat" and "Demo Pune";
- schools `DEMOSPS` and `DEMOHVS`;
- users `demo_boss`, `demo_admin_surat` and `demo_admin_pune`;
- nine orders covering COD, a cancellation, a part refund and an exchange;
- one payment.

It runs only with `DEBUG` on (or `--allow-non-debug`) and never on production. Pass `--password`, or it prints a random one once.
