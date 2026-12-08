"""Nexus local-first prototype API. Python 3.10+, standard library only."""
import base64
import hashlib
import hmac
import json
import mimetypes
import os
import re
import secrets
import sqlite3
import time
import unicodedata
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parents[1]
DB = Path(os.getenv("NEXUS_DB", str(ROOT / "data" / "nexus.sqlite3")))
HOST = os.getenv("NEXUS_HOST", "127.0.0.1")
PORT = int(os.getenv("NEXUS_PORT", "8000"))
ORIGIN = os.getenv("NEXUS_ORIGIN", f"http://localhost:{PORT}").rstrip("/")
SECURE = ORIGIN.startswith("https://")
MAX_BODY = 2_000_000
TTL = 7 * 24 * 3600
HUB_TTL = 18
COMMAND_TTL = 45
KINDS = {"tv", "light", "fan", "speaker", "other"}
SCHEMA = """
CREATE TABLE IF NOT EXISTS users(id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL,
 password TEXT NOT NULL, display TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sessions(token TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS hubs(id INTEGER PRIMARY KEY, user_id INTEGER UNIQUE NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 mode TEXT NOT NULL, name TEXT NOT NULL, token TEXT UNIQUE, last_seen INTEGER,
 engine TEXT NOT NULL DEFAULT 'demo');
CREATE TABLE IF NOT EXISTS pairing(code TEXT PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 expires INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS devices(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 name TEXT NOT NULL, normalized TEXT NOT NULL, kind TEXT NOT NULL, room TEXT NOT NULL,
 photo TEXT NOT NULL DEFAULT '', target TEXT NOT NULL DEFAULT '', state TEXT NOT NULL,
 UNIQUE(user_id, normalized));
CREATE UNIQUE INDEX IF NOT EXISTS device_target ON devices(user_id,target) WHERE target <> '';
CREATE TABLE IF NOT EXISTS commands(id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
 device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE, action TEXT NOT NULL,
 status TEXT NOT NULL, created INTEGER NOT NULL, message TEXT NOT NULL, finished INTEGER);
CREATE INDEX IF NOT EXISTS command_queue ON commands(user_id, status, id);
"""

class APIError(Exception):
    def __init__(self, status, message):
        self.status, self.message = status, message

def now():
    return int(time.time())

def db_connect():
    DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn

def init():
    with db_connect() as conn:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(SCHEMA)

def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()

def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    hashed = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(salt), 600_000)
    return salt + ":" + hashed.hex()

def password_matches(password, saved):
    return hmac.compare_digest(hash_password(password, saved.split(":")[0]), saved)

def normalize(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())

def clean(value, field, limit=60, allow_empty=False):
    if not isinstance(value, str):
        raise APIError(400, f"{field} must be text.")
    value = " ".join(value.split())
    if (not value and not allow_empty) or len(value) > limit or any(ord(c)<32 for c in value):
        raise APIError(400, f"Invalid {field.lower()} (maximum {limit} characters).")
    return value

def validate_photo(value):
    if value == "":
        return ""
    if not isinstance(value, str) or len(value) > 1_600_000:
        raise APIError(400, "Choose a photo under 1.2 MB.")
    m = re.fullmatch(r"data:image/(jpeg|png|webp);base64,([A-Za-z0-9+/=]+)", value)
    if not m:
        raise APIError(400, "Only JPEG, PNG or WebP photos are supported.")
    try:
        data = base64.b64decode(m.group(2), validate=True)
    except ValueError:
        raise APIError(400, "Invalid image.")
    valid = {"jpeg": data.startswith(b"\xff\xd8\xff"), "png":data.startswith(b"\x89PNG\r\n\x1a\n"), "webp":data[:4]==b"RIFF" and data[8:12]==b"WEBP"}
    if not valid[m.group(1)] or len(data) > 1_200_000:
        raise APIError(400, "Invalid or oversized image.")
    return value

