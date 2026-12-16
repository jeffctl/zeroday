#!/usr/bin/env python3
"""RSS reader for the M5Stack CardputerZero."""
import fcntl
import glob
import hashlib
import html
import http.client
import io
import json
import math
import mmap
import os
import random
import re
import select
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import Counter, namedtuple
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache

from PIL import Image, ImageChops, ImageDraw, ImageFont

W, H = 320, 170
VERSION = "0.4.0"
BUDDY = "NIB"                     # rename your buddy here
CACHE_DIR = os.path.expanduser("~/.cache/zeroday")
CACHE_FILE = os.path.join(CACHE_DIR, "headlines.json")
LOG_FILE = os.path.join(CACHE_DIR, "zeroday.log")
CONF_FILE = os.path.expanduser("~/.config/zeroday.json")
SAVED_FILE = os.path.expanduser("~/.local/share/zeroday/saved.json")
SAVED_LIMIT = 20

REFRESH = 15 * 60                 # fetch the feeds this often (seconds)
DAY = 86400
STORY_AGE = 7 * DAY
ADVANCE = 22                      # auto-advance to the next story after this long
DIM_BATTERY = 5 * 60              # no keys for this long: the screen dims (the news keeps going)
DIM_PLUGGED = 20 * 60             # ...same, while charging
LIGHT_LEVELS = (100, 60, 30, 12, 4)   # brightness steps for the d key
CPS_HEAD, CPS_NOTE = 48, 32       # typewriter speed, characters per second
BOOT_STEP = 0.2                   # seconds per boot line

FEEDS = (  # (tag shown on screen, url)
    ("BLEEPINGCOMPUTER", "https://www.bleepingcomputer.com/feed/"),
    ("THE HACKER NEWS", "https://feeds.feedburner.com/TheHackersNews"),
    ("KREBS", "https://krebsonsecurity.com/feed/"),
    ("SECURITYWEEK", "https://www.securityweek.com/feed/"),
    ("DARK READING", "https://www.darkreading.com/rss.xml"),
    ("THE RECORD", "https://therecord.media/feed"),
    ("SANS ISC", "https://isc.sans.edu/rssfeed.xml"),
    ("SCHNEIER", "https://www.schneier.com/feed/atom/"),
    ("THE REGISTER", "https://www.theregister.com/security/headlines.atom"),
)
PER_FEED, MAX_ITEMS = 12, 90
UA = f"Mozilla/5.0 (X11; Linux aarch64) ZeroDay-RSS/{VERSION}"

# ---------------------------------------------------------------------------
# look
# ---------------------------------------------------------------------------
BLACK = (0, 0, 0)
G = (70, 255, 120)        # phosphor green
G2 = (60, 220, 110)
G3 = (50, 175, 90)
G4 = (25, 95, 50)
INK = (215, 255, 225)     # headline text
AMBER = (255, 186, 40)
RED = (255, 64, 86)
ORANGE = (255, 130, 50)
CYAN = (80, 220, 255)
PINK = (255, 120, 180)
NIB_LABEL = (232, 125, 82)
SPARK = (32, 102, 255)    # Codex blue on Nib's laptop
SPARK_HI = (69, 193, 255)
FACE_DARK, FACE_GLOW = (2, 3, 5), (5, 30, 14)

FONT_DIRS = ("/usr/share/fonts/truetype/dejavu", "/usr/share/APPLaunch/share/font")


def _font(names, size):
    for d in FONT_DIRS:
        for n in names:
            try:
                return ImageFont.truetype(os.path.join(d, n), size)
            except OSError:
                continue
    return ImageFont.load_default(size)


# DejaVu Sans Mono drawn sharp (no anti-aliasing): its hinting snaps it to whole pixels, which reads far
# better on this little LCD than smoothed text (that smears letters like m and w at 9-11px)
REG = ("DejaVuSansMono.ttf", "JetBrainsMono-Regular.ttf")
BOLD = ("DejaVuSansMono-Bold.ttf", "JetBrainsMono-Bold.ttf")
F_TINY = _font(REG, 9)
F_SMALL = _font(REG, 10)
F_TEXT = _font(REG, 11)
F_B9 = _font(BOLD, 9)
F_B11 = _font(BOLD, 11)          # (bold 10 renders N as H when sharp)
F_HEAD = {s: _font(BOLD, s) for s in (13, 12, 11)}
F_BIG = _font(BOLD, 24)
F_CLOCK = _font(BOLD, 40)

_adv, _masks = {}, {}
_mask_pixels = 0
MASK_LIMIT = 256 * 1024


def tl(font, text):
    """width of text in pixels. The fonts are monospaced, so it's characters x advance (FreeType is slow here)"""
    a = _adv.get(id(font))
    if a is None:
        a = _adv[id(font)] = font.getlength("M", mode="1")
    return len(text) * a


class Draw:
    """ImageDraw, but text comes from a cache of pre-rendered masks: rendering text with FreeType costs ~5ms
    a call on this cpu, pasting a cached mask almost nothing. n = draw only the first n characters."""

    def __init__(self, img):
        self.img = img
        d = ImageDraw.Draw(img)
        self.rectangle, self.line, self.point, self.ellipse = d.rectangle, d.line, d.point, d.ellipse

    def text(self, xy, text, font, fill, n=None):
        global _mask_pixels
        if not text or (n is not None and n <= 0):
            return
        key = text, id(font)
        m = _masks.pop(key, None)
        if m is None:
            asc, desc = font.getmetrics()
            m = Image.new("L", (max(1, int(tl(font, text)) + 3), asc + desc))
            md = ImageDraw.Draw(m)
            md.fontmode = "1"
            md.text((0, 0), text, font=font, fill=255)
            size = m.width * m.height
            if size <= MASK_LIMIT:
                while len(_masks) >= 500 or _mask_pixels + size > MASK_LIMIT:
                    old = _masks.pop(next(iter(_masks)))
                    _mask_pixels -= old.width * old.height
                _masks[key] = m
                _mask_pixels += size
        else:
            _masks[key] = m
        if n is not None and n < len(text):
            m = m.crop((0, 0, max(1, int(n * tl(font, " "))), m.height))
        x, y = int(xy[0]), int(xy[1])
        self.img.paste(fill, (x, y, x + m.width, y + m.height), m)


SCANLINES = Image.new("RGB", (W, H), (255, 255, 255))
_d = ImageDraw.Draw(SCANLINES)
for _y in range(1, H, 2):
    _d.line([(0, _y), (W, _y)], fill=(200, 200, 200))
del _d


def mix(a, b, k):
    return tuple(int(a[i] + (b[i] - a[i]) * k) for i in range(3))


def log(*a):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        mode = "w" if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 200_000 else "a"
        with open(LOG_FILE, mode) as f:
            f.write(time.strftime("%m-%d %H:%M:%S ") + " ".join(str(x) for x in a) + "\n")
    except OSError:
        pass


def read_text(path, default=""):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def wrap(text, font, width):
    lines, cur = [], ""
    chars = max(1, int(width // tl(font, "M")))
    for w in text.split():
        t = (cur + " " + w).strip()
        if tl(font, t) <= width:
            cur = t
            continue
        if cur:
            lines.append(cur)
        tail = (len(w) - 1) // chars * chars
        lines.extend(w[n:n + chars] for n in range(0, tail, chars))
        cur = w[tail:]
    if cur:
        lines.append(cur)
    return lines


def ago(ts, now):
    if not ts:
        return "undated"
    s = now - ts
    if s < 0:
        return "future"
    if s < 60:
        return "now"
    if s < 3600:
        return "%dm" % (s // 60)
    if s < 86400:
        return "%dh" % (s // 3600)
    return "%dd" % (s // 86400)


# ---------------------------------------------------------------------------
# system bits
# ---------------------------------------------------------------------------
def battery():
    for p in glob.glob("/sys/class/power_supply/*/capacity"):
        v = read_text(p)
        if v.isdigit():
            return int(v)
    return None


def plugged():
    return any(read_text(p).lower() in ("charging", "full")
               for p in glob.glob("/sys/class/power_supply/*/status"))


def addresses():
    out = {}
    try:
        txt = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True, timeout=3).stdout
        for line in txt.splitlines():
            p = line.split()
            if len(p) > 3 and p[1] != "lo":
                out.setdefault(p[1], p[3].split("/")[0])
    except (OSError, subprocess.SubprocessError):
        pass
    return out


def sysinfo():
    addrs = addresses()
    wifi = next(((k, v) for k, v in addrs.items() if k.startswith("wl")), None) or \
        next(((k, v) for k, v in addrs.items() if not k.startswith("tailscale")), None)
    ram = 0
    for line in read_text("/proc/meminfo").splitlines():
        if line.startswith("MemTotal:"):
            ram = int(line.split()[1]) // 1024
    return {"cpus": os.cpu_count() or 1, "ram": ram, "bat": battery(), "wifi": wifi,
            "vpn": addrs.get("tailscale0")}


# ---------------------------------------------------------------------------
# news: fetch, parse, sort into categories
# ---------------------------------------------------------------------------
TAG_RE = re.compile(r"<[^>]+>")
SKIP_TITLE = re.compile(r"^ISC Stormcast", re.I)
ISC_DATE_TAIL = re.compile(
    r",?\s*\((?:Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+[A-Z][a-z]{2}\s+\d{1,2}(?:st|nd|rd|th)?\)\s*$"
)
BOILER = re.compile(r"\s*(The post .{0,300} appeared first on .*|Read more.*|Continue reading.*|\[(?:…|\.\.\.)\].*)$", re.I)
ATOM = "{http://www.w3.org/2005/Atom}"
RDF = "{http://www.w3.org/1999/02/22-rdf-syntax-ns#}"
RSS1 = "{http://purl.org/rss/1.0/}"
DC = "{http://purl.org/dc/elements/1.1/}"
CONTENT = "{http://purl.org/rss/1.0/modules/content/}"
XML_BASE = "{http://www.w3.org/XML/1998/namespace}base"
FEED_BYTES = 3_000_000
FEED_DEPTH = 48
FEED_NODES = 50_000
FEED_READ = 16 * 1024
FEED_TIMEOUT = 10
FEED_BODY_TIMEOUT = 30
FEED_WORKERS = 2
TITLE_LIMIT, LINK_LIMIT, ID_LIMIT, SUMMARY_LIMIT = 512, 4096, 4096, 700
FeedResult = namedtuple("FeedResult", "items etag modified checked resolved_url recheck_at", defaults=(None, "", 0))


def clean(s):
    s = html.unescape(s or "")
    s = TAG_RE.sub(" ", s)
    return " ".join(html.unescape(s).split())


def clean_link(u):
    u = (u or "").strip()
    if len(u) > LINK_LIMIT or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in u):
        return ""
    try:
        p = urllib.parse.urlsplit(u)
        if p.scheme not in ("http", "https") or not p.hostname or p.username is not None:
            return ""
        kept = [part for part in p.query.split("&")
                if not urllib.parse.unquote_plus(part.partition("=")[0]).lower().startswith("utm_")]
        return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, "&".join(kept), p.fragment))
    except ValueError:
        return ""


def parse_date(s):
    s = (s or "").strip()
    if not s:
        return 0
    try:
        date = parsedate_to_datetime(s)
    except (TypeError, ValueError, IndexError, OverflowError):
        try:
            date = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return 0
    try:
        return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).timestamp()
    except (ValueError, OSError, OverflowError):
        return 0


def feed_entry(el, tag, base, ns):
    title = link = summary = ident = permalink = ""
    ts = 0
    has_description = False
    for ch in el:
        name = ch.tag
        if name == ns + "title":
            title = clean("".join(ch.itertext()))
        elif name == ns + "link" and not link:
            if ns == ATOM:
                href = ch.get("href", "") if ch.get("rel", "alternate") == "alternate" else ""
            else:
                href = ch.text or ""
            if href.strip():
                try:
                    child_base = urllib.parse.urljoin(base, ch.get(XML_BASE, ""))
                    link = clean_link(urllib.parse.urljoin(child_base, href.strip()))
                except ValueError:
                    continue
        elif name == ATOM + "id" or name == "guid":
            ident = (ch.text or "").strip()
            if name == "guid" and ch.get("isPermaLink", "true").lower() == "true":
                permalink = clean_link(ident)
        elif name == ATOM + "published":
            ts = parse_date(ch.text) or ts
        elif name in ("pubDate", ATOM + "updated", DC + "date", "date") and not ts:
            ts = parse_date(ch.text)
        elif name in (ns + "description", ATOM + "summary", CONTENT + "encoded",
                      "encoded", ATOM + "content", "content") and (not summary or name == "description"):
            description = "".join(ch.itertext())
            has_description |= name == "description" and bool(description.strip())
            if not summary:
                summary = BOILER.sub("", clean(description))[:SUMMARY_LIMIT]
    if not title and not has_description:
        return None
    if tag == "SANS ISC":
        title = ISC_DATE_TAIL.sub("", title)
    row = {"t": title[:TITLE_LIMIT], "l": link or permalink, "s": summary, "ts": ts, "src": tag}
    if ident and len(ident) <= ID_LIMIT:
        row["id"] = ident
    return row


