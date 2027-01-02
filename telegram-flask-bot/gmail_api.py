import base64
import hashlib
import os
import secrets
from contextlib import closing
from urllib.parse import urlencode

import requests
from cryptography.fernet import Fernet, InvalidToken
from flask import Blueprint, request, redirect, render_template, url_for

mail = Blueprint("mail", __name__)
ROOT = "https://gmail.googleapis.com/gmail/v1/users/me"
SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
TOKEN = "https://oauth2.googleapis.com/token"
COOKIE = "__Host-mailowner"


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def gmail(access, path, **params):
    response = requests.get(ROOT + path, params=params, timeout=8,
                            headers={"Authorization": "Bearer " + access})
    response.raise_for_status()
    return response.json()


def bodies(part, mime):
    if part.get("filename"):
        return
    if part.get("mimeType") == mime:
        data = part.get("body", {}).get("data", "")
        yield base64.urlsafe_b64decode(data + "===").decode("utf8", "replace")
    for child in part.get("parts", []):
        yield from bodies(child, mime)


def message(item, html):
    payload = item["payload"]
    headers = {h["name"].lower(): h["value"] for h in payload.get("headers", [])}
    result = {k: headers.get(k, "") for k in ("subject", "from", "date")}
    result.update(id=item["id"], unread="UNREAD" in item.get("labelIds", []),
                  text="\n".join(bodies(payload, "text/plain")))
    if html:
        result["html"] = "\n".join(bodies(payload, "text/html"))
    return result


@mail.after_request
def private(response):
    response.headers.update({"Cache-Control": "no-store", "Referrer-Policy": "no-referrer",
                             "X-Frame-Options": "DENY", "X-Content-Type-Options": "nosniff"})
    return response


@mail.errorhandler(requests.RequestException)
def unavailable(error):
    return {"error": "Google request failed. Retry or reconnect Gmail."}, 502


def register_mailbox(app, db):
    def sql(statement, args=()):
        with closing(db()) as conn, conn, conn.cursor() as cur:
            cur.execute("""CREATE TABLE IF NOT EXISTS gmail_connection (
                id integer PRIMARY KEY CHECK(id=1), address text NOT NULL,
                credential text NOT NULL, key_hash text)""")
            cur.execute(statement, args)
            if cur.description:
                return cur.fetchone()

    def settings():
        return {k: os.getenv("GMAIL_" + k, "") for k in
                ("CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI", "FERNET_KEY", "ADMIN_SECRET")}

    def exchange(cfg, **fields):
        res = requests.post(TOKEN, data=dict(fields, client_id=cfg["CLIENT_ID"],
                            client_secret=cfg["CLIENT_SECRET"]), timeout=10)
        res.raise_for_status()
        return res.json()

    @mail.route("/admin/mailbox", methods=["GET", "POST"])
    def dashboard():
        cfg = settings()
        if not all(cfg.values()) or len(cfg["ADMIN_SECRET"]) < 20:
            return render_template("mailbox.html", setup=True), 503
        cipher = Fernet(cfg["FERNET_KEY"])
        owner = digest(cfg["ADMIN_SECRET"])
        def session(response):
            token = cipher.encrypt((owner + secrets.token_hex(24)).encode()).decode()
            response.set_cookie(COOKIE, token, secure=True, httponly=True,
                                samesite="Lax", max_age=900)
            return response

        if request.form.get("action") == "login":
            if not secrets.compare_digest(owner, digest(request.form.get("secret", ""))):
                return render_template("mailbox.html", error="Incorrect mailbox admin secret."), 403
            return session(redirect(url_for("mail.dashboard")))
        try:
            value = cipher.decrypt(request.cookies.get(COOKIE, "").encode(), ttl=900).decode()
            if value[:64] != owner:
                raise InvalidToken
        except InvalidToken:
            return render_template("mailbox.html")
        state = value[64:]
        key = None
        if request.method == "POST":
            if not secrets.compare_digest(state.encode(), request.form.get("csrf", "").encode()):
                return "Invalid request", 403
            action = request.form.get("action")
            if action == "connect":
                return redirect("https://accounts.google.com/o/oauth2/v2/auth?" + urlencode(
                    dict(client_id=cfg["CLIENT_ID"], redirect_uri=cfg["REDIRECT_URI"],
                         response_type="code", scope=SCOPE, state=state,
                         access_type="offline", prompt="select_account consent")))
            if action == "logout":
                response = redirect(url_for("mail.dashboard"))
                response.delete_cookie(COOKIE, secure=True)
                return response
            if action == "disconnect":
                sql("DELETE FROM gmail_connection")
            if action in ("rotate", "revoke"):
                key = secrets.token_urlsafe(32) if action == "rotate" else None
                sql("UPDATE gmail_connection SET key_hash=%s", (digest(key) if key else None,))
        elif request.args:
            if not secrets.compare_digest(state.encode(), request.args.get("state", "").encode()):
                return "Invalid authorization state", 403
            if not request.args.get("code"):
                return "Google authorization cancelled. Return to /admin/mailbox.", 400
            tokens = exchange(cfg, code=request.args["code"], grant_type="authorization_code",
                              redirect_uri=cfg["REDIRECT_URI"])
            if not tokens.get("refresh_token"):
                return "Offline access missing. Reconnect Gmail.", 400
            address = gmail(tokens["access_token"], "/profile")["emailAddress"]
            encrypted = cipher.encrypt(tokens["refresh_token"].encode()).decode()
            sql("""INSERT INTO gmail_connection VALUES (1,%s,%s,NULL)
                ON CONFLICT(id) DO UPDATE SET address=excluded.address,
                credential=excluded.credential,key_hash=NULL""", (address, encrypted))
            return session(redirect(url_for("mail.dashboard")))
        row = sql("SELECT address,key_hash IS NOT NULL FROM gmail_connection")
        return render_template("mailbox.html", csrf=state, row=row, key=key,
                               endpoint=cfg["REDIRECT_URI"].split("/admin/mailbox")[0]+"/api/mailbox/messages")

    @mail.get("/api/mailbox/messages")
    def messages():
        auth = request.authorization
        if not auth or auth.type != "bearer" or not auth.token:
            return {"error": "Bearer key required"}, 401
        row = sql("SELECT credential,key_hash FROM gmail_connection")
        if not row or not row[1] or not secrets.compare_digest(row[1], digest(auth.token)):
            return {"error": "Invalid key"}, 401
        count = request.args.get("num", "10")
        if count not in {str(i) for i in range(1, 21)} or request.args.get("htmlOut","0") not in ("0","1"):
            return {"error": "Use num=1 to 20 and htmlOut=0 or 1"}, 400
        cfg = settings()
        refresh = Fernet(cfg["FERNET_KEY"]).decrypt(row[0].encode()).decode()
        access = exchange(cfg, grant_type="refresh_token", refresh_token=refresh)["access_token"]
        items = gmail(access, "/messages", labelIds="INBOX", maxResults=count)
        data = [message(gmail(access, "/messages/" + m["id"], format="full"),
                        request.args.get("htmlOut") == "1") for m in items.get("messages", [])]
        return {"messages": data, "total": len(data)}

    app.register_blueprint(mail)
