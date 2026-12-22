# Release plan: ID cards, emails and teacher logins

Written 22 December 2026. Part 1 is done on this PC. Nothing is live yet.

**Status: Part 1 waits for your approval.** The joined code is in the folder `School_Store-idcards-release`, branch `release/id-cards`, made from `4237ac4`. It is not committed or pushed.

## What goes live

- ID card designs, print PDFs and A4 print sheets
- Confirmation emails for ID card requests
- One-time setup links for teacher logins, in place of 6-digit passwords the office can read
- The other finished changes in this folder, such as the product page updates

## What is live today (checked 22 December)

| Part | Running now | Go back to |
| --- | --- | --- |
| Store server (192.168.0.125) | `4237ac4`, branch `release/state-teacher-prod` of School_Store_Live | `4237ac4` |
| Website (`school-store-live`) | `67812c4`, version `34b9c8a3-db4a-4a57-9b91-61a462cde1f7` | that version |
| Database (barboox, `supabase-db`) | Backed up every night at 02:30, kept 14 days on the same machine | Part 3, step 1 |

Check all three again on the day. If any has changed, stop and update this plan.

## Part 1. Get the code ready (this PC only)

**Do not put the `School_Store` folder's server code on the live server.** It comes from an older line and lacks parts that live uses, such as Supabase sign-in. Use only the `release/id-cards` branch.

### What was joined

- All the ID card, email and login work, plus teacher setup links and WhatsApp order references
- Live's own code for Supabase sign-in, payment follow-ups, quick add and photo links is kept
- Database updates: `accounts` 0013 and 0014, `orders` 0017, `schools` 0027 to 0031

### What was fixed along the way

- **Gujarati and Hindi names** print with the server's own font files, and names with joined letters are now centred.
- **Allowed addresses:** live's setting is kept, so the server needs no change.
- **Teacher access (a gap on live today):** a state admin or school admin could make a teacher login that sees every school. A school admin, or an admin tied to a city, is now refused.
- **Card requests:** the live website now sends them to the store server. The new website sends them to Supabase again, as you chose, whenever `sb_idcards` is `on`.
- **Student list from Supabase:** it now includes parents' names and mobiles for school staff. Before, a list could say they were missing.
- **ID office school list from Supabase:** it now includes the school's card emails.

### Test results

- Server tests on PostgreSQL: no new failures. The 34 that fail also fail on live's code.
- Website: all 250 tests, the type check, the route check and the build pass.
- The database upgrade from `4237ac4` works, and live's old code signs in and takes requests on the upgraded database.
- Supabase and the server give the same answers for all ID card requests compared.
- A setup link works with a stand-in for Supabase sign-in: the new password works, and the old password and old sign-ins stop.
- One request went from the Supabase function to a finished PDF and an email with nothing attached. The email was kept on this PC.
- Sign-in as teacher, boss and ID office was tested on the server; their pages, the shop and the setup link page fit a 360px screen. Parent sign-in was not tried in the browser.
- You tested Gmail sending yourself and received the email.

**Done when:** you have approved it and the branch is pushed.

## Part 2. Get the live server ready (needs your yes)

These steps do not change what visitors see.

1. **Email settings.** You add these to `E:\Projects\School_Store\.env` yourself, because they include secrets. None are there today:
   - `APP_PUBLIC_URL=https://school-store-live.colorbenz.workers.dev`
   - `EMAIL_BACKEND=schools.gmail_api_backend.GmailApiEmailBackend`
   - `DEFAULT_FROM_EMAIL`, `EMAIL_REPLY_TO`, `ID_CARD_OFFICE_EMAIL`
   - `GMAIL_OAUTH_CLIENT_ID`, `GMAIL_OAUTH_CLIENT_SECRET`, `GMAIL_OAUTH_REFRESH_TOKEN`
   - `EMAIL_NOTIFICATIONS_ENABLED=0` for now, so no email goes out during the release. Requests sent while it is `0` are marked as skipped and do not get an email later.
2. **Four new packages** for making PDFs: `reportlab`, `pypdf`, `pypdfium2`, `uharfbuzz`. The server has none of them. Install them from the joined `requirements.txt`, then check that each one loads.
3. **Tell the ID office** that they will no longer see teacher passwords. Existing passwords keep working. For a forgotten one they send a setup link.

