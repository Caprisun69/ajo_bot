# Group Savings Bot (Telegram, Python)

A Telegram bot that helps savings groups (ajo, esusu, adashi) keep clear records.
This is the **foundation + Sprints 1 to 6** of the final-year project.

## What works now

| Requirement | Feature | Sprint |
|---|---|---|
| FR1 | Users are registered automatically when they message the bot | 1 |
| FR2 | `/newgroup` guides the admin through name, amount, frequency, size, start date | 1 |
| FR3 | Members join through an invite link; the admin approves or rejects with buttons | 1 |
| FR4 | Admin can remove members before the group starts | 1 |
| FR5 | Payout order: random draw or chosen by the admin, visible to all members | 2 |
| FR6 | `/pay`: a member sends a screenshot of their payment receipt; the admin reviews it and confirms or rejects (with a reason) | 3, 6 |
| FR7 | Admin records a payment for a member (for example cash handed over) | 3 |
| FR10 | Admin records each payout, optionally with a receipt screenshot; the collector checks it and confirms receipt | 4, 6 |
| FR8 | Automatic reminders before the due date, on it, and when a payment is overdue | 5 |
| FR9 | Overdue members are flagged; the admin sees a defaulter list (now and past rounds) | 5 |
| FR11 | Round status for everyone; each member's own statement (paid, owed, collected, history) | 3, 6 |
| FR12 | Reports for the admin: summary in chat, CSV (spreadsheet) and PDF | 6 |
| FR13 | Admin starts the group (rounds with due dates); confirmed payouts close a round and open the next; the group completes after the last round; the next cycle can be started with the same members | 2, 4, 6 |
| FR14 | Admin can undo a payment confirmed by mistake, with a recorded reason | 6 |
| FR15 | Every change is written to an audit log with time and actor | 1-6 |
| FR19 | `/help`, button menus, `/mygroups` with tappable group details | 1-6 |
| NFR3 | Admin-only actions are checked in the service layer; non-members see nothing | 1-6 |

Not built yet: late payments after a round has closed (see the end of the Sprint 6 section), deployment and backups.

### How Sprint 2 works for the admin

1. Open `/mygroups`, tap your group, and approve members until everyone has joined.
2. Tap **Draw order** (random) or **Set order** (you pick who collects first, second, ...).
   Members are told the result. Redraws are allowed while the group is forming, but each
   one is recorded in the audit log and announced to the members.
3. Tap **Start group** and check the summary (members, payout per round, dates), then **Start now**.
4. After starting, the member list and order are locked. Everyone can open **Schedule** to
   see who collects in each round and when.

If a member is approved or removed after the order was made, the order is cleared and must
be made again, because it would no longer match the group.

Rounds are due daily, weekly or monthly, counted from the first date (31 January + monthly
gives 28 February, then 31 March). If the planned start date has already passed when you
start, the first round is due that day.

### How payments work (Sprints 3 and 6)

1. After the group starts, a member pays the admin outside the bot (bank transfer, mobile money or cash)
   and then sends `/pay` (or taps **I have paid** in the group). The bot shows the round and the amount.
2. The member taps **Send receipt** and sends a **screenshot of the transfer receipt** (a photo, an image
   file or a PDF). Without a receipt, nothing is sent to the admin.
3. The receipt arrives in the admin's chat with **Confirm** and **Reject** buttons. The admin should check
   the amount, date and account on the receipt against their own bank alert. Waiting payments also show in the
   group view as **Review ...** buttons, so nothing is lost if a message is missed.
4. If the **same image** was already sent for another round or by another member, the admin is warned
   under the receipt (this catches reused screenshots, but it cannot catch a faked one, so checking the
   bank alert still matters).
5. To reject, the admin picks a reason (wrong amount, unclear image, not found in my account, receipt already
   used). The member sees the reason and can send a new receipt. A member can only have one waiting or
   confirmed payment per round (the database enforces this, not just the bot).
6. If someone pays in cash, the admin taps **Record a payment**. Round status shows how each payment was
   made: a receipt (🧾) or recorded by the admin.
7. The admin's own payment is confirmed straight away, because there is nobody else to check it.
8. The bot keeps the receipt's Telegram file reference, not a copy of the image, and only the admin can open it.

Everyone in the group pays every round, including the member who collects that round.

### How Sprint 4 works (payouts and moving on)

1. When the round's payments are in, the admin taps **Record payout**. The bot shows the collector and
   the amount, and asks for confirmation. The admin should only confirm after really handing the money over.
