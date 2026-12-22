#!/usr/bin/env python3
"""Keep data/uber.json (the "on the ground" board on the places page) current from
Uber trip receipt emails.

Runs on pi3 from cron. It reads new Uber receipts over IMAP, adds each ride to the
totals and to the recent-rides list, and pushes data/uber.json when it changed.

Only coarse data is published: month, city, neighbourhood, miles, minutes. Street
addresses, house numbers and plus codes are dropped by `area()`. Credentials and the
list of receipts already counted live in ~/.uber-feed/ on the Pi, never in the repo.

RegCheck: ~/.uber-feed/regcheck.json contains {"username": "..."}.
Only newly counted Indian Uber rides qualify. Keep regcheck.sqlite on the Pi:
it records the three lifetime attempts, including timeouts. No dry-run lookups.

Alternative Indian vehicle provider: put the rc-check checkout on PYTHONPATH and add
"rc_url" (HTTPS) and "rc_key" to the private config for an authorized provider.
Only this alternative supports --backfill-cars, which can incur lookup charges.

    python3 scripts/uber_feed.py --dry-run   # print what would be added, change nothing
    python3 scripts/uber_feed.py             # update data/uber.json, commit and push
    python3 scripts/uber_feed.py --test      # parser self-checks
"""
import email
import email.utils
import html
import imaplib
import json
import pathlib
import re
import sqlite3
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import subprocess
import sys
from datetime import datetime, timedelta, timezone

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "uber.json"
HOME = pathlib.Path.home() / ".uber-feed"
CONFIG = HOME / "config.json"   # {"user": "...@gmail.com", "app_password": "..."}, chmod 600
SEEN = HOME / "seen.json"       # Message-IDs already counted
RECENT_KEPT = 5
KM_PER_MI = 1.609344
COUNTRY = {"us": "united states", "usa": "united states", "u.s.": "united states", "ca": "canada",
           "es": "spain", "fr": "france", "in": "india", "uk": "united kingdom", "gb": "united kingdom"}
# shortcut: fixed exchange rates (Dec 2026); refresh them if a currency moves a lot
USD_PER = {"$": 1, "US$": 1, "₹": 0.0112, "€": 1.16, "CA$": 0.72, "C$": 0.72, "£": 1.33}
STREETISH = re.compile(r"\d|\+|\b(st|street|rd|road|ave|avenue|blvd|dr|drive|ln|lane|way|hwy|highway|pkwy|marg|path|shop|no\.?)\b", re.I)


def area(address):
    """'..., RTO Colony, Uttara Nagar, Nashik, Maharashtra 422011, India' -> ('uttara nagar', 'nashik', 'india').

    The neighbourhood is the part just before the city; if that part looks like a
    street or building it falls back to the city, so no street address is published.
    """
    parts = [p.strip() for p in address.split(",") if p.strip()]
    if len(parts) < 3:
        return None
    country = COUNTRY.get(parts[-1].lower(), parts[-1].lower())
    # state/postcode is the part before the country ("Maharashtra 422011", "TX 78701")
    city = parts[-3]
    near = parts[-4] if len(parts) >= 4 else city
    if "airport" in address.lower():
        hood = next(p for p in parts if "airport" in p.lower())
    elif STREETISH.search(near):
        hood = city
    else:
        hood = near
    return hood.lower(), city.lower(), country


def text_of(msg):
    """Plain text of an email, from its text part or its HTML with tags stripped."""
    plain = htmlbody = ""
    for part in msg.walk():
        kind = part.get_content_type()
        if kind not in ("text/plain", "text/html"):
            continue
        body = part.get_payload(decode=True).decode(part.get_content_charset() or "utf-8", "replace")
        if kind == "text/plain":
            plain += body
        else:
            htmlbody += body
    if htmlbody:
        htmlbody = re.sub(r"(?is)<(script|style).*?</\1>", " ", htmlbody)
        htmlbody = re.sub(r"(?i)<br\s*/?>|</(p|div|td|tr|li|h\d)>", "\n", htmlbody)
        htmlbody = html.unescape(re.sub(r"<[^>]+>", " ", htmlbody))
    text = htmlbody or plain
    return "\n".join(l for l in (re.sub(r"[ \t ]+", " ", l).strip() for l in text.splitlines()) if l)


