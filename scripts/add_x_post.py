#!/usr/bin/env python3
"""Add one X post to data/x.json (the x activity page).

Text and date come from X's public oEmbed endpoint (no login, no API key). Images on X
come back only as pic.x.com links, so the chart is copied in from disk instead,
resized to 1080px tall to keep the page light.

    python3 scripts/add_x_post.py https://x.com/palashpawar7/status/123 [chart.png clip.mp4 ...]
    python3 scripts/add_x_post.py --test
"""
import html
import json
import pathlib
import re
import shutil
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime

ROOT = pathlib.Path(__file__).resolve().parent.parent
OUT = ROOT / "data" / "x.json"


def parse_oembed(markup):
    """(text, 'YYYY-MM-DD') from oEmbed's blockquote html."""
    body = re.search(r"<p[^>]*>(.*?)</p>", markup, re.S).group(1)
    body = re.sub(r"<br\s*/?>", "\n", body)
    text = html.unescape(re.sub(r"<[^>]+>", "", body))
    text = re.sub(r"\s*pic\.(x|twitter)\.com/\S+", "", text).strip()  # attached media; t.co links resolved in main()
    day = re.findall(r">([A-Z][a-z]+ \d{1,2}, \d{4})</a>", markup)[-1]
    return text, datetime.strptime(day, "%B %d, %Y").date().isoformat()


def unshorten(link):
    """t.co -> ' example.com/page', or '' for links to X posts (own media, quoted posts)."""
    with urllib.request.urlopen(urllib.request.Request(link, method="HEAD"), timeout=20) as r:
        real = r.url
    if re.search(r"(x|twitter)\.com/\w+/status/\d+", real):  # own photo/video, or a quoted post
        return ""
    return " " + re.sub(r"^https?://(www\.)?|/$", "", real)


def cashtags(text, symbol_of=None):
    """oEmbed writes Solana cashtags as 'solana:<mint>'; turn them back into '$SYMBOL' (left as-is if unknown)."""
    def swap(m):
        try:
            sym = (symbol_of or jupiter_symbol)(m.group(1))
        except (OSError, ValueError):
            sym = None
        return f"${sym}" if sym else m.group(0)
    return re.sub(r"\bsolana:([1-9A-HJ-NP-Za-km-z]{32,44})\b", swap, text)


def jupiter_symbol(mint):
    """Token symbol for a Solana mint from Jupiter's public token search (no key)."""
    q = urllib.parse.urlencode({"query": mint})
    with urllib.request.urlopen(f"https://lite-api.jup.ag/tokens/v2/search?{q}", timeout=20) as r:
        return next((t.get("symbol") for t in json.load(r) if t.get("id") == mint), None)


def main(url, *media):
    q = urllib.parse.urlencode({"url": url, "omit_script": 1, "dnt": 1})
    with urllib.request.urlopen(f"https://publish.x.com/oembed?{q}", timeout=20) as r:
        text, day = parse_oembed(json.load(r)["html"])
    text = re.sub(r"\s*https://t\.co/\w+", lambda m: unshorten(m.group(0).strip()), text).strip()
    text = cashtags(text)
    post = {"url": url.split("?")[0], "date": day, "text": text}
    if media:
        post["media"] = []
    for m in media:
        src = pathlib.Path(m).expanduser()
        dest = ROOT / "img" / "x" / src.name
        dest.parent.mkdir(exist_ok=True)
        shutil.copy(src, dest)
        if src.suffix.lower() == ".png":
            subprocess.run(["sips", "-Z", "1080", str(dest)], check=True, capture_output=True)  # macOS
        post["media"].append(f"img/x/{src.name}")
    data = json.loads(OUT.read_text()) if OUT.exists() else {"posts": []}
    data["posts"] = sorted([p for p in data["posts"] if p["url"] != post["url"]] + [post],
                           key=lambda p: int(p["url"].rsplit("/", 1)[1]), reverse=True)  # post ids grow with time; dates tie
    OUT.write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    print(post)


def selftest():
    m = ('<blockquote class="twitter-tweet"><p lang="en" dir="ltr">Kalshi has Texas &amp; Utah<br>priced low '
         '<a href="https://t.co/abc">pic.x.com/abc</a></p>&mdash; Palash (@palashpawar7) '
         '<a href="https://x.com/palashpawar7/status/1?ref_src=twsrc">December 8, 2026</a></blockquote>')
    assert parse_oembed(m) == ("Kalshi has Texas & Utah\npriced low", "2026-12-08"), parse_oembed(m)
    mint = "Xsc9qvGR1efVDFGLrVsmkzv3qi45LTBjeUKSPmx9qEh"
    assert cashtags(f"@solana's solana:{mint} pool", {mint: "NVDAx"}.get) == "@solana's $NVDAx pool"
    assert cashtags(f"solana:{mint}", lambda _: None) == f"solana:{mint}"  # unknown mint stays readable as-is
    print("ok")


if __name__ == "__main__":
    if sys.argv[1:] == ["--test"]:
        selftest()
    else:
        main(*sys.argv[1:])
