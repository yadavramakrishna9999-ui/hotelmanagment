import os, json, sqlite3, secrets, re, time
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from pathlib import Path
from contextlib import closing
import click
import hmac, requests, copy
from flask import Flask, request, session, g, render_template, abort, redirect
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.exceptions import HTTPException

app = Flask(__name__)
root = Path(app.instance_path)
data = Path(os.getenv("STATE_DIR", root))

cloud = bool(os.getenv("VERCEL") or os.getenv("BLOB_READ_WRITE_TOKEN"))
mode = "hosted" if cloud else "local"
if cloud:
    token = os.environ["BLOB_READ_WRITE_TOKEN"]
    app.secret_key = hmac.digest(token.encode(), b"blissful-session-v1", "sha384")
    origin = (
        "https://" + token.split("_")[3].lower() + ".private.blob.vercel-storage.com"
    )
    headers = {"Authorization": "Bearer " + token}
else:
    data.mkdir(exist_ok=True, parents=True)
    key = data / "session.key"
    try:
        with open(key, "xb", opener=lambda p, f: os.open(p, f, 0o600)) as file:
            file.write(secrets.token_bytes(48))
    except FileExistsError:
        pass
    app.secret_key = key.read_bytes()
    if len(app.secret_key) != 48:
        raise RuntimeError("Invalid session key")
app.config.update(
    SESSION_COOKIE_SECURE=cloud,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=16384,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)

if not cloud:

    def conn():
        return sqlite3.connect(data / "hotel.db", timeout=10)

    with closing(conn()) as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS items (pk TEXT, sk TEXT, body TEXT, PRIMARY KEY(pk,sk))"
        )


def snapshot():
    if "records" not in g:
        res = requests.get(
            origin + "/hotel.json",
            headers={
                **headers,
                "Cache-Control": "no-cache",
                "Accept-Encoding": "identity",
            },
            params={"cache": "0"},
            timeout=8,
        )
        if res.status_code == 404:
            rooms = json.loads((root / "demo_data.json").read_text())
            g.records = {"ROOM": {r[0]: room(*r, i) for i, r in enumerate(rooms, 1)}}
            g.etag = None
        else:
            res.raise_for_status()
            g.etag = res.headers["ETag"].removeprefix("W/").strip(chr(34))
            g.records = res.json()
    return g.records


def store_snapshot(records):
    options = {
        **headers,
        "x-api-version": "12",
        "x-vercel-blob-access": "private",
        "x-content-type": "application/json",
        "x-add-random-suffix": "0",
        "x-allow-overwrite": "1" if g.etag else "0",
        "x-cache-control-max-age": "60",
    }
    if g.etag:
        options["x-if-match"] = g.etag
    res = requests.put(
        "https://vercel.com/api/blob",
        params={"pathname": "hotel.json"},
        headers=options,
        data=json.dumps(records).encode(),
        timeout=10,
    )
    if res.status_code in [409, 412] or (
        res.status_code == 400 and "already exists" in res.text
    ):
        abort(409, f"Storage update conflict ({res.status_code}). Please refresh.")
    res.raise_for_status()
    g.etag = res.json().get("etag")
    g.records = records


def read(p, s=None):
    if not cloud:
        with closing(conn()) as c:
            rows = (
                c.execute("SELECT body FROM items WHERE pk=? AND sk=?", (p, s))
                if s is not None
                else c.execute("SELECT body FROM items WHERE pk=? ORDER BY sk", (p,))
            )
            values = [json.loads(r[0]) for r in rows]

    else:
        partition = snapshot().get(p, {})
        return copy.deepcopy(
            partition.get(s)
            if s is not None
            else [partition[k] for k in sorted(partition)]
        )
    return values if s is None else next(iter(values), None)


def conflict():
    abort(409, "Record changed or already exists. Refresh and try again.")