def parse_receipt(text, when):
    """One ride from a receipt's text, or None when it isn't a completed-trip receipt.

    Under "Trip details" a receipt gives the distance and duration ("4.89 kilometers,
    11 minutes"), then each stop as a time line followed by its address; the stop list
    is printed twice, so it is cut where the pickup repeats.
    """
    head = re.match(r"([A-Z][a-z]{2} \d{1,2}, \d{4})", text)  # receipt's own (local) date, e.g. "Dec 7, 2026"
    if head:
        when = datetime.strptime(head.group(1), "%b %d, %Y")
    text = text[text.find("Trip details"):] if "Trip details" in text else text
    # "4.89 kilometers, 11 minutes"; long trips add hours: "212.4 kilometers, 3 hours 12 minutes"
    m = re.search(r"([\d.]+)\s*(miles?|mi|kilometers?|km)\s*[,|]\s*(?:(\d+)\s*h(?:ours?|rs?)?\b\s*)?(?:(\d+)\s*min)?", text, re.I)
    if not m or not (m.group(3) or m.group(4)):
        return None
    mins = int(m.group(3) or 0) * 60 + int(m.group(4) or 0)
    product = text.splitlines()[1] if text.startswith("Trip details") and "\n" in text else ""
    if re.search(r"(?i)scooter|bike|moped", product):  # Lime etc. booked in the Uber app
        return {"scooter": True, "minutes": mins, "at": when.date().isoformat()}
    if float(m.group(1)) < 0.2:
        return None  # zero-distance receipts are cancellation fees, not rides
    dist = float(m.group(1)) / (KM_PER_MI if m.group(2).lower().startswith("k") else 1)
    lines = text.splitlines()
    stops = [lines[i + 1] for i, l in enumerate(lines[:-1])
             if re.fullmatch(r"\d{1,2}:\d{2}\s*(AM|PM)?", l, re.I) and "," in lines[i + 1]]
    if stops[:1] and stops[0] in stops[1:]:
        stops = stops[:stops.index(stops[0], 1)]
    if len(stops) < 2:
        return None
    a, b = area(stops[0]), area(stops[-1])
    if not a and not b:
        return None
    a, b = a or (b[1], b[1], b[2]), b or (a[1], a[1], a[2])  # a bare place name ("Terminal 2") -> the other end's city
    return {"month": when.strftime("%b %Y").lower(), "from": a[0], "to": b[0], "city": a[1],
            "country": a[2], "miles": round(dist, 1), "minutes": mins, "vehicle": product.lower(),
            "airport": "airport" in (stops[0] + stops[-1]).lower(), "at": when.date().isoformat()}  # date only: no ride times in the public file


def receipt_total(text):
    """(currency symbol, amount text) of what a receipt charged, else None.

    Uber and Lime print "Total" then the amount; Lyft scooters "Scooter ride total: $3.19";
    Lyft car rides the amount under the payment method, i.e. after credits.
    """
    m = (re.search(r"\nTotal\n([^\d\s]*)([\d,]+(?:\.\d+)?)\n", text)
         or re.search(r"ride total: (\$)([\d.]+)", text)
         or re.search(r"\n(?:Apple Pay|Google Pay|Visa|Master[Cc]ard|American Express|Discover|PayPal|Venmo|Lyft Cash)[^\n]*\n(\$)([\d.]+)", text))
    return (m.group(1) or "$", m.group(2)) if m else None


def price_usd(text):
    """What a receipt charged, in US dollars (0 if no total is found)."""
    total = receipt_total(text)
    if not total:
        return 0.0
    rate = USD_PER.get(total[0])
    if rate is None:
        print(f"unknown currency {total[0]!r}; price left out", file=sys.stderr)
        return 0.0
    return round(float(total[1].replace(",", "")) * rate, 2)


def price_local(text):
    """'₹85.58' for a receipt paid in another currency, None for US dollars or no total."""
    total = receipt_total(text)
    return None if not total or total[0] in ("$", "US$") else total[0] + total[1]


def parse_lime(text):
    """Minutes of a Lime scooter ride from its receipt ("Riding - $0.54/min (8 min)"), else None.
    Lime receipts carry no distance or location, so scooters are only counted."""
    if "riding with Lime" not in text:
        return None
    m = re.search(r"Riding\b.*?\((\d+) min\)", text)
    return int(m.group(1)) if m else None


