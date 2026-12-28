"""WhatsApp hotel booking assistant: staff availability updates and booking requests."""
import contextlib, hashlib, hmac, json, os, sqlite3, threading
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import PlainTextResponse

app = FastAPI()  # top level, so Vercel can find it

DRY = os.getenv("DRY_RUN") == "1"
PG_URL = os.getenv("DATABASE_URL")  # Postgres when set, otherwise a local SQLite file
if os.getenv("VERCEL") and not PG_URL:
    raise RuntimeError("Set DATABASE_URL: Vercel does not keep SQLite files.")
lock = threading.Lock()

SCHEMA = """
CREATE TABLE IF NOT EXISTS hotel(id INTEGER PRIMARY KEY, name TEXT, phone_id TEXT UNIQUE, info TEXT);
CREATE TABLE IF NOT EXISTS staff(hotel_id INT, wa TEXT, name TEXT, active INT DEFAULT 1, UNIQUE(hotel_id,wa));
CREATE TABLE IF NOT EXISTS room(id INTEGER PRIMARY KEY, hotel_id INT, name TEXT, rate INT, total INT);
CREATE TABLE IF NOT EXISTS inventory(room_id INT, day TEXT, rooms_left INT, closed INT DEFAULT 0, confirmed_at TEXT, PRIMARY KEY(room_id,day));
CREATE TABLE IF NOT EXISTS booking(id INTEGER PRIMARY KEY, hotel_id INT, wa TEXT, guest TEXT, room_id INT, check_in TEXT, nights INT, qty INT, status TEXT DEFAULT 'requested');
CREATE TABLE IF NOT EXISTS handover(hotel_id INT, wa TEXT, UNIQUE(hotel_id,wa));
CREATE TABLE IF NOT EXISTS audit(id INTEGER PRIMARY KEY, hotel_id INT, staff TEXT, room_id INT, day TEXT, before TEXT, after TEXT, at TEXT DEFAULT CURRENT_TIMESTAMP, undone INT DEFAULT 0);
CREATE TABLE IF NOT EXISTS seen(msg_id TEXT PRIMARY KEY);
"""

class Database:
    def __init__(self):
        self.conn = None
        if not PG_URL:
            self.conn = sqlite3.connect(os.getenv("DB_PATH", "hotel.db"), check_same_thread=False)
            self.conn.row_factory = sqlite3.Row

    def execute(self, sql, args=()):
        return self.conn.execute(sql.replace("?", "%s") if PG_URL else sql, args)

    @contextlib.contextmanager
    def transaction(self):
        if not PG_URL:
            with self.conn:
                yield
            return
        import psycopg
        from psycopg.rows import dict_row
        with psycopg.connect(PG_URL, row_factory=dict_row, prepare_threshold=None) as conn:
            self.conn = conn
            yield

db = Database()

def setup():
    with db.transaction():
        for statement in SCHEMA.split(";"):
            if PG_URL:
                statement = statement.replace("id INTEGER PRIMARY KEY", "id INT GENERATED ALWAYS AS IDENTITY PRIMARY KEY")
            if statement.strip():
                db.execute(statement)

setup()

def q(sql, *args):
    return db.execute(sql, args).fetchall()

def one(sql, *args):
    return db.execute(sql, args).fetchone()

# ---------- messages (queued, sent after the database commit) ----------
def text(out, to, body):
    out.append((to, {"type": "text", "text": {"body": body}}))

def menu(out, to, body, options):
    """options: (id, title) pairs. Up to 3 become buttons, up to 10 a list."""
    if len(options) <= 3:
        action = {"buttons": [{"type": "reply", "reply": {"id": i, "title": t[:20]}} for i, t in options]}
        kind = "button"
    else:
        action = {"button": "Choose", "sections": [{"rows": [{"id": i, "title": t[:24]} for i, t in options[:10]]}]}
        kind = "list"
    out.append((to, {"type": "interactive", "interactive": {"type": kind, "body": {"text": body}, "action": action}}))