def save(*changes):
    # Each tuple holds a partition, a document and an optional delete flag.
    writes = []
    for p, obj, *delete in changes:
        s = obj["id"]
        old = obj.get("rev")
        new = dict(obj, rev=secrets.token_hex(12))
        body = json.dumps(new)
        writes.append((p, s, old, new["rev"], body, bool(delete)))
    if cloud:

        records = copy.deepcopy(snapshot())
        for p, s, old, rev, body, remove in writes:
            bucket = records.setdefault(p, {})
            if bucket.get(s, {}).get("rev") != old:
                conflict()
            if remove:
                del bucket[s]
            else:
                bucket[s] = json.loads(body)
        store_snapshot(records)
    else:
        with closing(conn()) as c, c:
            c.execute("BEGIN IMMEDIATE")
            for p, s, old, rev, body, remove in writes:
                row = c.execute(
                    "SELECT body FROM items WHERE pk=? AND sk=?", (p, s)
                ).fetchone()
                if (json.loads(row[0])["rev"] if row else None) != old:
                    conflict()
                if remove:
                    c.execute("DELETE FROM items WHERE pk=? AND sk=?", (p, s))
                else:
                    c.execute(
                        "INSERT OR REPLACE INTO items VALUES(?,?,?)", (p, s, body)
                    )
    for change, w in zip(changes, writes):
        change[1]["rev"] = w[3]


def today():
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def room(id, name, capacity, rate, details, image):
    return dict(
        id=id,
        name=name,
        capacity=capacity,
        rate=rate,
        details=details,
        image=image,
        nights={},
        active=0,
    )


def seed():
    rooms = json.loads((root / "demo_data.json").read_text())
    for i, r in enumerate(rooms, 1):
        if not read("ROOM", r[0]):
            save(("ROOM", room(*r, i)))
    if not cloud:
        for role, name in [
            ("guest", "Maya Rao"),
            ("staff", "Dev Sharma"),
            ("admin", "Anita Das"),
        ]:
            email = role + "@demo.invalid"
            if not read("USER", email):
                save(("USER", dict(id=email, name=name, role=role, password=None)))


if not cloud and not read("USER", "admin@demo.invalid"):
    seed()


@app.cli.command("seed")
def seed_rooms():
    seed()


@app.cli.command("promote")
@click.argument("email")
def promote(email):
    u = read("USER", email.lower())
    if not u:
        raise click.ClickException("Register first")
    u["role"] = "admin"
    save(("USER", u))


@app.before_request
def prepare():
    g.start = time.monotonic()
    if request.endpoint == "static":
        return
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        if not session.get("token") or session["token"] != request.headers.get(
            "X-CSRF"
        ):
            abort(403, "Reload this page and retry.")
        if not isinstance(request.get_json(silent=True), dict):
            abort(400, "Expected JSON object.")
    g.user = read("USER", session["uid"]) if session.get("uid") else None
    if g.user and (session.get("epoch") != g.user.get("epoch") or
                   (otp_enabled() and not session.get("otp"))):
        g.user = None
        session.clear()


