import base64
import json
from threading import Lock
import re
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
    schema_lock = Lock()
    ready = False

    def ensure_schema():
        nonlocal ready
        with schema_lock:
            if ready:
                return
            with closing(db()) as conn, conn, conn.cursor() as cur:
                if hasattr(conn, "server_version"):
                    cur.execute("SELECT pg_advisory_xact_lock(772140913)")
                cur.execute("""CREATE TABLE IF NOT EXISTS gmail_connection (
                    id integer PRIMARY KEY, address text NOT NULL,
                    credential text NOT NULL, key_hash text)""")
                cur.execute("""CREATE TABLE IF NOT EXISTS gmail_server_key (
                    id integer PRIMARY KEY CHECK(id=1), key_hash text NOT NULL)""")
                cur.execute("""CREATE TABLE IF NOT EXISTS gmail_share (
                    id integer PRIMARY KEY REFERENCES gmail_connection(id) ON DELETE CASCADE,
                    token_hash text NOT NULL, snapshot text NOT NULL)""")
                cur.execute("""CREATE TABLE IF NOT EXISTS gmail_customer (
                    address text PRIMARY KEY, connection_id integer NOT NULL
                    REFERENCES gmail_connection(id) ON DELETE CASCADE,
                    password_hash text NOT NULL, snapshot text NOT NULL)""")
                if hasattr(conn, "server_version"):
                    # Remove the original singleton restriction in place. Keep id 1,
                    # its key, and all existing customer/share foreign keys.
                    cur.execute("""ALTER TABLE gmail_connection
                                   DROP CONSTRAINT IF EXISTS gmail_connection_id_check""")
                cur.execute("""CREATE UNIQUE INDEX IF NOT EXISTS gmail_owner_address
                               ON gmail_connection(lower(address))""")
            ready = True

    def sql(statement, args=(), many=False):
        ensure_schema()
        with closing(db()) as conn, conn, conn.cursor() as cur:
            cur.execute(statement, args)
            if cur.description:
                return cur.fetchall() if many else cur.fetchone()

    def settings():
        return {k: os.getenv("GMAIL_" + k, "") for k in
                ("CLIENT_ID", "CLIENT_SECRET", "REDIRECT_URI", "FERNET_KEY", "ADMIN_SECRET")}

    def exchange(cfg, **fields):
        res = requests.post(TOKEN, data=dict(fields, client_id=cfg["CLIENT_ID"],
                            client_secret=cfg["CLIENT_SECRET"]), timeout=10)
        res.raise_for_status()
        return res.json()

    def normalize(address):
        if not isinstance(address, str):
            return ""
        address = address.strip().lower()
        return address if len(address) <= 254 and re.fullmatch(r"[^@\s]+@[^@\s]+", address) else ""

    def assigned(address, password=None):
        row = sql("""SELECT password_hash,snapshot,credential FROM gmail_customer
                     JOIN gmail_connection ON connection_id=id WHERE gmail_customer.address=%s""",
                  (address,))
        if not row or (password is not None and not secrets.compare_digest(row[0], digest(password))):
            return None
        try:
            owner, data = json.loads(Fernet(settings()["FERNET_KEY"]).decrypt(row[1].encode()))
        except InvalidToken:
            return None
        return data if owner == digest(row[2]) else None

    @mail.get("/mailbox")
    def customer_page():
        return render_template("customer_mail.html")

    @mail.post("/mailbox")
    @mail.post("/api/mailbox/customer")
    def customer():
        api = request.path.startswith("/api/")
        args = request.get_json(silent=True) if api else request.form
        if not isinstance(args, dict):
            return {"error": "Send email and password as JSON"}, 400
        address = normalize(args.get("email"))
        password = args.get("password")
        data = None
        if address and isinstance(password, str) and 1 <= len(password) <= 128:
            data = assigned(address, password)
        if data is None:
            error = "Email or mailbox password is incorrect."
            return ({"error": error} if api else render_template("customer_mail.html", error=error)), 401
        if api:
            return {"messages": data, "total": len(data)}
        return render_template("inbox.html", messages=data, customer=address)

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
        key = server_key = None
        accounts = sql("SELECT id,address,key_hash IS NOT NULL FROM gmail_connection ORDER BY lower(address)", many=True)
        selected = request.form.get("account", str(accounts[0][0]) if len(accounts)==1 else "")
        current = next((a for a in accounts if str(a[0]) == selected), None)
        def inbox(**values):
            return render_template("inbox.html", csrf=state, account=current, **values)

        if request.method == "POST":
            if not secrets.compare_digest(state.encode(), request.form.get("csrf", "").encode()):
                return "Invalid request", 403
            action = request.form.get("action")
            address = normalize(request.form.get("email"))
            if action in ("lookup", "remove", "assign") and not address:
                return "Enter a valid customer email.", 400
            if action == "lookup":
                direct = next((a for a in accounts if a[1].lower() == address), None)
                if direct:
                    current = direct
                else:
                    assigned_to = sql("SELECT connection_id FROM gmail_customer WHERE address=%s", (address,))
                    if assigned_to:
                        data = assigned(address)
                        if data is not None:
                            current = next(a for a in accounts if a[0] == assigned_to[0])
                            return inbox(messages=data, lookup=address)
                    if len(accounts) > 1:
                        return render_template("mailbox.html", csrf=state, accounts=accounts,
                                               query=address, endpoint=cfg["REDIRECT_URI"].split("/admin/mailbox")[0]+"/api/mailbox/messages")
                search = "" if direct else address
                action = "inbox"
            else:
                search = normalize(request.form.get("search"))
            if action == "server_rotate":
                server_key = secrets.token_urlsafe(32)
                sql("""INSERT INTO gmail_server_key VALUES(1,%s)
                       ON CONFLICT(id) DO UPDATE SET key_hash=excluded.key_hash""", (digest(server_key),))
            if action == "server_revoke":
                sql("DELETE FROM gmail_server_key")
            if action not in ("connect", "logout", "server_rotate", "server_revoke") and not current:
                return "Choose a connected Gmail account.", 400
            if current:
                account_id = current[0]
            if action == "unshare":
                sql("DELETE FROM gmail_share WHERE id=%s", (account_id,))
            if action == "remove":
                sql("DELETE FROM gmail_customer WHERE address=%s AND connection_id=%s", (address, account_id))
                return redirect(url_for("mail.dashboard"))
            if action == "matches":
                row = sql("SELECT credential FROM gmail_connection WHERE id=%s", (account_id,))
                if not row or not search:
                    return {"error": "Invalid search"}, 400
                _, items = list_messages(row[0], 20, search)
                return {"count": len(items.get("messages", []))}
            if action in ("inbox", "share", "assign"):
                row = sql("SELECT credential FROM gmail_connection WHERE id=%s", (account_id,))
                if not row:
                    return redirect(url_for("mail.dashboard"))
                data = fetch(row[0], 20, True, search)
                link = None
                if action in ("share", "assign"):
                    ids = set(request.form.getlist("selected"))
                    chosen = [m for m in data if m["id"] in ids]
                    if not ids or len(chosen) != len(ids):
                        return "Selection changed. Refresh the inbox and select messages again.", 400
                    if action == "assign":
                        # High entropy service password, independent of the user's Gmail login.
                        password = secrets.token_urlsafe(18)
                        snapshot = cipher.encrypt(json.dumps([digest(row[0]), chosen]).encode()).decode()
                        saved = sql("""INSERT INTO gmail_customer VALUES(%s,%s,%s,%s)
                            ON CONFLICT(address) DO UPDATE SET password_hash=excluded.password_hash,
                            snapshot=excluded.snapshot WHERE gmail_customer.connection_id=excluded.connection_id
                            RETURNING address""", (address, account_id, digest(password), snapshot))
                        if not saved:
                            return "This customer already belongs to another inbox. Revoke that assignment first.", 409
                        return inbox(messages=chosen, lookup=address,
                                               issued=password)
                    token = secrets.token_urlsafe(32)
                    snapshot = cipher.encrypt(json.dumps([digest(row[0]), chosen]).encode()).decode()
                    sql("""INSERT INTO gmail_share VALUES(%s,%s,%s)
                        ON CONFLICT(id) DO UPDATE SET token_hash=excluded.token_hash,
                        snapshot=excluded.snapshot""", (account_id, digest(token), snapshot))
                    link = cfg["REDIRECT_URI"].split("/admin/mailbox")[0] + "/mailbox/shared#" + token
                return inbox(messages=data, link=link, search=search)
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
                sql("DELETE FROM gmail_connection WHERE id=%s", (account_id,))
                return redirect(url_for("mail.dashboard"))
            if action in ("rotate", "revoke"):
                key = secrets.token_urlsafe(32) if action == "rotate" else None
                sql("UPDATE gmail_connection SET key_hash=%s WHERE id=%s", (digest(key) if key else None, account_id))
                accounts = sql("SELECT id,address,key_hash IS NOT NULL FROM gmail_connection ORDER BY lower(address)", many=True)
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
            sql("""INSERT INTO gmail_connection(id,address,credential,key_hash) VALUES (%s,%s,%s,NULL)
                ON CONFLICT(lower(address)) DO UPDATE SET credential=excluded.credential""",
                (secrets.randbelow(2147483646)+2, address, encrypted))
            return session(redirect(url_for("mail.dashboard")))
        return render_template("mailbox.html", csrf=state, accounts=accounts, key=key, selected=selected,
                               server_key=server_key, active_server=sql("SELECT id FROM gmail_server_key"),
                               endpoint=cfg["REDIRECT_URI"].split("/admin/mailbox")[0]+"/api/mailbox/messages")

    @mail.get("/api/mailbox/messages")
    def messages():
        auth = request.authorization
        if not auth or auth.type != "bearer" or not auth.token:
            return {"error": "Bearer key required"}, 401
        # Legacy mailbox= and email= are equivalent. Reject ambiguous selectors.
        selectors = request.args.getlist("email") + request.args.getlist("mailbox")
        address = normalize(selectors[0]) if selectors else ""
        if len(selectors) > 1 or (selectors and not address):
            return {"error": "Specify one valid email address"}, 400
        token_hash = digest(auth.token)
        if sql("SELECT id FROM gmail_server_key WHERE key_hash=%s", (token_hash,)):
            if not address:
                return {"error": "email is required for the server key"}, 400
            row = sql("SELECT credential FROM gmail_connection WHERE lower(address)=%s", (address,))
            if not row:
                return {"error": "Mailbox not connected"}, 404
        else:
            row = sql("SELECT credential,address FROM gmail_connection WHERE key_hash=%s", (token_hash,))
            if not row:
                return {"error": "Invalid key"}, 401
            if address and address != row[1].lower():
                return {"error": "Key does not belong to this mailbox"}, 403
        count = request.args.get("num", "10")
        if count not in {str(i) for i in range(1, 21)} or request.args.get("htmlOut","0") not in ("0","1"):
            return {"error": "Use num=1 to 20 and htmlOut=0 or 1"}, 400
        data = fetch(row[0], count, request.args.get("htmlOut") == "1")
        return {"messages": data, "total": len(data)}

    @mail.route("/mailbox/shared", methods=["GET", "POST"])
    def shared():
        if request.method == "GET":
            return render_template("inbox.html", landing=True)
        row = sql("""SELECT snapshot,credential FROM gmail_share
                  JOIN gmail_connection USING(id) WHERE token_hash=%s""",
                  (digest(request.form.get("token", "")),))
        if row:
            try:
                raw = Fernet(settings()["FERNET_KEY"]).decrypt(row[0].encode(), ttl=900)
                owner, selected = json.loads(raw)
                if owner == digest(row[1]):
                    return render_template("inbox.html", messages=selected)
            except InvalidToken:
                sql("DELETE FROM gmail_share WHERE snapshot=%s", (row[0],))
        return "This link is invalid, expired or revoked.", 404

    def list_messages(credential, count, search):
        cfg = settings()
        refresh = Fernet(cfg["FERNET_KEY"]).decrypt(credential.encode()).decode()
        access = exchange(cfg, grant_type="refresh_token", refresh_token=refresh)["access_token"]
        params = {"q": 'to:"' + search + '"'} if search else {}
        items = gmail(access, "/messages", labelIds="INBOX", maxResults=count, **params)
        return access, items

    def fetch(credential, count, html, search=None):
        access, items = list_messages(credential, count, search)
        return [message(gmail(access, "/messages/" + m["id"], format="full"), html)
                for m in items.get("messages", [])]

    app.register_blueprint(mail)
