import os, tempfile, re, time, secrets
from unittest.mock import patch

with tempfile.TemporaryDirectory() as tmp:
    assert not os.getenv("VERCEL") and not os.getenv("BLOB_READ_WRITE_TOKEN")
    os.environ.update(STATE_DIR=tmp, SMTP_USER="sender@example.org", SMTP_APP_PASSWORD="mock")
    import app as a
    a.app.testing = True
    c = a.app.test_client()
    info = dict(email="tester@example.org", password=secrets.token_hex(12), name="Test")
    def token():
        assert b'id="verify"' in c.get("/login").data
        with c.session_transaction() as sess:
            return sess["token"]
    def post(action, data, status):
        r = c.post("/api/auth/"+action, json=data, headers={"X-CSRF":token()})
        assert r.status_code == status, (action,r.status_code,r.json)
    def latest():
        body = smtp.send_message.call_args.args[0].get_content()
        return dict(code=re.search(r"\b[0-9]{6}\b",body)[0])
    now = time.time()
    with patch("smtplib.SMTP_SSL") as transport, patch("time.time",return_value=now) as clock:
        smtp = transport.return_value.__enter__.return_value
        post("register",info,202)
        otp = latest()
        assert not a.read("USER",info["email"])
        post("register",info,429)
        post("verify",otp,200)
        post("verify",otp,400)
        post("logout",{},200)
        clock.return_value += 61
        post("login",info,202)
        otp = latest()
        for i in range(5):
            post("verify",dict(code="wrong"),400)
        post("verify",otp,400)
        clock.return_value += 61
        post("login",info,202)
        clock.return_value += 301
        post("verify",latest(),400)
        post("login",info,202)
        post("verify",latest(),200)
        old = c
        c = a.app.test_client()
        clock.return_value += 61
        new = dict(info,password=secrets.token_hex(12))
        post("reset",new,202)
        post("verify",latest(),200)
        assert old.get("/api/stays").status_code == 401
        post("login",info,401)
        clock.return_value += 3601
        smtp.send_message.side_effect = OSError()
        post("login",new,503)
        print("PASS registration, cooldown, replay, attempt limit, expiry, login, reset, session revocation, SMTP failure")
    import json
    for role, status in [("admin", 200), ("guest", 403)]:
        email = role+"@example.org"
        temp = secrets.token_hex(5)[:9]
        os.environ["HOTEL_INVITES"] = json.dumps({email:dict(name=role,role=role,hash=a.generate_password_hash(temp))})
        c = a.app.test_client()
        assert c.get("/manage").status_code == 302
        with patch("app.mail_code") as send:
            creds = dict(email=email,password=temp)
            post("login",creds,202)
            assert c.get("/manage").status_code == 302
            code=send.call_args.args[1]
            post("verify",dict(code=code),400)
            post("verify",dict(code=code,new_password=secrets.token_hex(14)),200)
            assert c.get("/manage").status_code == status
            post("logout",{},200)
            post("login",creds,401)
    print("PASS first login, required password change, admin access and guest exclusion")
