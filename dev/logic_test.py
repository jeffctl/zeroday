"""Regression checks that run without the CardputerZero or a live feed."""
import json
import pathlib
import struct
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import zeroday as z


ONE = "https://one.example.test/feed"
TWO = "https://two.example.test/feed"
RSS = b"""<rss version="2.0"><channel>
<title>Sample</title><link>https://example.test/</link><description>Sample feed</description>
<item><title>Gateway update</title><guid>https://example.test/advisory</guid>
<pubDate>Sun, 06 Dec 2026 12:00:00 GMT</pubDate><description>An update.</description></item>
</channel></rss>"""


def story(title, source="ONE", link=None, stamp=None, **fields):
    if link is None:
        link = "https://%s.example.test/article" % source.lower()
    return dict(t=title, src=source, l=link, ts=time.time() - 60 if stamp is None else stamp, s="", **fields)


class NewsTests(unittest.TestCase):
    def test_dates_and_threat_window(self):
        now = 1_800_000_000
        rows = [
            story("Forty-day-old zero-day advisory", stamp=now - 40 * z.DAY),
            story("Future zero-day advisory", stamp=now + 60),
            story("Last week's zero-day advisory", "TWO", stamp=now - 6 * z.DAY),
            story("Undated zero-day advisory", "THREE", stamp=0),
        ]
        view = z.build_view(rows, {}, now)
        self.assertEqual([it["ts"] for it in view], [now - 6 * z.DAY, 0])
        self.assertEqual(z.ago(0, now), "undated")
        self.assertIsNone(z.threat_level(view, now))
        recent = z.categorize(story("Current zero-day advisory", stamp=now - 60))
        self.assertEqual(z.threat_level(view + [recent], now), 5)
        self.assertIsNone(z.threat_level([recent], now + z.DAY))

    def test_tags_distinguish_exploitation_from_a_zero_day_or_poc(self):
        for title, wanted in [
            ("Vendor confirms a zero-day vulnerability", "0day"),
            ("CISA lists a known exploited vulnerability first patched in 2021", "exploit"),
            ("Attackers exploit a patched gateway flaw", "exploit"),
            ("Vendor says gateway flaw is not actively exploited", "vuln"),
            ("Researchers release proof of concept for patched bug", "vuln"),
        ]:
            with self.subTest(title=title):
                self.assertEqual(z.categorize({"t": title})["cat"], wanted)

    def test_identity_uses_full_source_id_or_link(self):
        now = 1_800_000_000
        prefix = "Vendor describes the incident response and recovery effort over the holiday weekend"
        rows = [
            story(prefix + " in Paris", link="https://one.example.test/paris", stamp=now - 1, id="paris"),
            story("Vendor updates the Paris timeline", link="https://one.example.test/paris", stamp=now - 2, id="paris"),
            story(prefix + " in Lyon", link="https://one.example.test/lyon", stamp=now - 3, id="lyon"),
        ]
        self.assertEqual({row["id"] for row in z.build_view(rows, {}, now)}, {"paris", "lyon"})

    def test_all_nine_outlets_survive_and_are_unique(self):
        now = 1_800_000_000
        rows = [story("Acme issues Gateway security update", f"SRC{i}", stamp=now - i, id="42")
                for i in range(9)]
        rows.append(story("Acme issues Gateway security update", "SRC8", link="https://sample.test/revision",
                          stamp=now - 10, id="42"))
        head, = z.build_view(rows, {}, now)
        self.assertEqual(head["n"], 9)
        self.assertEqual(len({head["src"], *(alt["src"] for alt in head["alts"])}), 9)

    def test_roundups_and_distinct_incident_ids_stay_separate(self):
        now = 1_800_000_000
        rows = [
            story("Weekly security roundup: Acme Gateway, phone updates and more",
                  stamp=now - 1, id="weekly"),
            story("Acme confirms Gateway flaw CVE-2099-12345", "TWO", stamp=now - 5, id="a"),
            story("Acme confirms Gateway flaw CVE-2099-67890", "THREE", stamp=now - 7, id="b"),
            story("Gateway flaw CVE-2099-12345 draws attention", "FOUR", stamp=now - 8,
                  link="https://four.example.test/advisory", id="a"),
        ]
        self.assertEqual(sorted(group["n"] for group in z.build_view(rows, {}, now)), [1, 1, 2])

    def test_wrap_splits_long_words_at_the_column(self):
        width = z.tl(z.F_TEXT, "MMMMM")
        self.assertEqual(z.wrap("left " + "a" * 11 + " end", z.F_TEXT, width),
                         ["left", "aaaaa", "aaaaa", "a end"])


