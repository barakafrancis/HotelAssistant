import os, itertools
os.environ.update(DRY_RUN="1", DB_PATH=":memory:")
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ.pop("DATABASE_URL", None) if not os.getenv("TEST_PG") else None
import sys, runpy
import app

sys.argv = ["seed.py", "P1", "254700000001"]
runpy.run_path("seed.py")
STAFF, GUEST, ids = "254700000001", "254700000002", itertools.count()

def say(who, body="", tap=""):
    m = {"from": who, "id": str(next(ids))}
    m.update({"interactive": {"button_reply": {"id": tap}}} if tap else {"text": {"body": body}})
    return app.handle("P1", m)

def read(fn, *args):
    with app.db.transaction():
        return fn(*args)

day = app.next_days()[1]
room = read(app.one, "SELECT * FROM room WHERE name='Family suite'")
rid = room["id"]

say(STAFF, tap=f"s|save|{rid}|{day}|closed")
assert not read(app.available, room, day, 1, 1)
say(STAFF, tap="s|undo|1")
assert read(app.available, room, day, 1, 1)

say(GUEST, tap=f"g|pick|{day}|1|1|{rid}")
say(STAFF, tap="s|accept|1")
assert read(app.state, room, day)["left"] == 0
say(STAFF, tap="s|accept|1")          # second tap changes nothing
assert read(app.state, room, day)["left"] == 0

say(GUEST, tap=f"s|save|{rid}|{day}|1")  # a guest cannot use staff buttons
assert read(app.state, room, day)["left"] == 0

m = {"from": GUEST, "id": "dup", "text": {"body": "book"}}
assert app.handle("P1", m) and app.handle("P1", m) == []
print("All checks passed.")