2. The amount is what was **actually confirmed**. If someone has not paid, the pool is smaller and the bot says
   by how much. The admin must first confirm or reject any payment that is still waiting, so nothing is left hanging.
3. The collector gets **I received it / I did not**. Only when they confirm does the round close and the next one
   open. Everyone is told who collects next and when.
4. If the collector says **no**, the admin is warned. The admin can check with them and either **Void** the record
   (and record it again) or **Mark as received** if the collector confirms in person. Marking on someone's
   behalf asks for confirmation first, and is written to the audit log as an admin action.
5. If the admin is the collector, their own receipt is confirmed straight away.
6. After the last round the group becomes **Completed**. The schedule then shows what each round paid out.
   A completed group is read-only.

A member who did not pay before their round closed is listed as a defaulter (Sprint 5).

**Payout receipts.** When the admin taps **Record payout**, there are two choices:
- **Attach receipt and record**: the admin sends a screenshot (photo, image file or PDF) of the transfer to the
  collector. Nothing is recorded until the receipt arrives. The collector gets it with **Yes, I received it** and
  **No** buttons, so they can check their own account before confirming.
- **Record without a receipt**: for cash, or when there is no receipt. The collector is told that none was attached.
If the admin is the collector, no receipt is needed. If the same image was already used for another round's
payout, the collector is warned. Only the admin and the collector can open the receipt again (**Payout receipt**
button), because a bank receipt can show account details the rest of the group should not see.

### How Sprint 5 works (reminders and defaulters)

**Automatic reminders.** While the bot is running it checks every 15 minutes. Anyone who has not paid the
open round (not even a waiting payment) is reminded:

| When | Message |
|---|---|
| The day before the due date | "Your payment is due tomorrow" |
| On the due date | "Today is the due date" |
| 1 day after, or later if the bot was off | "Your payment was due ... (n days ago)" |
| 3 days after, or later | A second overdue warning |

Each message has a **How to pay** button and an **I have paid** button. Reminders are sent only between **08:00 and 20:00** local time,
never at night. Each reminder is sent **once**: the bot records what it sent, so a restart never repeats
a message. If the bot was switched off on the day, "before" and "due" reminders are skipped, but the overdue
ones still go out. **The bot must be running for reminders to be sent.**

**For the admin.** One day after the due date, and again three days after, the admin gets a message listing
who is still overdue. Inside the group the admin also sees:
- **Overdue: n** in the group details and **overdue** marks in Round status. Overdue marks are visible only to
  the admin and the member concerned, so nobody is shamed in front of the group.
- **Defaulters**: who is overdue now and for how many days, and who missed a round that has already closed.
- **Remind members who have not paid**: sends a nudge right away. Each member can be nudged once a day.

**Time zone.** Due dates and the 08:00 to 20:00 window use local time, set by `TZ_OFFSET_HOURS` in `.env`
(Nigeria is `1`, because it has no daylight saving).

**How to pay.** The bot never moves money, so the **How to pay** button shows the details the admin has
added for the group (for example bank, account number and account name). The admin adds or changes them with
**Add payment details** in the group view (up to 300 characters; send `clear` to remove them). Members see
them only after they have joined the group, together with the amount and due date, and the account text is
never written to the audit log. The button also appears in the group view for anyone who still owes the round.
If no details are set, the member is told to ask the admin.

`/pay` now says why it cannot help: the group has not started, your join request is still waiting, or the
group has finished.

### How Sprint 6 works (statements, reports, corrections, next cycle)

**My statement.** Every member sees **My statement** in the group: what they have paid, what is due now, what
is still to come, what they have collected, and every round with its status. Nobody else can see it.

**Reports (admin).** **Reports** in the group view offers:
- **Summary in chat**: collected, paid out, money still held, and each round at a glance.
- **CSV**: one row per member per round, ready for Excel or Google Sheets (names with accents and commas are safe).
- **PDF**: rounds, members and a full payments table, with page numbers. It needs no extra software.
The PDF uses the standard fonts, so the naira sign is written as NGN and accented letters are simplified.

**Corrections (admin).** If a payment was confirmed by mistake, **Correct a payment** lets the admin undo it.
A reason of 3 to 200 characters is required, the member is told the reason, and the correction is recorded in
the audit log. It works only while the round is open and no payout has been recorded for it.

**Next cycle (admin).** When a group completes, **Start the next cycle** creates a new group with the same
amount, rhythm, payment details and members. The admin gives the new start date, then draws or sets the order and
starts it as usual, and can still remove anyone who does not want to continue. Everyone is told. Each completed
group can have one next cycle, and the name becomes "Group (cycle 2)".

