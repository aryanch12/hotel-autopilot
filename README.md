# Hotel autopilot

A small program that runs a 20-room hotel for a day through the hotel API: it gives arriving guests suitable rooms, keeps rooms clean, answers guest messages and sends repairs, without anyone at the desk.

## What it does
- **Rooms:** about 90 minutes before a guest arrives, it picks the smallest free room that suits them. It checks room type, `step_free` (floor 1 only), and the booking comment (for example quiet, high floor, no stairs, or extra space for the kids). If the only fitting room is dirty, it sends a cleaner there first.
- **Cleaning:** it keeps a queue for 2 cleaners. Rooms that an arriving guest needs go first. It never cleans an occupied room.
- **Messages:** it tags every topic in a message, replies within seconds, and escalates only refund requests or safety issues. It never promises money back. If something is broken it books the single repair person, and safety cases go to the front of the queue.
- **Notice:** it prints the notice loudly and logs it to `notices.log`. If an AI key is set, it also suggests which rooms to block. A person can step in while the program runs, using `blocked_rooms.txt` or `manual.py`.
- **Old system:** it sends at most 4 requests a second and retries with backoff on 429 and 5xx errors.

## Tech stack
Python 3 with the standard library only, so there is nothing to install. Claude (Anthropic API) is optional: it reads free-text comments, messages and the notice. If no key is set, keyword rules do the same job, so the program still runs offline.

## Run
```bash
export HOTEL_KEY=...            # from the challenge page – never commit it
export ANTHROPIC_API_KEY=...    # optional
python3 hotel_bot.py
```
During the day: `python3 manual.py assign <booking_id> <room>`, `manual.py block 203`, etc.

## Business problem
Small hotels run with very few staff. This program handles routine desk work: room allocation, housekeeping dispatch and first replies to guests. Staff only need to handle the exceptions, such as refunds, safety incidents and unusual notices.

## Results
Final run: **78 / 100**. Rooms 26.7/30, guest comments 15/15, cleaning 10/10, messages and repairs 16.4/20, notice 10/25.

The mid-day notice (a water leak closing a whole column of rooms) arrived during a restart and was handled by hand after the deadline. The bot now handles closure notices automatically: it blocks the named rooms (and the full column for "above and below" notices) and moves guests out straight away.