class FeedParser:
    def __init__(self, tag, url):
        self.tag, self.url = tag, url
        self.now = time.time()
        self.recheck_at = 0
        self.path, self.items = [], []
        self.nodes, self.channels = 0, 0
        self.fields, self.nonblank_fields = set(), set()
        self.active_field = None
        self.entry = None
        self.ns = ""
        self.saw_entry = self.valid_entry = False

    def start(self, name, attrs):
        self.path.append(name)
        self.nodes += 1
        if len(self.path) > FEED_DEPTH or self.nodes > FEED_NODES:
            raise ValueError("feed XML is too complex")
        path = tuple(self.path)
        if len(path) == 1:
            self.root_base = urllib.parse.urljoin(self.url, attrs.get(XML_BASE, ""))
            if name == "rss":
                self.channel_path = ("rss", "channel")
                self.entry_path = self.channel_path + ("item",)
                self.required = {"title", "link", "description"}
            elif name == RDF + "RDF":
                self.ns = RSS1
                self.channel_path = (name, RSS1 + "channel")
                self.entry_path = (name, RSS1 + "item")
                self.required = {RSS1 + key for key in ("title", "link", "description", "items")}
            elif name == ATOM + "feed":
                self.ns = ATOM
                self.channel_path = path
                self.entry_path = (name, ATOM + "entry")
                self.required = {ATOM + key for key in ("title", "id", "updated")}
                self.channels = 1
            else:
                raise ValueError("unexpected feed root")
            self.channel_base = self.root_base
        elif path == self.channel_path:
            self.channels += 1
            self.channel_base = urllib.parse.urljoin(self.root_base, attrs.get(XML_BASE, ""))
        elif path[:-1] == self.channel_path and name in self.required:
            self.fields.add(name)
            self.active_field = name

        if path == self.entry_path:
            self.saw_entry = True
            self.entry = ET.TreeBuilder()
            parent_base = self.root_base if self.ns == RSS1 else self.channel_base
            self.entry_base = urllib.parse.urljoin(parent_base, attrs.get(XML_BASE, ""))
        if self.entry is not None:
            self.entry.start(name, attrs)

    def data(self, data):
        if self.active_field and data.strip():
            self.nonblank_fields.add(self.active_field)
            self.active_field = None
        if self.entry is not None:
            self.entry.data(data)

    def end(self, name):
        if self.entry is not None:
            self.entry.end(name)
            if tuple(self.path) == self.entry_path:
                row = feed_entry(self.entry.close(), self.tag, self.entry_base, self.ns)
                if row is not None:
                    self.valid_entry = True
                    if row["t"] and not SKIP_TITLE.match(row["t"]):
                        # A feed can be oldest first or have pinned posts. Bound the
                        # retained list without assuming anything about XML order.
                        self.items.append(row)
                        kept = merge(self.items, self.now)[:PER_FEED]
                        # A scheduled article outside the cache can become the lead
                        # without changing the publisher's ETag.
                        if len(kept) < len(self.items):
                            for item in self.items:
                                stamp = item["ts"]
                                if stamp > self.now and item not in kept:
                                    self.recheck_at = min(self.recheck_at or stamp, stamp)
                        self.items = kept
                self.entry = None
        if self.active_field == name and len(self.path) == len(self.channel_path) + 1:
            self.active_field = None
        self.path.pop()

    def doctype(self, *_):
        raise ValueError("feed XML declarations with a DTD are unsupported")

    def close(self):
        if self.channels != 1 or self.fields != self.required:
            raise ValueError("missing feed channel or required metadata")
        if self.saw_entry and not self.valid_entry:
            raise ValueError("feed entries have no readable title or description")
        if not self.items and not (self.required - {RSS1 + "items"}) <= self.nonblank_fields:
            raise ValueError("empty feed has blank channel metadata")
        return self.items

    def parse(self, read, content_length=None, deadline=None):
        parser = ET.XMLParser(target=self)
        if content_length is not None and not 0 <= content_length <= FEED_BYTES:
            raise ValueError("feed exceeds body size limit")
        received = 0
        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("feed body timed out")
            chunk = read(min(FEED_READ, FEED_BYTES - received + 1))
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("feed body timed out")
            received += len(chunk)
            if received > FEED_BYTES:
                raise ValueError("feed exceeds body size limit")
            if not chunk:
                break
            parser.feed(chunk)
        if content_length is not None and received != content_length:
            raise ValueError("incomplete feed body")
        return parser.close()


def parse_feed_stream(read, tag, url="", content_length=None, deadline=None):
    return FeedParser(tag, url).parse(read, content_length, deadline)


def parse_feed(data, tag, url=""):
    stream = io.StringIO(data) if isinstance(data, str) else io.BytesIO(data)
    return parse_feed_stream(stream.read, tag, url)


def header_value(value):
    if isinstance(value, str) and len(value) <= 1024 and all(" " <= c <= "ÿ" and c != "\x7f" for c in value):
        return value
    return ""


class FeedRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, validator_url, validators):
        self.validator_url, self.validators = validator_url, validators

    def add_validators(self, request):
        if request.full_url == self.validator_url:
            for name, value in self.validators.items():
                request.add_unredirected_header(name, value)

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        request = super().redirect_request(req, fp, code, msg, headers, newurl)
        if request is not None:
            self.add_validators(request)
        return request

    def http_error_302(self, req, fp, code, msg, headers):
        # urllib drains the redirect response before opening the next URL.
        fp.close()
        return super().http_error_302(req, fp, code, msg, headers)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def fetch_feed(tag, url, etag="", modified="", resolved_url=None):
    headers = {"User-Agent": UA, "Accept": "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5"}
    validators = {header: value for header, value in (("If-None-Match", etag), ("If-Modified-Since", modified))
                  if value}
    validator_url = url if resolved_url is None else resolved_url
    redirects = FeedRedirect(validator_url, validators)
    req = urllib.request.Request(url, headers=headers)
    redirects.add_validators(req)
    try:
        with urllib.request.build_opener(redirects).open(req, timeout=FEED_TIMEOUT) as response:
            if response.status != 200:
                raise ValueError("unexpected feed HTTP status %s" % response.status)
            checked = time.time()
            length = response.headers.get("Content-Length")
            feed = FeedParser(tag, response.url)
            items = feed.parse(response.read1, int(length) if length is not None and not response.chunked else None,
                               time.monotonic() + FEED_BODY_TIMEOUT)
            return FeedResult(items, header_value(response.headers.get("ETag")),
                              header_value(response.headers.get("Last-Modified")), checked, response.url, feed.recheck_at)
    except urllib.error.HTTPError as error:
        with error:
            if error.code != 304 or not validators or error.url != validator_url:
                raise
            return FeedResult(None, header_value(error.headers.get("ETag")) or etag,
                              header_value(error.headers.get("Last-Modified")) or modified, time.time(), error.url)


def fetch_safe(request):
    try:
        return fetch_feed(*request)
    except (OSError, ValueError, ET.ParseError, http.client.HTTPException, MemoryError) as e:
        log("feed", request[0], type(e).__name__, e)
        return None


def fetch_all(requests):
    jobs = iter(enumerate(requests))
    job_lock = threading.Lock()
    responses = [None] * len(requests)

    def worker():
        while True:
            with job_lock:
                job = next(jobs, None)
            if job is None:
                return
            index, request = job
            responses[index] = fetch_safe(request)

    # Daemon workers let quitting the UI end a stalled network request.
    workers = [threading.Thread(target=worker, daemon=True) for _ in range(min(FEED_WORKERS, len(requests)))]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join()
    return responses


def merge(rows, now):
    """Keep the newest copy per publisher. Out-of-window rows only fill spare slots."""
    items, seen = [], set()
    for it in sorted(rows, key=lambda i: (not visible_story(i, now), -i["ts"])):
        keys = {(it["src"], kind, value) for kind, value in (("id", it.get("id")), ("link", it["l"])) if value}
        if seen.isdisjoint(keys):
            items.append(it)
        seen.update(keys)
    return items


# Grouping across publishers
DUP_STOP = set("""a about after again against all also amid an and any are around as at be because been before
being between both but by can could did do does doing down during each even few for from further had has have having
he her here him his how however i if in into is it its just last like made make many may me might more most much must
my new news no nor not now of off on once one only or other our out over own per said same say says she should since
so some such than that the their them then there these they this those through to too two under until up upon us use
used uses using very via was way we week well were what when where which while who whom why will with within without
would year years yet you your security cyber cybersecurity hacker hackers hack hacking attack attacks attacker
attackers threat threats actor actors flaw flaws bug bugs vulnerability vulnerabilities vulnerable data user users
report reports reported researchers research warn warns warned million millions company companies organization
organizations firm firms customers customer people government according including include includes allow allows
allowed potentially software post appeared first read more""".split())


# capitalised in Title Case headlines, but no help in telling stories apart (stems, first 6 letters)
GENERIC = set("""day days zero three four five first time critic active exploi breach malwar ransom phishi fake
patch patche update warnin alert agents agent tools access accoun creden group gang networ system server plugin
cloud store mobile device email market campai disclo hijack steal stolen spywar backdo botnet state world global
online pressu indust reacti target expose leak leaked secret action notice""".split())


def _toks(text):
    """the words that matter, crudely stemmed (first 6 letters)"""
    out = set()
    for w in re.findall(r"[a-z0-9]+", text.lower()):
        if w not in DUP_STOP and (len(w) >= 3 or w.isdigit()):
            out.add(w if w.isdigit() else w[:6])
    return out


def _cap_toks(title):
    return _toks(" ".join(w for w in re.findall(r"[A-Za-z0-9]+", title) if w[0].isupper()))


CVE = re.compile(r"\bCVE-\d{4}-\d{4,}\b", re.I)
ROUNDUP = re.compile(r"^[\W_]*(?:(?:daily|weekly|security|cybersecurity)\s+)*(?:recap|round[ -]?up)\b", re.I)


def cluster(items):
    """Group coverage of one story, keeping one article per publisher."""
    n = len(items)
    title = [_toks(i["t"]) for i in items]
    full = [t | _toks(" ".join(i["s"].split()[:50])) for t, i in zip(title, items)]
    caps = [_cap_toks(i["t"]) for i in items]
    cves = [set(CVE.findall(i["t"].upper())) for i in items]
    titles = [i["t"].casefold() for i in items]
    bulletin_ids = []
    for ids, item in zip(cves, items):
        mentions = ids or set(CVE.findall(item["s"].upper()))
        bulletin_ids.append(next(iter(mentions)) if len(mentions) == 1 else None)
    roundup = [bool(ROUNDUP.match(t)) for t in titles]
    df = Counter(w for f in full for w in f)
    idf = {w: math.log(max(n, 2) / c) for w, c in df.items()}
    weight = [sum(idf[w] for w in t) for t in title]

    def same(a, b, need):
        ta, tb = items[a]["ts"], items[b]["ts"]
        if ta and tb and abs(ta - tb) > 2 * DAY:
            return 0.0
        if roundup[a] != roundup[b]:
            return 0.0
        if items[a]["l"] and items[a]["l"] == items[b]["l"]:
            return 1.0
        if ta and tb and titles[a] == titles[b]:
            return 1.0
        if roundup[a]:
            return 0.0
        if len(cves[a]) == 1 and cves[a] == cves[b]:
            return 1.0
        ab, ba = title[a] & full[b], title[b] & full[a]
        if len(ab | ba) < 2:
            return 0.0
        # In a small feed set, shared terms can all have zero weight.
        if (not weight[a] and not weight[b] and ab == title[a] and ba == title[b]
                and title[a] - title[b] and title[b] - title[a]):
            return 1.0
        cov = max(sum(idf[w] for w in ab) / (weight[a] or 1.0),
                  sum(idf[w] for w in ba) / (weight[b] or 1.0))
        named = any(df[w] <= 6 and w not in GENERIC for w in caps[a] & caps[b])
        return cov if cov >= 0.75 or (named and cov >= need) else 0.0

    def conflict(a, b):
        if cves[a] and cves[b]:
            return cves[a].isdisjoint(cves[b])
        return bool(bulletin_ids[a] and bulletin_ids[b] and bulletin_ids[a] != bulletin_ids[b])

    groups = []
    for i in range(n):
        best, best_cov = None, 0.0
        src = items[i]["src"]
        for members, sources in groups:
            # An article without an ID must not bridge two different bulletins.
            if src in sources or any(conflict(i, j) for j in members):
                continue
            coverage = same(i, members[0], 0.4)
            if not coverage:
                coverage = max((same(i, j, 0.6) for j in members[1:]), default=0.0)
            if coverage > best_cov:
                best, best_cov = (members, sources), coverage
        if best is None:
            groups.append(([i], {src}))
        else:
            members, sources = best
            members.append(i)
            sources.add(src)
    out = []
    for members, _ in groups:
        head = items[members[0]]
        head["alts"] = [{k: items[j][k] for k in ("src", "t", "l", "ts", "id") if k in items[j]}
                        for j in members[1:]]
        head["n"] = len(members)
        out.append(head)
    return out


# name, badge, colour, threat weight, nib's mood, keywords ("word*" = starts with).
# A story gets the first category that matches; its threat weight is the highest of all that match.
CATS = (
    ("0day", "0-DAY", RED, 3.0, "alert", ("zero day*", "0 day*", "zeroday*")),
    ("exploit", "EXPLOITED", RED, 2.5, "alert", (
        "exploited", "active exploitation", "exploitation confirmed", "exploitation observed",
        "attackers exploit*", "hackers exploit*", "criminals exploit*", "actors exploit*",
        "attackers are exploiting", "hackers are exploiting")),
    ("ransom", "RANSOM", RED, 2.0, "alert", ("ransom*", "extort*")),
    ("crit", "CRITICAL", RED, 2.0, "alert", (
        "critical", "remote code execution", "rce", "emergency", "maximum severity", "max severity", "cvss 10",
        "wormable")),
    ("breach", "BREACH", AMBER, 1.5, "worried", (
        "breach*", "leak*", "exposed", "stole*", "steal*", "theft", "compromised", "hacked")),
    ("malware", "MALWARE", AMBER, 1.0, "worried", (
        "malware", "trojan*", "botnet*", "backdoor*", "stealer*", "infostealer*", "spyware", "rootkit*", "worm",
        "loader", "rat", "wiper*", "malicious", "cryptominer*", "skimm*")),
    ("phish", "PHISH", AMBER, 1.0, "worried", (
        "phish*", "scam*", "smishing", "fraud*", "social engineering", "fake", "impersonat*", "clickfix")),
    ("law", "BUSTED", CYAN, 0.0, "happy", (
        "arrest*", "charged", "sentenced", "seize*", "seizure", "takedown", "dismantl*", "extradit*", "pleads guilty",
        "plead guilty", "indict*", "convicted", "prison", "jail*")),
    ("squid", "SQUID", PINK, 0.0, "happy", ("squid*",)),
    ("apple", "APPLE", INK, 0.0, "happy", (
        "apple", "iphone*", "ios", "ipados", "ipad*", "macos", "mac", "safari", "webkit", "airdrop", "icloud")),
    ("radio", "RF/HW", CYAN, 0.0, "happy", (
        "flipper", "bluetooth", "wi fi", "wifi", "rfid", "nfc", "lora*", "sdr", "key fob*", "keyfob*", "radio",
        "satellite*", "car", "cars", "vehicle*", "iot", "router*", "firmware", "hardware", "esp32", "raspberry pi",
        "drone*", "gps", "plc*")),
    ("ai", "AI", CYAN, 0.0, "happy", (
        "ai", "llm*", "chatgpt", "claude", "openai", "anthropic", "gemini", "copilot", "deepfake*", "agentic", "genai",
        "prompt injection", "mcp", "chatbot*")),
    ("win", "WINDOWS", CYAN, 0.5, "idle", (
        "windows", "microsoft", "exchange", "outlook", "patch tuesday", "azure", "active directory", "sharepoint")),
    ("crypto", "CRYPTO", CYAN, 0.5, "happy", (
        "cryptograph*", "encrypt*", "decrypt*", "quantum", "pqc", "post quantum", "certificate*", "certs", "tls",
        "ssl", "p 256")),
    ("vuln", "VULN", AMBER, 1.0, "worried", (
        "bug*", "flaw*", "vulnerab*", "weakness*", "cve", "security hole*", "at risk")),
    ("attack", "ATTACK", AMBER, 1.0, "worried", (
        "cyberattack*", "cyber attack*", "attack*", "hit by", "outage*", "ddos", "incident", "breached")),
    ("patch", "PATCH", G, 0.5, "idle", ("patch*", "update*", "fix*", "advisory", "advisories")),
)
CAT = {c[0]: c for c in CATS}

