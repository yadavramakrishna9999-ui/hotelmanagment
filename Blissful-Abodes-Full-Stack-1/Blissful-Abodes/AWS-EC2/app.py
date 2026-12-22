import os, json, sqlite3, secrets, re, time
from datetime import datetime, timedelta, date
from zoneinfo import ZoneInfo
from pathlib import Path
from contextlib import closing
import click
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, BotoCoreError
from flask import Flask, request, session, g, render_template, abort, redirect
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.exceptions import HTTPException

app = Flask(__name__)
root = Path(app.instance_path)
data = Path(os.getenv("STATE_DIR", root))
data.mkdir(exist_ok=True, parents=True)
mode = os.getenv("MODE", "local")
if mode not in ["local", "aws"]:
    raise ValueError("Invalid MODE")
cloud = mode == "aws"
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
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=16384,
    PERMANENT_SESSION_LIFETIME=timedelta(hours=8),
)
if cloud:
    table = os.environ["TABLE_NAME"]
    topic = os.environ["SNS_TOPIC_ARN"]
    config = Config(
        region_name=os.getenv("AWS_REGION", "ap-south-1"),
        connect_timeout=3,
        read_timeout=5,
        retries={"total_max_attempts": 2},
    )
    db = boto3.client("dynamodb", config=config)
    sns = boto3.client("sns", config=config)
else:

    def conn():
        return sqlite3.connect(data / "hotel.db", timeout=10)

    with closing(conn()) as c:
        c.execute(
            "CREATE TABLE IF NOT EXISTS items (pk TEXT, sk TEXT, body TEXT, PRIMARY KEY(pk,sk))"
        )


def keys(p, s):
    return {"pk": {"S": p}, "sk": {"S": s}}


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
        if s is not None:
            item = db.get_item(
                TableName=table, Key=keys(p, s), ConsistentRead=True
            ).get("Item")
            items = [item] if item else []
        else:
            items = []
            args = dict(
                TableName=table,
                KeyConditionExpression="pk = :p",
                ExpressionAttributeValues={":p": {"S": p}},
                ConsistentRead=True,
            )
            while True:
                result = db.query(**args)
                items.extend(result["Items"])
                if "LastEvaluatedKey" not in result:
                    break
                args["ExclusiveStartKey"] = result["LastEvaluatedKey"]
        values = [json.loads(i["body"]["S"]) for i in items]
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
        actions = []
        for p, s, old, rev, body, remove in writes:
            args = dict(
                TableName=table,
                ConditionExpression="rev = :v" if old else "attribute_not_exists(pk)",
            )
            if old:
                args["ExpressionAttributeValues"] = {":v": {"S": old}}
            if remove:
                args["Key"] = keys(p, s)
            else:
                args["Item"] = dict(keys(p, s), rev={"S": rev}, body={"S": body})
            actions.append({"Delete" if remove else "Put": args})
        try:
            db.transact_write_items(TransactItems=actions)
        except ClientError as e:
            if e.response["Error"]["Code"] == "TransactionCanceledException" and any(
                i.get("Code") in ["ConditionalCheckFailed", "TransactionConflict"]
                for i in e.response.get("CancellationReasons", [])
            ):
                conflict()
            raise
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
        if not session.get("token") or not secrets.compare_digest(session["token"].encode(), request.headers.get("X-CSRF", "").encode()):
            abort(403, "Reload this page and retry.")
        if not isinstance(request.get_json(silent=True), dict):
            abort(400, "Expected JSON object.")
    g.user = read("USER", session["uid"]) if session.get("uid") else None


@app.after_request
def finish(r):
    r.headers["Server-Timing"] = "app;dur=%.2f" % ((time.monotonic() - g.start) * 1000)
    r.headers["Content-Security-Policy"] = (
        "default-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    )
    r.headers["X-Content-Type-Options"] = "nosniff"
    r.headers["Referrer-Policy"] = "same-origin"
    r.headers["X-Frame-Options"] = "DENY"
    if cloud:
        r.headers["Strict-Transport-Security"] = "max-age=31536000"
    if request.endpoint != "static":
        r.headers["Cache-Control"] = "no-store"
    return r


@app.errorhandler(ClientError)
@app.errorhandler(BotoCoreError)
@app.errorhandler(sqlite3.Error)
def service(e):
    app.logger.error(
        "Storage failure %s",
        e.response["Error"]["Code"] if isinstance(e, ClientError) else type(e).__name__,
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
        local=not cloud,
        csrf=session.setdefault("token", secrets.token_hex(24)),
        now=today(),
        tomorrow=today() + timedelta(days=1),
    )


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/login")
def login():
    return render_template("login.html")


@app.get("/stays")
def stays():
    if not g.user:
        return redirect("/login")
    return render_template("stays.html")


@app.get("/manage")
def manage():
    require("admin")
    return render_template("manage.html")


@app.post("/api/auth/<action>")
def auth(action):
    if action == "logout":
        session.clear()
        return {"ok": True}
    if action == "demo" and not cloud:
        role = field("role")
        if role not in ["admin", "staff", "guest"]:
            abort(400)
        u = fetch("USER", role + "@demo.invalid")
    elif action in ["register", "login"]:
        email = field("email", 180).lower()
        password = request.json.get("password")
        if (
            not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", email)
            or not isinstance(password, str)
            or not 10 <= len(password) <= 128
        ):
            abort(400, "Enter a valid email and a 10–128 character password.")
        if action == "register":
            u = dict(
                id=email,
                name=field("name"),
                password=generate_password_hash(password),
                role="guest",
            )
            save(("USER", u))
        else:
            u = read("USER", email)
            if (
                not u
                or not u["password"]
                or not check_password_hash(u["password"], password)
            ):
                abort(401, "Invalid email or password.")
    else:
        abort(404)
    session.clear()
    session.permanent = True
    session["uid"] = u["id"]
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
    message = f"Blissful Abodes | {b['id']} {b['status']} | Room {b['room']} | {b['arrival']} to {b['departure']}"
    notice = "SNS simulated"
    if cloud:
        try:
            sns.publish(
                TopicArn=topic, Message=message, Subject="Blissful Abodes reservation"
            )
            notice = "SNS accepted"
        except (BotoCoreError, ClientError) as e:
            app.logger.error("SNS failed for %s: %s", b["id"], type(e).__name__)
            notice = "Saved, but staff alert failed"
    else:
        app.logger.warning("SNS simulated: %s", message)
    return dict(b, notice=notice)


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
