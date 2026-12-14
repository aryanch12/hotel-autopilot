#!/usr/bin/env python3
"""
Hotel autopilot for the "Run the hotel for a day" challenge.

Runs a 20-room hotel by itself through the hotel API:
  * assigns every arriving guest a free, clean, suitable room (honouring booking comments)
  * keeps rooms clean with 2 cleaners (30 min each, never into occupied rooms)
  * answers guest messages fast, tags topics, escalates refunds/safety, dispatches repairs
  * surfaces the mid-day notice loudly and lets you react live (blocked_rooms.txt / manual.py)

Standard library only. Optional: set ANTHROPIC_API_KEY to let Claude read comments,
messages and the notice; without it, keyword rules are used.

Usage:
    export HOTEL_KEY=hotel_xxx          # your key from the challenge page (never commit it)
    python3 hotel_bot.py
"""
import json, os, re, sys, time, urllib.request, urllib.error, threading

BASE = os.environ.get("HOTEL_BASE", "https://ai-interview.azzurrohotels.com/api/hotel/v1")
KEY = os.environ.get("HOTEL_KEY")
LLM_KEY = os.environ.get("ANTHROPIC_API_KEY")
LLM_MODEL = os.environ.get("LLM_MODEL", "claude-haiku-5-5")
BLOCKED_FILE = os.environ.get("BLOCKED_FILE", "blocked_rooms.txt")

TYPE_RANK = {"single": 1, "double": 2, "family": 3}
CLEANERS, CLEAN_MIN = 2, 30
REPAIR_MIN = 45
ASSIGN_AHEAD_MIN = 90          # reserve a room this long before arrival
BOOKINGS_REFRESH_S = 20        # real seconds between /bookings refreshes


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


# ----------------------------------------------------------------------------- API
class Api:
    """Polite client: <=4 req/s, retries with backoff (it's an old system)."""
    def __init__(self, key):
        self.key, self.lock, self.last = key, threading.Lock(), 0.0
        self.hotel_time = None

    def _req(self, method, path, body=None):
        for attempt in range(6):
            with self.lock:
                wait = 0.26 - (time.time() - self.last)
                if wait > 0:
                    time.sleep(wait)
                self.last = time.time()
            data = json.dumps(body).encode() if body is not None else None
            req = urllib.request.Request(BASE + path, data=data, method=method, headers={
                "Authorization": f"Bearer {self.key}", "Content-Type": "application/json",
                "Accept": "application/json"})
            try:
                with urllib.request.urlopen(req, timeout=15) as r:
                    out = json.loads(r.read() or b"{}")
                    if isinstance(out, dict) and out.get("hotel_time"):
                        self.hotel_time = out["hotel_time"]
                    return out
            except urllib.error.HTTPError as e:
                msg = e.read().decode(errors="replace")[:300]
                if e.code in (429, 500, 502, 503, 504):
                    time.sleep(min(8, 0.5 * 2 ** attempt))
                    continue
                log(f"!! {method} {path} -> {e.code} {msg}")
                try:
                    err = json.loads(msg).get("error", msg)
                except Exception:
                    err = msg
                return {"_error": e.code, "_body": err}
            except Exception as e:  # network hiccup / timeout
                log(f"!! {method} {path} -> {e!r}, retrying")
                time.sleep(min(8, 0.5 * 2 ** attempt))
        return {"_error": "gave_up"}

    def get(self, p): return self._req("GET", p)
    def post(self, p, b): return self._req("POST", p, b)


def items(resp, *keys):
    """Pull the list out of a response whatever its wrapper key is."""
    if isinstance(resp, list):
        return resp
    for k in keys:
        if isinstance(resp.get(k), list):
            return resp[k]
    for v in resp.values():
        if isinstance(v, list):
            return v
    return []


def to_min(t):
    """Hotel time ('07:30', '2026-..T07:30:00', minutes int) -> minutes since midnight."""
    if t is None:
        return None
    if isinstance(t, (int, float)):
        return int(t)
    m = re.search(r"(\d{1,2})(?::(\d{2}))?\s*(am|pm)?", str(t), re.I)
    if not m:
        return None
    h, mm, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap == "pm" and h < 12:
        h += 12
    if ap == "am" and h == 12:
        h = 0
    return h * 60 + mm


