#!/usr/bin/env python3
"""Manual controls for handling the mid-day notice while hotel_bot.py keeps running.

  python3 manual.py rooms
  python3 manual.py bookings
  python3 manual.py assign <booking_id> <room>     # also moves a staying guest
  python3 manual.py clean <room>
  python3 manual.py repair <room>
  python3 manual.py block <room> [<room> ...]      # bot stops giving these rooms to new guests
"""
import json, sys
from hotel_bot import Api, KEY, BLOCKED_FILE

a = sys.argv[1:]
if not a or not KEY:
    sys.exit(__doc__)
api = Api(KEY)
cmd = a[0]
if cmd == "rooms":
    print(json.dumps(api.get("/rooms"), indent=1))
elif cmd == "bookings":
    print(json.dumps(api.get("/bookings"), indent=1))
elif cmd == "assign":
    print(api.post("/assign", {"booking_id": a[1], "room": int(a[2])}))
elif cmd == "clean":
    print(api.post("/clean", {"room": int(a[1])}))
elif cmd == "repair":
    print(api.post("/repair", {"room": int(a[1])}))
elif cmd == "block":
    with open(BLOCKED_FILE, "a") as f:
        f.write(" ".join(a[1:]) + "\n")
    print("blocked", a[1:])
else:
    sys.exit(__doc__)