def parse_lyft(text, when):
    """One ride (or scooter ride) from a Lyft receipt, else None.

    Car receipts give "fare (0.61mi, 3m 29s)" and "Pickup 11:46 PM" / "Drop-off ..." lines
    each followed by the address; scooter receipts give "$0.65 per min (3 min)". Daily
    recaps ("recap of your day's rides") repeat rides already emailed one by one, so skip them.
    """
    if "recap of your day" in text:
        return None
    d = re.search(r"([A-Z]+ \d{1,2}, \d{4})", text)  # receipt's local date, "DECEMBER 2, 2026"
    if d:
        when = datetime.strptime(d.group(1).title(), "%B %d, %Y")
    s = re.search(r"per min \((\d+) min\)", text)
    if s and "Scooter ride" in text:
        return {"scooter": True, "minutes": int(s.group(1)), "at": when.date().isoformat()}
    m = re.search(r"([^\n]*?) fare \(([\d.]+)mi, (?:(\d+)h )?(\d+)m", text)
    if not m or float(m.group(2)) < 0.2:
        return None  # cancellation fees, promos
    lines = text.splitlines()
    stops = [lines[i + 1] for i, l in enumerate(lines[:-1]) if re.match(r"(Pickup|Drop-off) \d", l)]
    if len(stops) < 2:
        return None
    # shortcut: Lyft car receipts omit the country, assumed US; fix if a Canada ride shows up
    a, b = (area(x if re.search(r",\s*(US|United States)$", x) else x + ", US") for x in (stops[0], stops[-1]))
    if not a or not b:
        return None
    return {"month": when.strftime("%b %Y").lower(), "from": a[0], "to": b[0], "city": a[1],
            "country": a[2], "miles": round(float(m.group(2)), 1), "minutes": int(m.group(3) or 0) * 60 + int(m.group(4)),
            "vehicle": "lyft" if m.group(1) in ("", "Lyft") else "lyft " + m.group(1).lower(),
            "airport": "airport" in (stops[0] + stops[-1]).lower(), "at": when.date().isoformat()}


def fetch(cfg, since, sender="uber.com"):
    """Yield (message_id, datetime, text) for emails from `sender` newer than `since`."""
    box = imaplib.IMAP4_SSL("imap.gmail.com")
    box.login(cfg["user"], cfg["app_password"])
    box.select('"[Gmail]/All Mail"', readonly=True)
    _, ids = box.search(None, "FROM", f'"{sender}"', "SINCE", since.strftime("%d-%b-%Y"))
    for num in ids[0].split():
        _, data = box.fetch(num, "(RFC822)")
        msg = email.message_from_bytes(data[0][1])
        when = email.utils.parsedate_to_datetime(msg["Date"])
        yield msg["Message-ID"], when, text_of(msg)
    box.logout()


def add(state, ride):
    t = state["totals"]
    t["rides"] += 1
    t["miles"] = round(t["miles"] + ride["miles"], 1)
    t["minutes"] += ride["minutes"]
    t["airport"] += ride["airport"]
    t["longest"] = max(t["longest"], ride["miles"])
    t["spent"] = round(t.get("spent", 0) + ride.get("usd", 0), 2)
    for key, val in (("cities", ride["city"]), ("countries", ride["country"])):
        if val not in t[key]:
            t[key].append(val)
    # newest first; the stable sort keeps a same-day ride added later ahead of earlier ones
    state["recent"] = sorted([ride] + state["recent"], key=lambda r: r["at"], reverse=True)[:RECENT_KEPT]


def add_scooter(state, minutes, usd=0):
    t = state["totals"]
    t["spent"] = round(t.get("spent", 0) + usd, 2)
    t["scooters"] = t.get("scooters", 0) + 1
    t["scooter_minutes"] = t.get("scooter_minutes", 0) + minutes


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def vehicle_label(record, plate):
    data = record.get("data") or record
    make = data.get("maker") or data.get("make")
    label = data.get("maker_model") or data.get("make_model")
    if not label and isinstance(make, str) and isinstance(data.get("model"), str):
        label = make + " " + data["model"]
    if not isinstance(label, str):
        return None
    label = " ".join(label.lower().split())
    if (not re.fullmatch(r"[a-z0-9][a-z0-9 .&()+/-]{1,59}", label)
            or label in ("unknown", "n/a", "none")
            or plate in re.sub("[^A-Z0-9]", "", label.upper())):
        return None
    return label