@app.after_request
def finish(r):
    r.headers["Server-Timing"] = "app;dur=%.2f" % ((time.monotonic() - g.start) * 1000)
    r.headers["Content-Security-Policy"] = (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    r.headers["X-Content-Type-Options"] = "nosniff"
    if request.endpoint != "static":
        r.headers["Cache-Control"] = "no-store"
    return r


@app.errorhandler(requests.RequestException)
@app.errorhandler(sqlite3.Error)
def service(e):
    app.logger.error(
        "Storage failure %s %s",
        type(e).__name__,
        getattr(getattr(e, "response", None), "status_code", None),
    )
    return {"error": "Storage unavailable. Check your stays before retrying."}, 503


@app.errorhandler(HTTPException)
def invalid(e):
    return {"error": e.description}, e.code


def require(*roles):
    if not g.user:
        abort(401, "Please sign in.")
    if roles and g.user["role"] not in roles:
        abort(403, "Insufficient permissions.")


def field(k, limit=80):
    v = request.json.get(k)
    if not isinstance(v, str) or not 1 <= len(v.strip()) <= limit:
        abort(400, "Check " + k)
    return v.strip()


def number(d, k, maximum):
    v = str(d.get(k, ""))
    if not re.fullmatch("[0-9]{1,7}", v) or not 1 <= int(v) <= maximum:
        abort(400, "Check " + k)
    return int(v)


def fetch(p, s):
    obj = read(p, s)
    if not obj:
        abort(404, "Record not found.")
    return obj


@app.context_processor
def context():
    return dict(
        user=g.user,
        local=not cloud and not otp_enabled(),
        otp=otp_enabled(),
        csrf=session.setdefault("token", secrets.token_hex(24)),
        now=today(),
        tomorrow=today() + timedelta(days=1),
    )


@app.get("/")
def index():
    return render_template("index.html")


def invitations():
    return json.loads(os.getenv("HOTEL_INVITES", "{}"))


def provision():
    changes = []
    for email, invite in invitations().items():
        if not read("USER", email):
            changes.append(("USER", dict(id=email, name=invite["name"], role="guest",
                                         password=invite["hash"], temporary=True)))
    if changes:
        save(*changes)


@app.get("/login")
def login():
    provision()
    return render_template("login.html")


@app.get("/stays")
def stays():
    if not g.user:
        return redirect("/login")
    return render_template("stays.html")


@app.get("/manage")
def manage():
    if not g.user:
        return redirect("/login")
    require("admin")
    return render_template("manage.html")


def otp_enabled():
    return bool(os.getenv("SMTP_APP_PASSWORD") or os.getenv("HOTEL_INVITES"))


def mail_code(address, code, action):
    import smtplib
    import ssl
    from email.message import EmailMessage

    sender = os.environ.get("SMTP_USER")
    if not sender or not os.getenv("SMTP_APP_PASSWORD"):
        abort(503, "Email sender is missing.")
    reason = {"register": "create your account", "login": "sign in",
              "reset": "reset your password"}[action]
    msg = EmailMessage()
    msg["From"] = f"Blissful Abodes <{sender}>"
    msg["To"] = address
    msg["Subject"] = "Your Blissful Abodes verification code"
    msg.set_content(f"Use {code} to {reason} at Blissful Abodes. It expires in 5 minutes. "
                    "Never share this code. If you did not request it, ignore this message.")
    try:
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=8,
                              context=ssl.create_default_context()) as smtp:
            smtp.login(sender, os.environ["SMTP_APP_PASSWORD"].replace(" ", ""))
            smtp.send_message(msg, from_addr=sender, to_addrs=[address])
    except (OSError, ValueError):
        abort(503, "Email delivery failed. Please try again in a minute.")


def digest(value):
    return hmac.digest(app.secret_key, value.encode(), "sha256").hex()


def pool():
    return read("AUTH", "codes") or dict(id="codes", events=[], pending={})


def issue(action, email, user):
    state = pool()
    now = time.time()
    events = state["events"] = [e for e in state["events"] if now-e[0] < 3600]
    key = digest("email:" + email)
    ip = digest("ip:" + (request.remote_addr or "unknown"))
    recent = [t for t, k, _ in events if k == key]
    if (len(events) >= 60 or len(recent) >= 5 or
            any(now-t < 60 for t in recent) or sum(i == ip for _, _, i in events) >= 15):
        abort(429, "Please wait before requesting another code. Limit is 5 per hour.")
    events.append([now, key, ip])
    pending = state["pending"] = {k:v for k,v in state["pending"].items()
                                   if v["expires"] > now}
    nonce = secrets.token_hex(24)
    code = f"{secrets.randbelow(1000000):06d}"
    if user:
        pending[key] = dict(action=action, nonce=nonce, proof=digest(nonce+code),
                            expires=now+300, attempts=5, user=user)
    save(("AUTH", state))
    if user:
        mail_code(email, code, action)
    session["challenge"] = [key, nonce]
    return {"otp": True, "change": bool(user and user.get("temporary") and action == "login")}, 202


