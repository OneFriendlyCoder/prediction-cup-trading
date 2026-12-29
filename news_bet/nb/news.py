"""News search (Google News RSS) and matching stories to our races.

ponytail: Google News RSS is free but its terms allow "personal, non-commercial" feed reading and it
lags minutes behind wires; swap `search()` for a licensed / faster news API when that matters.
"""
from __future__ import annotations

import email.utils
import hashlib
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from .races import Race

RSS = "https://news.google.com/rss/search?{}"


def search(query: str, window: str = "1h", timeout: float = 15.0) -> list[dict]:
    """Recent news items for a query: [{id, title, source, link, published_ts, summary}]."""
    url = RSS.format(urllib.parse.urlencode({"q": f"{query} when:{window}", "hl": "en-US", "gl": "US", "ceid": "US:en"}))
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (predictions-cup news reader)"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return parse_rss(resp.read())


def parse_rss(xml_bytes: bytes) -> list[dict]:
    items = []
    for it in ET.fromstring(xml_bytes).iter("item"):
        title = (it.findtext("title") or "").strip()
        source = (it.findtext("source") or "").strip()
        if source and title.endswith(f" - {source}"):
            title = title[: -len(source) - 3]
        try:
            ts = email.utils.parsedate_to_datetime(it.findtext("pubDate") or "").timestamp()
        except (TypeError, ValueError):
            ts = None
        summary = re.sub(r"<[^>]+>", " ", it.findtext("description") or "")
        items.append({"id": hashlib.sha1(title.lower().encode()).hexdigest()[:16], "title": title,
                      "source": source, "link": it.findtext("link") or "", "published_ts": ts,
                      "summary": re.sub(r"\s+", " ", summary).strip()[:400]})
    return items


def match_races(text: str, races: list[Race]) -> list[Race]:
    """Races a story is about: the state (or chamber) AND the office must both be mentioned."""
    t = f" {text.lower()} "
    return [r for r in races if r.matches(t)]