def regcheck_label(mid, plate, username, database):
    """Reserve before POST. A timeout may still consume a credit."""
    with sqlite3.connect(database) as db:
        db.execute("CREATE TABLE IF NOT EXISTS attempts (receipt TEXT PRIMARY KEY, label TEXT)")
        db.execute("BEGIN IMMEDIATE")
        previous = db.execute("SELECT label FROM attempts WHERE receipt=?", (mid,)).fetchone()
        if previous:
            return previous[0]
        if db.execute("SELECT COUNT(*) FROM attempts").fetchone()[0] >= 3:
            return None
        user = urllib.parse.urlencode({"username": username})
        with urllib.request.urlopen("https://www.regcheck.org.uk/ajax/getcredits.aspx?" + user, timeout=12) as response:
            if int(response.read()) <= 0:
                return None
        db.execute("INSERT INTO attempts(receipt) VALUES (?)", (mid,))
        db.commit()
        body = urllib.parse.urlencode({"RegistrationNumber": plate, "username": username}).encode()
        with urllib.request.urlopen("https://www.regcheck.org.uk/api/reg.asmx/CheckIndia", body, timeout=90) as response:
            root = ET.fromstring(response.read())
        record = json.loads(root.findtext(".//{*}vehicleJson"))
        make, model = (record[k]["CurrentTextValue"] for k in ("CarMake", "CarModel"))
        if any(not isinstance(v, str) or v.strip().lower() in ("", "unknown", "n/a", "none", "null", "-")
               for v in (make, model)):
            return None
        label = vehicle_label({"make": make, "model": model}, plate)
        db.execute("UPDATE attempts SET label=? WHERE receipt=?", (label, mid))
        return label


def label_new_uber(ride, mid, text, home):
    if not mid or ride.get("country") != "india" or ride.get("make_model"):
        return
    match = re.search(r"(?im)^license plate\s*:\s*([^\r\n]+)", text)
    if not match:
        return
    plate = re.sub(r"[ .-]", "", match[1]).upper()
    if not re.fullmatch(r"[A-Z]{2}\d{1,2}[A-Z]{1,3}\d{4}|\d{2}BH\d{4}[A-Z]{1,2}", plate):
        return
    try:
        username = json.loads((home / "regcheck.json").read_text())["username"]
        label = regcheck_label(mid, plate, username, home / "regcheck.sqlite")
        if label:
            ride["make_model"] = label
    except Exception:
        print("RegCheck unavailable, keeping ride type", file=sys.stderr)


def enrich_cars(recent, receipts, cfg):
    if not cfg.get("rc_url", "").startswith("https://") or not cfg.get("rc_key"):
        return False
    try:
        from rc_check import VehicleClient, normalize_plate
    except ImportError:
        print("Vehicle lookup skipped: add rc-check to PYTHONPATH", file=sys.stderr)
        return False
    client = VehicleClient(cfg["rc_url"], cfg["rc_key"])
    if client.mock:
        return False
    changed = False
    fields = ("at", "from", "to", "vehicle", "miles", "minutes", "local")
    for ride in recent:
        if ride.get("country") != "india" or ride.get("make_model"):
            continue
        matches = [body for parsed, body in receipts
                   if all(parsed.get(k) == ride.get(k) for k in fields)]
        if len(matches) != 1:
            continue
        match = re.search(r"(?im)^license plate\s*:\s*([^\r\n]+)", matches[0])
        if not match:
            continue
        try:
            plate = normalize_plate(match[1])
            label = vehicle_label(client.lookup(plate), plate)
        except Exception:
            # Validation and provider errors may contain the plate or credentials.
            print("Vehicle lookup failed, keeping ride type", file=sys.stderr)
            continue
        if label:
            ride["make_model"] = label
            changed = True
            print(ride["at"], label)
    return changed


