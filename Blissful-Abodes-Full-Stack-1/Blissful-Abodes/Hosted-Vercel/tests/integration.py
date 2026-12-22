"""Run from project root via python -m tests.integration."""

import os, tempfile, importlib
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta


def exercise():
    with tempfile.TemporaryDirectory() as state:
        os.environ.update(STATE_DIR=state)
        import app as a

        importlib.reload(a)

        def client():
            c = a.app.test_client()
            for path in [
                "/",
                "/login",
                "/static/css/style.css",
                "/static/js/script.js",
            ]:
                assert c.get(path).status_code == 200
            return c

        def send(c, path, d, code=200, method="POST"):
            c.get("/")
            with c.session_transaction() as s:
                token = s["token"]
            r = c.open("/api/" + path, method=method, json=d, headers={"X-CSRF": token})
            assert r.status_code == code, (path, r.status_code, r.data)
            return r.json

        guest, admin = client(), client()
        assert guest.post("/api/stays", json={}).status_code == 403
        assert guest.get("/api/stays").status_code == 401
        for c, name in [(guest, "guest"), (admin, "boss")]:
            d = dict(name=name, email=name + "@test.com", password="a-test-phrase")
            send(c, "auth/register", d)
            send(c, "auth/logout", {})
            send(c, "auth/login", d)
        assert guest.get("/manage").status_code == 403
        assert guest.get("/api/occupancy").status_code == 403
        assert (
            a.app.test_cli_runner().invoke(args=["promote", "boss@test.com"]).exit_code
            == 0
        )
        assert admin.get("/manage").status_code == 200
        assert admin.get("/api/occupancy").json["total_rooms"] == 6
        assert len(admin.get("/api/users").json) >= 2
        for role in ["staff", "guest"]:
            send(admin, "users/guest@test.com", dict(role=role), 200, "PATCH")
        room = dict(
            id="X", name="Double", rate=2000, capacity=2, image=1, details="Garden"
        )
        send(admin, "rooms", room, 201)
        send(admin, "rooms/X", dict(room, rate=2300), 200, "PATCH")
        send(admin, "rooms/X", {}, 200, "DELETE")
        q = dict(
            room="101",
            arrival=str(a.today()),
            departure=str(a.today() + timedelta(days=1)),
            guests=2,
            rate=4200,
        )
        send(guest, "stays", dict(q, guests=0), 400)
        send(guest, "stays", dict(q, rate=1), 409)
        stay = send(guest, "stays", q, 201)
        assert stay["notice"] == "Saved to your stays"
        send(guest, "stays", q, 409)
        send(admin, "rooms/101", {}, 409, "DELETE")
        path = "stays/" + stay["id"]
        send(guest, path, dict(status="Checked in"), 403, "PATCH")
        send(guest, path, dict(status="Cancelled"), 200, "PATCH")

        def race(client):
            with client.session_transaction() as s:
                token = s["token"]
            return client.post("/api/stays", json=q, headers={"X-CSRF": token})

        with ThreadPoolExecutor(2) as pool:
            results = list(pool.map(race, [guest, admin]))
        assert sorted(r.status_code for r in results) == [201, 409]
        stay = next(r.json for r in results if r.status_code == 201)
        for status, occupied in [("Checked in", 1), ("Checked out", 0)]:
            send(admin, "stays/" + stay["id"], dict(status=status), 200, "PATCH")
            assert admin.get("/api/occupancy").json["occupied_rooms"] == occupied
        assert len(admin.get("/api/stays").json) == 2
        print("PASS", a.mode)


exercise()
