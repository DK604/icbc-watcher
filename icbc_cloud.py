#!/usr/bin/env python3
"""
ICBC road test watcher - cloud version (runs on GitHub Actions, no Mac needed).

One run = one check of every Surrey + Richmond location for the target dates.
GitHub's scheduler runs it every ~10 minutes.

Settings come from GitHub repository secrets / variables (never from code):
  ICBC_LAST_NAME, ICBC_LICENCE, ICBC_KEYWORD     (secrets, required)
  NTFY_TOPIC                                      (secret, required: phone push channel)
  EXAM_CLASS        5 or 7 (variable, default 5)
  TARGET_DATES      comma list (variable, default 2026-12-29,2026-12-30)
  AUTO_BOOK         "true" to book automatically (variable, default off)
  GMAIL_ADDRESS, GMAIL_APP_PASSWORD   (secrets, only for AUTO_BOOK: reads ICBC's
                    emailed 6-digit code; must be the email on your ICBC profile)
"""
import base64, random, urllib.parse
import datetime as dt, email, email.utils, imaplib, json, os, re, sys, time
import urllib.error, urllib.request

BASE = "https://onlinebusiness.icbc.com/deas-api/v1"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
SEARCH_POINTS = [(49.1913, -122.8490), (49.1666, -123.1336)]  # Surrey, Richmond
CITIES = {"surrey", "richmond"}

E = os.environ
LAST, LIC, KEY = E.get("ICBC_LAST_NAME", ""), E.get("ICBC_LICENCE", ""), E.get("ICBC_KEYWORD", "")
NTFY = E.get("NTFY_TOPIC", "")
EXAM = f'{(E.get("EXAM_CLASS") or "5").strip()}-R-1'
TARGETS = {d.strip() for d in (E.get("TARGET_DATES") or "2026-12-29,2026-12-30").split(",") if d.strip()}
AUTO = (E.get("AUTO_BOOK") or "").strip().lower() == "true"
GMAIL, GPASS = E.get("GMAIL_ADDRESS", ""), E.get("GMAIL_APP_PASSWORD", "")
TW_SID, TW_TOKEN = E.get("TWILIO_ACCOUNT_SID", "").strip(), E.get("TWILIO_AUTH_TOKEN", "").strip()
TW_FROM, TW_TO = E.get("TWILIO_FROM", "").strip(), E.get("ALERT_PHONE", "").strip()

token, drvr_id = None, None


def log(m):
    print(f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}Z] {m}", flush=True)