def main(dry):
    cfg = json.loads(CONFIG.read_text())
    seen = set(json.loads(SEEN.read_text())) if SEEN.exists() else set()
    if not dry:
        git("pull", "--rebase", "-q")
    state = json.loads(OUT.read_text())
    since = datetime.fromisoformat(state["updated"]) - timedelta(days=2)  # overlap; seen.json stops double counting
    backfill = "--backfill-cars" in sys.argv
    if backfill and state["recent"]:
        since = min(since, min(datetime.fromisoformat(r["at"]) for r in state["recent"]) - timedelta(days=1))
    regcheck = (HOME / "regcheck.json").is_file()
    receipts = []
    added = []
    for sender, parse in (("uber.com", parse_receipt), ("lyftmail.com", parse_lyft)):
        for mid, when, text in fetch(cfg, since, sender):
            if mid in seen and not (backfill and sender == "uber.com"):
                continue
            ride = parse(text, when)
            if ride is None:
                continue  # promos, codes, Eats orders
            ride["usd"] = price_usd(text)
            if price_local(text):
                ride["local"] = price_local(text)
            if sender == "uber.com":
                receipts.append((ride, text, mid if mid not in seen else None))
            if mid in seen:
                continue
            added.append(ride)
            if dry:
                print(ride)
                continue
            if ride.get("scooter"):
                add_scooter(state, ride["minutes"], ride["usd"])
            else:
                add(state, ride)
            seen.add(mid)
    for mid, when, text in fetch(cfg, since, "li.me"):
        minutes = parse_lime(text)
        if mid in seen or minutes is None:
            continue
        usd = price_usd(text)
        added.append({"scooter": True, "minutes": minutes, "usd": usd})
        if dry:
            print("lime app scooter ride,", minutes, "min, $", usd)
            continue
        add_scooter(state, minutes, usd)
        seen.add(mid)
    if dry:
        print(f"{len(added)} new ride(s) (dry run, nothing written)")
        return
    enriched = False
    if regcheck:
        for ride, text, mid in receipts:
            if any(ride is row for row in state["recent"]):
                label_new_uber(ride, mid, text, HOME)
    else:
        enriched = enrich_cars(state["recent"], [(r, text) for r, text, _ in receipts], cfg)
    if added:
        state["updated"] = datetime.now(timezone.utc).date().isoformat()
    if added or enriched:
        OUT.write_text(json.dumps(state, indent=1) + "\n")
        git("add", str(OUT))
        git("commit", "-q", "-m", f"Uber feed: {len(added)} new ride(s)" if added else "Uber feed: add vehicle labels")
        SEEN.write_text(json.dumps(sorted(seen)))  # counted once committed, even if the push below fails
    git("push", "-q")  # also retries a commit an earlier failed push left behind
    print(f"{len(added)} new ride(s)")


