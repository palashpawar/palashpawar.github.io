#!/usr/bin/env python3
"""Keep data/x.json (the x activity page) current from my public X profile.

Runs every 15 minutes on pi3 from cron. Headless Chromium loads x.com/palashpawar7 signed out (X
shows the newest few posts that way), and any post newer than the newest one already in
data/x.json is added through add_x_post.py (text and date from oEmbed) with its photos
downloaded from X. Commits and pushes when something was added.

If X shows a login wall or the page shape changes, no posts are found and nothing is
written; the log says so.

    python3 scripts/x_feed.py --dry-run   # print new posts, change nothing
    python3 scripts/x_feed.py             # add them, commit and push
    python3 scripts/x_feed.py --test      # parser self-check
"""
import json
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
import urllib.request

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import add_x_post  # noqa: E402

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "x.json"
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
        # shortcut: a video post keeps only its thumbnail (the mp4 streams as a blob); use the API if videos matter
        media = list(dict.fromkeys(re.findall(r'pbs\.twimg\.com/((?:media|amplify_video_thumb|ext_tw_video_thumb|tweet_video_thumb)/[^"&?]+)', own)))
        posts.append((first.group(2), [f"https://pbs.twimg.com/{re.sub(r'.(jpg|png)$', '', m)}?format=jpg&name=large" for m in media]))
    return posts


def git(*args):
    return subprocess.run(["git", "-C", str(ROOT), *args], check=True, capture_output=True, text=True).stdout


def main(dry):
    if not dry:
        git("pull", "--rebase", "-q")
    known = [int(p["url"].rsplit("/", 1)[1]) for p in json.loads(OUT.read_text())["posts"]]
    found = parse_profile(load_profile())
    if not found:
        sys.exit("no posts on the profile page (login wall or page change); nothing written")
    new = sorted((p for p in found if int(p[0]) > max(known, default=0)), key=lambda p: int(p[0]))  # pinned old posts are skipped
    for pid, media in new:
        url = f"https://x.com/{USER}/status/{pid}"
        if dry:
            print(url, media)
            continue
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for i, m in enumerate(media, 1):
                f = pathlib.Path(tmp) / f"{pid}-{i}.jpg"
                # pbs.twimg.com answers 403 to Python's default User-Agent
                with urllib.request.urlopen(urllib.request.Request(m, headers={"User-Agent": UA}), timeout=30) as r:
                    f.write_bytes(r.read())
                files.append(str(f))
            add_x_post.main(url, *files)
    if dry or not new:
        print(f"{len(new)} new post(s)" + (" (dry run, nothing written)" if dry else ""))
        return
    git("add", str(OUT), str(ROOT / "img" / "x"))
    git("commit", "-q", "-m", f"X feed: {len(new)} new post(s)")
    git("push", "-q")
    print(f"{len(new)} new post(s)")


def selftest():
    dom = ('<article><a href="/palashpawar7/status/200">2h</a><img src="https://pbs.twimg.com/media/AAA?format=jpg&amp;name=small">'
           '<img src="https://pbs.twimg.com/amplify_video_thumb/9/img/BBB.jpg"></article>'
           '<article><a href="/someone/status/150">x</a><a href="/palashpawar7/status/150">x</a></article>'
           '<article><a href="/palashpawar7/status/100">1d</a></article>')
    got = parse_profile(dom)
    assert got == [("200", ["https://pbs.twimg.com/media/AAA?format=jpg&name=large",
                            "https://pbs.twimg.com/amplify_video_thumb/9/img/BBB?format=jpg&name=large"]),
                   ("100", [])], got
    print("ok")


if __name__ == "__main__":
    if "--test" in sys.argv:
        selftest()
    else:
        main("--dry-run" in sys.argv)