**Not built yet: late payments after a round has closed.** Today a member who missed a round is listed as a
defaulter, but cannot pay that round later through the bot. Doing it properly means deciding who receives the
late money, so it needs a decision before it is built.

### Upgrading from an older sprint

Copy the new project files over your old ones. **Do not** replace your `.env` or `data/ajo.db`
(the zip does not contain them). The database upgrades itself the first time you run
`python main.py` (nothing is lost).

## Set up

1. Install Python 3.10 or newer.
2. Open Telegram, message **@BotFather**, send `/newbot`, and copy the token it gives you.
3. In this folder:

```bash
python -m venv venv
venv\Scripts\activate          # Windows   (Mac/Linux: source venv/bin/activate)
pip install -r requirements.txt
copy .env.example .env         # Mac/Linux: cp .env.example .env
```

4. Open `.env` and paste your token after `BOT_TOKEN=`.
5. Run the bot:

```bash
python main.py
```

6. In Telegram, open your bot and send `/start`, then `/newgroup`.
   To test joining, open the invite link from a **second Telegram account**.

## Run the tests

```bash
python -m unittest discover -s tests -t . -v
```

(`pip install pytest` and running `pytest` also works.) The tests use a temporary
database and fake Telegram objects, so they need no token or internet.

## How the code is organised

```
main.py                 starts the bot
bot/
  config.py             reads BOT_TOKEN and DB_PATH from .env
  db.py                 SQLite connection + numbered schema migrations
  utils.py              money in kobo (never floats), local time, dates, timestamps
  pdf.py                a tiny PDF writer for the reports (no extra packages)
  errors.py             ServiceError = a message safe to show the user
  services/             business rules, no Telegram code (easy to test)
    users.py  groups.py  rotation.py  contributions.py  payouts.py  reminders.py
    statements.py  reports.py  audit.py
  handlers/             thin Telegram layer: read the update, call a service, reply
    start.py  groups.py  rotation.py  contributions.py  payouts.py  reminders.py  common.py
    receipts.py  statements.py  reports.py  corrections.py  cycles.py  payment_details.py
  app.py                registers all handlers
tests/                  service tests + handler tests
```

**Rule of thumb:** rules go in `services/`, conversation and buttons go in `handlers/`.

## Adding to the database later

Never edit an old migration. Append a new script to `MIGRATIONS` in `bot/db.py`.
SQLite's `user_version` makes sure each script runs once.

## If the bot says "Sorry, something went wrong"

The real reason is printed in the terminal where `python main.py` is running. To see it in the chat as well,
add this line to `.env`, restart the bot, and repeat what failed:

```
DEBUG_ERRORS=1
```

The reply then ends with a line like `[debug] OperationalError: no such column: ...`, which tells you what to fix.
Turn it off (delete the line) before real users use the bot, because it shows technical details.
Common causes: two copies of the bot running at once, or old and new project files mixed after an upgrade
(delete the old `bot`, `tests` and `main.py`, keep `.env` and `data/`, then unzip the new version).

## Keep safe

- Never share or commit your bot token (`.env` is in `.gitignore`).
- Back up `data/ajo.db` regularly once real groups use the bot.

## Roadmap

1. ~~Foundation and Sprint 1: groups, joining, members~~
2. ~~Sprint 2: payout order, starting the group, rounds~~
3. ~~Sprint 3: payments with admin confirmation, round status~~
4. ~~Sprint 4: payouts, closing the round, moving to the next one, finishing the group~~
5. ~~Sprint 5: reminders, overdue flags, defaulter list, how to pay~~
6. ~~Sprint 6: receipt screenshots, statements, reports (chat, CSV, PDF), corrections, next cycle~~
7. **Next:** late payments after a round closes, then deploy and back up

## Sprint 7 improvements

- Group creation now asks for optional member-facing payment instructions (bank name, account name and account number). Approved members receive those details privately; admins can edit them later from the group screen, and active members are notified when they change.
- The start-date prompt now explains the accepted date formats and shows the chosen date in a human-readable confirmation summary.
- Active members can use **My payout account** in a group to submit/update their bank name, account name and account number. The details are stored per group and sent privately to that group's administrator. The bot rechecks active membership when saving.
- Payout receipt screenshots/files were already supported: when an admin records a payout with a receipt, the intended recipient receives the receipt and can confirm or dispute receipt of the money.
- Database migration 9 adds the member payout account table without modifying existing data. Back up your SQLite database before deploying an update.

Privacy note: bank account details are sensitive. Keep access to the bot and its SQLite database restricted, and do not share payout details in group chats.