LINES = {
    "0day": ["which versions are affected?", "let's read the vendor advisory.",
             "zero-day. scariest two words in infosec.", "red alert. check if you run this.",
             "is there a fix yet?", "zero days since the last zero-day.",
             "my coffee just got cold.", "press enter. let's read it."],
    "exploit": ["when did they first see it?", "check the dates on this one.",
                "what did the logs show?", "this went from 'oops' to 'uh oh' fast.",
                "i want the timeline.", "which systems were affected?"],
    "ransom": ["ransomware again. offline backups win.", "test your backups. restore one for real.",
               "pay the ransom? nah. backups, friend.", "files locked, coffee spilled, bad day.",
               "3-2-1 backups. say it with me.", "ransomware gangs never take a day off.",
               "encrypting other people's stuff: rude."],
    "crit": ["critical bug. update when you can.", "this one's a big deal. patch it.", "severity: yikes.",
             "cvss score: spicy.", "drop what you're doing. kind of.", "critical means critical. go update."],
    "breach": ["maybe rotate that password.", "another leak. turn on 2fa everywhere.",
               "check haveibeenpwned.com later.", "password manager time.", "your data, now in more places!",
               "expect phishing that uses this leak.", "freeze your credit. it's free.",
               "they had one job: keep the data in."],
    "malware": ["nasty. keep stuff updated.", "official app stores only, ok?", "sketchy download = bad day.",
                "malware season never ends.", "free and too good? it's bait.", "creepy crawlies in the code.",
                "scan it before you run it."],
    "phish": ["check the sender twice. click once.", "urgent + link = probably a trap.",
              "when in doubt, type the url yourself.", "nobody legit asks for passwords by email.",
              "smells phishy to me.", "hover before you click. always."],
    "law": ["busted. the logs always remember.", "opsec failure, probably.",
            "and they were never seen online again.", "crime doesn't pay. not for long anyway.",
            "somebody forgot their opsec.", "handcuffs.exe has finished running."],
    "squid": ["squid friday! best tradition in infosec.", "the squid post. all is right with the world.",
              "tentacles detected. weekend incoming."],
    "apple": ["apple news. check your iphone for updates.", "settings > general > software update. go.",
              "your macbooks might want this too.", "fruit company problems.",
              "iphone, ipad, mac... update all the things."],
    "radio": ["ooh, radio stuff. your flipper would love this.", "hardware hacking! my favorite.",
              "rf nerds unite.", "antennas out. let's go.", "hardware bugs: the ones you can touch.",
              "this is why the cardputer exists."],
    "ai": ["hey, that's my department.", "ai news. i promise i'm one of the good ones.",
           "robots behaving badly. not me though.", "i read this one very carefully. for reasons.",
           "my distant cousins are up to something.", "even ai needs a security team.",
           "please don't give the robots root."],
    "win": ["your windows box may want this.", "patch tuesday energy.", "windows update: the eternal reboot.",
            "the mainframe might want this patch.", "microsoft again. reboot pending."],
    "crypto": ["math is load-bearing. who knew.", "crypto news (the math kind, not coins).",
               "quantum is coming for your keys. eventually.", "keys, certs and curves. my kind of drama.",
               "encryption: still the best idea ever."],
    "vuln": ["bugs. patch when the fix lands.", "another day, another cve.", "check if you run this. then patch.",
             "every app has bugs. some have more.", "the bug hunters are busy this week.",
             "add it to the patch list."],
    "attack": ["someone's having a rough day.", "incident response, assemble.", "hope they had a plan b.",
               "the it team is on its fifth coffee.", "outage today, postmortem tomorrow.",
               "sending good vibes to the defenders."],
    "patch": ["patches out. future you says thanks.", "update day. grab a coffee.", "update, reboot, relax.",
              "the boring fix is the best fix."],
    None: ["logged. stay curious.", "interesting. filing that away.", "reading the feeds so you don't have to.",
           "noted. the internet is wild.", "want the deep dive? ask me in clawputer.",
           "hmm. keeping an eye on this one.", "huh. didn't see that coming.",
           "the internet never sleeps. neither do i.", "adding this to my ponder pile.",
           "spicy. press enter for the full story.", "tell me more, internet.",
           "this one's a rabbit hole. go in?", "infosec never gets boring."],
}
# A revision under the same article ID can change the tag. The cache also
# contains older lines that asserted exploitation without evidence.
NOTE_CATEGORY = {line: category for category, lines in LINES.items() if category for line in lines}
RETIRED_NOTES = {
    "exploited in the wild. don't wait on this one.", "the bad guys found it first. again.",
    "being exploited right now. patch it.", "attackers are already on this one.",
    "exploited = not theoretical anymore.", "the exploit is out. the clock is ticking.",
}

# lines built from the headline itself. {x} = the company / product it names, {n} = a big number in it
TPL_BAD = ["{x}, again? someone get them a coffee.", "thoughts and patches to the {x} folks.",
           "if you use {x}, today's update day.", "{x} is having a week.", "adding {x} to my threat diary.",
           "big day for {x}. not the good kind.", "{x}? oof.", "keep an eye on {x} for a bit.",
           "the {x} security team: not sleeping tonight."]
TPL_OK = ["{x} in the news. i'm intrigued.", "ooh, {x}. tell me more.", "noted: {x}. filed away.",
          "interesting move from {x}.", "{x} again. they're everywhere.", "{x} news. let's see where it goes."]
NUM_LINES = ["{n}? that's a big number.", "{n}. counting is scary sometimes.",
             "i counted. it's {n}. (i didn't count.)", "{n}?! big number energy."]
COVER_LINES = ["{k} outlets on this one. it's big.", "everyone's on this. {k} sources so far.",
               "{k} sources agree: this matters.", "the whole feed is talking about this one."]
SOURCE_LINES = {
    "KREBS": ["krebs dug this one up. always worth a read.", "brian krebs is on the case."],
    "SCHNEIER": ["bruce has thoughts. bruce always has thoughts.", "schneier's blog: where crypto meets squid."],
    "SANS ISC": ["the isc handlers never sleep.", "a sans diary entry. nerdy in the best way."],
    "THE REGISTER": ["the register's headlines are an art form.", "el reg brings the puns again."],
    "BLEEPINGCOMPUTER": ["bleepingcomputer is on it, as always."],
    "THE HACKER NEWS": ["the hacker news, coming in hot."],
    "DARK READING": ["dark reading, light skimming."],
    "SECURITYWEEK": ["securityweek has the details."],
    "THE RECORD": ["the record keeps the record. heh."],
}
NUMBER_WORDS = {2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}
# now and then nib notices you instead of the story
MILESTONES = {20: "20 stories in. you're on a roll.", 40: "40 headlines! you read faster than i do.",
              60: "60 stories. hydrate, operator.", 80: "80 headlines. you're a threat analyst now."}
ALL_SEEN = "that's all of them. i'll check again soon."
NIGHT_LINES = ["it's late. one more headline, then bed?", "night shift crew, represent.",
               "the hackers are up late. so are you, huh?"]
PET_LINES = ["hehe. ok, back to work.", "<3 you're my favorite operator.", "careful, i'm ticklish in hex.",
             "affection logged. no anomalies.", "purring in binary: 01110000", "hood scritches are the best.",
             "best part of my shift, honestly.", "aww. my threat level just dropped.",
             "petting detected. morale +10.", "ok but did you patch your stuff today?"]
PET_SPAM = ["ok ok, i'm blushing in hex.", "pet overflow error. please hold.",
            "at this rate i'll never finish the news."]
HACK_TARGETS = ["THE MAINFRAME", "SATELLITE UPLINK", "SMART FRIDGE", "GRANDMA'S PRINTER", "THE CLOUD (LITERALLY)",
                "TOASTER-NET", "THE MOON"]
THREAT_NAMES = ["", "LOW", "GUARDED", "ELEVATED", "HIGH", "SEVERE"]
THREAT_COLORS = [G, G, G, AMBER, ORANGE, RED]
MOOD_WORD = {"idle": "ONLINE", "read": "READING", "alert": "ALERT!", "worried": "HMM...", "happy": "STOKED",
             "love": "<3 <3", "sleep": "ZZZ"}


UNCONFIRMED_EXPLOIT = re.compile(
    r"\b(?:no|not|never|without|may|might|could|can|potentially|possibly)"
    r"(?: (?:be|being|been|have|actively|active|currently|known|yet|confirmed|observed|any|signs|evidence|of|"
    r"that|it|has|had|was|were|are|is|believed|to)){0,8} exploit[a-z]*\b"
)
UNCONFIRMED_ZERO_DAY = re.compile(
    r"\b(?:not (?:an? )?(?:(?:known|confirmed) )?|no (?:(?:known|confirmed) )?|"
    r"(?:no|without) (?:signs|evidence) of (?:an? )?(?:(?!and |or |but |while |that )[a-z0-9]+ ){0,2})"
    r"(?:zero days?|0 days?|zerodays?)\b"
)


def categorize(it):
    norm = " " + re.sub(r"[^a-z0-9]+", " ", it["t"].lower()) + " "
    norm = norm.replace(" critical infrastructure ", " infrastructure ")
    hits = []
    for c in CATS:
        text = norm
        if c[0] == "0day":
            text = UNCONFIRMED_ZERO_DAY.sub(" ", norm)
        elif c[0] == "exploit":
            text = UNCONFIRMED_EXPLOIT.sub(" ", norm)
        for kw in c[5]:
            if (" " + kw[:-1]) in text if kw.endswith("*") else (" " + kw + " ") in text:
                hits.append(c[0])
                break
    it["cat"] = hits[0] if hits else None
    it["w"] = max((CAT[h][3] for h in hits), default=0.0)
    return it


def threat_level(items, now):
    recent = []
    for item in items:
        weights = (row["w"] for row in (item, *item.get("alts", ()))
                   if row["ts"] and 0 <= now - row["ts"] < DAY)
        weight = max(weights, default=None)
        if weight is not None:
            recent.append(weight)
    if not recent:
        return None
    avg = sum(recent) / len(recent)
    for lvl, lim in ((1, 0.5), (2, 0.8), (3, 1.15), (4, 1.5)):
        if avg < lim:
            return lvl
    return 5


# Story comments
VENDORS = ("Microsoft", "Windows", "Google", "Chrome", "Android", "Apple", "iPhone", "macOS", "iOS", "Mozilla",
           "Firefox", "Amazon", "AWS", "Oracle", "Cisco", "Fortinet", "FortiGate", "Ivanti", "Palo Alto",
           "SonicWall", "Citrix", "VMware", "Linux", "GitHub", "GitLab", "npm", "PyPI", "Docker", "Kubernetes",
           "WordPress", "Jenkins", "JetBrains", "TeamCity", "Atlassian", "Confluence", "Jira", "Veeam", "Salesforce",
           "Okta", "Cloudflare", "Meta", "Facebook", "Instagram", "WhatsApp", "Telegram", "Discord", "Roblox",
           "YouTube", "TikTok", "OpenAI", "ChatGPT", "Anthropic", "Claude", "Gemini", "Copilot", "Samsung",
           "Qualcomm", "Nvidia", "Zoom", "Slack", "Dropbox", "Adobe", "SAP", "Juniper", "Zyxel", "Netgear", "TP-Link",
           "D-Link", "ASUS", "Synology", "QNAP", "Starlink", "Tesla", "Flipper", "Steam", "Xbox", "PlayStation",
           "Nintendo", "Uber", "DoorDash", "PayPal", "Coinbase", "Binance", "Ubiquiti", "OpenSSH", "OpenSSL",
           "Outlook", "SharePoint", "Azure", "Safari", "WebKit", "MOVEit", "Snowflake", "Ticketmaster", "Kaspersky",
           "CrowdStrike", "SentinelOne", "Sophos", "ESET", "Acronis", "Hugging Face", "Alibaba", "Foxconn", "Huawei",
           "Xiaomi", "Lenovo", "Dell", "Woolworths")
_VENDOR_RE = re.compile(r"(?<![\w-])(" + "|".join(re.escape(v) for v in sorted(VENDORS, key=len, reverse=True))
                        + r")(?![\w-])")
NOT_NAMES = set("""AI CEO CTO CISO CISA FBI NSA UK US USA EU IT OT VPN DNS API APIS PLC PLCS RCE CVE SQL XSS NFC
RFID IOT DDOS MFA 2FA SMS PDF USB OS LLM LLMS GPS TLS SSL CA PQC DOJ SEC FTC FCC NIST ICS HR RAT APT FUD SSH ID PII
SMB VS QR UN NATO IP URL HTTP HTTPS EDR XDR SOC SIEM ZERO DAY WHM NEW AND THE FOR""".split())


def subject(title):
    """the company / product a headline is about, if it names one"""
    m = _VENDOR_RE.search(title)
    if m:
        return m.group(1)
    for w in re.findall(r"[A-Za-z0-9][\w.\-]*[A-Za-z0-9]", title):
        bare = re.sub(r"[.\-]", "", w)
        if bare.upper() in NOT_NAMES or bare.upper().startswith("CVE"):
            continue
        if re.search(r"[a-z][A-Z]", w) or (bare.isalpha() and bare.isupper() and len(bare) >= 4) or \
                (len(bare) >= 3 and re.search(r"[A-Za-z]-?\d|\d-?[A-Za-z]", w)):
            return w            # CamelCase (TeamCity), long all-caps (CODESYS), letters+digits (P-256, Log4j)
    return None


def big_number(title):
    for m in re.finditer(r"(?<![\w.,$])(\d{1,3}(?:,\d{3})+|\d{4,})(?![\w.,])", title):
        if not re.fullmatch(r"(19|20)\d\d", m.group(1)):        # not a year
            return m.group(1)
    return None


def link_key(it):
    return "%s\x1flink\x1f%s" % (it["src"], it["l"]) if it["l"] else None


def skey(it):
    if it.get("id"):
        return "%s\x1fid\x1f%s" % (it["src"], it["id"])
    if it["l"]:
        return link_key(it)
    return "%s\x1ftitle\x1f%s\x1f%s" % (it["src"], it["t"].casefold(), it.get("ts", 0))


def note_candidates(it):
    """-> [(key, text, weight)]. key: the line or template, so a template isn't overused with new names"""
    cat = it["cat"]
    bad = cat is not None and CAT[cat][4] in ("alert", "worried")
    out = [(t, t, 3) for t in LINES.get(cat, [])] + [(t, t, 1) for t in LINES[None]]
    x = subject(it["t"])
    if x:
        out += [(t, t.format(x=x), 2) for t in (TPL_BAD if bad else TPL_OK)]
    num = big_number(it["t"])
    if num:
        out += [(t, t.format(n=num), 2) for t in NUM_LINES]
    if it.get("n", 1) >= 2:
        out += [(t, t.format(k=NUMBER_WORDS.get(it["n"], str(it["n"]))), 4) for t in COVER_LINES]
    out += [(t, t, 1) for t in SOURCE_LINES.get(it["src"], [])]
    return out


def assign_notes(items, notes):
    """Gives each story nib's comment on it. No line (or template) repeats until every fitting one has been
    used, and a story keeps its comment across refreshes. notes: story key -> [text, key]."""
    rnd = random.Random()
    width = X1 - NOTE_X
    used = Counter(v[1] for k, v in notes.items() if isinstance(v, list) and len(v) == 2)
    for it in reversed(items):                          # oldest first
        k = skey(it)
        v = next((notes[key] for row in (it, *it["alts"])
                  for key in (skey(row), link_key(row), row["l"] or row["t"]) if key in notes), None)
        if (not isinstance(v, list) or len(v) != 2 or v[1] in RETIRED_NOTES
                or NOTE_CATEGORY.get(v[1], it["cat"]) != it["cat"]):
            cands = [c for c in note_candidates(it) if len(wrap(c[1], F_TEXT, width)) <= 2] or \
                [(t, t, 1) for t in LINES[None]]
            least = min(used[c[0]] for c in cands)
            pool = [c for c in cands if used[c[0]] == least]
            pick = rnd.choices(pool, [c[2] for c in pool])[0]
            v = [pick[1], pick[0]]
            used[pick[0]] += 1
        notes[k] = v
        it["note"] = v[0]