def http(method, path, body, auth=True):
    req = urllib.request.Request(BASE + path, data=json.dumps(body).encode(), method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", UA)
    if auth and token:
        req.add_header("Authorization", token)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            raw = r.read().decode() or "null"
            try:
                return r.status, r.headers, json.loads(raw)
            except json.JSONDecodeError:
                return r.status, r.headers, raw
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read().decode(errors="replace")
    except Exception as e:  # timeouts, DNS, connection resets
        return 0, None, f"network error: {e}"


SMS_CAP = 5          # hard cap on texts per run (a run lasts ~5.5 h)
sms_sent = 0


def sms(text):
    global sms_sent
    if not (TW_SID and TW_TOKEN and TW_FROM and TW_TO):
        return
    if sms_sent >= SMS_CAP:
        log("SMS cap reached for this run; push only")
        return
    sms_sent += 1
    req = urllib.request.Request(
        f"https://api.twilio.com/2010-04-01/Accounts/{TW_SID}/Messages.json",
        data=urllib.parse.urlencode({"From": TW_FROM, "To": TW_TO, "Body": text[:600]}).encode(),
        method="POST")
    req.add_header("Authorization", "Basic " + base64.b64encode(f"{TW_SID}:{TW_TOKEN}".encode()).decode())
    try:
        urllib.request.urlopen(req, timeout=20).read()
        log("SMS sent")
    except urllib.error.HTTPError as e:
        log(f"SMS failed: HTTP {e.code} {e.read().decode(errors='replace')[:200]}")
    except Exception as e:
        log(f"SMS failed: {e}")


def push(title, msg, priority="urgent", text=True, important=False):
    # Dave wants no alerts until something is booked: only booking results
    # (BOOKED / auto-book FAILED), a manual test and the Gmail check go out.
    if not important:
        log(f"Alert muted: {title}")
        return
    if text:
        sms(f"{title}\n{msg}\nBook: https://onlinebusiness.icbc.com/webdeas-ui/booking")
    if not NTFY:
        return
    req = urllib.request.Request(f"https://ntfy.sh/{NTFY}", data=msg.encode(), method="POST")
    req.add_header("Title", title)
    req.add_header("Priority", priority)
    req.add_header("Click", "https://onlinebusiness.icbc.com/webdeas-ui/booking")
    try:
        urllib.request.urlopen(req, timeout=15).read()
    except Exception as e:
        log(f"push failed: {e}")


def login():
    global token, drvr_id
    s, h, b = http("PUT", "/webLogin/webLogin",
                   {"drvrLastName": LAST, "licenceNumber": LIC, "keyword": KEY}, auth=False)
    token = h.get("Authorization") if h else None
    if s != 200 or not token:
        log(f"Login failed: HTTP {s} {str(b)[:200]}")
        return False
    drvr_id = b.get("drvrId") if isinstance(b, dict) else None
    return True


def locations():
    found = {}
    for lat, lng in SEARCH_POINTS:
        s, _, b = http("PUT", "/web/getNearestPos",
                       {"lng": lng, "lat": lat, "examType": EXAM, "startDate": dt.date.today().isoformat()})
        if s != 200 or not isinstance(b, list):
            log(f"Location lookup failed: HTTP {s} {str(b)[:200]}")
            continue
        for item in b:
            p = item.get("pos", item)
            if (p.get("city") or "").strip().lower() in CITIES:
                found[p["posId"]] = p.get("agency") or p.get("address") or str(p["posId"])
    return found


def check(pid):
    start = max(dt.date.today() + dt.timedelta(days=1), dt.date.fromisoformat(min(TARGETS)))
    s, _, b = http("POST", "/web/getAvailableAppointments", {
        "aPosID": pid, "examType": EXAM, "examDate": start.isoformat(), "ignoreReserveTime": False,
        "prfDaysOfWeek": "[0,1,2,3,4,5,6]", "prfPartsOfDay": "[0,1]",
        "lastName": LAST, "licenseNumber": LIC})
    if s != 200 or not isinstance(b, list):
        raise RuntimeError(f"location {pid}: HTTP {s} {str(b)[:150]}")
    hits = [a for a in b if a.get("appointmentDt", {}).get("date") in TARGETS]
    earliest = min((a["appointmentDt"]["date"] for a in b if "appointmentDt" in a), default=None)
    return hits, earliest


def _extract_code(msg):
    for part in msg.walk():
        if part.get_content_type() not in ("text/html", "text/plain"):
            continue
        payload = part.get_payload(decode=True)
        if not payload:
            continue
        txt = payload.decode(errors="replace")
        mm = (re.search(r"<h2[^>]*>\s*(\d{6})\s*</h2>", txt)
              or re.search(r"code[^0-9]{0,120}?(\d{6})\b", txt, re.I | re.S))
        if mm:
            return mm.group(1)
    return None


ICBC_SEARCH = '(OR FROM "icbc.com" BODY "icbc.com")'  # BODY catches hand-forwarded copies


def _arrived(m, mid):
    """When Gmail received a message (epoch seconds), fetched on its own so the
    INTERNALDATE is never lost behind the message body in the IMAP reply."""
    st, data = m.fetch(mid, "(INTERNALDATE)")
    if st != "OK" or not data or not data[0]:
        return None
    raw = data[0][0] if isinstance(data[0], tuple) else data[0]
    t = imaplib.Internaldate2tuple(raw)
    return time.mktime(t) if t else None


def _message(m, mid):
    st, data = m.fetch(mid, "(RFC822)")
    for part in data or []:
        if st == "OK" and isinstance(part, tuple):
            return email.message_from_bytes(part[1])
    return None


def read_otp(not_before):
    """Newest ICBC code that arrived in the mailbox after not_before.
    Works for auto-forwarded mail: matches on ICBC anywhere in the message,
    and judges freshness by when Gmail received it (INTERNALDATE)."""
    m = imaplib.IMAP4_SSL("imap.gmail.com")
    try:
        m.login(GMAIL, GPASS)
        for box in ('"[Gmail]/All Mail"', "INBOX", '"[Gmail]/Spam"'):
            if m.select(box, readonly=True)[0] != "OK":
                continue
            since = time.strftime("%d-%b-%Y", time.gmtime(not_before - 86400))
            st, ids = m.search(None, f'(SINCE {since} {ICBC_SEARCH})')
            if st != "OK":
                continue
            for mid in reversed(ids[0].split()[-15:]):
                arrived = _arrived(m, mid)
                if arrived is None or arrived < not_before - 60:
                    continue  # unknown or older than this booking attempt
                msg = _message(m, mid)
                code = _extract_code(msg) if msg else None
                if code:
                    return code
    finally:
        try:
            m.logout()
        except Exception:
            pass
    return None


def book(a, where):
    when = f'{a["appointmentDt"]["date"]} {a.get("startTm", "")}'
    http("PUT", "/web/lock", {"appointmentDt": {}, "dlExam": {}, "drvrDriver": {"drvrId": drvr_id}, "drscDrvSchl": {}})
    time.sleep(3)
    s, _, b = http("PUT", "/web/lock", {
        "appointmentDt": a["appointmentDt"], "dlExam": a["dlExam"], "drvrDriver": {"drvrId": drvr_id},
        "drscDrvSchl": {}, "instructorDlNum": None,
        "bookedTs": dt.datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "startTm": a["startTm"], "endTm": a["endTm"], "posId": a["posId"],
        "resourceId": a["resourceId"], "signature": a["signature"]})
    ts = b.get("bookedTs") if isinstance(b, dict) else None
    if not ts:
        log(f"Lock failed: HTTP {s} {str(b)[:200]}")
        return False
    asked = time.time()
    s, _, b = http("POST", "/web/sendOTP", {"bookedTs": ts, "drvrID": drvr_id, "method": "E"})
    if not (isinstance(b, dict) and b.get("code") == "success"):
        log(f"sendOTP failed: HTTP {s} {str(b)[:200]}")
        return False
    code = None
    for _ in range(36):  # up to 6 min (forwarding adds delay)
        time.sleep(10)
        try:
            code = read_otp(asked)
        except Exception as e:
            log(f"Gmail read failed: {e}")
        if code:
            break
    if not code:
        log("No code arrived in Gmail.")
        return False
    s, _, b = http("PUT", "/web/verifyOTP", {"bookedTs": ts, "drvrID": drvr_id, "code": code})
    if not (isinstance(b, dict) and b.get("status") == "VERIFIED"):
        log(f"verifyOTP failed: HTTP {s} {str(b)[:200]}")
        return False
    s, _, b = http("PUT", "/web/book", {"userId": f"WEBD:{drvr_id}", "appointment": {"drvrDriver": {"drvrId": drvr_id}}})
    if isinstance(b, dict) and b.get("code") == "success":
        push("ICBC road test BOOKED", f"{when} at {where}. Check your email for ICBC's confirmation.", important=True)
        log(f"BOOKED {when} at {where}")
        return True
    log(f"book failed: HTTP {s} {str(b)[:300]}")
    return False


LOOP_MINUTES = int(E.get("LOOP_MINUTES") or "0")   # 0 = single check
INTERVAL = int(E.get("CHECK_INTERVAL_SEC") or "120")
LOGIN_RETRY_SEC = 15 * 60


def one_round(locs, alerted, send_summary):
    found, summary = [], []
    for pid, name in locs.items():
        hits, earliest = check(pid)
        log(f"{name} [{pid}]: {len(hits)} on target dates (earliest open {earliest})")
        summary.append(f"{name.split(' (')[0]}: earliest {earliest}")
        found += [(a, name) for a in hits]
        time.sleep(1.5)
    if send_summary:
        push("ICBC watcher is working", "\n".join(summary), "urgent", important=True)
    new = [(a, n) for a, n in found
           if (a.get("posId"), a["appointmentDt"]["date"], a.get("startTm")) not in alerted]
    if not new:
        return False
    for a, n in new:
        alerted.add((a.get("posId"), a["appointmentDt"]["date"], a.get("startTm")))
    new.sort(key=lambda x: (x[0]["appointmentDt"]["date"], x[0].get("startTm", "")))
    lines = "\n".join(f'{a["appointmentDt"]["date"]} {a.get("startTm","")} - {n}' for a, n in new[:8])
    if AUTO and GMAIL and GPASS:
        push("ICBC road test opening!", lines + "\nAuto-booking now. Wait for a BOOKED or FAILED text before booking it yourself.")
        for a, n in new[:3]:
            if book(a, n):
                return True
        push("ICBC auto-book FAILED", "Book it manually now:\n" + lines, important=True)
    else:
        push("ICBC road test opening!", lines + "\nTap to open ICBC booking.", important=True)
    return False


def gmail_check():
    """Read-only test: sign in to the alerts Gmail and look for forwarded ICBC mail.
    Touches nothing at ICBC. Never prints a code."""
    if not (GMAIL and GPASS):
        push("Gmail check FAILED", "GMAIL_ADDRESS or GMAIL_APP_PASSWORD secret is missing.", "high", important=True)
        sys.exit(1)
    try:
        m = imaplib.IMAP4_SSL("imap.gmail.com")
        m.login(GMAIL, GPASS)
    except Exception as e:
        log(f"Gmail sign-in failed: {e}")
        push("Gmail check FAILED", "Couldn't sign in to the alerts Gmail. Check the app password "
             "in GMAIL_APP_PASSWORD (16 letters, no spaces) and that IMAP is on.", "high", important=True)
        sys.exit(1)
    log("Gmail sign-in OK")
    found, newest, has_code = 0, None, False
    try:
        if m.select('"[Gmail]/All Mail"', readonly=True)[0] == "OK":
            since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - 30 * 86400))
            st, ids = m.search(None, f'(SINCE {since} {ICBC_SEARCH})')
            mids = ids[0].split() if st == "OK" else []
            found = len(mids)
            for mid in reversed(mids[-5:]):
                arrived = _arrived(m, mid)
                if arrived and newest is None:
                    newest = time.strftime("%b %d %H:%M UTC", time.gmtime(arrived))
                msg = _message(m, mid)
                if msg and _extract_code(msg):
                    has_code = True
                    break
    finally:
        try:
            m.logout()
        except Exception:
            pass
    log(f"ICBC emails in last 30 days: {found}; newest arrived {newest}; code readable: {has_code}")
    if found:
        detail = f"{found} ICBC email(s) found, newest {newest}. " + (
            "A 6-digit code in it is readable." if has_code else "No 6-digit code in the newest ones.")
    else:
        detail = "No ICBC emails there yet, which is expected until ICBC sends one."
    push("Gmail check passed", "The watcher can sign in to the alerts Gmail. " + detail, "default", important=True)


