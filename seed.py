"""Add a demo hotel. Usage: python seed.py <phone_number_id> <staff_number e.g. 2547XXXXXXXX>"""
import sys
from app import db, one

phone_id, staff = sys.argv[1], sys.argv[2].lstrip("+")
with db.transaction():
    if one("SELECT 1 FROM hotel WHERE phone_id=?", phone_id):
        sys.exit("This hotel already exists.")
    hid = db.execute("INSERT INTO hotel(name,phone_id,info) VALUES(?,?,?) RETURNING id", ("Acacia Court", phone_id,
        "Free parking. Breakfast 6:30-10:00, included. Check-in from 2 pm, check-out by 11 am. Free Wi-Fi.")).fetchone()["id"]
    db.execute("INSERT INTO staff(hotel_id,wa,name) VALUES(?,?,?)", (hid, staff, "Reception"))
    for name, rate, total in [("Standard", 4500, 5), ("Double", 6500, 3), ("Family suite", 11000, 1)]:
        db.execute("INSERT INTO room(hotel_id,name,rate,total) VALUES(?,?,?,?)", (hid, name, rate, total))
print("Demo hotel added.")
