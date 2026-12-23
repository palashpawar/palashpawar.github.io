#!/usr/bin/env python3
"""Put new charts I post on X at the front of the carousel in graphics.html.

Runs hourly on pi3 from cron. Headless Chromium loads x.com/palashpawar7 signed out (X shows
the newest few posts that way). A photo counts as a chart when it is 4:5, the size I make them
all; other photos and text posts are ignored. Only posts newer than data-last-post in
graphics.html are looked at, so a chart taken off the page by hand stays off.

If X shows a login wall or the page shape changes, no posts are found and nothing is
written; the log says so.

    python3 scripts/x_feed.py --dry-run   # print new charts, change nothing
    python3 scripts/x_feed.py             # add them, commit and push
    python3 scripts/x_feed.py --test      # self-check
"""
import html
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import textwrap
import urllib.parse
import urllib.request
from datetime import date

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from add_x_post import parse_oembed  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
PAGE = ROOT / "graphics.html"
LAST = re.compile(r'(<div class="graphics" data-last-post=")(\d+)("[^\n]*\n)')
USER = "palashpawar7"
BROWSER = shutil.which("chromium") or "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"  # X serves headless UAs a blank page


def load_profile():
    with tempfile.TemporaryDirectory() as prof:
        return subprocess.run(
            [BROWSER, "--headless=new", f"--user-data-dir={prof}", f"--user-agent={UA}", "--disable-gpu",
             "--disable-dev-shm-usage", "--blink-settings=imagesEnabled=false",  # img URLs stay in the DOM; saves RAM on the Pi
             "--virtual-time-budget=15000", "--dump-dom", f"https://x.com/{USER}"],
            capture_output=True, text=True, timeout=240).stdout


def parse_profile(dom):
    """[(post id, [media urls])] for my own posts on the profile page, newest first.

    An article whose first status link is someone else's is a repost, so it is skipped.
    """
    posts = []
    for art in re.findall(r"<article.*?</article>", dom, re.S):
        first = re.search(r'href="/(\w+)/status/(\d+)"', art)
        if not first or first.group(1) != USER:
            continue
        quote = re.search(rf'href="/(?!{USER}/)\w+/status/\d+"', art)
        own = art[:quote.start()] if quote else art  # a quoted post's card (and its media) comes after the link to it
        # shortcut: a video post keeps only its thumbnail (the mp4 streams as a blob); add videos to graphics.html by hand
        media = list(dict.fromkeys(re.findall(r'pbs\.twimg\.com/((?:media|amplify_video_thumb|ext_tw_video_thumb|tweet_video_thumb)/[^"&?]+)', own)))
        posts.append((first.group(2), [f"https://pbs.twimg.com/{re.sub(r'.(jpg|png)$', '', m)}?format=jpg&name=large" for m in media]))
    return posts


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def fetch(url):
    # pbs.twimg.com answers 403 to Python's default User-Agent
    with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": UA}), timeout=30) as r:
        return r.read()


def is_chart(jpg):
    """True for a 4:5 JPEG; the size is in its start-of-frame segment."""
    i = 2
    while i + 9 < len(jpg) and jpg[i] == 0xFF:
        if jpg[i + 1] in (0xC0, 0xC1, 0xC2):
            h, w = int.from_bytes(jpg[i + 5:i + 7], "big"), int.from_bytes(jpg[i + 7:i + 9], "big")
            return abs(w / h - 0.8) < 0.005
        i += 2 + int.from_bytes(jpg[i + 2:i + 4], "big")
    return False


def figure(src, text, day):
    text = re.sub(r"\s*(https?://\S+|#\w+)", "", text).replace("@", "").strip()
    d = date.fromisoformat(day)
    title = textwrap.shorten(re.split(r"(?<=[.?!])\s|\n", text)[0].rstrip("."), 90, placeholder="…").lower()
    caption = f"{d:%b} {d.day} {d.year}".lower() + (f" · {title}" if title else "")
    return (f'      <figure><a href="{src}" target="_blank" rel="noopener"><img src="{src}" width="1080" height="1350" '
            f'alt="{html.escape(" ".join(text.split()) or "Chart")}"></a><figcaption>{html.escape(caption)}</figcaption></figure>\n')


def main(dry):
    if not dry:
        git("pull", "--rebase", "-q")
    page = PAGE.read_text()
    last = int(LAST.search(page).group(2))
    found = parse_profile(load_profile())
    if not found:
        sys.exit("no posts on the profile page (login wall or page change); nothing written")
    added = []
    for pid, media in sorted((p for p in found if int(p[0]) > last), key=lambda p: int(p[0])):
        charts = [c for c in map(fetch, media) if is_chart(c)]
        if not charts:
            continue
        q = urllib.parse.urlencode({"url": f"https://x.com/{USER}/status/{pid}", "omit_script": 1, "dnt": 1})
        text, day = parse_oembed(json.loads(fetch(f"https://publish.x.com/oembed?{q}"))["html"])
        figs = ""
        for i, c in enumerate(charts, 1):
            src = f"img/graphics/x-{pid}-{i}.jpg"
            figs += figure(src, text, day)
            added.append(src)
            if not dry:
                (ROOT / src).write_bytes(c)
        print(figs, end="")
        page = LAST.sub(lambda m: m[1] + pid + m[3] + figs, page)
    print(f"{len(added)} new chart(s)" + (" (dry run, nothing written)" if dry else ""))
    if dry or not added:
        return
    PAGE.write_text(page)
    git("add", str(PAGE), *(str(ROOT / a) for a in added))
    git("commit", "-q", "-m", f"Graphics: {len(added)} new chart(s) from X")
    git("push", "-q")


def selftest():
    dom = ('<article><a href="/palashpawar7/status/200">2h</a><img src="https://pbs.twimg.com/media/AAA?format=jpg&amp;name=small">'
           '<img src="https://pbs.twimg.com/amplify_video_thumb/9/img/BBB.jpg"></article>'
           '<article><a href="/someone/status/150">x</a><a href="/palashpawar7/status/150">x</a></article>'
           '<article><a href="/palashpawar7/status/100">1d</a></article>')
    got = parse_profile(dom)
    assert got == [("200", ["https://pbs.twimg.com/media/AAA?format=jpg&name=large",
                            "https://pbs.twimg.com/amplify_video_thumb/9/img/BBB?format=jpg&name=large"]),
                   ("100", [])], got
    jpg = lambda w, h: b"\xff\xd8\xff\xe0\x00\x04ab\xff\xc2\x00\x11\x08" + h.to_bytes(2, "big") + w.to_bytes(2, "big") + b"\x03"
    assert is_chart(jpg(1638, 2048)) and not is_chart(jpg(1536, 2048)) and not is_chart(b"<html>")
    f = figure("a.jpg", 'only 4 @premierleague teams "stayed" up. will @manutd? #EPL https://t.co/x', "2026-12-03")
    assert "<figcaption>dec 3 2026 · only 4 premierleague teams &quot;stayed&quot; up</figcaption>" in f, f
    assert LAST.search(PAGE.read_text()), "graphics.html lost its data-last-post marker"
    print("ok")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
    else:
        main("--dry-run" in sys.argv)