class FeedTests(unittest.TestCase):
    def test_rss_guid_and_atom_base(self):
        item, = z.parse_feed(RSS, "ONE", ONE)
        self.assertEqual((item["id"], item["l"]), ("https://example.test/advisory",) * 2)
        atom = b"""<feed xmlns="http://www.w3.org/2005/Atom" xml:base="https://example.test/news/">
          <title>Sample</title><id>urn:sample</id><updated>2026-12-06T10:00:00Z</updated>
          <entry xml:base="updates/"><title>Gateway update</title><id>urn:article</id>
          <updated>2026-12-06T10:00:00Z</updated>
          <link href="one?x=a%20b&amp;utm_medium=rss#section"/></entry></feed>"""
        item, = z.parse_feed(atom, "TWO", TWO)
        self.assertEqual(item["id"], "urn:article")
        self.assertEqual(item["l"], "https://example.test/news/updates/one?x=a%20b#section")

    def test_valid_empty_bad_xml_and_body_limit(self):
        self.assertEqual(z.parse_feed(RSS[:RSS.index(b"<item>")] + b"</channel></rss>", "ONE"), [])
        with self.assertRaises(ValueError):
            z.parse_feed(b"<html><body>Try again</body></html>", "ONE")
        with self.assertRaises(z.ET.ParseError):
            z.parse_feed(RSS + b"<broken>", "ONE")
        with patch.object(z, "FEED_BYTES", len(RSS) - 1), self.assertRaises(ValueError):
            z.parse_feed(RSS, "ONE")

    def test_malformed_tail_after_item_limit(self):
        start, end = RSS.index(b"<item>"), RSS.index(b"</item>") + len(b"</item>")
        full = RSS[:start] + RSS[start:end] * (z.PER_FEED + 1)
        with self.assertRaises(z.ET.ParseError):
            z.parse_feed(full + b"</channel>", "ONE")

    def test_http_304_returns_cached_validator(self):
        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                if self.headers.get("If-None-Match") == '"v1"':
                    self.send_response(304)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Length", str(len(RSS)))
                self.send_header("ETag", '"v1"')
                self.end_headers()
                self.wfile.write(RSS)

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                url = "http://127.0.0.1:%d/feed" % server.server_port
                first = z.fetch_feed("ONE", url)
                self.assertEqual(len(first.items), 1)
                second = z.fetch_feed("ONE", url, first.etag, first.modified)
                self.assertIsNone(second.items)
                self.assertEqual(second.etag, first.etag)
            finally:
                server.shutdown()
                worker.join()


class CacheAndAppTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.cache = pathlib.Path(folder) / "cache" / "headlines.json"
        self.conf = pathlib.Path(folder) / "config" / "zeroday.json"
        self.enterContext(patch.multiple(z, CACHE_DIR=str(self.cache.parent), CACHE_FILE=str(self.cache),
                                         CONF_FILE=str(self.conf), LOG_FILE=str(self.cache.parent / "app.log"),
                                         FEEDS=(("ONE", ONE), ("TWO", TWO))))
        self.enterContext(patch.object(z, "sysinfo", return_value={
            "cpus": 4, "ram": 352, "bat": None, "wifi": None, "vpn": None,
        }))

    def test_cache_schema_migration_and_settings(self):
        self.cache.parent.mkdir()
        row = story("Gateway update")
        self.cache.write_text(json.dumps({"items": [row, {"src": "ONE"}], "fetched": 100,
                                          "notes": {row["l"]: ["sample note", "sample note"]}}))
        f = z.Fetcher()
        self.assertEqual(f.items[0]["note"], "sample note")
        self.cache.write_text("[]")
        self.assertEqual(z.Fetcher().items, [])
        z.save_conf({"scanlines": True})
        self.assertEqual(z.load_conf(), {"scanlines": True})

    def test_failures_retain_each_publisher_and_skip_cache_write(self):
        fresh = story("Old cached advisory", id="a")
        z.save_cache({"ONE": z.publisher_snapshot(ONE, [fresh], time.time() - 900)}, {})
        f = z.Fetcher()
        stamp, previous = f.fetched, self.cache.read_bytes()
        with patch.object(z, "fetch_safe", return_value=None):
            f.refresh()
        self.assertEqual(f.items[0]["id"], "a")
        self.assertEqual(f.fetched, stamp)
        self.assertEqual(self.cache.read_bytes(), previous)
        other = story("New story", "TWO", "https://two.example.test/item")
        with patch.object(z, "fetch_safe", side_effect=lambda req: z.FeedResult([other], "", "") if req[0] == "TWO" else None):
            f.refresh()
        self.assertEqual({row["src"] for row in f.raw}, {"ONE", "TWO"})

    def test_valid_empty_replaces_its_snapshot_without_touching_failed_source(self):
        now = time.time()
        z.save_cache({"ONE": z.publisher_snapshot(ONE, [story("Old first publisher item")], now),
                      "TWO": z.publisher_snapshot(TWO, [story("Old second publisher item", "TWO")], now)}, {})
        f = z.Fetcher()
        with patch.object(z, "fetch_safe", side_effect=lambda req: z.FeedResult([], "", "") if req[0] == "ONE" else None):
            f.refresh()
        self.assertEqual([row["src"] for row in f.raw], ["TWO"])

    def test_not_modified_does_not_publish_a_new_view(self):
        fresh = story("Cached gateway update", id="a")
        z.save_cache({"ONE": z.publisher_snapshot(ONE, [fresh], time.time() - 60, '"v1"')}, {})
        f = z.Fetcher()
        items, version = f.items, f.version
        with patch.object(z, "fetch_safe", side_effect=lambda req: z.FeedResult(None, '"v1"', "") if req[0] == "ONE" else None):
            f.refresh()
        self.assertIs(f.items, items)
        self.assertEqual(f.version, version)
        self.assertEqual(f.ok, 1)

    def test_newer_download_wins_over_late_recheck(self):
        old = z.publisher_snapshot(ONE, [story("Previous bulletin", id="old")], 500, '"old"', downloaded=100)
        new = z.publisher_snapshot(ONE, [story("Current bulletin", id="new")], 400, '"new"')
        z.save_cache({"ONE": new}, {})
        z.save_cache({"ONE": old}, {})
        snapshots, _ = z.load_cache()
        self.assertEqual(snapshots["ONE"]["items"][0]["id"], "new")

    def test_report_and_qr_keep_the_open_story_through_refresh(self):
        old = story("Gateway update", id="a")
        alternate = story(old["t"], "TWO", "https://two.example.test/update", stamp=old["ts"] - 1, id="b")
        f = z.Fetcher()
        f.items = z.build_view([old, alternate], {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        app.on_key("enter", 2)
        self.assertEqual(app.mode, "report")
        f.items = z.build_view([story("Another story", id="c")], {})
        f.version += 1
        app.tick(3)
        self.assertIn(old["t"], [line[0] for line in app.report])
        self.assertEqual(app.cur()["id"], "c")
        app.on_key("enter", 4)
        app.frame(4.5)
        self.assertEqual(app.qr[0], old["l"])
        app.on_key("x", 5)
        app.frame(5.5)
        self.assertEqual(app.qr[0], alternate["l"])
        app.on_key("q", 6)
        app.on_key("esc", 7)
        self.assertEqual(app.mode, "main")
        self.assertFalse(app.report_sources)

    def test_controls_and_dim_wake(self):
        class Light(z.NoBacklight):
            dimmed = False

            def dim(self):
                self.dimmed = True

            def restore(self):
                self.dimmed = False

        f = z.Fetcher()
        f.items = z.build_view([story("First advisory", id="first"),
                                story("Second advisory", link="https://one.example.test/second", id="second")], {})
        light = Light()
        app = z.App(f, light, 0)
        app.on_key("x", 1)
        app.on_key("p", 2)
        t = 3 + z.DIM_PLUGGED
        idx = app.idx
        app.tick(t)
        self.assertTrue(light.dimmed)
        app.on_key("x", t + 1)
        self.assertFalse(light.dimmed)
        self.assertEqual(app.idx, idx)
        old = light.user
        app.on_key("d", t + 2)
        self.assertNotEqual(light.user, old)
        for i in range(5):
            app.on_key("b", t + 3 + i * 0.5)
        self.assertIn(app.pet_line, z.PET_SPAM)
        app.on_key("n", t + 6)
        self.assertEqual(app.mode, "sleep")
        app.on_key("x", t + 7)
        self.assertEqual(app.mode, "main")
        self.assertFalse(light.dimmed)

    def test_qr_margin_and_large_links(self):
        qr = z.article_qr("https://one.example.test/article")
        self.assertIsNotNone(qr)
        self.assertLessEqual(qr.width, z.H - 8)
        version = 2
        modules = 17 + 4 * version + 8
        scale = qr.width // modules
        self.assertGreater(qr.crop((0, 0, 4 * scale, qr.height)).getextrema()[0], 0)
        self.assertIsNone(z.article_qr("https://one.example.test/" + "x" * 3_000))


class DisplayTests(unittest.TestCase):
    def test_rgb565_packing(self):
        fb = z.Framebuffer.__new__(z.Framebuffer)
        fb.pixel_bytes, fb.swap_rb, fb.alpha = 2, False, 0
        image = z.Image.new("RGB", (3, 1))
        image.putdata([(255, 0, 0), (0, 255, 0), (0, 0, 255)])
        self.assertEqual(fb.pack(image), struct.pack("<3H", 0xf800, 0x07e0, 0x001f))

    def test_indexed_ticker_stays_rgb_when_pasted(self):
        ticker = z.build_ticker([story("Gateway update")])
        self.assertEqual(ticker.mode, "P")
        image = z.Image.new("RGB", (z.W, 12))
        crop = ticker.crop((0, 0, z.W, 12))
        image.paste(crop, (0, 0))
        self.assertEqual(image.tobytes(), crop.convert("RGB").tobytes())

    def test_incompatible_framebuffer_is_never_mapped(self):
        def query(_, command, data):
            if command == 0x4600:
                struct.pack_into("8I", data, 0, 300, z.H, 300, z.H, 0, 0, 16, 0)
                for off, field in zip((32, 44, 56), z.Framebuffer.RGB565):
                    struct.pack_into("3I", data, off, *field)
            else:
                struct.pack_into("@16xLII4xI6xI", data, 0, 0, 600 * z.H, 0, 2, 600)

        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_FBDEV_DEVICE": "/dev/fake"}),
              patch.object(z.os, "open", return_value=42), patch.object(z.os, "close") as close,
              patch.object(z.fcntl, "ioctl", side_effect=query), patch.object(z.mmap, "mmap") as mapper):
            with self.assertRaisesRegex(RuntimeError, "unsupported framebuffer mode"):
                z.Framebuffer()
            mapper.assert_not_called()
            close.assert_called_once_with(42)


if __name__ == "__main__":
    unittest.main(verbosity=2)