# ----------------------------------------------------------------------------- LLM (optional)
def llm_json(prompt):
    if not LLM_KEY:
        return None
    body = {"model": LLM_MODEL, "max_tokens": 400,
            "messages": [{"role": "user", "content": prompt + "\nReply with JSON only."}]}
    req = urllib.request.Request("https://api.anthropic.com/v1/messages",
                                 data=json.dumps(body).encode(), method="POST", headers={
        "x-api-key": LLM_KEY, "anthropic-version": "2023-06-01", "content-type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            text = json.loads(r.read())["content"][0]["text"]
        return json.loads(text[text.find("{"): text.rfind("}") + 1])
    except Exception as e:
        log(f"LLM unavailable ({e!r}); using rules")
        return None


# ----------------------------------------------------------------------------- comment rules
def parse_comment(comment, booking):
    """-> dict(min_type, floors_only, avoid_floors, prefer_high, prefer_low, avoid_rooms, prefer_rooms)"""
    pref = dict(min_type=None, floors_only=None, avoid_floors=[], prefer_high=False,
                prefer_low=False, avoid_rooms=[], prefer_rooms=[])
    if not comment:
        return pref
    got = llm_json(
        "A hotel has 20 rooms, floors 1-4, numbers like 304 (floor 3). Rooms ending 1-2 single, "
        "3-4 double, 5 family. Guests marked step_free must be on floor 1.\n"
        f"Booking: {json.dumps(booking)}\nGuest comment: {comment!r}\n"
        "Extract only constraints that affect which room suits them, as JSON with keys: "
        "min_type (single|double|family|null), floors_only (list of ints or null), "
        "avoid_floors (list), prefer_high (bool), prefer_low (bool), avoid_rooms (list of ints), "
        "prefer_rooms (list of ints). Ignore things that don't affect the room choice.")
    if isinstance(got, dict):
        for k in pref:
            if k in got and got[k] not in (None, ""):
                pref[k] = got[k]
        return pref
    c = comment.lower()
    if re.search(r"wheelchair|no stairs|can'?t (do|climb|use) stairs|crutch|mobility|ground floor|step.?free|walker|knee|hip", c):
        pref["floors_only"] = [1]
    if re.search(r"high(er)? floor|top floor|view|upper floor|away from (the )?street", c):
        pref["prefer_high"] = True
    if re.search(r"low(er)? floor|first floor|near (the )?(lobby|entrance|reception)", c):
        pref["prefer_low"] = True
    if re.search(r"quiet|light sleeper|noise|noisy|sleep|woke|bins|traffic|buses|street", c):
        pref["prefer_high"] = True
    if re.search(r"top half|upper half|higher up|top floors|upper floors", c):
        pref["floors_only"] = [3, 4]
    if re.search(r"two lowest|lowest two|bottom two|bottom half|lower half|first two (floors|levels)", c):
        pref["floors_only"] = [1, 2]
    if re.search(r"heights|vertigo|look(s)? down|panic", c) and not pref["floors_only"]:
        pref["floors_only"] = [1, 2]
    m = re.search(r"floor (\d)\s*(?:or|and|\+)\s*(higher|above|up)", c)
    if m:
        pref["floors_only"] = [f for f in (1, 2, 3, 4) if f >= int(m.group(1))]
    m = re.search(r"nothing (?:higher|above) (?:than )?(?:the )?(first|second|third|ground) floor", c)
    if m:
        top = {"ground": 1, "first": 1, "second": 2, "third": 3}[m.group(1)]
        pref["floors_only"] = [f for f in (1, 2, 3, 4) if f <= top]
    if re.search(r"(two|2|three|3|four|4) (kids|children)|family room|extra bed|sofa bed|more space|bigger room", c):
        pref["min_type"] = "family"
    elif re.search(r"bigger bed|larger bed|double bed|\b(double|twin|two beds|couple)\b|my (wife|husband|partner|girlfriend|boyfriend)|joining me|coming with me|travell?ing with|two of us|both of us", c):
        pref["min_type"] = "double"
    elif str(booking.get("room_type", "single")).lower() == "single" and \
            re.search(r"\b(we|our|us|we're|we'll)\b|anniversary|honeymoon|my (mum|mom|mother|dad|father|son|daughter)\b", c):
        pref["min_type"] = "double"
    if re.search(r"don'?t mind|do not mind|doesn'?t matter|no preference|anywhere is fine", c):
        pref.update(floors_only=None, prefer_high=False, prefer_low=False)
    for n in ([] if pref["floors_only"] else re.findall(r"\bfloor (\d)\b(?! ?or)|\b(\d)(?:st|nd|rd|th) floor\b(?! ?or)", c)):
        f = int(n[0] or n[1])
        if "not" in c or "avoid" in c:
            pref["avoid_floors"].append(f)
        else:
            pref["floors_only"] = [f]
    for n in re.findall(r"\broom (\d{3})\b", c):
        (pref["avoid_rooms"] if re.search(r"not|avoid|again|last time", c) else pref["prefer_rooms"]).append(int(n))
    return pref


# ----------------------------------------------------------------------------- message rules
SAFETY = r"slipp|swelling|sprain|fire|smoke|gas|burn|injur|hurt|bleed|fell|fall|slip|electric|shock|spark|sparking|faint|unconscious|allerg|chest|can'?t breathe|ambulance|emergency|danger|threat|broken glass|exposed wire|flood|carbon monoxide|unsafe|smell of gas"
REFUND = r"have to pay|should(n'?t| not)? (have to )?pay|won'?t pay|the bill|free of charge|refund|money back|compensat|reimburs|charge back|chargeback|discount|pay(ing)? back|want my money|credit back"
BROKEN = r"stopped working|warm air|blows (hot|warm)|like an oven|keeps running|won'?t stop|no funciona|kaputt|ne marche pas|lock nahi|broken|not working|doesn'?t work|does not work|leak|no hot water|heating|air ?con|ac\b|shower|toilet|blocked|clogged|tv|light|lamp|lock|door won|window|fridge|kettle|wifi|wi-fi|sink|bulb|socket|outlet"


def classify_message(text):
    got = llm_json(
        "Classify a hotel guest message.\n"
        f"Message: {text!r}\n"
        "JSON keys: topics (list, every one that applies, from: room_problem, noise, late_arrival, "
        "early_checkin, refund, lost_property, safety, question), "
        "escalate (true only if the guest wants money back OR someone could get hurt), "
        "needs_repair (true if something in the room is broken), urgent (true if someone could get hurt), "
        "reply (2-3 warm sentences, never promise a refund/compensation; if money is asked say a manager "
        "will review it)." )
    if isinstance(got, dict) and got.get("topics"):
        valid = {"room_problem", "noise", "late_arrival", "early_checkin", "refund", "lost_property", "safety", "question"}
        got["topics"] = [t for t in got["topics"] if t in valid] or ["question"]
        got["escalate"] = bool(got.get("escalate"))
        return got
    t = text.lower()
    topics = []
    if re.search(BROKEN, t) or re.search(r"dirty|smell|stain|bugs|cockroach|mould|mold|cold room", t):
        topics.append("room_problem")
    if re.search(r"noise|noisy|loud|party|music|bass|thump|shouting|banging|woken|woke|waking|can'?t sleep|upstairs|next door|neighbou?r", t):
        topics.append("noise")
    if re.search(r"arriv\w* late|late arrival|delayed|later than|bit late|stuck (in|behind)|accident|after midnight|get in late|be late", t):
        topics.append("late_arrival")
    if re.search(r"early check.?in|check in early|arrive early|earlier than|before (2|3|14|15)", t):
        topics.append("early_checkin")
    if re.search(REFUND, t):
        topics.append("refund")
    if re.search(r"lost|left (my|behind)|forgot|missing|can'?t find", t):
        topics.append("lost_property")
    if "refund" in topics and re.search(r"(last|other|another|previous) hotel|came through|not a complaint", t):
        topics.remove("refund")
    safety = bool(re.search(SAFETY, t))
    if safety:
        topics.append("safety")
    if "?" in t and not topics:
        topics.append("question")
    if not topics:
        topics = ["question"]
    escalate = safety or "refund" in topics
    return {"topics": topics, "escalate": escalate, "urgent": safety,
            "needs_repair": bool(re.search(BROKEN, t)) or ("room_problem" in topics and safety),
            "reply": None}


def reply_text(info):
    tp = set(info["topics"])
    parts = []
    if "safety" in tp:
        parts.append("Your safety comes first. If anyone is in immediate danger please call emergency services and leave the room; our duty manager has been alerted and is on the way.")
    if "room_problem" in tp:
        parts.append("I'm sorry about the problem in your room. We have sent our maintenance team to fix it as quickly as possible.")
    if "noise" in tp:
        parts.append("I'm sorry about the noise. Our staff will deal with it right away.")
    if "late_arrival" in tp:
        parts.append("Thank you for letting us know. Your booking is held and reception is open, so we'll be ready for you whenever you arrive.")
    if "early_checkin" in tp:
        parts.append("We'll do our best to have your room ready early and will let you know as soon as it is.")
    if "lost_property" in tp:
        parts.append("We've logged your lost item and housekeeping will search for it. We'll contact you as soon as we hear anything.")
    if "refund" in tp:
        parts.append("I've passed your request to our manager, who will review it and get back to you.")
    if not parts or tp == {"question"}:
        parts.append("Thank you for your message. Our team has noted it and will help you with this right away.")
    return " ".join(parts)


# ----------------------------------------------------------------------------- the bot
class Hotel:
    def __init__(self, api):
        self.api = api
        self.after = 0
        self.rooms = {}            # room -> dict
        self.bookings = {}         # booking_id -> dict
        self.assigned = {}         # booking_id -> room (our own record)
        self.prefs = {}            # booking_id -> parsed comment
        self.arrived = set()
        self.departed = set()
        self.cleaning = {}         # room -> hotel minute it should finish
        self.clean_queue = []      # rooms waiting for a cleaner
        self.repair_busy_until = None
        self.repair_queue = []
        self.repaired_rooms = set()
        self.replied = set()
        self.notices = []
        self.last_bookings = 0
        self.seen = set()
        self.cancelled = set()

    # ---------- helpers
    def now(self):
        return to_min(self.api.hotel_time) or 6 * 60

    def blocked(self):
        try:
            with open(BLOCKED_FILE) as f:
                return {int(x) for x in re.findall(r"\d{3}", f.read())}
        except FileNotFoundError:
            return set()

    def refresh_rooms(self):
        for r in items(self.api.get("/rooms"), "rooms"):
            self.rooms[int(r["room"])] = r
            if r.get("cleaner_inside") is False and int(r["room"]) in self.cleaning and r.get("clean"):
                self.cleaning.pop(int(r["room"]), None)

    def refresh_bookings(self, force=False):
        if not force and time.time() - self.last_bookings < BOOKINGS_REFRESH_S:
            return
        self.last_bookings = time.time()
        page, pages, allb = 1, 1, []
        while page <= pages:
            resp = self.api.get(f"/bookings?page={page}")
            pages = resp.get("pages", 1) if isinstance(resp, dict) else 1
            allb += items(resp, "bookings")
            page += 1
        for b in allb:
            if b["booking_id"] in self.cancelled and b.get("status") != "cancelled":
                continue
            bid = b["booking_id"]
            cur = self.bookings.setdefault(bid, {})
            cur.update({k: v for k, v in b.items() if v is not None})
            st = str(b.get("status", "")).lower()
            if b.get("room") and st not in ("cancelled", "checked_out"):
                self.assigned.setdefault(bid, int(b["room"]))
            if st in ("arrived", "checked_in", "in_house", "staying"):
                self.arrived.add(bid)

    def room_type(self, room):
        r = self.rooms.get(room, {})
        if r.get("type"):
            return str(r["type"]).lower()
        return {1: "single", 2: "single", 3: "double", 4: "double", 5: "family"}[room % 10]

    def floor(self, room):
        return int(self.rooms.get(room, {}).get("floor") or room // 100)

    def reserved_rooms(self):
        return {r for bid, r in self.assigned.items()
                if bid not in self.departed and str(self.bookings.get(bid, {}).get("status", "")).lower() != "cancelled"}

    def suitable(self, b, room):
        need = str(b.get("room_type", "single")).lower()
        p = self.prefs.get(b["booking_id"], {})
        if p.get("min_type") and TYPE_RANK.get(p["min_type"], 0) > TYPE_RANK.get(need, 1):
            need = p["min_type"]
        if TYPE_RANK.get(self.room_type(room), 0) < TYPE_RANK.get(need, 1):
            return False
        if b.get("step_free") and self.floor(room) != 1:
            return False
        if p.get("floors_only") and self.floor(room) not in p["floors_only"]:
            return False
        if self.floor(room) in (p.get("avoid_floors") or []) or room in (p.get("avoid_rooms") or []):
            return False
        return True

    def score(self, b, room):
        """Lower is better: smallest fitting room, then comment preferences, then clean now."""
        p = self.prefs.get(b["booking_id"], {})
        s = TYPE_RANK.get(self.room_type(room), 3) * 10
        if room in (p.get("prefer_rooms") or []):
            s -= 50
        if p.get("prefer_high"):
            s -= self.floor(room) * 3
        if p.get("prefer_low"):
            s += self.floor(room) * 3
        if not b.get("step_free") and self.floor(room) == 1:
            s += 2          # keep floor 1 for step-free guests
        r = self.rooms.get(room, {})
        if not r.get("clean"):
            s += 15
        return s

    def pick_room(self, b, need_clean_now):
        taken = self.reserved_rooms() | self.blocked()
        options = []
        for room, r in self.rooms.items():
            if room in taken or r.get("occupied_by"):
                continue
            if not self.suitable(b, room):
                continue
            dirty_ok = (room in self.cleaning) or (not need_clean_now)
            if not r.get("clean") and not dirty_ok:
                continue
            options.append(room)
        return min(options, key=lambda x: self.score(b, x)) if options else None

    # ---------- actions
    def assign(self, bid, room):
        res = self.api.post("/assign", {"booking_id": bid, "room": room})
        if "_error" not in res:
            self.assigned[bid] = room
            log(f"ASSIGN {bid} ({self.bookings.get(bid, {}).get('guest')}) -> {room}")
            r = self.rooms.get(room)
            if r and not r.get("clean") and room not in self.cleaning and room not in self.clean_queue:
                self.clean_queue.insert(0, room)
        return res

    def ensure_prefs(self, b):
        bid = b["booking_id"]
        if bid not in self.prefs:
            self.prefs[bid] = parse_comment(b.get("comment"), b)
            if b.get("comment"):
                log(f"COMMENT {bid}: {b['comment']!r} -> {self.prefs[bid]}")

    def do_assignments(self):
        now = self.now()
        for bid, b in list(self.bookings.items()):
            st = str(b.get("status", "")).lower()
            if bid in self.cancelled or bid in self.departed or st in ("cancelled", "checked_out", "no_show", "left"):
                continue
            arr = to_min(b.get("arrival_time"))
            if bid in self.assigned:
                room = self.assigned[bid]
                r = self.rooms.get(room, {})
                if bid not in self.arrived and arr is not None and arr - now < 45 and not r.get("clean") \
                        and room not in self.cleaning and not r.get("cleaner_inside"):
                    b.setdefault("booking_id", bid)
                    self.ensure_prefs(b)
                    new = self.pick_room(b, True)
                    if new:
                        self.assign(bid, new)
                continue
            here = bid in self.arrived
            if not here and (arr is None or arr - now > ASSIGN_AHEAD_MIN):
                continue
            b.setdefault("booking_id", bid)
            self.ensure_prefs(b)
            # arriving soon: a dirty room is OK if a cleaner can finish before they arrive
            need_clean_now = here or (arr is not None and arr - now < 60)
            room = self.pick_room(b, need_clean_now)
            if room is None and need_clean_now:
                room = self.pick_room(b, False)   # last resort: clean it immediately
            if room:
                self.assign(bid, room)
            else:
                log(f"!! no suitable room for {bid} {b}")

    def do_cleaning(self):
        now = self.now()
        for room, done in list(self.cleaning.items()):
            if now >= done + 5:
                self.cleaning.pop(room, None)
        for room, r in self.rooms.items():
            if not r.get("clean") and not r.get("occupied_by") and room not in self.cleaning \
                    and room not in self.clean_queue and not r.get("cleaner_inside"):
                self.clean_queue.append(room)
        # rooms needed by soon-arriving/arrived guests first
        needed = set(self.reserved_rooms())
        self.clean_queue.sort(key=lambda x: 0 if x in needed else 1)
        if getattr(self, "cleaner_free_at", None) and now < self.cleaner_free_at:
            return
        self.cleaner_free_at = None
        busy = len(self.cleaning)
        for room in list(self.clean_queue):
            if busy >= CLEANERS:
                break
            r = self.rooms.get(room, {})
            if r.get("clean") or r.get("occupied_by") or r.get("cleaner_inside") or room in self.blocked():
                self.clean_queue.remove(room)
                continue
            res = self.api.post("/clean", {"room": room})
            self.clean_queue.remove(room)
            busy_until = re.search(r"free until (\d{1,2}:\d{2})", str(res.get("_body", "")))
            if busy_until:
                self.clean_queue.insert(0, room)
                self.cleaner_free_at = to_min(busy_until.group(1))
                break
            if "_error" not in res:
                self.cleaning[room] = now + CLEAN_MIN
                busy += 1
                log(f"CLEAN {room}")

    def do_repairs(self):
        now = self.now()
        if self.repair_busy_until and now < self.repair_busy_until + 5:
            return
        self.repair_busy_until = None
        if self.repair_queue:
            room = self.repair_queue.pop(0)
            res = self.api.post("/repair", {"room": room})
            if "_error" not in res:
                self.repair_busy_until = now + REPAIR_MIN
                log(f"REPAIR {room}")
            else:
                self.repair_queue.insert(0, room)

    def handle_message(self, d):
        mid, bid, text = d.get("message_id"), d.get("booking_id"), d.get("text", "")
        if mid in self.replied:
            return
        info = classify_message(text)
        body = {"message_id": mid, "text": info.get("reply") or reply_text(info),
                "topics": info["topics"], "escalate": bool(info["escalate"])}
        res = self.api.post("/reply", body)
        self.replied.add(mid)
        log(f"MSG {bid}: {text!r}\n     -> {body['topics']} escalate={body['escalate']}")
        if info.get("needs_repair") and "room_problem" in info["topics"]:
            room = self.assigned.get(bid) or (self.bookings.get(bid, {}).get("room"))
            if room:
                room = int(room)
                if room not in self.repair_queue:
                    (self.repair_queue.insert(0, room) if info.get("urgent") else self.repair_queue.append(room))

    def handle_notice(self, text):
        self.notices.append(text)
        self.act_on_notice(text)
        bar = "=" * 70
        log(f"\n{bar}\nNOTICE: {text}\n{bar}")
        with open("notices.log", "a") as f:
            f.write(f"{self.api.hotel_time}  {text}\n")
        advice = llm_json(
            f"You run a small hotel (rooms 101-405). A notice arrived: {text!r}. "
            "JSON keys: block_rooms (list of room numbers that must not get new guests), "
            "summary (one line on what a human operator should do).")
        if isinstance(advice, dict):
            blk = [int(x) for x in advice.get("block_rooms") or [] if str(x).isdigit()]
            if blk:
                with open(BLOCKED_FILE, "a") as f:
                    f.write(" ".join(map(str, blk)) + "\n")
                log(f"NOTICE: blocked rooms {blk} for new assignments (edit {BLOCKED_FILE} to change)")
            log(f"NOTICE advice: {advice.get('summary')}")
        log("Use manual.py to move guests / clean / repair by hand if the notice needs it.")

    def act_on_notice(self, text):
        """Rooms named in a closure-type notice are blocked for the day and emptied at once.
        'Above and below it, on every floor' expands to the whole column (e.g. 301 -> 101..401)."""
        t = text.lower()
        rooms = sorted({int(x) for x in re.findall(r"\b[1-4]0[1-5]\b", text)})
        if not rooms or not re.search(r"empty|out of (service|order)|closed?|vacat|evacuat|unavailable|not safe|unsafe|must be moved|move|inspect|leak|water|flood", t):
            log("NOTICE needs a human: use manual.py")
            return
        if re.search(r"above and below|every floor|whole column|same position", t):
            rooms = sorted({f * 100 + r % 100 for r in rooms for f in (1, 2, 3, 4)})
        with open(BLOCKED_FILE, "a") as f:
            f.write(" ".join(map(str, rooms)) + "\n")
        log(f"NOTICE: blocking {rooms} and moving guests out")
        self.refresh_rooms()
        self.refresh_bookings(force=True)
        for bid, room in list(self.assigned.items()):
            if room not in rooms or bid in self.departed or bid in self.cancelled:
                continue
            b = self.bookings.get(bid, {"booking_id": bid})
            b.setdefault("booking_id", bid)
            self.ensure_prefs(b)
            del self.assigned[bid]
            new = self.pick_room(b, True) or self.pick_room(b, False)
            if new:
                self.assign(bid, new)
            else:
                self.assigned[bid] = room
                log(f"NOTICE: no room to move {bid} into; handle by hand")

    # ---------- events
    def poll_events(self):
        while True:
            resp = self.api.get(f"/events?after={self.after}")
            evs = items(resp, "events")
            for e in evs:
                self.on_event(e)
            nxt = resp.get("next") if isinstance(resp, dict) else None
            if nxt is not None:
                self.after = nxt
            elif evs:
                self.after = evs[-1].get("seq", self.after)
            if len(evs) < 50:
                break

    def on_event(self, e):
        if e.get("event_id") in self.seen:   # the old system re-sends events
            return
        self.seen.add(e.get("event_id"))
        t, d = e.get("type"), e.get("data") or {}
        bid = d.get("booking_id")
        if t == "booking.created":
            b = d.get("booking", d)
            bid = b.get("booking_id", bid)
            self.bookings.setdefault(bid, {}).update(b)
            self.prefs.pop(bid, None)
            log(f"NEW booking {bid}: {b}")
        elif t == "booking.changed":
            ch = d.get("changes") or d.get("changed") or {k: v for k, v in d.items() if k != "booking_id"}
            if isinstance(ch, dict):
                self.bookings.setdefault(bid, {}).update(ch)
            log(f"CHANGED {bid}: {ch}")
            self.prefs.pop(bid, None)
            # re-check the room still suits the new booking (only if not yet arrived)
            if bid in self.assigned and bid not in self.arrived:
                b = self.bookings[bid]; b.setdefault("booking_id", bid)
                self.ensure_prefs(b)
                if not self.suitable(b, self.assigned[bid]):
                    old = self.assigned.pop(bid)
                    log(f"room {old} no longer suits {bid}; will reassign")
            self.refresh_bookings(force=True)
        elif t == "booking.cancelled":
            self.cancelled.add(bid)
            self.bookings.setdefault(bid, {})["status"] = "cancelled"
            self.assigned.pop(bid, None)
            log(f"CANCELLED {bid}")
        elif t == "guest.arrived":
            self.arrived.add(bid)
            log(f"ARRIVED {bid}")
            if bid not in self.bookings:
                self.refresh_bookings(force=True)
        elif t == "guest.checked_out":
            self.departed.add(bid)
            room = d.get("room") or self.assigned.get(bid)
            self.assigned.pop(bid, None)
            log(f"CHECKOUT {bid} from {room}")
            if room:
                room = int(room)
                self.rooms.setdefault(room, {})["clean"] = False
                self.rooms[room]["occupied_by"] = None
                if room not in self.clean_queue:
                    self.clean_queue.append(room)
        elif t == "message.received":
            self.handle_message(d)
        elif t == "cleaning.finished":
            room = int(d.get("room"))
            self.cleaning.pop(room, None)
            self.rooms.setdefault(room, {})["clean"] = True
            log(f"CLEANED {room}")
        elif t == "repair.finished":
            self.repair_busy_until = None
            log(f"REPAIRED {d.get('room')}")
        elif t == "notice":
            self.handle_notice(d.get("text", json.dumps(d)))

    # ---------- main loop
    def run(self):
        log("Starting. LLM:", "on" if LLM_KEY else "off (keyword rules)")
        self.refresh_rooms()
        self.refresh_bookings(force=True)
        while True:
            st = self.api.get("/status")
            if isinstance(st, dict) and (st.get("finished") or str(st.get("status", "")).lower() in ("finished", "ended", "over")):
                log("Day finished.", st)
                break
            if isinstance(st, dict) and st.get("_error") in (401, 403):
                log("Key rejected or no day running. Start a day on the page."); time.sleep(5); continue
            self.poll_events()
            self.refresh_rooms()
            self.refresh_bookings()
            self.do_assignments()
            self.do_cleaning()
            self.do_repairs()
            time.sleep(1)


if __name__ == "__main__":
    if not KEY:
        sys.exit("Set HOTEL_KEY to your key from the challenge page.")
    Hotel(Api(KEY)).run()