def send(phone_id, to, message):
    payload = {"messaging_product": "whatsapp", "to": to, **message}
    if DRY:
        print("->", to, json.dumps(message))
        return
    import httpx
    url = f"https://graph.facebook.com/{os.environ['GRAPH_VERSION']}/{phone_id}/messages"
    r = httpx.post(url, json=payload, headers={"Authorization": f"Bearer {os.environ['WA_TOKEN']}"}, timeout=15)
    if r.is_error:
        print("send failed", r.status_code, r.text)

# ---------- availability ----------
def days_from(start, n):
    return [(date.fromisoformat(start) + timedelta(i)).isoformat() for i in range(n)]

def state(room, day):
    row = one("SELECT rooms_left, closed FROM inventory WHERE room_id=? AND day=?", room["id"], day)
    return {"left": row["rooms_left"], "closed": row["closed"]} if row else {"left": room["total"], "closed": 0}

def label(s):
    return "closed" if s["closed"] else f"{s['left']} left"

def put(room_id, day, s):
    db.execute("INSERT INTO inventory VALUES(?,?,?,?,?) ON CONFLICT(room_id,day) DO UPDATE SET "
               "rooms_left=excluded.rooms_left, closed=excluded.closed, confirmed_at=excluded.confirmed_at",
               (room_id, day, s["left"], s["closed"], datetime.now(timezone.utc).isoformat()))

def available(room, start, nights, qty):
    return all(not (s := state(room, d))["closed"] and s["left"] >= qty for d in days_from(start, nights))

def next_days(n=7):
    today = datetime.now(ZoneInfo(os.getenv("HOTEL_TZ", "Africa/Nairobi"))).date()
    return [(today + timedelta(i)).isoformat() for i in range(n)]

def pretty(day):
    return date.fromisoformat(day).strftime("%a %d %b")

# ---------- staff ----------
def staff_flow(out, hotel, wa, msg, reply):
    hid = hotel["id"]
    parts = reply.split("|") if reply else []
    if msg.lower().startswith("reply "):
        _, to, body = (msg.split(" ", 2) + ["", ""])[:3]
        if body and one("SELECT 1 FROM handover WHERE hotel_id=? AND wa=?", hid, to):
            return text(out, to, body)
        return text(out, wa, "Use: reply <guest number> <message>")
    if msg.lower().startswith("done "):
        db.execute("DELETE FROM handover WHERE hotel_id=? AND wa=?", (hid, msg[5:].strip()))
        return text(out, wa, "Guest returned to the assistant.")
    if not parts or parts[0] != "s":
        return menu(out, wa, "Staff menu", [("s|rooms", "Update availability"), ("s|today", "Today's rooms")])
    rooms = q("SELECT * FROM room WHERE hotel_id=?", hid)
    step, args = parts[1], parts[2:]
    if step == "today":
        return text(out, wa, "\n".join(f"{r['name']}: {label(state(r, next_days(1)[0]))}" for r in rooms))
    if step == "rooms":
        return menu(out, wa, "Which room type?", [(f"s|room|{r['id']}", r["name"]) for r in rooms])
    if step in ("accept", "decline"):
        return decide(out, hotel, wa, step, int(args[0]))
    if step == "undo":
        a = one("SELECT * FROM audit WHERE id=? AND hotel_id=? AND undone=0", int(args[0]), hid)
        if not a:
            return text(out, wa, "Nothing to undo.")
        room = one("SELECT * FROM room WHERE id=?", a["room_id"])
        if state(room, a["day"]) != json.loads(a["after"]):
            return text(out, wa, "Availability has changed since, so it was not undone.")
        put(a["room_id"], a["day"], json.loads(a["before"]))
        db.execute("UPDATE audit SET undone=1 WHERE id=?", (a["id"],))
        return text(out, wa, "Change undone.")
    room = one("SELECT * FROM room WHERE id=? AND hotel_id=?", int(args[0]), hid)
    if not room:
        return
    if step == "room":
        return menu(out, wa, "Which date?", [(f"s|day|{room['id']}|{d}", pretty(d)) for d in next_days()])
    day = args[1]
    current = state(room, day)
    if step == "day":
        # WhatsApp lists hold 10 rows, so larger counts would need a typed number.
        values = [("closed", "Closed"), ("open", "Open")] + [(str(n), f"{n} left") for n in range(min(room["total"], 7) + 1)]
        return menu(out, wa, f"Now: {label(current)}. Change to?", [(f"s|set|{room['id']}|{day}|{v}", t) for v, t in values])
    value = args[2]
    new = {**current, "closed": 1} if value == "closed" else {**current, "closed": 0}
    if value.isdigit():
        new["left"] = int(value)
    if step == "set":
        return menu(out, wa, f"{room['name']}, {pretty(day)}\n{label(current)} → {label(new)}",
                    [(f"s|save|{room['id']}|{day}|{value}", "Confirm"), ("s|rooms", "Cancel")])
    if step == "save":
        put(room["id"], day, new)
        audit_id = db.execute("INSERT INTO audit(hotel_id,staff,room_id,day,before,after) VALUES(?,?,?,?,?,?) RETURNING id",
                              (hid, wa, room["id"], day, json.dumps(current), json.dumps(new))).fetchone()["id"]
        return menu(out, wa, "Saved.", [(f"s|undo|{audit_id}", "Undo"), ("s|rooms", "Update another")])