def main():
    if not (LAST and LIC and KEY):
        sys.exit("Missing ICBC_LAST_NAME / ICBC_LICENCE / ICBC_KEYWORD secrets.")
    from zoneinfo import ZoneInfo as _Z
    if dt.datetime.now(_Z("America/Vancouver")).date().isoformat() >= max(TARGETS):
        log("Target dates have passed; nothing to do.")
        open("STOP", "w").write("dates passed")
        return
    # Never switch off over failed logins: ICBC sometimes refuses one (HTTP 403).
    # Retry every 2 min, then every 15 min after 3 failures, and text once per run.
    run_end = time.time() + LOOP_MINUTES * 60
    login_fails, login_alerted = 0, False
    while not login():
        login_fails += 1
        if login_fails >= 3 and not login_alerted:
            login_alerted = True
            push("ICBC watcher: login failing",
                 "3 ICBC logins in a row failed. Still watching: retrying every 15 minutes. "
                 "If this keeps up, check the ICBC secrets.", "high")
        wait = 120 if login_fails < 3 else LOGIN_RETRY_SEC
        if time.time() + wait > run_end:
            log("Login still failing at end of run; the next run will keep trying.")
            return
        time.sleep(wait)
    if login_alerted:
        push("ICBC watcher: login working again", "Checks have resumed.", "default", text=False)
    logged_in_at = time.time()
    locs = locations()
    if not locs:
        sys.exit("No Surrey/Richmond locations found.")
    alerted = set()
    fails, fail_alerted, heartbeat_day = 0, False, None
    from zoneinfo import ZoneInfo
    send_summary = (E.get("TEST_ALERT") or "").lower() == "true"
    end = run_end
    while True:
        if time.time() - logged_in_at > 25 * 60:
            if login():
                logged_in_at = time.time()
        try:
            if one_round(locs, alerted, send_summary):
                open("STOP", "w").write("booked")
                return
            if fail_alerted:
                push("ICBC watcher recovered", "Checks are working again.", "default", text=False)
            fails, fail_alerted = 0, False
        except Exception as e:
            fails += 1
            log(f"Round failed ({fails} in a row): {e}")
            if fails >= 5 and not fail_alerted:
                fail_alerted = True
                push("ICBC watcher is failing", f"5 checks in a row failed. Last error: {str(e)[:150]}", "high")
            try:
                if login():
                    logged_in_at = time.time()
            except Exception as e2:
                log(f"Re-login failed: {e2}")
        now = dt.datetime.now(ZoneInfo("America/Vancouver"))
        if now.hour == 9 and now.minute < 5 and heartbeat_day != now.date():
            heartbeat_day = now.date()
            push("ICBC watcher: still watching", "Daily check-in. No Dec 29/30 slot yet.", "low", text=False)
        send_summary = False
        if time.time() + INTERVAL > end:
            return
        time.sleep(INTERVAL + random.uniform(0, 20))


if __name__ == "__main__":
    gmail_check() if (E.get("MODE") or "") == "gmail_check" else main()