def verify():
    code = field("code", 6)
    key, nonce = session.get("challenge", ["", ""])
    state = pool()
    entry = state["pending"].get(key)
    if not entry or entry["nonce"] != nonce or time.time() >= entry["expires"]:
        abort(400, "Code expired or unavailable. Request a new code.")
    if not hmac.compare_digest(entry["proof"], digest(nonce + code)):
        entry["attempts"] -= 1
        if not entry["attempts"]:
            del state["pending"][key]
        save(("AUTH", state))
        abort(400, "Incorrect code." if entry["attempts"] else "Request a new code.")
    del state["pending"][key]
    user = entry["user"]
    # Revision checks protect concurrent account changes and consume the OTP atomically.
    if user.pop("temporary", False) and entry["action"] == "login":
        password = request.json.get("new_password")
        if not isinstance(password, str) or not 10 <= len(password) <= 128:
            abort(400, "Choose a new password with 10–128 characters.")
        user.update(password=generate_password_hash(password), epoch=secrets.token_hex(16))
    invite = invitations().get(user["id"])
    if invite and not user.get("claimed"):
        user.update(role=invite["role"], claimed=True, epoch=secrets.token_hex(16))
    user["verified"] = True
    save(("AUTH", state), ("USER", user))
    return user


@app.post("/api/auth/<action>")
def auth(action):
    if action == "logout":
        session.clear()
        return {"ok": True}
    if action == "verify" and otp_enabled():
        u = verify()
    elif action == "demo" and not cloud and not otp_enabled():
        role = field("role")
        if role not in ["admin", "staff", "guest"]:
            abort(400)
        u = fetch("USER", role + "@demo.invalid")
    elif action in ["register", "login", "reset"]:
        email = field("email", 180).lower()
        if email in invitations():
            provision()
        password = request.json.get("password")
        if (
            not re.fullmatch(r"[a-z0-9._%+'-]+@[a-z0-9.-]+[.][a-z]{2,63}", email)
            or not isinstance(password, str)
            or not (9 if action == "login" else 10) <= len(password) <= 128
        ):
            abort(400, "Enter a valid email and a 10–128 character password.")
        if action == "register":
            u = dict(
                id=email,
                name=field("name"),
                password=generate_password_hash(password),
                role="guest",
            )
            if otp_enabled():
                if read("USER", email):
                    abort(409, "Account already exists. Sign in or reset your password.")
                return issue(action, email, u)
            save(("USER", u))
        elif action == "reset":
            if not otp_enabled():
                abort(503, "Password reset is not configured.")
            u = read("USER", email)
            hashed = generate_password_hash(password)
            if u:
                u.update(password=hashed, epoch=secrets.token_hex(16))
            return issue(action, email, u)
        else:
            u = read("USER", email)
            if (
                not u
                or not u["password"]
                or not check_password_hash(u["password"], password)
            ):
                abort(401, "Invalid email or password.")
            if u.get("temporary") and not otp_enabled():
                abort(503, "Email verification required.")
            if otp_enabled():
                return issue(action, email, u)
    else:
        abort(404)
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
    session["epoch"] = u.get("epoch")
    session["otp"] = otp_enabled()
    return {"role": u["role"]}


@app.get("/api/users")
def users():
    require("admin")
    return [{k: u[k] for k in ["id", "name", "role"]} for u in read("USER")]


@app.patch("/api/users/<path:email>")
def roles(email):
    require("admin")
    u = fetch("USER", email)
    role = field("role")
    if (
        email == g.user["id"]
        or role not in ["guest", "staff", "admin"]
        or not u["password"]
    ):
        abort(400, "Cannot change this account.")
    u["role"] = role
    save(("USER", u))
    return {"role": role}


def search(d):
    try:
        a, b = [date.fromisoformat(str(d.get(k))) for k in ("arrival", "departure")]
    except ValueError:
        abort(400, "Choose valid dates.")
    if not today() <= a < b or (b - a).days > 30 or (a - today()).days > 365:
        abort(400, "Choose 1–30 nights starting within the next year.")
    return (
        [(a + timedelta(days=i)).isoformat() for i in range((b - a).days)],
        number(d, "guests", 8),
        b.isoformat(),
    )


def public(r):
    return {k: r[k] for k in ("id", "name", "rate", "details", "capacity", "image")}


@app.get("/api/rooms")
def rooms():
    if request.args.get("all"):
        require("admin")
        return [public(r) for r in read("ROOM")]
    days, n, _ = search(request.args)
    return [
        dict(public(r), total=r["rate"] * len(days))
        for r in read("ROOM")
        if r["capacity"] >= n and not set(days).intersection(r["nights"])
    ]