def decide(out, hotel, wa, step, booking_id):
    b = one("SELECT * FROM booking WHERE id=? AND hotel_id=? AND status='requested'", booking_id, hotel["id"])
    if not b:
        return text(out, wa, "That request has already been handled.")
    room = one("SELECT * FROM room WHERE id=?", b["room_id"])
    ok = step == "accept" and available(room, b["check_in"], b["nights"], b["qty"])
    if ok:
        for d in days_from(b["check_in"], b["nights"]):
            s = state(room, d)
            put(room["id"], d, {**s, "left": s["left"] - b["qty"]})
    db.execute("UPDATE booking SET status=? WHERE id=?", ("confirmed" if ok else "declined", booking_id))
    text(out, wa, f"Booking {booking_id} {'confirmed' if ok else 'declined'}.")
    text(out, b["wa"], f"Your booking at {hotel['name']} is confirmed." if ok
         else "Sorry, we could not confirm your booking. Reply to try other dates.")

# ---------- guest ----------
def answer(hotel, question):
    if not os.getenv("ANTHROPIC_API_KEY"):
        return hotel["info"]
    import anthropic
    system = (f"You are the WhatsApp assistant for {hotel['name']}. Answer briefly, using only these facts: "
              f"{hotel['info']} Never state prices or availability, and never confirm a booking. "
              "If the facts do not cover the question, tell the guest to type 'person'.")
    try:
        r = anthropic.Anthropic(timeout=20).messages.create(
            model=os.getenv("MODEL", "claude-haiku-5-5"), max_tokens=300,
            system=system, messages=[{"role": "user", "content": question[:1000]}])
        return "".join(b.text for b in r.content if b.type == "text") or "Type 'person' to reach reception."
    except anthropic.APIError as e:
        print("AI error", e)
        return "Type 'book' for a room or 'person' for reception."

def notify_staff(out, hid, body, options=None):
    for s in q("SELECT wa FROM staff WHERE hotel_id=? AND active=1", hid):
        menu(out, s["wa"], body, options) if options else text(out, s["wa"], body)

