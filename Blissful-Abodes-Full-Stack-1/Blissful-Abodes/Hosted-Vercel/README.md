# Blissful Abodes Hotel Booking System

A single-property reservation system for a fictional hotel in Goa. The project addresses double booking, delayed alerts, and stale staff permissions. Guests reserve a specific room and pay at the hotel. All dates use India time and rates are in INR.

## Run locally

Use Python 3.12 on Linux or macOS. From the project root run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python app.py
```

On Windows use `py -3.12 -m venv .venv` and `.venv\Scripts\Activate.ps1` in PowerShell. Open http://127.0.0.1:5000. If occupied, run `PORT=5001 python app.py` in Bash. Local mode uses SQLite. Keep the demo on loopback because it offers passwordless demo roles. The first local launch seeds six rooms. State survives restarts in instance/hotel.db. Keep the randomly generated instance/session.key private.

1. Select dates and guest count. Click Reserve and sign in, register, or choose Guest on the local sign-in page. Select the room again and confirm the total. My stays shows the reference and allows cancellation before check-in.
2. Sign out and use Staff. Filter the front desk by guest, reference, room or status. Check in during the booked dates, then check out to release the room. The desk refreshes every 30 seconds. Cancel unclaimed reservations manually.
3. Use Admin → Manage to create, edit or delete rooms, and assign roles to registered accounts. Fixed demo roles and your own role are protected. Active bookings block room changes. Photo numbers correspond to static/images/1.jpg through 6.jpg.
4. Check My stays for confirmations. The local database contains test data only. To test from scratch set STATE_DIR to a new private directory.

## Source map and architecture

| Path | Purpose |
|---|---|
| app.py | All Flask routes, validation, sessions, SQLite and private Vercel Blob storage |
| templates/ | Jinja base, index, login, stays and manage pages |
| static/ | CSS, JavaScript and local hotel photos |
| instance/demo_data.json | Sample inventory for local startup or explicit cloud seed |
| requirements.txt, requirements-dev.txt | Runtime and additional test packages |
| tests/ | Integration and Chromium tests |
| .gitignore | Excludes runtime state and virtual environment |

The browser uses same-origin JSON requests. Flask renders HTML and checks a signed, HTTP-only session and CSRF header. An eight-hour renewable session holds an account ID and CSRF token. Permissions are read from storage on each request. Werkzeug hashes passwords. The hosted version uses secure cookies. Public registration creates guest accounts only and passwordless demo access is disabled. Confirmations are displayed in My stays. With SMTP enabled the app sends authentication codes only. Booking alerts stay in My stays. There are no SMS, payment or real hotel integrations.

## Hosted demo

https://blissful-abodes-goa.vercel.app

Select Flask on Vercel and attach a private Blob store to this project. Vercel supplies BLOB_READ_WRITE_TOKEN on the server. Never expose it to clients. Deploy app.py, requirements.txt, instance/demo_data.json, templates and static. Exclude SQLite, session keys and local environment files.

The app reads one private JSON document per request, with cache bypass and conditional writes using the current ETag. A conflicting write returns HTTP 409. Reload to get current inventory. This storage design targets a small demonstration. Use a transactional database for a commercial hotel.

An operator can verify the owner of an existing account and promote it with `flask --app app promote EMAIL` from a trusted operator shell connected to that project's private storage. A plain local shell updates only the local database. Enable SMTP for verified registration and login before inviting staff.

## Tests

Run in a local shell without deployment variables.

```sh
python -m pip install -r requirements-dev.txt
python -m tests.integration
python -m playwright install chromium
python -m tests.browser
```

Sample photos from Unsplash [resort](https://images.unsplash.com/photo-1571896349842-33c89424de2d), [1](https://images.unsplash.com/photo-1611892440504-42a792e24d32), [2](https://images.unsplash.com/photo-1566665797739-1674de7a421a), [3](https://images.unsplash.com/photo-1582719478250-c89cae4dc85b), [4](https://images.unsplash.com/photo-1560448204-e02f11c3d0e2), [5](https://images.unsplash.com/photo-1590490360182-c33d57733427), [6](https://images.unsplash.com/photo-1618773928121-c32242e63f39).

## Email verification
Set SMTP_USER to the Gmail sender and SMTP_APP_PASSWORD to a Google app password in server environment settings. Redeploy after changes. Keep credentials outside this folder. With no mail settings or invites the original password-only demo is available. For production keep both mail settings configured.

Optional HOTEL_INVITES is a sensitive JSON object keyed by lowercase email. Each value has name, role and hash, a Werkzeug password hash for a temporary password. New invited accounts are provisioned on the login page. First login requires a code and a new password. Existing accounts retain their password and claim the invited role after email verification. Remove invitations after activation while keeping SMTP configured.

Codes expire in five minutes and are tied to the browser session. Allow a minute between requests. Use /login and /manage. Run python -m tests.otp in a local shell with cloud variables unset. It uses mocked email.