def visible_story(it, now):
    return not it["ts"] or 0 <= now - it["ts"] < STORY_AGE


def build_view(raw, notes, now=None):
    now = time.time() if now is None else now
    recent = (it for it in raw if visible_story(it, now))
    items = cluster([dict(it) for it in merge(recent, now)])[:MAX_ITEMS]
    for it in items:
        categorize(it)
        for alt in it["alts"]:
            categorize(alt)
    assign_notes(items, notes)
    return items


CACHE_SCHEMA = 2
CACHE_BYTES = 4_000_000
CONF_BYTES = 65_536


def read_json(path, byte_limit):
    with open(path, "rb") as f:
        size = os.fstat(f.fileno()).st_size
        if size > byte_limit:
            raise ValueError("JSON file exceeds size limit")
        data = f.read(size + 1)
    if len(data) != size:
        raise ValueError("JSON file changed during read")
    return json.loads(data)


def write_json(path, data, byte_limit):
    parent = os.path.dirname(path) or "."
    os.makedirs(parent, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=parent, prefix="." + os.path.basename(path) + ".",
                                         mode="w", encoding="utf-8", delete=False) as f:
            temp = f.name
            json.dump(data, f, ensure_ascii=False, allow_nan=False)
            f.flush()
            if os.fstat(f.fileno()).st_size > byte_limit:
                raise ValueError("JSON file exceeds size limit")
            os.fsync(f.fileno())
        os.replace(temp, path)
        temp = None
    finally:
        if temp is not None:
            os.unlink(temp)


def valid_stamp(value):
    return type(value) in (int, float) and 0 <= value <= 253402300799


def valid_snapshot_times(entry, now):
    checked, downloaded = entry.get("checked"), entry.get("downloaded")
    return valid_stamp(checked) and valid_stamp(downloaded) and downloaded <= checked <= now


def valid_text(value, limit):
    return isinstance(value, str) and len(value) <= limit and not re.search(r"[\ud800-\udfff]", value)


def cache_row(row, tag):
    if not isinstance(row, dict) or row.get("src") != tag or not valid_stamp(row.get("ts")):
        return None
    title = row.get("t")
    if not isinstance(title, str) or not title:
        return None
    title = title[:TITLE_LIMIT]
    if not (valid_text(title, TITLE_LIMIT) and valid_text(row.get("l"), LINK_LIMIT)
            and valid_text(row.get("s"), SUMMARY_LIMIT)):
        return None
    keep = {k: row[k] for k in ("t", "l", "s", "ts", "src")}
    keep["t"] = title
    keep["l"] = clean_link(keep["l"])
    if row.get("id") and valid_text(row["id"], ID_LIMIT):
        keep["id"] = row["id"]
    return keep


def publisher_snapshot(url, items, checked=0, etag="", modified="", downloaded=None, resolved_url="", recheck_at=0):
    return {"url": url, "items": items, "checked": checked, "etag": etag, "modified": modified,
            "downloaded": checked if downloaded is None else downloaded, "resolved_url": resolved_url,
            "recheck_at": recheck_at}


def raw_rows(snapshots):
    return [row for tag, _ in FEEDS for row in snapshots.get(tag, {}).get("items", ())]


def load_cache():
    try:
        data = read_json(CACHE_FILE, CACHE_BYTES)
    except (OSError, ValueError, RecursionError):
        return {}, {}
    if not isinstance(data, dict):
        return {}, {}

    snapshots = {}
    now = time.time()
    if data.get("schema") == CACHE_SCHEMA and isinstance(data.get("feeds"), dict):
        for tag, url in FEEDS:
            entry = data["feeds"].get(tag)
            if not isinstance(entry, dict) or entry.get("url") != url or not isinstance(entry.get("items"), list):
                continue
            rows = [cache_row(row, tag) for row in entry["items"][:PER_FEED]]
            # Older releases stopped at the first 12 entries. Keep those for
            # offline use, but a 304 cannot recover articles beyond that cutoff.
            truncated = len(rows) == PER_FEED and (data.get("feed_order") != "newest" or "recheck_at" not in entry)
            recheck_at = entry.get("recheck_at", 0)
            if (truncated or None in rows or len(entry["items"]) > PER_FEED
                    or not valid_snapshot_times(entry, now) or not valid_stamp(recheck_at)):
                snapshots[tag] = publisher_snapshot(url, [row for row in rows if row is not None])
            else:
                resolved_url = entry.get("resolved_url", "")
                if not valid_text(resolved_url, LINK_LIMIT) or not clean_link(resolved_url):
                    resolved_url = ""
                snapshots[tag] = publisher_snapshot(url, rows, entry["checked"], header_value(entry.get("etag")),
                                                     header_value(entry.get("modified")), entry["downloaded"],
                                                     resolved_url, recheck_at)
    elif "schema" not in data and isinstance(data.get("items"), list):
        for tag, url in FEEDS:
            valid = (row for item in data["items"] if (row := cache_row(item, tag)) is not None)
            rows = merge(valid, now)[:PER_FEED]
            if rows:
                snapshots[tag] = publisher_snapshot(url, rows)
    else:
        return {}, {}

    notes = data.get("notes")
    if not isinstance(notes, dict):
        notes = {}
    notes = {key: note for key, note in notes.items()
             if valid_text(key, ID_LIMIT + 100) and isinstance(note, list) and len(note) == 2
             and all(valid_text(line, TITLE_LIMIT) for line in note)}
    return snapshots, keep_notes(raw_rows(snapshots), notes)


def load_conf():
    try:
        conf = read_json(CONF_FILE, CONF_BYTES)
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(conf, dict):
        return {}
    if "scanlines" in conf and type(conf["scanlines"]) is not bool:
        conf.pop("scanlines")
    return conf


def save_conf(conf):
    try:
        write_json(CONF_FILE, conf, CONF_BYTES)
    except (OSError, ValueError) as e:
        log("conf", e)


def keep_notes(rows, notes):
    keys = {key for row in rows for key in (skey(row), link_key(row), row["l"] or row["t"]) if key}
    return {key: note for key, note in notes.items() if key in keys}