def guest_flow(out, hotel, wa, name, msg, reply):
    hid, parts = hotel["id"], reply.split("|") if reply else []
    if one("SELECT 1 FROM handover WHERE hotel_id=? AND wa=?", hid, wa):
        return notify_staff(out, hid, f"Guest {wa}: {msg}")
    if "person" in msg.lower():
        db.execute("INSERT INTO handover VALUES(?,?) ON CONFLICT DO NOTHING", (hid, wa))
        notify_staff(out, hid, f"{name} ({wa}) wants a person.\nreply {wa} <message>\ndone {wa}")
        return text(out, wa, "I have asked reception to help you.")
    if not parts or parts[0] != "g":
        if "book" in msg.lower() or "room" in msg.lower():
            return menu(out, wa, "Which day do you arrive?", [(f"g|in|{d}", pretty(d)) for d in next_days()])
        return text(out, wa, answer(hotel, msg) if msg else "Type 'book' to request a room.")
    step, start = parts[1], parts[2]
    if start not in next_days():
        return text(out, wa, "That date has passed. Type 'book' to start again.")
    if step == "in":
        return menu(out, wa, "How many nights?", [(f"g|n|{start}|{n}", f"{n} night(s)") for n in (1, 2, 3)])
    nights = int(parts[3])
    if step == "n":
        return menu(out, wa, "How many rooms?", [(f"g|q|{start}|{nights}|{n}", str(n)) for n in (1, 2)])
    qty = int(parts[4])
    if step == "q":
        rooms = [r for r in q("SELECT * FROM room WHERE hotel_id=?", hid) if available(r, start, nights, qty)]
        if not rooms:
            return text(out, wa, "No rooms for those dates. Type 'book' to try others, or 'person'.")
        lines = "\n".join(f"{r['name']}: KES {r['rate'] * nights * qty:,}" for r in rooms)
        return menu(out, wa, f"Available for your stay:\n{lines}",
                    [(f"g|pick|{start}|{nights}|{qty}|{r['id']}", r["name"]) for r in rooms])
    room = one("SELECT * FROM room WHERE id=? AND hotel_id=?", int(parts[5]), hid)
    if not room or not available(room, start, nights, qty):
        return text(out, wa, "That room is no longer available. Type 'book' to start again.")
    if one("SELECT 1 FROM booking WHERE hotel_id=? AND wa=? AND room_id=? AND check_in=? AND status='requested'", hid, wa, room["id"], start):
        return text(out, wa, "Reception already has your request.")
    bid = db.execute("INSERT INTO booking(hotel_id,wa,guest,room_id,check_in,nights,qty) VALUES(?,?,?,?,?,?,?) RETURNING id",
                     (hid, wa, name, room["id"], start, nights, qty)).fetchone()["id"]
    notify_staff(out, hid, f"Request {bid}: {name} ({wa}), {qty} × {room['name']}, {pretty(start)}, {nights} night(s).",
                 [(f"s|accept|{bid}", "Accept"), (f"s|decline|{bid}", "Decline")])
    text(out, wa, "Request sent. Reception will confirm shortly.")

# ---------- webhook ----------
def handle(phone_id, msg, name="Guest"):
    out = []
    with lock, db.transaction():  # rolls back on error
        hotel = one("SELECT * FROM hotel WHERE phone_id=?", phone_id)
        if not hotel:
            return []
        if PG_URL:  # one message at a time per hotel, across all server instances
            db.execute("SELECT pg_advisory_xact_lock(?)", (hotel["id"],))
        if not db.execute("INSERT INTO seen VALUES(?) ON CONFLICT DO NOTHING", (msg["id"],)).rowcount:
            return []
        inter = msg.get("interactive", {})
        reply = (inter.get("button_reply") or inter.get("list_reply") or {}).get("id", "")
        body = msg.get("text", {}).get("body", "").strip()
        wa = msg["from"]
        if one("SELECT 1 FROM staff WHERE hotel_id=? AND wa=? AND active=1", hotel["id"], wa):
            staff_flow(out, hotel, wa, body, reply)
        else:
            guest_flow(out, hotel, wa, name, body, reply)
    for to, message in out:
        send(phone_id, to, message)
    return out

def signed(body, header):
    secret = os.getenv("APP_SECRET")
    if not secret:
        return False
    return hmac.compare_digest("sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest(), header or "")

@app.get("/webhook")
def verify(request: Request):
    p = request.query_params
    if os.getenv("VERIFY_TOKEN") and p.get("hub.verify_token") == os.getenv("VERIFY_TOKEN"):
        return PlainTextResponse(p.get("hub.challenge", ""))
    raise HTTPException(403)

@app.post("/webhook")
async def webhook(request: Request):
    raw = await request.body()
    if not signed(raw, request.headers.get("x-hub-signature-256")):
        raise HTTPException(403)
    for entry in json.loads(raw).get("entry", []):
        for change in entry.get("changes", []):
            v = change.get("value", {})
            names = {c["wa_id"]: c["profile"]["name"] for c in v.get("contacts", []) if "profile" in c}
            for m in v.get("messages", []):
                await run_in_threadpool(handle, v["metadata"]["phone_number_id"], m, names.get(m["from"], "Guest"))
    return {"ok": True}