def parse_command(text, names=()):
    text = normalize(clean(text, "Command", 220)).rstrip("?!., ")
    text = re.sub(r"^(?:hey nexus[, ]*|nexus[, ]*)", "", text)
    text = re.sub(r"^please\s+", "", text)
    text = re.sub(r"\s+please$", "", text)
    patterns = [r"turn\s+(on|off)\s+(.+)", r"switch\s+(on|off)\s+(.+)",
                r"turn\s+(.+)\s+(on|off)", r"switch\s+(.+)\s+(on|off)",
                r"power\s+(.+)\s+(on|off)"]
    for i, pattern in enumerate(patterns):
        m = re.fullmatch(pattern, text)
        if m:
            action, name = m.groups() if i < 2 else m.groups()[::-1]
            name = name.strip()
            if name not in names and name.startswith("the "):
                name = name[4:]
            return name, action
    m = re.fullmatch(r"(?:is|status of|what is the status of)\s+(.+?)(?:\s+on)?", text)
    if m:
        name = m.group(1)
        if name not in names and name.startswith("the "):
            name = name[4:]
        return name, "status"
    raise APIError(400, 'Try "Turn Bruno on", "Switch off TV", or "Status of Bruno".')

def hub_public(hub):
    if not hub:
        return None
    return {"mode":hub["mode"], "name":hub["name"], "engine":hub["engine"],
            "online": hub["mode"]=="demo" or (hub["last_seen"] is not None and now()-hub["last_seen"]<HUB_TTL)}

def expire_commands(conn, user_id):
    conn.execute("""UPDATE devices SET state='unknown' WHERE user_id=? AND id IN
                    (SELECT device_id FROM commands WHERE user_id=? AND status='sent' AND created<?)""",
                 (user_id,user_id,now()-COMMAND_TTL))
    conn.execute("""UPDATE commands SET status='expired',message='Hub confirmation timed out. Check the appliance before retrying.',finished=?
                    WHERE user_id=? AND status IN ('queued','sent') AND created<?""",
                 (now(),user_id,now()-COMMAND_TTL))

def command(conn, user, name, action):
    expire_commands(conn, user)
    dev = conn.execute("SELECT * FROM devices WHERE user_id=? AND normalized=?", (user,name)).fetchone()
    if not dev:
        raise APIError(404, f'There is no device named "{name}".')
    if action == "status":
        msg = f"{dev['name']} is {dev['state']}." if dev["state"]!="unknown" else f"I don't have a confirmed state for {dev['name']}."
        return {"message": msg, "status":"info"}
    hub = conn.execute("SELECT * FROM hubs WHERE user_id=?", (user,)).fetchone()
    if not hub:
        raise APIError(409, "Unlock or pair your Nexus Hub first.")
    if not hub_public(hub)["online"]:
        raise APIError(409, "Your Nexus Hub is offline. No command was sent.")
    if conn.execute("SELECT 1 FROM commands WHERE device_id=? AND status IN ('queued','sent')",(dev["id"],)).fetchone():
        raise APIError(409,"A command is already waiting for this device.")
    demo = hub["mode"]=="demo"
    status = "done" if demo else "queued"
    msg = f"{dev['name']} turned {action} (demo)." if demo else f"Sending command to {dev['name']}..."
    cursor = conn.execute("INSERT INTO commands(user_id,device_id,action,status,created,message,finished) VALUES(?,?,?,?,?,?,?)",
                          (user,dev["id"],action,status,now(),msg,now() if demo else None))
    if demo:
        conn.execute("UPDATE devices SET state=? WHERE id=?", (action,dev["id"]))
    return {"id":cursor.lastrowid,"status":status,"message":msg}