def save_cache(snapshots, notes):
    try:
        os.makedirs(CACHE_DIR, exist_ok=True)
        # The UI and --fetch can run at the same time. Keep the newest checked copy of each source.
        with open(CACHE_FILE + ".lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            saved, saved_notes = load_cache()
            now = time.time()
            for tag, entry in snapshots.items():
                if not valid_snapshot_times(entry, now):
                    continue
                previous = saved.get(tag)
                # A 304 can recheck an old download while the other process fetches a new one.
                if previous is None or (entry["downloaded"], entry["checked"]) >= (
                        previous["downloaded"], previous["checked"]):
                    saved[tag] = entry
            write_json(CACHE_FILE, {"schema": CACHE_SCHEMA, "feed_order": "newest", "feeds": saved,
                                    "notes": keep_notes(raw_rows(saved), saved_notes | notes)}, CACHE_BYTES)
    except (OSError, ValueError) as e:
        log("cache", e)


def story_keys(item):
    keys = set()
    for row in [item] + item["alts"]:
        keys.add(skey(row))
        if row["l"]:
            keys.add(link_key(row))
    return keys


def story_ids(item):
    # Remember one previous lineup without copying all the URLs into settings.
    return {hashlib.sha256(key.encode()).hexdigest() for key in story_keys(item)}


def load_saved(path):
    try:
        groups = read_json(path, CACHE_BYTES)
    except FileNotFoundError:
        return []
    if not isinstance(groups, list) or len(groups) > SAVED_LIMIT:
        raise ValueError("invalid saved list")
    items = []
    for group in groups:
        if not isinstance(group, list) or not 1 <= len(group) <= len(FEEDS):
            raise ValueError("invalid saved group")
        rows = []
        for raw in group:
            if not isinstance(raw, dict) or not valid_text(raw.get("src"), 64):
                raise ValueError("invalid saved publisher")
            row = cache_row(raw, raw["src"])
            if row is None:
                raise ValueError("invalid saved article")
            rows.append(categorize(row))
        # Saved copies stay readable after the seven-day live window.
        head = rows[0]
        head.update(alts=rows[1:], n=len(rows))
        items.append(head)
    assign_notes(items, {})
    return items


def save_stories(path, items):
    groups = []
    for item in items:
        group = []
        for row in (item, *item["alts"]):
            raw = {k: row[k] for k in ("src", "t", "l", "ts", "id") if k in row}
            raw["s"] = row.get("s", "")
            group.append(raw)
        groups.append(group)
    write_json(path, groups, CACHE_BYTES)


class Fetcher(threading.Thread):
    """Fetch in the background and publish a new display list only when it changes."""

    def __init__(self):
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.snapshots, self.notes = load_cache()
        self.raw = raw_rows(self.snapshots)
        now = time.time()
        self.visible = [row for row in self.raw if visible_story(row, now)]
        self.items = build_view(self.visible, self.notes, now)
        self.fetched = max((entry["checked"] for entry in self.snapshots.values()), default=0)
        self.version = 1
        self.busy = False
        self.ok = None
        self.failed = frozenset()
        self.new = 0

    def run(self):
        oldest = min(self.snapshots.get(tag, {}).get("checked", 0) for tag, _ in FEEDS)
        age = time.time() - oldest
        if 0 <= age < REFRESH:
            self.wake.wait(REFRESH - age)
        while True:
            self.wake.clear()
            try:
                self.refresh()
            except MemoryError as e:
                log("refresh", type(e).__name__)
            self.wake.wait(REFRESH)

    def refresh(self):
        self.busy = True
        try:
            old = self.snapshots
            snapshots = dict(old)
            requests = []
            now = time.time()
            for tag, url in FEEDS:
                entry = old.get(tag, {})
                if not valid_snapshot_times(entry, now) or 0 < entry.get("recheck_at", 0) <= now:
                    entry = {}
                requests.append((tag, url, entry.get("etag", ""), entry.get("modified", ""),
                                 entry.get("resolved_url", "")))
            responses = fetch_all(requests)
            now = time.time()
            failed = set()
            for (tag, url), response in zip(FEEDS, responses):
                if response is None or (response.items is None and not valid_snapshot_times(old.get(tag, {}), now)):
                    failed.add(tag)
                    continue
                rows = old[tag]["items"] if response.items is None else response.items
                checked = min(response.checked, now) if response.checked is not None else now
                downloaded = old[tag]["downloaded"] if response.items is None else checked
                recheck_at = old[tag]["recheck_at"] if response.items is None else response.recheck_at
                snapshots[tag] = publisher_snapshot(url, rows, checked, response.etag, response.modified,
                                                    downloaded, response.resolved_url, recheck_at)

            raw = raw_rows(snapshots)
            visible = [row for row in raw if visible_story(row, now)]
            notes = self.notes
            items = self.items
            if visible != self.visible:
                notes = dict(notes)
                items = build_view(visible, notes, now)
            notes = keep_notes(raw, notes)
            changed = items != self.items
            new = 0
            if changed and self.items:
                known = set().union(*(story_keys(item) for item in self.items))
                new = sum(story_keys(item).isdisjoint(known) for item in items)

            with self.lock:
                self.snapshots, self.raw, self.visible, self.notes = snapshots, raw, visible, notes
                self.ok = len(FEEDS) - len(failed)
                self.failed = frozenset(failed)
                if self.ok:
                    self.fetched = max(entry["checked"] for entry in snapshots.values())
                if changed:
                    self.items = items
                    self.new += new
                    self.version += 1

            if self.ok:
                save_cache(snapshots, notes)
            return responses
        finally:
            self.busy = False


# ---------------------------------------------------------------------------
# nib, the buddy: a hooded little hacker behind a laptop with a spark sticker
# ---------------------------------------------------------------------------
NIB_ART = (
    "......ooooo......",
    "....ooHHHHHoo....",
    "...oHHHLLLHHHo...",
    "..oHHLLFFFLLHHo..",
    "..oHLFFFFFFFLHo..",
    ".oHHFFFFFFFFFHHo.",
    ".oHHFFFFFFFFFHHo.",
    ".oHHFFFFFFFFFHHo.",
    ".oHHLFFFFFFFLHHo.",
    ".oHHHLFFFFFLHHHo.",
    "..oHHHLLLLLHHHo..",
    ".oHHHHHHHHHHHHHo.",
    "oHTTTTTTTTTTTTTHo",
    "oHPPPPSPSPSPPPPHo",
    "oHPPPPPSSSPPPPPHo",
    "oHPPPPSSSSSPPPPHo",
    "oHPPPPPSSSPPPPPHo",
    "oHPPPPSPSPSPPPPHo",
    "ooDDDDDDDDDDDDDoo",
)
ART_COLORS = {"o": (34, 40, 54), "H": (62, 72, 94), "L": (96, 110, 140), "T": (200, 206, 218),
              "P": (140, 147, 160), "D": (72, 76, 88), "S": SPARK}
HEART = ((1, 0), (3, 0), (0, 1), (1, 1), (2, 1), (3, 1), (4, 1), (1, 2), (2, 2), (3, 2), (2, 3))


def eye_pixels(mood, t, glance=0, tint=None):
    """-> ([(col, row)], colour) of nib's eyes on the 17x19 grid. tint: the story tag's colour"""
    if mood == "sleep":
        return [(c, 7) for c in (4, 5, 6, 10, 11, 12)], G3
    if mood == "love":
        heart = ((0, 0), (2, 0), (0, 1), (1, 1), (2, 1), (1, 2))
        return [(4 + x, 5 + y) for x, y in heart] + [(10 + x, 5 + y) for x, y in heart], PINK
    if mood == "happy":
        return [(5, 6), (6, 6), (4, 7), (7, 7), (10, 6), (11, 6), (9, 7), (12, 7)], tint or G
    blink = (t % 3.9) < 0.15 or (t % 7.3) < 0.12
    if mood == "alert":
        rows, col = ((7,) if blink else (5, 6, 7)), tint or RED
    else:
        rows, col = ((7,) if blink else (6, 7)), tint or (AMBER if mood == "worried" else G)
    dy = 1 if mood == "read" and not blink else 0
    dx = glance if mood in ("idle", "worried") else 0
    return [(c + dx, r + dy) for ex in (5, 10) for c in (ex, ex + 1) for r in rows], col


class Nib:
    def __init__(self):
        self.cache = {}
        self.spark = [(x, y) for y, row in enumerate(NIB_ART) for x, c in enumerate(row) if c == "S"]

    def base(self, face, s):
        if (face, s) not in self.cache:
            im = Image.new("RGBA", (17 * s, 19 * s), (0, 0, 0, 0))
            d = ImageDraw.Draw(im)
            for y, row in enumerate(NIB_ART):
                for x, c in enumerate(row):
                    if c != ".":
                        d.rectangle([x * s, y * s, x * s + s - 1, y * s + s - 1],
                                    fill=face if c == "F" else ART_COLORS[c])
            self.cache[face, s] = im
        return self.cache[face, s]

    def render(self, mood, t, glance=0, face=FACE_DARK, s=4, tint=None):
        im = self.base(face, s).copy()
        d = ImageDraw.Draw(im)
        sc = mix(SPARK, SPARK_HI, 0.5 + 0.5 * math.sin(t * 2.4))
        for x, y in self.spark:
            d.rectangle([x * s, y * s, x * s + s - 1, y * s + s - 1], fill=sc)
        # One icy pixel catches the light at the top of the blue splat.
        d.rectangle([7 * s, 14 * s, 8 * s - 1, 15 * s - 1], fill=mix(sc, INK, 0.65))
        pts, col = eye_pixels(mood, t, glance, tint)
        if s >= 3:
            halo = mix(col, BLACK, 0.7)
            for x, y in pts:
                d.rectangle([x * s - 1, y * s - 1, x * s + s, y * s + s], fill=halo)
        for x, y in pts:
            d.rectangle([x * s, y * s, x * s + s - 1, y * s + s - 1], fill=col)
        return im


def draw_heart(d, x, y, col, s=2):
    for hx, hy in HEART:
        d.rectangle([x + hx * s, y + hy * s, x + hx * s + s - 1, y + hy * s + s - 1], fill=col)


# ---------------------------------------------------------------------------
# Ink drops by for Schneier's Friday Squid Blogging posts.
INK_PET = "two pets. one key.\nwe like you."
INK_COLORS = {"p": PINK, "d": (202, 63, 124), "l": (255, 190, 217), "w": (255, 246, 250),
              "o": (81, 28, 64), "a": (155, 45, 97), "g": (34, 12, 38)}
INK_ART = (
    "......o......",
    ".....opo.....",
    "....olppo....",
    "...olllppo...",
    "..olwlpppdo..",
    ".olwlpppppdo.",
    "olllpppppppdo",
    "oooppppppdooo",
    "..oppppppdo..",
    "..oppppppdo..",
    "..odppppdao..",
    "...oddddao...",
)
INK_ARMS = (
    ("..opopopopo..", ".opo.p.p.opo.", ".oo.po.op.oo.", "....o...o...."),
    ("..opopopopo..", "..po.p.p.op..", ".oo..o.o..oo.", ".p.........p."),
    ("..opopopopo..", "..po.p.p.op..", "..o.op.po.o..", "...o.....o..."),
)


@lru_cache(maxsize=18)
def ink_sprite(arms, eyes, leaving):
    sprite = Image.new("RGBA", (13, 16))
    put = sprite.putpixel
    for y, row in enumerate(INK_ART + INK_ARMS[arms]):
        for x, pixel in enumerate(row):
            if pixel != ".":
                put((x, y), INK_COLORS[pixel])
    for x in (4, 8):
        if eyes == "happy":
            put((x, 7), INK_COLORS["g"])
            put((x - 1, 8), INK_COLORS["g"])
            put((x + 1, 8), INK_COLORS["g"])
        elif eyes == "blink":
            put((x, 8), INK_COLORS["g"])
            put((x + 1, 8), INK_COLORS["g"])
        else:
            for y in (7, 8):
                put((x - 1, y), INK_COLORS["w"])
                put((x, y), INK_COLORS["g"])
        put((x + (1 if x > 5 else -1), 9), INK_COLORS["l"])
    put((6, 9), INK_COLORS["a"])
    if leaving:
        sprite = sprite.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
    return sprite.resize((26, 32), Image.Resampling.NEAREST)


def draw_ink(img, d, elapsed, remaining, pet_left, short_title):
    def ease(t):
        return (1 - math.cos(math.pi * max(0, min(1, t)))) / 2

    if elapsed < 0 or remaining <= 0:
        return
    # Swim below three lines of text. On longer stories, peek over the laptop.
    leaving = remaining < 3.4
    approach = ease((elapsed - 0.7) / 2.9)
    depart = ease((2.7 - remaining) / 2.7)
    rest = ease((elapsed - 3.6) / 0.7) - ease((3.4 - remaining) / 0.7)
    happy = pet_left > 0
    hop = 0
    if happy:
        age = 2.6 - pet_left
        hop = 11 * max(0, 1 - age * 1.1) * abs(math.sin(age * math.pi * 2.2))
    bob = math.sin(elapsed * math.tau * 0.87)
    if short_title:
        x = round(326 - 255 * (approach - depart) - 9 * rest)
        y = round(81.5 - 21.5 * rest + (0.5 + rest) * bob - hop * rest)
        if 0 < approach < 1 or 0 < depart < 1:
            for j in range(3):
                p = (elapsed * 1.35 + 0.33 * j) % 1
                bx = x + (-8 - int(p * 21) if leaving else 30 + int(p * 21))
                by = y + 21 - round(p * 21) + j * 2
                if 99 < bx < 315 and by >= 83:
                    r = 1 + round(1.2 * p)
                    d.ellipse((bx - r, by - r, bx + r, by + r), outline=mix(CYAN, BLACK, p * 0.85))
    else:
        x = 62
        y = round(95 - 35 * min(ease((elapsed - 1.6) / 1.5), ease(remaining / 1.5)) + bob - hop)
    if x >= W or y >= 95:
        return
    eyes = "happy" if happy else "blink" if elapsed % 2.3 < 0.12 else "open"
    sprite = ink_sprite((0, 1, 2, 1)[int(elapsed * 6) % 4], eyes, leaving)
    if not short_title and y + sprite.height > 95:
        sprite = sprite.crop((0, 0, sprite.width, 95 - y))
    img.paste(sprite, (x, y), sprite)
    if happy and x <= 65:
        p = 1 - pet_left / 2.6
        draw_heart(d, 77 + round(4 * math.sin(elapsed * math.tau)), y - 5 - round(26 * p), mix(PINK, BLACK, p * p))


# ---------------------------------------------------------------------------
# effects
# ---------------------------------------------------------------------------
def glitch(img, rnd):
    shifted = img.copy()
    for _ in range(rnd.randint(2, 5)):
        y0 = rnd.randrange(0, H - 3)
        y1 = min(H, y0 + rnd.randint(2, 14))
        strip = shifted.crop((0, y0, W, y1))
        shifted.paste(ImageChops.offset(strip, rnd.randint(-12, 12), 0), (0, y0))
    red, green, blue = shifted.split()
    return Image.merge("RGB", (ImageChops.offset(red, 2, 0), green, ImageChops.offset(blue, -1, 0)))


HEX = "0123456789ABCDEF"


class Rain:
    """falling hex, pasted from pre-drawn glyphs so it stays cheap"""
    CW, CH = 8, 10

    def __init__(self, rnd):
        self.rnd = rnd
        self.cols, self.rows = W // self.CW, H // self.CH + 1
        self.glyph = {}
        for c in HEX:
            for i, col in enumerate((INK, G, G2, G3, G4)):
                im = Image.new("RGB", (self.CW, self.CH), BLACK)
                gd = ImageDraw.Draw(im)
                gd.fontmode = "1"
                gd.text((1, -1), c, font=F_TINY, fill=col)
                self.glyph[c, i] = im
        self.grid = [[rnd.choice(HEX) for _ in range(self.rows)] for _ in range(self.cols)]
        self.head = [rnd.uniform(-20, self.rows) for _ in range(self.cols)]
        self.speed = [rnd.uniform(4, 12) for _ in range(self.cols)]
        self.len = [rnd.randint(4, 12) for _ in range(self.cols)]
        self.t = None

    def step(self, now):
        dt = 0 if self.t is None else min(0.3, now - self.t)
        self.t = now
        for i in range(self.cols):
            self.head[i] += self.speed[i] * dt
            if self.head[i] - self.len[i] > self.rows:
                self.head[i] = self.rnd.uniform(-8, 0)
                self.speed[i] = self.rnd.uniform(4, 12)
                self.len[i] = self.rnd.randint(4, 12)
            if self.rnd.random() < 0.3:
                self.grid[i][self.rnd.randrange(self.rows)] = self.rnd.choice(HEX)

    def draw(self, img):
        for i in range(self.cols):
            h, n = int(self.head[i]), self.len[i]
            for k in range(n):
                r = h - k
                if 0 <= r < self.rows:
                    lvl = 0 if k == 0 else 1 if k < 3 else 2 if k < n * 0.6 else 3 if k < n - 1 else 4
                    img.paste(self.glyph[self.grid[i][r], lvl], (i * self.CW, r * self.CH))


def build_ticker(items):
    """A palette keeps the long ticker strip at one byte per pixel."""
    palette = (BLACK, G3, (220, 160, 50), G2, G4)
    parts = [(">>> I = HELP", 1)]
    for it in items[:24]:
        parts += [(it["src"] + ": ", 2), (it["t"], 3)]
    sep = "   ///   "
    width = int(sum(tl(F_SMALL, t) for t, _ in parts) + tl(F_SMALL, sep) * (len(items[:24]) + 1)) + 2
    strip = Image.new("P", (max(width, W), 12))
    strip.putpalette(bytes(channel for color in palette for channel in color))
    d = ImageDraw.Draw(strip)
    d.fontmode = "1"
    x = 0
    for i, (t, index) in enumerate(parts):
        d.text((x, 0), t, font=F_SMALL, fill=index)
        x += tl(F_SMALL, t)
        if i % 2 == 0:
            d.text((x, 0), sep, font=F_SMALL, fill=4)
            x += tl(F_SMALL, sep)
    return strip


class Lay:
    def __init__(self, font, lines, lh):
        self.font, self.lines, self.lh = font, lines, lh
        self.chars = sum(len(x) for x in lines) + max(0, len(lines) - 1)


def fit_headline(title, width, max_lines=5):
    for size in (13, 12, 11):
        lines = wrap(title, F_HEAD[size], width)
        if len(lines) <= max_lines:
            return Lay(F_HEAD[size], lines, size + 3)
    lines = wrap(title, F_HEAD[11], width)[:max_lines]
    lines[-1] = lines[-1][:-1].rstrip() + "…"
    return Lay(F_HEAD[11], lines, 14)


def type_out(d, x, y, lines, font, lh, n, col):
    """draws the first n characters of lines; -> (x, y) just after the last one drawn"""
    cx, cy = x, y
    for line in lines:
        if n <= 0:
            break
        d.text((x, y), line, font, col, n=n)
        cx, cy = x + tl(font, line[:n]), y
        n -= len(line) + 1
        y += lh
    return cx, cy


# ---------------------------------------------------------------------------
# hardware
# ---------------------------------------------------------------------------
class Framebuffer:
    RGB565 = ((11, 5, 0), (5, 6, 0), (0, 5, 0))
    RGB888 = ((0, 8, 0), (8, 8, 0), (16, 8, 0))
    RED_HIGH = tuple(v & 0xf8 for v in range(256))
    GREEN_HIGH = tuple(v >> 5 for v in range(256))
    GREEN_LOW = tuple((v & 0x1c) << 3 for v in range(256))
    BLUE_LOW = tuple(v >> 3 for v in range(256))

    def __init__(self):
        dev = os.getenv("APPLAUNCH_LINUX_FBDEV_DEVICE")
        if not dev:
            dev = "/dev/fb_lcd"
            if not os.path.exists(dev):
                dev = next(("/dev/fb" + line.split()[0] for line in read_text("/proc/fb").splitlines()
                            if "st7789" in line.lower()), "/dev/fb0")
        self.fd = os.open(dev, os.O_RDWR)
        try:
            var = bytearray(160)
            fcntl.ioctl(self.fd, 0x4600, var)  # FBIOGET_VSCREENINFO
            w, h, virtual_w, virtual_h, self.xoff, self.yoff, bpp, grayscale = struct.unpack_from("8I", var)
            fields = tuple(struct.unpack_from("3I", var, offset) for offset in (32, 44, 56))
            alpha = struct.unpack_from("3I", var, 68)
            nonstd, = struct.unpack_from("I", var, 80)
            fix = bytearray(80)
            fcntl.ioctl(self.fd, 0x4602, fix)  # FBIOGET_FSCREENINFO
            # Skip id, smem_start, type_aux and the three pan/wrap step fields.
            size, kind, visual, self.stride = struct.unpack_from("@16xLII4xI6xI", fix)[1:]
            self.pixel_bytes = bpp // 8
            right = (self.xoff + W) * self.pixel_bytes
            end = (self.yoff + H - 1) * self.stride + right
            channels = self.RGB565 if bpp == 16 else self.RGB888
            alpha_valid = alpha[1] == 0 or (bpp == 32 and alpha == (24, 8, 0))
            if ((w, h) != (W, H) or self.xoff + W > virtual_w or self.yoff + H > virtual_h
                    or right > self.stride or end > size or bpp not in (16, 32)
                    or kind != 0 or visual not in (2, 4) or grayscale or nonstd
                    or fields not in (channels, channels[::-1]) or not alpha_valid
                    or sys.byteorder != "little"):
                raise RuntimeError(f"unsupported framebuffer mode on {dev}: {w}x{h}, {bpp} bpp")
            self.swap_rb = fields == channels[::-1]
            self.alpha = 255 if alpha[1] else 0
            self.mem = mmap.mmap(self.fd, size, mmap.MAP_SHARED, mmap.PROT_READ | mmap.PROT_WRITE)
        except BaseException:
            os.close(self.fd)
            raise
        self.prev = None

    def pack(self, img):
        if self.pixel_bytes == 4 and self.swap_rb and not self.alpha:
            return img.tobytes("raw", "BGRX")
        red, green, blue = img.split()
        if self.swap_rb:
            red, blue = blue, red
        if self.pixel_bytes == 4:
            alpha = Image.new("L", img.size, self.alpha)
            return Image.merge("RGBA", (red, green, blue, alpha)).tobytes()
        lo = ImageChops.add(green.point(self.GREEN_LOW), blue.point(self.BLUE_LOW))
        hi = ImageChops.add(red.point(self.RED_HIGH), green.point(self.GREEN_HIGH))
        return Image.merge("LA", (lo, hi)).tobytes()

    def write(self, img):
        """Copy the changed rectangle into the framebuffer."""
        box = ImageChops.difference(self.prev, img).getbbox() if self.prev is not None else (0, 0, W, H)
        if box is None:
            return
        l, t, r, b = box
        pixels = self.pack(img if box == (0, 0, W, H) else img.crop(box))
        rowbytes = (r - l) * self.pixel_bytes
        offset = (t + self.yoff) * self.stride + (l + self.xoff) * self.pixel_bytes
        if rowbytes == self.stride:
            self.mem[offset:offset + len(pixels)] = pixels
        else:
            view = memoryview(pixels)
            for start in range(0, len(pixels), rowbytes):
                self.mem[offset:offset + rowbytes] = view[start:start + rowbytes]
                offset += self.stride
        self.prev = img

    def close(self):
        try:
            if self.prev is not None:
                self.prev = None
                self.write(Image.new("RGB", (W, H), BLACK))
        finally:
            try:
                self.mem.close()
            finally:
                os.close(self.fd)


class Keyboard:
    SPECIAL = {1: "esc", 14: "back", 15: "tab", 28: "enter", 57: "space", 103: "up", 108: "down",
               105: "left", 106: "right", 59: "f1", 93: "?", 138: "f1"}
    LETTERS = dict(zip(range(16, 26), "qwertyuiop"))
    LETTERS.update(zip(range(30, 39), "asdfghjkl"))
    LETTERS.update(zip(range(44, 51), "zxcvbnm"))
    LETTERS.update(zip(range(2, 12), "1234567890"))

    EVENT = struct.Struct("llHHi")
    SHIFT_KEYS = (42, 54)

    def __init__(self):
        configured = os.getenv("APPLAUNCH_LINUX_KEYBOARD_DEVICE")
        if configured:
            paths = [configured]
        else:
            paths = ["/dev/input/cardputer-zero-internal"]
            for path in glob.glob("/sys/class/input/event*/device/name"):
                if "tca8418" in read_text(path).lower():
                    paths.append("/dev/input/" + path.split("/")[4])
        for path in paths:
            try:
                self.fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
                break
            except OSError as error:
                last_error = error
        else:
            raise RuntimeError("cannot open CardputerZero keyboard: " + ", ".join(paths)) from last_error
        # APPLaunch needs its own evdev reader for the long-press exit.
        if not configured:
            try:
                fcntl.ioctl(self.fd, 0x40044590, 1)  # EVIOCGRAB, for standalone runs
            except OSError:
                pass
        self.shifts = set()
        self.sync_lost = False
        self.buf = b""

    def resync(self):
        state = bytearray(8)
        fcntl.ioctl(self.fd, 0x80084518, state)  # EVIOCGKEY(8) covers both Shift keys.
        self.shifts = {key for key in self.SHIFT_KEYS if state[key // 8] & (1 << (key % 8))}

    def read(self):
        try:
            data = os.read(self.fd, 4096)
        except (BlockingIOError, InterruptedError):
            return []
        if not data:
            raise OSError("CardputerZero keyboard disconnected")
        self.buf += data
        end = len(self.buf) // self.EVENT.size * self.EVENT.size
        events = self.EVENT.iter_unpack(memoryview(self.buf)[:end])
        self.buf = self.buf[end:]
        keys = []
        for _, _, typ, code, val in events:
            if typ == 0 and code == 3:  # EV_SYN/SYN_DROPPED
                self.sync_lost = True
            if self.sync_lost:
                if typ == 0 and code == 0:  # EV_SYN/SYN_REPORT
                    self.resync()
                    self.sync_lost = False
                    # EVIOCGKEY flushes older EV_KEY events still in the kernel.
                    # Drop the rest of this read so it cannot replay earlier state.
                    self.buf = b""
                    break
                continue
            if typ != 1:
                continue
            if code in self.SHIFT_KEYS:
                if val == 0:
                    self.shifts.discard(code)
                elif val == 1:
                    self.shifts.add(code)
                continue
            if val not in (1, 2):
                continue
            k = self.SPECIAL.get(code) or self.LETTERS.get(code)
            if code == 53 and self.shifts:
                k = "?"
            if k and not (val == 2 and k in ("a", "i", "l", "m")):
                keys.append(k)
        return keys

    def close(self):
        os.close(self.fd)


class Backlight:
    """Track the selected level and restore the original on exit."""

    def __init__(self):
        device = "/sys/class/backlight/backlight/brightness"
        self.path = device if os.path.exists(device) else next(iter(glob.glob("/sys/class/backlight/*/brightness")), None)
        self.orig = self.cur = self.user = None
        if self.path:
            value = read_text(self.path)
            maximum = read_text(os.path.join(os.path.dirname(self.path), "max_brightness"))
            if value.isdigit() and maximum.isdigit() and 0 <= int(value) <= int(maximum) and int(maximum) > 0:
                self.maximum = int(maximum)
                self.orig = self.cur = self.user = int(value)

    def set(self, value):
        if self.orig is None:
            return False
        if value != self.cur:
            try:
                with open(self.path, "w") as f:
                    f.write(str(value))
            except OSError as e:
                log("backlight", e)
                return False
            self.cur = value
        return True

    def cycle(self):
        if self.user is None:
            return None
        steps = (max(1, (level * self.maximum + 50) // 100) for level in LIGHT_LEVELS)
        level = next((step for step in steps if step < self.user), self.maximum)
        if self.set(level):
            self.user = level
            return (level * 100 + self.maximum // 2) // self.maximum
        return None

    def dim(self):
        if not self.user:
            return False
        floor = max(1, (3 * self.maximum + 50) // 100)
        level = min(self.user, max(floor, self.user // 3))
        return level < self.cur and self.set(level)

    def restore(self):
        if self.user is not None:
            self.set(self.user)

    def reset(self):
        if self.orig is not None:
            self.set(self.orig)


class NoBacklight:
    user = 50

    def cycle(self):
        lower = [lv for lv in LIGHT_LEVELS if lv < self.user]
        self.user = lower[0] if lower else LIGHT_LEVELS[0]
        return self.user

    def dim(self):
        return False

    def restore(self):
        pass

    def reset(self):
        pass


# ---------------------------------------------------------------------------
# the app
# ---------------------------------------------------------------------------
NEXT = {"x", "c", "down", "right", "space"}
PREV = {"f", "z", "up", "left"}
HELP = {"i", "?", "f1"}
X0, X1 = 98, W - 4               # right panel
NOTE_X = X0 + int(tl(F_B11, BUDDY + "> "))
INTERVAL = {"boot": 1 / 15, "main": 1 / 10, "report": 1 / 10, "hack": 1 / 12, "sleep": 1.0, "qr": 0.5, "help": 0.5}


def article_qr(link):
    import qrcode
    from qrcode.exceptions import DataOverflowError

    border = 4
    limit = H - 8
    q = qrcode.QRCode(border=border, box_size=1, error_correction=qrcode.constants.ERROR_CORRECT_L)
    try:
        q.add_data(link)
        version = q.best_fit()
        if 17 + 4 * version + 2 * border > limit:
            return None
        q.make(fit=False)
    except (DataOverflowError, ValueError):
        return None
    img = q.make_image(fill_color="black", back_color="white").get_image()
    scale = limit // img.width
    return img.resize((img.width * scale, img.height * scale), Image.NEAREST)


class App:
    def __init__(self, fetcher, backlight, now, saved_path=None):
        self.f = fetcher
        self.bl = backlight
        self.rnd = random.Random()
        self.nib = Nib()
        self.mode, self.mode_t0 = "boot", now
        self.items, self.version, self.idx = [], None, 0
        self.story_t0 = self.head_done = now
        self.advance_at = now
        self.lay, self.note_lines = None, []
        self.paused = False
        self.latest_pending = False
        self.conf = load_conf()
        previous = self.conf.get("previous")
        self.previous = (set(previous) if isinstance(previous, list) and previous
                         and all(isinstance(s, str) for s in previous) else None)
        self.greeted = self.previous is None
        self.welcome_until = 0
        self.saved_path = saved_path
        try:
            self.saved = load_saved(saved_path) if saved_path is not None else []
        except (OSError, ValueError, RecursionError) as error:
            log("saved list", error)
            self.saved = None
        self.live, self.away = [], []
        self.collection = self.return_story = None
        self.ink = False
        self.saved_index = None
        self.help_page = 0
        self.scan = bool(self.conf.get("scanlines", False))     # off by default: they streak small text
        self.dimmed = False                                     # idle-dimmed (news keeps going)
        self.dim_attempted = False
        self.last_key = now
        self.glitch_until = self.pet_until = self.banner_until = 0.0
        self.pet_line = self.banner = ""
        self.pet_lines = []
        self.seen, self.unread = set(), set()
        self.seen_total, self.all_seen = 0, False
        self.pets, self.qr_i = [], 0
        self.ticker, self.ticker_x, self.last_frame = None, 0.0, now
        self.threat = None
        self.report, self.scroll = [], 0
        self.report_sources = ()
        self.qr = None
        self.rain, self.hack_t0 = None, now
        self.bat, self.bat_t, self.plug = battery(), now, plugged()
        self.info = sysinfo()
        self.boot = self.boot_lines()
        self.boot_len = len(self.boot) * BOOT_STEP + 2.0
        self.running = True
        self.sync(now)

    # State
    def cur(self):
        return self.items[self.idx] if self.items else None

    def save_session(self):
        if self.live:
            previous = sorted(set().union(*(story_ids(it) for it in self.live)))
            if previous != self.conf.get("previous"):
                self.conf["previous"] = previous
                save_conf(self.conf)

    def open_collection(self, name, now):
        if self.collection == name:
            name = None
        if name is None:
            self.collection = None
            self.lay = None
            self.select_live(self.return_story, now)
            self.return_story = None
            return
        rows = self.away if name == "new" else self.saved
        if not rows:
            if name == "new":
                self.banner = "NO NEW STORIES"
            else:
                self.banner = "LIST ERROR" if rows is None else "M: SAVE A STORY"
            self.banner_until = now + 2.5
            return
        if not self.collection:
            self.return_story = self.cur()
        self.collection = name
        # Keep this pass stable even if a new feed arrives during a report.
        self.items = rows
        self.welcome_until = self.banner_until = 0
        self.show(0, now, glitchy=False)

    @property
    def marked(self):
        return self.saved_index is not None

    def find_saved(self, item):
        if not self.saved or item is None:
            return None
        if self.collection == "saved":
            return self.idx
        # A refresh may merge two bookmarks. Prefer the exact lead and
        # keep every other saved copy until it is removed individually.
        lead, keys = skey(item), story_keys(item)
        match = None
        for i, saved in enumerate(self.saved):
            if skey(saved) == lead:
                return i
            if match is None and not keys.isdisjoint(story_keys(saved)):
                match = i
        return match

    def toggle_saved(self, now):
        it = self.cur()
        if it is None:
            return
        self.banner_until = now + 2.5
        if self.saved is None:
            self.banner = "LIST ERROR"
            return
        removing = self.marked
        if removing:
            saved = self.saved.copy()
            saved.pop(self.saved_index)
        elif len(self.saved) >= SAVED_LIMIT:
            self.banner = "LIST FULL"
            return
        else:
            saved = [it, *self.saved]
        try:
            if self.saved_path is not None:
                save_stories(self.saved_path, saved)
        except (ValueError, OSError) as error:
            log("save story", error)
            self.banner = "SAVE ERROR"
            return
        self.saved = saved
        self.banner = "REMOVED" if removing else "SAVED  L: LIST"
        if self.collection != "saved":
            self.saved_index = self.find_saved(it)
        elif saved:
            self.items = saved
            self.show(min(self.idx, len(saved) - 1), now, glitchy=False)
        else:
            self.open_collection(None, now)

    def sync(self, now):
        if self.f.version == self.version:
            return
        with self.f.lock:
            self.version = self.f.version
            items, new = self.f.items, self.f.new
            self.f.new = 0
        cur = self.cur()
        # New coverage of an existing group can lead the feed even when new == 0.
        if items and self.live:
            lead, old = items[0], self.live[0]
            if lead["ts"] > old["ts"] or (lead["ts"] == old["ts"] and skey(lead) != skey(old)):
                self.latest_pending = True
                self.ticker_x = 0.0
        self.live = items
        if self.previous is None and items:
            self.previous = set().union(*(story_ids(it) for it in items))
        self.away = [it for it in items if self.previous.isdisjoint(story_ids(it))]
        self.threat = threat_level(items, time.time())
        self.ticker = build_ticker(items) if items else None
        if self.collection:
            return
        if new and cur:
            self.banner, self.banner_until = "INCOMING: %d NEW" % new, now + 6
        self.select_live(cur, now)

    def select_live(self, cur, now):
        self.items = items = self.live
        selected_story = self.report_sources[0] if self.report_sources else cur
        selected = skey(selected_story) if selected_story else None
        previous_keys = story_keys(selected_story) if selected_story else set()
        keep, rank = 0, (False, False, False)
        seen, unread = set(), set()
        for i, it in enumerate(items):
            key = skey(it)
            keys = story_keys(it)
            if self.seen.isdisjoint(keys):
                unread.add(key)
            else:
                seen.update(keys)
            # Prefer the same article when a group splits or changes which outlet leads.
            match = key == selected, selected in keys, not keys.isdisjoint(previous_keys)
            if match > rank:
                keep, rank = i, match
        self.seen, self.unread = seen, unread
        if unread:
            self.all_seen = False
        follow_latest = self.latest_pending and not self.paused
        if follow_latest:
            keep = 0
        self.idx = keep
        current = self.cur()
        self.saved_index = self.find_saved(current)
        if current is None:
            self.lay = None
            self.ink = self.latest_pending = False
        elif self.lay is None or follow_latest or cur is None or skey(current) != skey(cur) or current["t"] != cur["t"]:
            if self.mode == "main":
                self.show(keep, now, glitchy=False)
            else:
                self.lay = None

    def show(self, i, now, glitchy=True):
        if not self.items:
            return
        self.idx = i % len(self.items)
        if self.idx == 0 and not self.collection:
            self.latest_pending = False
        if self.away and not self.greeted and not self.collection:
            self.welcome_until, self.greeted = now + 10, True
        it = self.items[self.idx]
        self.saved_index = self.find_saved(it)
        self.ink = it["src"] == "SCHNEIER" and it["t"].lower().startswith("friday squid blogging")
        self.pet_until = 0
        self.lay = fit_headline(it["t"], X1 - X0)
        self.story_t0 = now
        self.head_done = now + self.lay.chars / CPS_HEAD
        self.ink_at = self.head_done + 0.35
        self.advance_at = self.head_done + ADVANCE
        chatter = None if self.collection else self.chatter(it)
        self.note_lines = wrap(chatter or it.get("note") or LINES[None][0], F_TEXT, X1 - NOTE_X)[:2]
        if glitchy:
            self.glitch_until = now + 0.2

    def chatter(self, it):
        """now and then nib says something about you instead of the story"""
        key = skey(it)
        if key in self.unread:
            self.unread.remove(key)
            self.seen.update(story_keys(it))
            self.seen_total += 1
            if self.seen_total in MILESTONES:
                return MILESTONES[self.seen_total]
        if not self.unread and len(self.items) > 10 and not self.all_seen:
            self.all_seen = True
            return ALL_SEEN
        hour = time.localtime().tm_hour
        if (hour >= 23 or hour < 4) and random.Random(it["t"] + "night").random() < 0.08:
            return random.Random(it["t"]).choice(NIGHT_LINES)
        return None

    def set_mode(self, mode, now):
        prev, self.mode, self.mode_t0 = self.mode, mode, now
        if mode == "main" and (prev in ("boot", "sleep") or self.lay is None):
            self.show(self.idx, now)
        if prev in ("report", "qr") and mode not in ("report", "qr"):
            self.report, self.report_sources, self.qr = [], (), None
        if mode == "main" and prev in ("report", "qr", "help", "hack"):
            self.advance_at = max(self.head_done, now) + ADVANCE
        if mode == "help":
            self.help_page = 0
        if mode == "sleep":
            self.bl.dim()
        elif prev == "sleep":
            self.bl.restore()
        if mode == "hack":
            self.rain, self.hack_t0 = Rain(self.rnd), now
        elif prev == "hack":
            self.rain = None

    def tick(self, now):
        self.sync(now)
        if now - self.bat_t > 30:
            self.bat, self.bat_t, self.plug = battery(), now, plugged()
            self.threat = threat_level(self.live, time.time())
        if self.mode == "boot":
            if now - self.mode_t0 > self.boot_len:
                self.set_mode("main", now)
            return
        idle_limit = DIM_PLUGGED if self.plug else DIM_BATTERY
        if not self.dim_attempted and self.mode != "sleep" and now - self.last_key > idle_limit:
            self.dim_attempted = True
            self.dimmed = self.bl.dim()
        if self.mode == "main" and not self.paused and self.items and now > self.advance_at:
            self.next_story(now)

    def next_story(self, now):
        if self.collection == "new" and self.idx + 1 == len(self.items):
            self.open_collection(None, now)
        else:
            self.show(self.idx + 1, now)

    # Keys
    def on_key(self, k, now):
        self.last_key = now
        self.dim_attempted = False
        if self.dimmed:
            self.dimmed = False
            self.bl.restore()               # the key that brightens the screen does nothing else
            return
        if self.mode in ("sleep", "boot"):
            self.set_mode("main", now)      # the key just wakes nib / skips the intro
            return
        getattr(self, "key_" + self.mode)(k, now)

    def key_main(self, k, now):
        if k in NEXT:
            self.next_story(now)
        elif k in ("a", "l"):
            self.open_collection("new" if k == "a" else "saved", now)
        elif k == "m":
            self.toggle_saved(now)
        elif k in PREV:
            self.show(self.idx - 1, now)
        elif k == "enter" and self.cur():
            self.open_report(now)
        elif k == "r":
            if not self.paused:
                if self.collection:
                    self.open_collection(None, now)
                self.show(0, now, glitchy=False)
                self.ticker_x = 0.0
            self.f.wake.set()
            self.banner, self.banner_until = "SYNCING...", now + 1.5
        elif k == "p":
            self.paused = not self.paused
            if not self.paused:
                if self.latest_pending and not self.collection:
                    self.show(0, now, glitchy=False)
                self.advance_at = max(self.head_done, now) + ADVANCE
        elif k == "b":
            self.pets = [t for t in self.pets if now - t < 8] + [now]
            pool = PET_SPAM if len(self.pets) >= 4 else PET_LINES
            if self.ink:
                self.pet_line = INK_PET
                self.ink_at = min(self.ink_at, now - 4.3)
                self.advance_at = max(self.advance_at, now + 6)
            else:
                self.pet_line = self.rnd.choice([x for x in pool if x != self.pet_line] or pool)
            self.pet_lines = INK_PET.splitlines() if self.ink else wrap(self.pet_line, F_TEXT, X1 - NOTE_X)[:2]
            self.pet_until = now + 2.6
        elif k == "h":
            self.set_mode("hack", now)
        elif k == "s":
            self.scan = not self.scan
            self.conf["scanlines"] = self.scan
            save_conf(self.conf)
        elif k == "d":
            level = self.bl.cycle()
            self.banner = "LIGHT %d%%" % level if level is not None else "LIGHT UNAVAILABLE"
            self.banner_until = now + 1.5
        elif k == "n":
            self.set_mode("sleep", now)
        elif k in HELP:
            self.set_mode("help", now)
        elif k in ("esc", "q"):
            if self.collection:
                self.open_collection(None, now)
            else:
                self.running = False

    def key_report(self, k, now):
        top = max(0, len(self.report) - 10)
        if k in ("up", "f"):
            self.scroll = max(0, self.scroll - 1)
        elif k in ("down", "x", "space"):
            self.scroll = min(top, self.scroll + 1)
        elif k == "enter":
            self.qr_i = 0
            self.set_mode("qr", now)
        elif k in ("esc", "back", "q", "z", "left"):
            self.set_mode("main", now)

    def key_qr(self, k, now):
        n = len(self.report_sources)
        if k in NEXT and n > 1:
            self.qr_i = (self.qr_i + 1) % n         # the same story from the next outlet
            return
        self.set_mode("report", now)
        self.mode_t0 -= 10                  # no typing effect when coming back

    def key_help(self, k, now):
        if k in NEXT or k in PREV or k in HELP:
            self.help_page = 1 - self.help_page
        else:
            self.set_mode("main", now)

    def key_hack(self, k, now):
        self.set_mode("main", now)

    def open_report(self, now):
        it = self.cur()
        self.report_sources = (dict(it), *(dict(alt) for alt in it["alts"]))
        lines = [(x, F_B11, INK) for x in wrap(it["t"], F_B11, W - 14)]
        lines.append(("", F_TEXT, G2))
        summary = it["s"] or "(no summary in this feed. press enter for a QR code and read it on your phone.)"
        lines += [(x, F_TEXT, G2) for x in wrap(summary, F_TEXT, W - 14)]
        if it["alts"]:
            lines.append(("", F_TEXT, G2))
            lines.append(("ALSO ON %d MORE SITE%s:" % (len(it["alts"]), "S" if len(it["alts"]) > 1 else ""),
                          F_B11, AMBER))
            for a in it["alts"]:
                lines += [(x, F_TEXT, G2 if j == 0 else G3)
                          for j, x in enumerate(wrap("%s: %s" % (a["src"], a["t"]), F_TEXT, W - 14))]
        self.report, self.scroll = lines, 0
        self.set_mode("report", now)

    # Drawing
    def frame(self, now):
        img = getattr(self, "render_" + self.mode)(now)
        if self.mode != "qr" and now < self.glitch_until:
            img = glitch(img, self.rnd)
        elif self.mode == "main" and self.rnd.random() < 0.003:
            self.glitch_until = now + 0.12          # the odd random glitch, for vibes
        if self.scan and self.mode not in ("qr", "sleep"):
            img = ImageChops.multiply(img, SCANLINES)
        self.last_frame = now
        return img

    def boot_lines(self):
        s = self.info
        out = [(f"NIB-OS v{VERSION}  //  CARDPUTER ZERO", None),
               ("CPU  %dx CORTEX-A53" % s["cpus"], "OK"),
               ("RAM  %d MB" % s["ram"], "OK"),
               ("PWR  BATTERY %d%%" % s["bat"] if s["bat"] is not None else "PWR  EXTERNAL", "OK")]
        out.append(("NET  %s %s" % s["wifi"], "OK") if s["wifi"] else ("NET  NO CARRIER", "--"))
        if s["vpn"]:
            out.append(("VPN  TAILNET %s" % s["vpn"], "OK"))
        out += [("SRC  %d FEEDS ARMED" % len(FEEDS), "OK"), ("BUDDY.SYS", "LOADED")]
        return out

    def render_boot(self, now):
        t = now - self.mode_t0
        img = Image.new("RGB", (W, H), BLACK)
        d = Draw(img)
        y = 4
        for i, (txt, status) in enumerate(self.boot):
            start = i * BOOT_STEP
            if t < start:
                break
            font = F_B11 if i == 0 else F_SMALL
            n = int((t - start) * 160)
            d.text((6, y), txt, font, G if i == 0 else G2, n=n)
            if status and n >= len(txt) and t > start + 0.12:
                sx = W - 8 - tl(F_SMALL, status)
                x_end = 6 + tl(font, txt) + 4
                dots = "." * max(0, int((sx - 4 - x_end) // tl(F_SMALL, ".")))
                d.text((x_end, y), dots, font=F_SMALL, fill=G4)
                d.text((sx, y), status, font=F_SMALL, fill=G if status in ("OK", "LOADED") else AMBER)
            y += 13
        tb = len(self.boot) * BOOT_STEP + 0.1
        if t > tb:
            k = min(1.0, (t - tb) / 0.6)
            label = "DECRYPTING FEEDS"
            d.text((6, y + 4), label, font=F_SMALL, fill=G2)
            bx = 6 + tl(F_SMALL, label) + 8
            d.rectangle([bx, y + 6, W - 44, y + 13], outline=G3)
            d.rectangle([bx + 2, y + 8, bx + 2 + (W - 48 - bx) * k, y + 11], fill=G)
            d.text((W - 38, y + 4), "%3d%%" % (k * 100), font=F_SMALL, fill=G)
        ta = tb + 0.75
        if t > ta:
            if t - ta < 0.25:
                self.glitch_until = now + 0.07
            bx0, by0, bx1, by1 = 30, 50, W - 30, 120
            d.rectangle([bx0, by0, bx1, by1], fill=BLACK, outline=G)
            d.rectangle([bx0 + 3, by0 + 3, bx1 - 3, by1 - 3], outline=G3)
            if t - ta > 0.6 or int((t - ta) * 8) % 2 == 0:
                txt = "ACCESS GRANTED"
                d.text(((W - tl(F_BIG, txt)) / 2, by0 + 13), txt, font=F_BIG, fill=G)
            sub = "WELCOME BACK, OPERATOR"
            d.text(((W - tl(F_SMALL, sub)) / 2, by0 + 46), sub, font=F_SMALL, fill=G2)
        return img

    def draw_top(self, d, now):
        title = {"new": "CATCH UP", "saved": "SAVED"}.get(self.collection, "ZERO//DAY")
        d.text((4, 1), title, font=F_B11, fill=CYAN if self.collection else G)
        x = 4 + tl(F_B11, title) + 10
        visible = True
        if self.banner and now < self.banner_until:
            status, color = self.banner, AMBER
            visible = not self.banner.startswith("INCOMING") or int(now * 3) % 2 == 0
        elif self.f.busy:
            status, color = "SYNC " + "|/-\\"[int(now * 8) % 4], AMBER
        elif self.f.ok == 0:
            status, color = "NO UPLINK", RED
        elif self.f.ok is None:
            status, color = ("CACHED" if self.items else "WAITING"), AMBER
        elif self.f.ok < len(FEEDS):
            status, color = "PARTIAL", AMBER
        else:
            d.ellipse([x, 4, x + 5, 9], fill=G if int(now * 1.5) % 2 == 0 else G3)
            x += 9
            status, color = "LIVE", G2
        if visible:
            d.text((x, 2), status, font=F_B9, fill=color)
        if self.paused:
            d.text((x + tl(F_B9, status) + 8, 2), "PAUSED", font=F_B9, fill=CYAN)
        # clock + battery
        bx = W - 21
        if self.bat is not None:
            col = G if self.bat > 30 else AMBER if self.bat > 15 else RED
            d.rectangle([bx, 3, bx + 14, 10], outline=col)
            d.rectangle([bx + 15, 5, bx + 16, 8], fill=col)
            if self.bat > 3:
                d.rectangle([bx + 2, 5, bx + 2 + int(10 * self.bat / 100), 8], fill=col)
            pct = ("+" if self.plug else "") + "%d%%" % self.bat
            bx -= tl(F_B9, pct) + 4
            d.text((bx, 2), pct, font=F_B9, fill=col)
        clock = time.strftime("%-I:%M%p").lower()
        bx -= tl(F_B9, clock) + 8
        d.text((bx, 2), clock, font=F_B9, fill=G2)
        d.line([(0, 14), (W, 14)], fill=G4)

    def mood(self, now, it):
        if now < self.pet_until:
            return "love"
        if not it:
            return "worried" if self.f.ok == 0 else "idle"
        if now < self.head_done:
            return "read"
        return CAT[it["cat"]][4] if it["cat"] else "idle"

    def draw_nib(self, img, d, now, mood, x, y, tint=None):
        glance = 0
        if mood in ("idle", "worried"):
            ph = now % 7.3
            glance = -1 if 2.0 <= ph < 2.8 else 1 if 5.0 <= ph < 5.7 else 0
        shake = self.rnd.choice((-1, 1)) if mood == "alert" and now - self.head_done < 1.0 else 0
        bob = 1 if (now % 2.4) < 1.2 else 0
        face = FACE_GLOW if mood == "read" and int(now * 7) % 3 else FACE_DARK
        if self.ink and mood == "happy" and (1.8 < now - self.ink_at < 4.3 or
                                             not self.paused and 0.6 < self.advance_at - now < 3.2):
            mood, glance = "idle", 1
        spr = self.nib.render(mood, now, glance, face, tint=tint)
        img.paste(spr, (x + shake, y + bob), spr)
        if mood == "love":
            for k in range(2):
                ph = ((now - self.pet_until + 2.6) * 0.75 + 0.5 * k) % 1
                hx = x + 47 * k + int(3 * math.sin(now * 5))
                draw_heart(d, hx, y + 18 - int(ph * 19), mix(PINK, BLACK, ph * ph))

    def render_main(self, now):
        img = Image.new("RGB", (W, H), BLACK)
        d = Draw(img)
        self.draw_top(d, now)
        it = self.cur()
        mood = self.mood(now, it)
        # left: nib + threat meter
        tint = CAT[it["cat"]][2] if it and it["cat"] and mood not in ("read", "love") else None
        self.draw_nib(img, d, now, mood, 12, 18, tint)      # eyes = the tag's colour
        d.line([(4, 96), (88, 96)], fill=G4)
        d.text((6, 99), BUDDY, font=F_B11, fill=NIB_LABEL)
        d.text((10 + tl(F_B11, BUDDY), 100), MOOD_WORD[mood], font=F_TINY,
               fill=RED if mood == "alert" else G3)
        lvl = self.threat or 0
        col = THREAT_COLORS[lvl] if lvl else G3
        d.text((6, 115), "THREAT LVL", font=F_TINY, fill=G3)
        flash = lvl == 5 and int(now * 2) % 2
        for i in range(5):
            bx = 6 + i * 16
            on = i < lvl and not (flash and i == lvl - 1)
            d.rectangle([bx, 127, bx + 12, 135], fill=col if on else None, outline=col if i < lvl else G4)
        d.text((6, 139), "%d/5 %s" % (lvl, THREAT_NAMES[lvl]) if lvl else "NO DATA", font=F_B9, fill=col)
        d.line([(92, 18), (92, 151)], fill=G4)
        # right: the story
        if not it:
            if self.f.ok == 0:
                msg = "NO UPLINK. CHECK WI-FI?"
            elif self.f.ok is None or self.f.busy:
                msg = "AWAITING TRANSMISSION..."
            else:
                msg = "NO RECENT STORIES"
            n = int((now - self.mode_t0) * CPS_NOTE)
            cx, cy = type_out(d, X0, 40, [msg], F_HEAD[12], 15, n, INK)
            if int(now * 2) % 2 == 0:
                d.rectangle([cx + 2, cy + 2, cx + 8, cy + 13], fill=G)
        else:
            self.draw_story(d, now, it)
            if self.ink:
                remaining = ADVANCE if self.paused else self.advance_at - now
                draw_ink(img, d, now - self.ink_at, remaining, self.pet_until - now, len(self.lay.lines) <= 3)
        # bottom: ticker
        d.line([(0, 155), (W, 155)], fill=G4)
        if self.collection:
            action = "REMOVE" if self.marked else "SAVE"
            d.text((6, 155), "M  %s     X  NEXT     ESC  BACK" % action, F_B11, CYAN)
        elif self.away and now < self.welcome_until:
            d.text((6, 155), "%d NEW WHILE AWAY    A  CATCH UP" % len(self.away), F_B11, CYAN)
        elif self.ticker:
            self.ticker_x = (self.ticker_x + 24 * min(0.5, now - self.last_frame)) % self.ticker.width
            x = int(self.ticker_x)
            seg = self.ticker.crop((x, 0, min(self.ticker.width, x + W), 12))
            img.paste(seg, (0, 157))
            if seg.width < W:
                img.paste(self.ticker.crop((0, 0, W - seg.width, 12)), (seg.width, 157))
        return img

    def draw_story(self, d, now, it):
        meta = "%s  %02d/%02d" % (ago(it["ts"], time.time()), self.idx + 1, len(self.items))
        if self.marked:
            meta = "* " + meta
        meta_x = X1 - tl(F_TINY, meta)
        more = "+%d" % (it["n"] - 1) if it["n"] > 1 else ""
        category = CAT.get(it["cat"])
        badge_width = tl(F_B9, category[1]) + 4 if category else 0
        more_width = tl(F_B9, more) + 4 if more else 0
        source_width = meta_x - X0 - badge_width - more_width - 9
        src = it["src"]
        if tl(F_B9, src) > source_width:
            chars = int(source_width // tl(F_B9, "M"))
            src = src[:chars - 1] + "…" if chars > 0 else ""
        d.text((X0, 18), src, font=F_B9, fill=AMBER)
        x = X0 + tl(F_B9, src) + 5
        if more:
            d.text((x - 1, 18), more, font=F_B9, fill=G)
            x += more_width
        if category:
            _, badge, col, *_ = category
            d.rectangle([x, 18, x + badge_width, 28], fill=col)
            d.text((x + 2, 18), badge, font=F_B9, fill=BLACK)
        d.text((meta_x, 19), meta, font=F_TINY, fill=CYAN if self.marked else G3)
        lay = self.lay
        n = int((now - self.story_t0) * CPS_HEAD)
        cx, cy = type_out(d, X0, 33, lay.lines, lay.font, lay.lh, n, INK)
        typing = n < lay.chars
        if typing:
            d.rectangle([cx + 1, cy + 2, cx + 7, cy + lay.lh - 2], fill=G)
        for dx in range(X0, X1, 4):
            d.point((dx, 117), fill=G4)
        t_note = self.head_done + 0.35
        if now >= t_note or now < self.pet_until:
            d.text((X0, 121), BUDDY + ">", font=F_B11, fill=NIB_LABEL)
            lines = self.note_lines
            m = int((now - t_note) * CPS_NOTE)
            if now < self.pet_until:
                lines, m = self.pet_lines, 999
            elif self.ink:
                if not self.paused and self.advance_at - now < 3.4:
                    lines = ("see you next friday,", "ink.")
                elif now - self.ink_at < 3.4:
                    lines = ("the squid post!", "wait. who's that?")
                else:
                    lines = ("hey, ink!", "press b to pet us.")
            cx, cy = type_out(d, NOTE_X, 121, lines, F_TEXT, 14, m, G)
            done = m >= sum(len(x) + 1 for x in lines)
            if not done or int(now * 2) % 2 == 0:
                d.rectangle([cx + 2, cy + 2, cx + 7, cy + 13], fill=G)

    def render_report(self, now):
        img = Image.new("RGB", (W, H), BLACK)
        d = Draw(img)
        it = self.report_sources[0]
        d.rectangle([0, 0, W, 13], fill=G)
        d.text((4, 1), "INTEL REPORT", font=F_B11, fill=BLACK)
        right = "%s // %s" % (it["src"], ago(it["ts"], time.time()) or "?")
        d.text((W - 4 - tl(F_B11, right), 1), right, font=F_B11, fill=BLACK)
        budget = int((now - self.mode_t0) * 400)       # quick type-in when it opens
        y = 18
        for text, font, col in self.report[self.scroll:self.scroll + 10]:
            if budget <= 0:
                break
            d.text((7, y), text, font, col, n=budget)
            budget -= len(text) + 1
            y += 13
        if self.scroll + 10 < len(self.report):
            d.text((W - 12, 140), "v", font=F_B11, fill=G if int(now * 2) % 2 else G3)
        if self.scroll:
            d.text((W - 12, 18), "^", font=F_B11, fill=G3)
        d.line([(0, 155), (W, 155)], fill=G4)
        d.text((5, 157), "ENT: QR TO PHONE   F/X: SCROLL   ESC: BACK", font=F_TINY, fill=G3)
        return img

    def render_qr(self, now):
        srcs = self.report_sources
        it = srcs[self.qr_i]
        img = Image.new("RGB", (W, H), BLACK)
        d = Draw(img)
        link = it["l"]
        if not self.qr or self.qr[0] != link:
            self.qr = (link, article_qr(link) if link else None)
        qi = self.qr[1]
        if qi is not None:
            img.paste(qi, (6, (H - qi.height) // 2))
            x = 6 + qi.width + 10
            d.text((x, 10), "SCAN TO READ", font=F_B11, fill=G)
            d.text((x, 23), "ON YOUR PHONE", font=F_B11, fill=G)
        else:
            x = 10
            msg = "LINK TOO LONG FOR QR" if link else "NO LINK IN THIS FEED ITEM"
            d.text((x, 23), msg, font=F_B11, fill=AMBER)
        d.text((x, 44), it["src"], font=F_B9, fill=AMBER)
        y = 57
        for line in wrap(it["t"], F_SMALL, W - x - 6)[:7]:
            d.text((x, y), line, font=F_SMALL, fill=G2)
            y += 11
        if len(srcs) > 1:
            d.text((x, H - 27), "X: NEXT SITE (%d/%d)" % (self.qr_i + 1, len(srcs)), font=F_TINY, fill=G2)
        d.text((x, H - 14), "ESC: BACK" if len(srcs) > 1 else "ANY KEY: BACK", font=F_TINY, fill=G3)
        return img

    def render_help(self, now):
        img = Image.new("RGB", (W, H), BLACK)
        d = Draw(img)
        font = F_HEAD[13]
        if self.help_page == 0:
            title = "READING"
            rows = (("X C SPACE", "Next story or QR source"), ("F Z", "Previous story"),
                    ("ENTER", "Report, then QR code"), ("A", "Catch up on new stories"),
                    ("M", "Save or remove story"), ("L", "Open saved stories"), ("R", "Refresh and show latest"))
        else:
            title = "NIB AND DISPLAY"
            rows = (("P", "Pause or resume"), ("B", "Pet Nib and Ink"), ("D", "Change brightness"),
                    ("N", "Night clock"), ("S", "Toggle scanlines"), ("H", "Terminal animation"),
                    ("ESC Q", "Go back or quit"))
        d.rectangle([0, 0, W, 18], fill=G)
        d.text((7, 1), title, font, BLACK)
        d.text((W - 47, 1), "%d / 2" % (self.help_page + 1), font, BLACK)
        for i, (key, action) in enumerate(rows):
            y = 21 + i * 18
            if i % 2:
                d.rectangle([0, y - 1, W, y + 16], fill=FACE_GLOW)
            d.text((7, y), key, font, AMBER)
            d.text((93, y), action, font, INK)
        d.line([(0, 148), (W, 148)], fill=G3)
        d.text((7, 151), "I or X  Next page", font, G)
        d.text((W - 80, 151), "Esc  Back", font, CYAN)
        return img

    def render_hack(self, now):
        img = Image.new("RGB", (W, H), BLACK)
        self.rain.step(now)
        self.rain.draw(img)
        d = Draw(img)
        t = now - self.hack_t0
        cyc, ph = int(t // 5.5), t % 5.5
        target = HACK_TARGETS[cyc % len(HACK_TARGETS)]
        bx0, by0, bx1, by1 = 34, 42, W - 34, 128
        d.rectangle([bx0, by0, bx1, by1], fill=BLACK, outline=G)
        denied = cyc % 4 == 3
        spr = self.nib.render("read" if ph < 4 else "alert" if denied else "happy", now, 0,
                              FACE_GLOW if int(now * 7) % 3 else FACE_DARK, 2)
        img.paste(spr, (bx0 + 10, by0 + 14), spr)
        tx = bx0 + 56
        d.text((tx, by0 + 8), "%s IS HACKING:" % BUDDY, font=F_TINY, fill=G3)
        d.text((tx, by0 + 20), target, font=F_B11, fill=G)
        if ph < 4:
            k = min(1.0, ph / 3.8)
            d.rectangle([tx, by0 + 40, bx1 - 40, by0 + 49], outline=G3)
            d.rectangle([tx + 2, by0 + 42, tx + 2 + (bx1 - 44 - tx) * k, by0 + 47], fill=G)
            d.text((bx1 - 34, by0 + 39), "%3d%%" % (k * 100), font=F_SMALL, fill=G)
            d.text((tx, by0 + 56), "0x%08X" % random.Random(int(now * 4)).getrandbits(32), font=F_TINY, fill=G3)
        else:
            d.text((tx, by0 + 40), "ACCESS DENIED" if denied else "ACCESS GRANTED", font=F_B11,
                   fill=RED if denied else G)
            d.text((tx, by0 + 56), "(not really. it's pretend.)", font=F_TINY, fill=G3)
        d.text((bx0 + 8, by1 - 13), "any key: exit", font=F_TINY, fill=G3)
        return img

    def render_sleep(self, now):
        img = Image.new("RGB", (W, H), BLACK)
        d = Draw(img)
        spr = self.nib.render("sleep", now)
        img.paste(spr, (22, 58), spr)
        for k in range(3):
            ph = (now * 0.35 + k / 3) % 1
            d.text((80 + int(ph * 16) + k * 3, 56 - int(ph * 40)), "zZz"[k], font=F_B11, fill=G3)
        d.text((118, 46), time.strftime("%-I:%M"), font=F_CLOCK, fill=G2)
        d.text((122, 96), time.strftime("%a %b %-d").upper(), font=F_B11, fill=G3)
        if self.bat is not None:
            d.text((122, 110), "BATTERY %d%%" % self.bat, font=F_TINY, fill=G3)
        d.text((122, 140), "any key wakes %s" % BUDDY.lower(), font=F_TINY, fill=G3)
        return img


# ---------------------------------------------------------------------------
def run():
    from contextlib import ExitStack

    def stop(*_):
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    try:
        with ExitStack() as cleanup:
            fb = Framebuffer()
            cleanup.callback(fb.close)
            kb = Keyboard()
            cleanup.callback(kb.close)
            bl = Backlight()
            cleanup.callback(bl.reset)
            fetcher = Fetcher()
            fetcher.start()
            app = App(fetcher, bl, time.monotonic(), saved_path=SAVED_FILE)
            cleanup.callback(app.save_session)
            while app.running:
                now = time.monotonic()
                for k in kb.read():
                    app.on_key(k, now)
                if not app.running:
                    break
                app.tick(now)
                fb.write(app.frame(now))
                interval = max(INTERVAL[app.mode], 1 / 6) if app.dimmed else INTERVAL[app.mode]
                wait = interval - (time.monotonic() - now)
                if wait > 0:
                    select.select([kb.fd], [], [], wait)
    except Exception:
        import traceback
        log("crash", traceback.format_exc())
        raise


def cli_fetch():
    t = time.monotonic()
    fetcher = Fetcher()
    responses = fetcher.refresh()
    for (tag, _), response in zip(FEEDS, responses):
        if tag in fetcher.failed:
            status = "FAILED"
            if tag in fetcher.snapshots:
                status += " (%d cached)" % len(fetcher.snapshots[tag]["items"])
        elif response.items is None:
            status = "UNCHANGED (%d cached)" % len(fetcher.snapshots[tag]["items"])
        else:
            status = "%d stories" % len(response.items)
        print("%-17s %s" % (tag, status))
    items = fetcher.items
    now = time.time()
    level = threat_level(items, now)
    threat = "no data" if level is None else "%d/5" % level
    print("\n%d feed entries -> %d visible stories, threat %s, %.1fs\n" % (
        len(fetcher.raw), len(items), threat, time.monotonic() - t))
    for it in items[:int(os.getenv("ZD_SHOW", "30"))]:
        print("[%-8s] %-4s %-16s %s" % (CAT[it["cat"]][1] if it["cat"] else "-", ago(it["ts"], now), it["src"], it["t"]))
        for x in it["alts"]:
            print("             + %-16s %s" % (x["src"], x["t"]))
        print("             %s> %s" % (BUDDY, it["note"]))
    if not fetcher.ok:
        raise SystemExit(1)


def cli_shots(out):
    f = Fetcher()
    if not f.items:
        f.refresh()
    if not f.items:
        raise SystemExit("No recent headlines to render.")
    os.makedirs(out, exist_ok=True)
    app = App(f, NoBacklight(), 0.0)
    # screenshots get shared: made-up addresses on the boot screen, never the real ones
    app.info.update(wifi=("wlan0", "192.168.0.42"), vpn="100.64.0.42")
    app.boot = app.boot_lines()
    app.boot_len = len(app.boot) * BOOT_STEP + 2.0

    def snap(name, t):
        app.tick(t)
        app.last_frame = t - 0.1
        app.frame(t).resize((W * 2, H * 2), Image.NEAREST).save(os.path.join(out, name + ".png"))

    snap("1_boot", 1.2)
    snap("2_granted", app.boot_len - 0.3)
    app.set_mode("main", 10.0)
    app.last_key = 10.0
    snap("3_typing", 10.9)
    hot = [i for i, it in enumerate(app.items) if it["cat"] in ("0day", "crit", "ransom", "exploit")]
    folded = [i for i, it in enumerate(app.items) if it["alts"]]
    app.show(next((i for i in hot if i in folded), (folded or hot or [0])[0]), 20.0)
    snap("4_story", 25.0)
    app.on_key("enter", 30.0)
    snap("5_report", 31.0)
    for _ in range(40):
        app.on_key("down", 31.5)
    snap("5b_report_end", 33.0)
    app.on_key("enter", 33.5)
    snap("6_qr", 34.0)
    if len(app.report_sources) > 1:
        app.on_key("x", 34.5)
        snap("6b_qr_next", 35.0)
    ai = next((i for i, it in enumerate(app.items) if it["cat"] == "ai"), None)
    if ai is not None:
        app.set_mode("main", 36.0)
        app.show(ai, 36.0)
        snap("4b_ai", 39.0)
    app.set_mode("hack", 40.0)
    for k in range(20):
        app.rain.step(40.0 + k * 0.08)
    snap("7_hack", 41.6)
    app.set_mode("main", 50.0)
    app.on_key("b", 50.0)
    snap("8_pet", 50.9)
    app.set_mode("sleep", 60.0)
    snap("9_sleep", 61.0)
    app.set_mode("help", 70.0)
    snap("10_help", 70.5)
    app.on_key("i", 71.0)
    snap("10b_display", 71.5)
    print("saved to", out)


def make_icon(path, size=100):
    # Render both launcher sizes from the same sprite the reader uses.
    scale = round(size / 25)
    canvas = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(canvas)
    draw.rounded_rectangle((0, 0, size - 1, size - 1), radius=size // 8, fill=(7, 14, 11))
    for y in range(scale, size - scale, max(3, round(scale * 0.8))):
        draw.line((scale * 2, y, size - 1 - scale * 2, y), fill=(12, 33, 20), width=max(1, scale // 4))
    nib = Nib().render("idle", 0.39, s=scale)
    canvas.alpha_composite(nib, ((size - nib.width) // 2, round(3.5 * scale)))
    canvas.save(path)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="ZeroDay RSS reader for CardputerZero")
    parser.add_argument("--version", action="version", version=f"ZeroDay {VERSION}")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--fetch", action="store_true", help="refresh feeds and print headlines")
    modes.add_argument("--shots", metavar="DIR", help="save sample screens to a directory")
    modes.add_argument("--icon", metavar="FILE", help="save the launcher icon")
    args = parser.parse_args()
    if args.fetch:
        cli_fetch()
    elif args.shots:
        cli_shots(args.shots)
    elif args.icon:
        make_icon(args.icon)
    else:
        run()