@app.post("/api/rooms")
@app.route("/api/rooms/<id>", methods=["PATCH", "DELETE"])
def inventory(id=None):
    require("admin")
    r = fetch("ROOM", id) if id else None
    if r and r["active"]:
        abort(409, "Close all active reservations first.")
    if request.method == "DELETE":
        save(("ROOM", r, True))
        return {"ok": True}
    code = id or field("id", 8)
    if not re.fullmatch("[A-Za-z0-9-]{1,8}", code):
        abort(400, "Use a short room number.")
    new = room(
        code,
        field("name", 48),
        number(request.json, "capacity", 8),
        number(request.json, "rate", 999999),
        field("details"),
        number(request.json, "image", 6),
    )
    if r:
        new["rev"] = r["rev"]
    save(("ROOM", new))
    return public(new), 200 if r else 201


def commit(r, b):
    mirror = dict(b)
    if "rev" in b:
        mirror["rev"] = fetch("GUEST#" + b["email"], b["id"])["rev"]
    save(("ROOM", r), ("STAY", b), ("GUEST#" + b["email"], mirror))

    return dict(b, notice="Saved to your stays")


@app.get("/api/occupancy")
def occupancy():
    require("staff", "admin")
    day = today().isoformat()
    inventory = read("ROOM")
    reservations = read("STAY")
    occupied = sum(bool(r.get("occupied")) for r in inventory)
    reserved_today = sum(day in r.get("nights", {}) for r in inventory)
    return {
        "date": day,
        "total_rooms": len(inventory),
        "occupied_rooms": occupied,
        "reserved_today": reserved_today,
        "available_tonight": sum(not r.get("occupied") and day not in r.get("nights", {}) for r in inventory),
        "arrivals_today": sum(b["arrival"] == day and b["status"] == "Confirmed" for b in reservations),
        "departures_due": sum(b["departure"] <= day and b["status"] == "Checked in" for b in reservations),
    }


@app.get("/api/stays")
def listing():
    require()
    return sorted(
        read("GUEST#" + g.user["id"] if g.user["role"] == "guest" else "STAY"),
        key=lambda b: b["created"],
        reverse=True,
    )


@app.post("/api/stays")
def reserve():
    require()
    days, n, end = search(request.json)
    r = fetch("ROOM", field("room"))
    if (
        r["capacity"] < n
        or set(days).intersection(r["nights"])
        or request.json.get("rate") != r["rate"]
    ):
        abort(409, "Room or rate unavailable. Search again.")
    ref = secrets.token_hex(6).upper()
    b = dict(
        id=ref,
        room=r["id"],
        name=r["name"],
        arrival=days[0],
        departure=end,
        guests=n,
        total=r["rate"] * len(days),
        email=g.user["id"],
        guest=g.user["name"],
        created=time.time_ns(),
        status="Confirmed",
    )
    r["nights"].update(dict.fromkeys(days, ref))
    r["active"] += 1
    return commit(r, b), 201


@app.patch("/api/stays/<ref>")
def change(ref):
    require()
    b = fetch("STAY", ref)
    action = field("status")
    if g.user["role"] == "guest" and (
        g.user["id"] != b["email"] or action != "Cancelled"
    ):
        abort(403)
    if action not in {
        "Confirmed": ["Checked in", "Cancelled"],
        "Checked in": ["Checked out"],
    }.get(b["status"], []):
        abort(409, "Invalid reservation change.")
    r = fetch("ROOM", b["room"])
    if action == "Checked in":
        if not b["arrival"] <= str(today()) < b["departure"]:
            abort(409, "Outside booked dates.")
        if r.get("occupied"):
            abort(409, "Previous guest must check out first.")
        r["occupied"] = ref
    else:
        if action == "Checked out":
            r.pop("occupied", None)
        r["active"] -= 1
        r["nights"] = {k: v for k, v in r["nights"].items() if v != ref}
    b["status"] = action
    return commit(r, b)


if __name__ == "__main__":
    app.run(port=int(os.getenv("PORT", 5000)))