class Handler(BaseHTTPRequestHandler):
    server_version = "Nexus/1.0"
    def log_message(self, fmt, *args):
        # Do not log request bodies, authorization tokens or appliance photos.
        super().log_message(fmt, *args)
    def send_bytes(self, status, data, content_type, cookie=None):
        self.send_response(status)
        self.send_header("Content-Type",content_type)
        self.send_header("Content-Length",str(len(data)))
        self.send_header("Cache-Control","no-store")
        self.send_header("X-Content-Type-Options","nosniff")
        self.send_header("X-Frame-Options","DENY")
        self.send_header("Referrer-Policy","no-referrer")
        self.send_header("Content-Security-Policy","default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data: blob:; connect-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'")
        if cookie:
            self.send_header("Set-Cookie",cookie)
        self.end_headers()
        self.wfile.write(data)
    def reply(self, status, body, cookie=None):
        self.send_bytes(status,json.dumps(body,ensure_ascii=False).encode(),"application/json; charset=utf-8",cookie)
    def read_json(self):
        try:
            length=int(self.headers.get("Content-Length","0"))
        except ValueError:
            raise APIError(400,"Invalid content length.")
        if not 0 < length <= MAX_BODY:
            raise APIError(413,"Request is empty or too large.")
        if self.headers.get_content_type()!="application/json":
            raise APIError(415,"Use application/json.")
        try:
            result=json.loads(self.rfile.read(length))
        except (ValueError,UnicodeError):
            raise APIError(400,"Invalid JSON.")
        if not isinstance(result,dict):
            raise APIError(400,"Expected a JSON object.")
        return result
    def session_cookie(self, token="", max_age=0):
        return f"nexus_session={token}; Path=/; HttpOnly; SameSite=Strict; Max-Age={max_age}" + ("; Secure" if SECURE else "")
    def session_token(self):
        cookies=SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie",""))
        except Exception:
            return None
        return cookies["nexus_session"].value if "nexus_session" in cookies else None
    def user(self, conn):
        token=self.session_token()
        user=conn.execute("SELECT u.* FROM users u JOIN sessions s ON s.user_id=u.id WHERE s.token=? AND s.expires>?",
                           (digest(token or ""),now())).fetchone()
        if not user:
            raise APIError(401,"Please sign in.")
        return user
    def hub(self, conn):
        auth=self.headers.get("Authorization","")
        if not auth.startswith("Bearer "):
            raise APIError(401,"Hub token required.")
        hub=conn.execute("SELECT * FROM hubs WHERE token=? AND mode='bridge'",(digest(auth[7:]),)).fetchone()
        if not hub:
            raise APIError(401,"Invalid hub token.")
        return hub
    def do_GET(self): self.handle_request("GET")
    def do_POST(self): self.handle_request("POST")
    def do_DELETE(self): self.handle_request("DELETE")
    def do_PATCH(self): self.handle_request("PATCH")
    def handle_request(self, method):
        path=urlparse(self.path).path
        try:
            # Restrict Host headers to avoid DNS rebinding against the local server.
            allowed_hosts={urlparse(ORIGIN).netloc, f"127.0.0.1:{PORT}", f"localhost:{PORT}"}
            if self.headers.get("Host","") not in allowed_hosts:
                raise APIError(403,"Unexpected host. Set NEXUS_ORIGIN for your deployment.")
            if not path.startswith("/api/"):
                if method!="GET":
                    raise APIError(405,"Method not allowed.")
                files={"/":"index.html","/app.js":"app.js","/style.css":"style.css","/manifest.webmanifest":"manifest.webmanifest","/icon.svg":"icon.svg"}
                if path not in files:
                    raise APIError(404,"Not found.")
                f=ROOT/"frontend"/files[path]
                return self.send_bytes(200,f.read_bytes(),mimetypes.guess_type(f)[0] or "application/octet-stream")
            origin=self.headers.get("Origin")
            if origin and origin not in {ORIGIN,f"http://localhost:{PORT}",f"http://127.0.0.1:{PORT}"}:
                raise APIError(403,"Cross-origin request rejected.")
            body=self.read_json() if method in ("POST","PATCH") else {}
            with db_connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                status, result, cookie=self.route(conn,method,path,body)
            return self.reply(status,result,cookie)
        except APIError as exc:
            return self.reply(exc.status,{"error":exc.message})
        except sqlite3.IntegrityError:
            return self.reply(409,{"error":"That name, account, or control target is already registered."})
        except (BrokenPipeError,ConnectionResetError):
            return
        except Exception:
            import traceback
            traceback.print_exc()
            return self.reply(500,{"error":"Something went wrong on the Nexus server."})
    def route(self,c,m,p,b):
        ok=lambda value: (200,value,None)
        if p=="/api/health" and m=="GET":
            return ok({"status":"up","version":"1.0"})
        if p in ("/api/auth/register","/api/auth/login") and m=="POST":
            email=clean(b.get("email"),"Email",254).lower()
            password=b.get("password")
            if not re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+",email) or not isinstance(password,str) or not 8<=len(password)<=128:
                raise APIError(400,"Enter a valid email and a password of 8–128 characters.")
            if p.endswith("register"):
                display=clean(b.get("display"),"Name",50)
                uid=c.execute("INSERT INTO users(email,password,display) VALUES(?,?,?)",(email,hash_password(password),display)).lastrowid
            else:
                user=c.execute("SELECT * FROM users WHERE email=?",(email,)).fetchone()
                if not user or not password_matches(password,user["password"]):
                    raise APIError(401,"Incorrect email or password.")
                uid=user["id"]
                display=user["display"]
            token=secrets.token_urlsafe(32)
            c.execute("DELETE FROM sessions WHERE expires<=?",(now(),))
            c.execute("INSERT INTO sessions VALUES(?,?,?)",(digest(token),uid,now()+TTL))
            return 200,{"display":display,"email":email},self.session_cookie(token,TTL)
        if p=="/api/hub/claim" and m=="POST":
            code=clean(b.get("code"),"Pairing code",32).replace("-","").upper()
            name=clean(b.get("name","Nexus Hub"),"Hub name",60)
            engine=b.get("engine","simulator")
            if engine not in ("simulator","home-assistant"):
                raise APIError(400,"Unknown hub engine.")
            pair=c.execute("SELECT * FROM pairing WHERE code=? AND expires>?",(digest(code),now())).fetchone()
            if not pair:
                raise APIError(404,"Pairing code is invalid or expired.")
            if c.execute("SELECT 1 FROM hubs WHERE user_id=?",(pair["user_id"],)).fetchone():
                raise APIError(409,"Account already has a hub.")
            token=secrets.token_urlsafe(32)
            c.execute("INSERT INTO hubs(user_id,mode,name,token,last_seen,engine) VALUES(?,?,?,?,?,?)",(pair["user_id"],"bridge",name,digest(token),now(),engine))
            c.execute("DELETE FROM pairing WHERE user_id=?",(pair["user_id"],))
            return ok({"token":token,"name":name})
        if p=="/api/hub/poll" and m=="POST":
            h=self.hub(c)
            uid=h["user_id"]
            c.execute("UPDATE hubs SET last_seen=? WHERE id=?",(now(),h["id"]))
            expire_commands(c,uid)
            row=c.execute("""SELECT q.id,q.action,d.target,d.name FROM commands q JOIN devices d ON d.id=q.device_id
                             WHERE q.user_id=? AND q.status='queued' ORDER BY q.id LIMIT 1""",(uid,)).fetchone()
            if not row:
                return ok({"command":None})
            c.execute("UPDATE commands SET status='sent',message='Waiting for hub confirmation...' WHERE id=?",(row["id"],))
            return ok({"command":dict(row)})
        if p=="/api/hub/ack" and m=="POST":
            h=self.hub(c)
            uid=h["user_id"]
            expire_commands(c,uid)
            row=c.execute("""SELECT q.*,d.name FROM commands q JOIN devices d ON d.id=q.device_id
                            WHERE q.id=? AND q.user_id=? AND q.status='sent'""",(b.get("id"),uid)).fetchone()
            if not row:
                raise APIError(409,"Command no longer awaiting confirmation.")
            success=b.get("success") is True and b.get("state")==row["action"]
            detail=clean(b.get("message",""),"Hub message",240,True)
            mode=" (hub simulator)" if h["engine"]=="simulator" else ""
            msg=f"{row['name']} turned {row['action']}{mode}." if success else f"Could not confirm {row['name']}: {detail or 'check the appliance.'}"
            c.execute("UPDATE commands SET status=?,finished=?,message=? WHERE id=?",("done" if success else "failed",now(),msg,row["id"]))
            if success:
                c.execute("UPDATE devices SET state=? WHERE id=?",(row["action"],row["device_id"]))
            else:
                c.execute("UPDATE devices SET state='unknown' WHERE id=?",(row["device_id"],))
            c.execute("UPDATE hubs SET last_seen=? WHERE id=?",(now(),h["id"]))
            return ok({"message":msg})
        u=self.user(c)
        uid=u["id"]
        if p=="/api/auth/logout" and m=="POST":
            c.execute("DELETE FROM sessions WHERE token=?",(digest(self.session_token() or ""),))
            return 200,{"message":"Signed out."},self.session_cookie()
        if p=="/api/me" and m=="GET":
            return ok({"display":u["display"],"email":u["email"]})
        if p=="/api/dashboard" and m=="GET":
            expire_commands(c,uid)
            h=c.execute("SELECT * FROM hubs WHERE user_id=?",(uid,)).fetchone()
            devices=[dict(x) for x in c.execute("SELECT id,name,kind,room,photo,target,state FROM devices WHERE user_id=? ORDER BY id",(uid,))]
            history=[dict(x) for x in c.execute("SELECT q.id,q.device_id,d.name,q.action,q.status,q.created,q.message FROM commands q JOIN devices d ON d.id=q.device_id WHERE q.user_id=? ORDER BY q.id DESC LIMIT 15",(uid,))]
            return ok({"hub":hub_public(h),"devices":devices,"history":history})
        if p in ("/api/hub/demo","/api/hub/pair-code") and m=="POST":
            if c.execute("SELECT 1 FROM hubs WHERE user_id=?",(uid,)).fetchone():
                raise APIError(409,"A hub is already connected to this account.")
            c.execute("DELETE FROM pairing WHERE user_id=? OR expires<=?",(uid,now()))
            if p.endswith("demo"):
                c.execute("INSERT INTO hubs(user_id,mode,name,engine) VALUES(?,?,?,?)",(uid,"demo","Virtual Nexus Hub","demo"))
                return ok({"message":"Demo hub unlocked."})
            code=secrets.token_hex(5).upper()
            c.execute("INSERT INTO pairing VALUES(?,?,?)",(digest(code),uid,now()+300))
            return ok({"code":code[:5]+"-"+code[5:],"expires_in":300})
        if p=="/api/hub/disconnect" and m=="POST":
            if c.execute("SELECT 1 FROM devices WHERE user_id=?",(uid,)).fetchone():
                raise APIError(409,"Remove your registered devices before disconnecting a hub.")
            c.execute("DELETE FROM hubs WHERE user_id=?",(uid,))
            c.execute("DELETE FROM pairing WHERE user_id=?",(uid,))
            return ok({"message":"Hub disconnected."})
        if p=="/api/devices" and m=="POST":
            h=c.execute("SELECT * FROM hubs WHERE user_id=?",(uid,)).fetchone()
            if not h:
                raise APIError(409,"Unlock or connect your hub first.")
            name=clean(b.get("name"),"Appliance name")
            kind=b.get("kind")
            if kind not in KINDS:
                raise APIError(400,"Choose a supported appliance type.")
            room=clean(b.get("room","Home"),"Room",50)
            target=clean(b.get("target",""),"Control target",100,True)
            if h["mode"]=="bridge" and not re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}",target):
                raise APIError(400,"Enter the exact control target from your hub configuration.")
            if h["mode"]=="demo":
                target=""
            photo=validate_photo(b.get("photo",""))
            device_id=c.execute("INSERT INTO devices(user_id,name,normalized,kind,room,photo,target,state) VALUES(?,?,?,?,?,?,?,?)",
                                (uid,name,normalize(name),kind,room,photo,target,"off" if h["mode"]=="demo" else "unknown")).lastrowid
            return 201,{"id":device_id,"message":f"{name} registered."},None
        match=re.fullmatch(r"/api/devices/(\d+)",p)
        if match and m in ("DELETE","PATCH"):
            device_id=int(match.group(1))
            dev=c.execute("SELECT * FROM devices WHERE id=? AND user_id=?",(device_id,uid)).fetchone()
            if not dev:
                raise APIError(404,"Device not found.")
            expire_commands(c,uid)
            if c.execute("SELECT 1 FROM commands WHERE device_id=? AND status IN ('queued','sent')",(device_id,)).fetchone():
                raise APIError(409,"Please wait for the active command to finish.")
            if m=="DELETE":
                c.execute("DELETE FROM devices WHERE id=?",(device_id,))
                return ok({"message":"Device removed."})
            name=clean(b.get("name",dev["name"]),"Appliance name")
            room=clean(b.get("room",dev["room"]),"Room",50)
            photo=validate_photo(b.get("photo",dev["photo"]))
            c.execute("UPDATE devices SET name=?,normalized=?,room=?,photo=? WHERE id=?",(name,normalize(name),room,photo,device_id))
            return ok({"message":f"{name} updated."})
        if p=="/api/commands" and m=="POST":
            names={x["normalized"] for x in c.execute("SELECT normalized FROM devices WHERE user_id=?",(uid,))}
            name,action=parse_command(b.get("text"),names)
            return ok(command(c,uid,name,action))
        if p=="/api/device-control" and m=="POST":
            dev=c.execute("SELECT normalized FROM devices WHERE id=? AND user_id=?",(b.get("id"),uid)).fetchone()
            if not dev:
                raise APIError(404,"Device not found.")
            action=b.get("action")
            if action not in ("on","off","status"):
                raise APIError(400,"Choose on or off.")
            return ok(command(c,uid,dev["normalized"],action))
        raise APIError(404,"Endpoint not found.")

if __name__ == "__main__":
    init()
    print(f"Nexus app: {ORIGIN} (listening on {HOST}:{PORT})",flush=True)
    ThreadingHTTPServer((HOST,PORT),Handler).serve_forever()