## Part 3. Release day (needs your yes)

Pick a quiet time, not during school hours. Past server restarts took about a minute. Follow the order, and stop at the first step that fails.

1. **Back up the database** on barboox: the store's data, plus the current Supabase functions. Check that both files open and copy them off that machine.

   ```bash
   sudo docker exec supabase-db pg_dump -U supabase_admin -d postgres -n public -Fc > before-idcards.dump
   sudo docker exec supabase-db pg_dump -U supabase_admin -d postgres -n store_api -n store_pay -n store_web -Fc > before-idcards-functions.dump
   ```

2. **Switch ID cards to the server.** Set the Cloudflare switch `sb_idcards` to `off` and wait 2 minutes. Requests then go through the server instead of the old Supabase functions, so nobody meets a half-updated version.
3. **Update the server.** Move `E:\Projects\School_Store` forward to the approved commit, then restart the `SchoolStorePublic` task. It updates the database, then starts the web, worker and beat programs.
4. **Check the server.** `/api/health/` says `ok` and `x-served-by: local`, and the database is at `schools` 0031 and `accounts` 0014. Worker and beat are both running: without them no PDF or email is made.
5. **Update the Supabase functions** on barboox:

   ```bash
   sudo docker exec -i supabase-db psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres < store_panel.sql
   sudo docker exec -i supabase-db psql -v ON_ERROR_STOP=1 -v app_role=store_app -U supabase_admin -d postgres < store_idcards.sql
   ```

6. **Update the website** from a clean copy of the approved commit, straight after step 5. Until this is done, the ID card logins tab cannot make passwords. Check that both website secrets are still there.
7. **Run the checks** in Part 4 with `sb_idcards` still `off`.
8. **Set `sb_idcards` to `on`,** wait 2 minutes, and repeat the ID card checks. The PDF should appear within about 2 minutes.
9. **Turn on email.** Set `EMAIL_NOTIFICATIONS_ENABLED=1` and restart. Send one test request to an address you have approved, and check that the email has no photo or private card details.

## Part 4. Checks on a phone

Use a test teacher and a made-up student, never a real child.

- [ ] A parent signs in, and the shop and bag open
- [ ] The boss, an admin, a teacher and the ID office each sign in
- [ ] The boss panel makes a teacher login and shows a setup link
- [ ] The ID office makes a login, and its link lets the teacher choose a password
- [ ] A teacher who already had a password can still sign in
- [ ] A teacher sends a request with a Gujarati name, and the PDF prints it correctly
- [ ] One teacher cannot see another teacher's staff card
- [ ] Orders still open, and an order's payment status is right

Remove the test records afterwards. For the first hour, watch the server's `web`, `worker` and `beat` logs. Look again the next morning.

## Part 5. How to go back

Go back if sign-in, the shop or payments break and there is no quick fix.

1. Set `sb_idcards` to `off` and leave it off. The old server code cannot finish requests saved by the new functions.
2. Put the website back, from `frontend/`:

   ```bash
   npx wrangler rollback 34b9c8a3-db4a-4a57-9b91-61a462cde1f7 --name school-store-live
   ```

3. Put the server back on `4237ac4` and restart `SchoolStorePublic`.
4. **Leave the database as it is.** The old code ran correctly on the upgraded database in tests, and the old saved passwords are still there. Teachers who used a new setup link keep their new password.
5. To turn `sb_idcards` back on with the old server, first put back the functions saved in Part 3, step 1.

Restore the full database only if data is damaged: it loses everything saved since the backup.

## After it settles

- Delete the old saved teacher passwords with a small database update. They can be decoded, so do not leave them for long. After that you cannot go back to `4237ac4`.
- Copy the nightly backups to a second machine.
- Admins cover a whole state on the server but only their own city in the Supabase functions, so some screens show them less than others. Live has this today.

## Your decisions

| When | What I need from you |
| --- | --- |
| Now | Yes to commit and push `release/id-cards`, then yes to Part 2 |
| Before Part 3 | A date and time, and who tells the ID office |
| Part 3, step 9 | The email address for the test |