def selftest():
    assert vehicle_label({"data": {"maker": "Honda", "model": "City"}}, "MH15AB1234") == "honda city"
    assert vehicle_label({"maker_model": "City MH15 AB 1234"}, "MH15AB1234") is None
    assert vehicle_label({}, "MH15AB1234") is None
    assert area("XRM5+5FC, Ashirvad Nagar, RTO Colony, Uttara Nagar, Nashik, Maharashtra 422011, India") == ("uttara nagar", "nashik", "india")
    assert area("Shop No 10, Panchavati Karanja Rd, near x, Ramkund, Panchavati, Nashik, Maharashtra 422003, India")[0] == "panchavati"
    # street right before the city -> fall back to the city, never the street
    assert area("1600 Guadalupe St, Austin, TX 78701, US") == ("austin", "austin", "united states")
    assert area("2900 E Martin Luther King Jr Blvd, Austin, TX 78702, US")[0] == "austin"
    assert area("3600 Presidential Blvd, Austin-Bergstrom International Airport, Austin, TX 78719, US")[0] == "austin-bergstrom international airport"
    when = datetime(2026, 12, 7, 11, 51, tzinfo=timezone.utc)
    a1 = "421/1/67, Sita Gufaa Rd, Karanja, Naikwadipura, Nashik, Maharashtra 422003, India"
    b1 = "XRM5+5FC, Ashirvad Nagar, RTO Colony, Uttara Nagar, Nashik, Maharashtra 422011, India"
    # layout of a real Dec 2026 receipt: header stop, then "Trip details" with the stops printed twice
    text = f"Dec 7, 2026\n11:40 AM\nNashik, Maharashtra, India\nTotal\n₹85.58\nTrip details\nAuto\n5.20 kilometers, 15 minutes\nLicense Plate:\nMH00\n11:51 AM\n{a1}\n12:06 PM\n{b1}\n11:51 AM\n{a1}\n12:06 PM\n{b1}\n4.87"
    r = parse_receipt(text, datetime(2026, 12, 6, 20, tzinfo=timezone.utc))  # email sent late on the 6th UTC
    assert r["at"] == "2026-12-07", r  # the receipt's local date wins
    assert r["from"] == "naikwadipura" and r["to"] == "uttara nagar" and r["miles"] == 3.2 and r["minutes"] == 15, r
    assert r["vehicle"] == "auto", r
    assert parse_receipt("Your code is 5007", when) is None
    s = parse_receipt("Nov 2, 2026\n6:39 PM\nAustin, TX, US\nThanks for choosing LIME scooter, Palash\nTrip details\nLime Scooter\n0.00 miles, 2 min\nScooter Number\nXXX\n6:38 PM\n" + "a, b, Austin, TX 78705, US\n6:39 PM\nc, d, Austin, TX 78705, US", when)
    assert s == {"scooter": True, "minutes": 2, "at": "2026-11-02"}, s
    assert parse_lime("Thank you for riding with Lime.\nSummary\nStart Fee\n$1.00\nRiding - $0.54/min (8 min)\n$4.32") == 8
    assert parse_lime("Welcome to Lime!") is None
    assert parse_receipt(text.replace("5.20 kilometers", "0.00 kilometers"), when) is None
    long = parse_receipt(text.replace("5.20 kilometers, 15 minutes", "212.40 kilometers, 3 hours 12 minutes"), when)
    assert long["minutes"] == 192 and long["miles"] == 132.0, long  # trips over an hour were dropped before
    car = "Lyft\nYOUR RIDE TO 1 X ST ON DECEMBER 2, 2026 AT 11:46 PM\nStandard fare (0.61mi, 3m 29s)\n$6.76\nYour trip\nPickup 11:46 PM\n101 E 21st St, Austin, TX\nDrop-off 11:50 PM\n3600 Presidential Blvd, Austin-Bergstrom International Airport, Austin, TX"
    assert price_usd(text) == 0.96, price_usd(text)  # ₹85.58 at the fixed rate
    assert price_local(text) == "₹85.58" and price_local("Total\n$5.76\nx") is None
    assert price_usd("Lyft\nApple Pay (MasterCard)\n$0.00\nStandard fare (0.61mi, 3m 29s)\n$6.76") == 0.0  # credits covered it
    assert price_usd("Thank you for riding with Lime.\nTotal\n$5.76\nx") == 5.76
    assert price_usd("Scooter ride total: $3.19 Apple Pay") == 3.19
    assert price_usd("Total\n¥500\n") == 0.0  # unknown currency: left out, not guessed
    l = parse_lyft(car, when)
    assert l["at"] == "2026-12-02" and l["from"] == "austin" and l["country"] == "united states" and l["minutes"] == 3 and l["airport"], l
    assert l["vehicle"] == "lyft standard" and parse_lyft(car.replace("Standard fare", "Lyft fare"), when)["vehicle"] == "lyft", l
    sc = "Lyft\nDECEMBER 1, 2026\nAT\nScooter ride total: $3.19\nUnlock fee\n$1.00\n$0.65 per min (3 min)\n$1.95"
    assert parse_lyft(sc, when) == {"scooter": True, "minutes": 3, "at": "2026-12-01"}
    assert parse_lyft("Here is a recap of your day's rides\n" + sc, when) is None
    state = {"totals": {"rides": 0, "miles": 0, "minutes": 0, "airport": 0, "longest": 0, "cities": [], "countries": []}, "recent": []}
    add(state, dict(r, usd=0.96))
    add_scooter(state, 3, 3.19)
    assert state["totals"]["rides"] == 1 and state["totals"]["cities"] == ["nashik"] and state["recent"][0]["to"] == "uttara nagar"
    assert state["totals"]["spent"] == 4.15 and state["recent"][0]["usd"] == 0.96, state
    print("ok")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
    else:
        main("--dry-run" in sys.argv)
