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
from unittest.mock import Mock, patch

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
            ("Vendor says Gateway vulnerability is not a zero-day", "vuln"),
            ("Vendor says no evidence of a Gateway zero-day vulnerability", "vuln"),
            ("Vendor says zero-day vulnerability was not actively exploited", "0day"),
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

    def test_sparse_feeds_need_mutual_evidence_to_fold(self):
        now = 1_800_000_000
        first = "Northbridge issues emergency Gateway update"
        second = "Gateway login failure prompts Northbridge patch"
        rows = [dict(story(first, stamp=now - 1), s=second),
                dict(story(second, "TWO", stamp=now - 2), s=first)]
        head, = z.build_view(rows, {}, now)
        self.assertEqual(head["n"], 2)

        rows = [story("Microsoft Exchange outage", stamp=now - 1),
                story("Microsoft Exchange update", "TWO", stamp=now - 2)]
        self.assertEqual(len(z.build_view(rows, {}, now)), 2)

    def test_same_generic_headline_with_different_cve_summaries_stays_separate(self):
        now = 1_800_000_000
        title = "Acme publishes a Gateway security update"
        first = dict(story(title, stamp=now - 1), s="The bulletin covers CVE-2099-12345.")
        second = dict(story(title, "TWO", stamp=now - 2), s="The bulletin covers CVE-2099-67890.")
        self.assertEqual(len(z.build_view([first, second], {}, now)), 2)
        second["s"] = first["s"]
        self.assertEqual(len(z.build_view([first, second], {}, now)), 1)

    def test_threat_keeps_recent_evidence_from_alternate_coverage(self):
        now = 1_800_000_000
        rows = [story("Gateway patches CVE-2099-12345", stamp=now - 60),
                story("Gateway zero-day CVE-2099-12345", "TWO", stamp=now - 23 * 3600)]
        view = z.build_view(rows, {}, now)
        self.assertEqual(len(view), 1)
        self.assertEqual(z.threat_level(view, now), 5)
        self.assertEqual(z.threat_level(view, now + 2 * 3600), 3)

    def test_notes_survive_new_guid_and_alternate_coverage(self):
        now = 1_800_000_000
        old = story("Gateway security update", stamp=now - 10)
        updated = dict(old, id="gateway-update")
        other = story(old["t"], "TWO", stamp=now - 9)
        for key in (old["l"], z.skey(old)):
            with self.subTest(key=key):
                notes = z.keep_notes([updated, other], {key: ["A saved note.", "note-id"]})
                head, = z.build_view([updated, other], notes, now)
                self.assertEqual(head["src"], "TWO")
                self.assertEqual(head["note"], "A saved note.")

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

    def test_sans_date_trim_leaves_parenthetical_names_intact(self):
        for title in (b"Gateway defense update (Sunburst)", b"Gateway defense update (Monero)"):
            row, = z.parse_feed(RSS.replace(b"Gateway update", title), "ONE")
            self.assertEqual(row["t"], title.decode())
        data = RSS.replace(b"Gateway update", b"Gateway defense update (Mon, Dec 7th)")
        row, = z.parse_feed(data, "SANS ISC")
        self.assertEqual(row["t"], "Gateway defense update")

    def test_empty_feed_distinguishes_invalid_and_filtered_entries(self):
        start = RSS.index(b"<item>")
        end = RSS.index(b"</item>") + len(b"</item>")
        for entry in (b"", b"<item><title>ISC Stormcast</title></item>",
                      b"<item><description>No headline supplied.</description></item>",
                      b"<item><content>Details.</content><description>No headline supplied.</description></item>"):
            with self.subTest(entry=entry):
                self.assertEqual(z.parse_feed(RSS[:start] + entry + RSS[end:], "ONE"), [])
        invalid = b"<item><guid>empty</guid></item>"
        with self.assertRaisesRegex(ValueError, "no readable title"):
            z.parse_feed(RSS[:start] + invalid + RSS[end:], "ONE")
        with self.assertRaisesRegex(ValueError, "blank channel metadata"):
            z.parse_feed(b"<rss><channel><title/><link/><description/></channel></rss>", "ONE")

    def test_redirect_bodies_are_closed_before_the_next_request(self):
        handler = z.FeedRedirect(ONE, {})
        for code in (301, 302, 303, 307, 308):
            with self.subTest(code=code):
                body = Mock()
                parent = Mock()
                handler.add_parent(parent)

                def after_close():
                    body.close.assert_called_once()
                    return b""

                body.read.side_effect = after_close
                req = z.urllib.request.Request(ONE)
                req.timeout = 10
                result = getattr(handler, f"http_error_{code}")(req, body, code, "Redirect", {"location": TWO})
                self.assertIs(result, parent.open.return_value)
                self.assertEqual(parent.open.call_args.args[0].full_url, TWO)

    def test_feed_deadline_rejects_eof_returned_after_timeout(self):
        chunks = iter((RSS, b""))
        clock = 0

        def read(_):
            nonlocal clock
            data = next(chunks)
            clock = 1 if data else 31
            return data

        with patch.object(z.time, "monotonic", side_effect=lambda: clock):
            with self.assertRaises(TimeoutError):
                z.parse_feed_stream(read, "ONE", deadline=30)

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
        row = story("Gateway update " + "x" * z.TITLE_LIMIT)
        self.cache.write_text(json.dumps({"items": [row, {"src": "ONE"}], "fetched": 100,
                                          "notes": {row["l"]: ["sample note", "sample note"]}}))
        f = z.Fetcher()
        self.assertEqual(f.items[0]["note"], "sample note")
        self.assertEqual(f.items[0]["t"], row["t"][:z.TITLE_LIMIT])
        self.cache.write_text("[]")
        self.assertEqual(z.Fetcher().items, [])
        z.save_conf({"scanlines": True})
        self.assertEqual(z.load_conf(), {"scanlines": True})

    def test_oversized_cache_update_keeps_previous_readable_file(self):
        old = story("Cached story", id="old")
        new = dict(story("Updated story", id="new"), s="Ω" * 150)
        now = time.time()
        z.save_cache({"ONE": z.publisher_snapshot(ONE, [old], now - 1)}, {})
        previous = self.cache.read_bytes()
        with patch.object(z, "CACHE_BYTES", len(previous) + 20):
            z.save_cache({"ONE": z.publisher_snapshot(ONE, [new], now)}, {})
            self.assertEqual(self.cache.read_bytes(), previous)
            self.assertEqual(z.Fetcher().items[0]["id"], "old")
        self.assertFalse(list(self.cache.parent.glob(".headlines.json.*")))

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

    def test_clock_correction_keeps_rows_and_allows_a_new_download(self):
        old = z.publisher_snapshot(ONE, [story("Last good bulletin", stamp=900, id="old")],
                                   5000, '"v1"', resolved_url=ONE)
        new = z.publisher_snapshot(ONE, [story("Current bulletin", stamp=950, id="new")],
                                   1999, '"v2"', resolved_url=ONE)
        with patch.object(z.time, "time", return_value=6000):
            z.save_cache({"ONE": old}, {})
        with patch.object(z.time, "time", return_value=2000):
            f = z.Fetcher()
            self.assertEqual(f.items[0]["id"], "old")
            self.assertEqual(f.snapshots["ONE"]["etag"], "")
            z.save_cache({"ONE": new}, {})
            self.assertEqual(z.Fetcher().items[0]["id"], "new")

    def test_late_recheck_after_clock_step_keeps_another_process_download(self):
        clock = 5000
        old = z.publisher_snapshot(ONE, [story("Last bulletin", stamp=900, id="old")],
                                   clock, '"v1"', resolved_url=ONE)
        new = z.publisher_snapshot(ONE, [story("Current bulletin", stamp=950, id="new")],
                                   2050, '"v2"', resolved_url=ONE)

        def fetch(request):
            nonlocal clock
            if request[0] != "ONE":
                return None
            self.assertEqual(request[2], '"v1"')
            clock = 2100
            z.save_cache({"ONE": new}, {})
            return z.FeedResult(None, '"v1"', "", clock, ONE)

        with patch.object(z.time, "time", side_effect=lambda: clock):
            z.save_cache({"ONE": old}, {})
            f = z.Fetcher()
            with patch.object(z, "fetch_safe", side_effect=fetch):
                f.refresh()
            self.assertIn("ONE", f.failed)
            z.save_cache({"ONE": dict(old, checked=clock)}, {})
            self.assertEqual(z.Fetcher().items[0]["id"], "new")
            with patch.object(z, "fetch_safe", return_value=None) as last_fetch:
                f.refresh()
            req = next(call.args[0] for call in last_fetch.call_args_list if call.args[0][0] == "ONE")
            self.assertEqual(req[2:], ("", "", ""))

    def test_validators_are_scoped_to_the_redirected_resource(self):
        hits = []
        destination = "/a"
        payload = b"Root bulletin"

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def do_GET(self):
                hits.append((self.path, self.headers.get("If-None-Match"), self.headers.get("If-Modified-Since")))
                if self.path == "/start" and destination:
                    self.send_response(302)
                    self.send_header("Location", destination)
                    self.end_headers()
                    return
                if self.headers.get("If-None-Match") == '"shared"':
                    self.send_response(304)
                    self.end_headers()
                    return
                title = payload if self.path == "/start" else self.path.encode()
                body = RSS.replace(b"Gateway update", title)
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("ETag", '"shared"')
                self.send_header("Last-Modified", "Sun, 06 Dec 2026 12:00:00 GMT")
                self.end_headers()
                self.wfile.write(body)

        with HTTPServer(("127.0.0.1", 0), Handler) as server:
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                base = "http://127.0.0.1:%d" % server.server_port
                with patch.object(z, "FEEDS", (("ONE", base + "/start"),)):
                    f = z.Fetcher()
                    self.assertEqual(f.refresh()[0].items[0]["t"], "/a")
                    self.assertEqual(f.snapshots["ONE"]["resolved_url"], base + "/a")
                    f = z.Fetcher()
                    self.assertIsNone(f.refresh()[0].items)
                    self.assertEqual(hits[-2], ("/start", None, None))
                    self.assertEqual(hits[-1], ("/a", '"shared"', "Sun, 06 Dec 2026 12:00:00 GMT"))

                    destination = "/b"
                    self.assertEqual(f.refresh()[0].items[0]["t"], "/b")
                    self.assertEqual(hits[-1], ("/b", None, None))
                    self.assertEqual(f.snapshots["ONE"]["resolved_url"], base + "/b")

                    # Older cache files kept validators but had no record of which URL sent them.
                    saved = json.loads(self.cache.read_bytes())
                    del saved["feeds"]["ONE"]["resolved_url"]
                    self.cache.write_text(json.dumps(saved))
                    f = z.Fetcher()
                    self.assertEqual(f.snapshots["ONE"]["items"][0]["t"], "/b")
                    self.assertEqual(f.refresh()[0].items[0]["t"], "/b")
                    self.assertEqual(hits[-1], ("/b", None, None))
                    self.assertIsNone(f.refresh()[0].items)

                    destination = ""
                    self.assertEqual(f.refresh()[0].items[0]["t"], "Root bulletin")
                    self.assertEqual(hits[-1], ("/start", None, None))
                    self.assertEqual(f.snapshots["ONE"]["resolved_url"], base + "/start")
            finally:
                server.shutdown()
                worker.join()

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
                return True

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

    def test_return_from_help_and_hack_keeps_the_story(self):
        for key, overlay in (("i", "help"), ("h", "hack")):
            with self.subTest(overlay=overlay):
                f = z.Fetcher()
                f.items = z.build_view([story("First advisory", id="first"),
                                        story("Second advisory", link="https://one.example.test/second", id="second")], {})
                app = z.App(f, z.NoBacklight(), 0)
                app.on_key("x", 1)
                before = app.idx
                app.on_key(key, 2)
                self.assertEqual(app.mode, overlay)
                now = app.advance_at + 1
                app.tick(now)
                app.on_key("esc", now)
                app.tick(now)
                self.assertEqual(app.mode, "main")
                self.assertEqual(app.idx, before)
                app.tick(now + z.ADVANCE + 0.1)
                self.assertNotEqual(app.idx, before)

    def test_failed_idle_dim_leaves_navigation_and_tries_once(self):
        f = z.Fetcher()
        f.items = z.build_view([story("First advisory", id="first"),
                                story("Second advisory", link="https://one.example.test/second", id="second")], {})
        light = z.NoBacklight()
        app = z.App(f, light, 0)
        app.on_key("x", 1)
        app.on_key("p", 2)
        now = z.DIM_PLUGGED + 3
        with patch.object(light, "dim", return_value=False) as dim:
            app.tick(now)
            app.tick(now + 1)
        dim.assert_called_once()
        self.assertFalse(app.dimmed)
        before = app.idx
        app.on_key("x", now + 2)
        self.assertNotEqual(app.idx, before)

    def test_qr_margin_and_large_links(self):
        qr = z.article_qr("https://one.example.test/article")
        self.assertIsNotNone(qr)
        self.assertLessEqual(qr.width, z.H - 8)
        version = 2
        modules = 17 + 4 * version + 8
        scale = qr.width // modules
        self.assertGreater(qr.crop((0, 0, 4 * scale, qr.height)).getextrema()[0], 0)
        self.assertIsNone(z.article_qr("https://one.example.test/" + "x" * 3_000))

    def test_main_badge_reserves_space_for_undated_and_story_counter(self):
        app = z.App(z.Fetcher(), z.NoBacklight(), 0.0)
        it = {"src": "BLEEPINGCOMPUTER", "n": 2, "cat": "exploit", "ts": 0}
        app.items, app.idx = [it] * 90, 89
        app.lay = z.fit_headline("Gateway security update", 210)
        draw = Mock()
        app.draw_story(draw, 10.0, it)
        badge = next(call.args[0] for call in draw.rectangle.call_args_list if call.args[0][1] == 18)
        meta = next(call.args[0] for call in draw.text.call_args_list if call.args[1] == "undated  90/90")
        self.assertLessEqual(badge[2], meta[0] - 4)


class KeyboardTests(unittest.TestCase):
    def test_launcher_keyboard_path_is_shared(self):
        path = "/dev/input/test-launcher-keyboard"
        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_KEYBOARD_DEVICE": path}),
              patch.object(z.os, "open", return_value=42) as opened,
              patch.object(z.os, "close") as closed,
              patch.object(z.fcntl, "ioctl") as ioctl):
            kb = z.Keyboard()
            opened.assert_called_once_with(path, z.os.O_RDONLY | z.os.O_NONBLOCK)
            ioctl.assert_not_called()
            kb.close()
            closed.assert_called_once_with(42)

    def test_standalone_keyboard_falls_back_and_grabs(self):
        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_KEYBOARD_DEVICE": ""}),
              patch.object(z.glob, "glob", return_value=["/sys/class/input/event4/device/name"]),
              patch.object(z, "read_text", return_value="tca8418 keypad"),
              patch.object(z.os, "open", side_effect=[FileNotFoundError(), 42]) as opened,
              patch.object(z.fcntl, "ioctl") as ioctl):
            kb = z.Keyboard()
            self.assertEqual(kb.fd, 42)
            self.assertEqual([call.args[0] for call in opened.call_args_list],
                             ["/dev/input/cardputer-zero-internal", "/dev/input/event4"])
            ioctl.assert_called_once_with(42, 0x40044590, 1)

    def test_unreadable_launcher_keyboard_aborts_startup(self):
        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_KEYBOARD_DEVICE": "/dev/input/configured"}),
              patch.object(z.os, "open", side_effect=PermissionError()) as opened,
              patch.object(z.fcntl, "ioctl") as ioctl):
            with self.assertRaisesRegex(RuntimeError, "cannot open CardputerZero keyboard"):
                z.Keyboard()
            opened.assert_called_once()
            ioctl.assert_not_called()

    def test_keyboard_read_handles_help_and_idle_then_fails_on_device_loss(self):
        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_KEYBOARD_DEVICE": "/dev/input/configured"}),
              patch.object(z.os, "open", return_value=42)):
            kb = z.Keyboard()
        help_press = struct.pack("llHHi", 0, 0, 1, 138, 1)
        enter_press = struct.pack("llHHi", 0, 0, 1, 28, 1)
        with patch.object(z.os, "read", side_effect=[
            BlockingIOError(), help_press[:5], help_press[5:] + enter_press, OSError("device lost"), b"",
        ]):
            self.assertEqual(kb.read(), [])
            self.assertEqual(kb.read(), [])
            self.assertEqual(kb.read(), ["f1", "enter"])
            with self.assertRaisesRegex(OSError, "device lost"):
                kb.read()
            with self.assertRaisesRegex(OSError, "keyboard disconnected"):
                kb.read()

    def test_keyboard_discards_overrun_and_restores_held_shifts(self):
        def event(typ, code, val=0):
            return struct.pack("llHHi", 0, 0, typ, code, val)

        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_KEYBOARD_DEVICE": "/dev/input/configured"}),
              patch.object(z.os, "open", return_value=42)):
            kb = z.Keyboard()

        def get_keys(fd, request, state):
            self.assertEqual((fd, request, len(state)), (42, 0x80084518, 8))
            state[54 // 8] |= 1 << (54 % 8)
            return len(state)

        reads = [
            event(1, 45, 1) + event(0, 0) + event(0, 3) + event(1, 16, 1),
            BlockingIOError(),
            event(1, 42, 1) + event(0, 0) + event(1, 16, 1) + event(0, 0),
            event(1, 42) + event(1, 53, 1) + event(0, 0),
            event(1, 54) + event(1, 53, 1) + event(1, 28, 1) + event(0, 0),
        ]
        with (patch.object(z.os, "read", side_effect=reads),
              patch.object(z.fcntl, "ioctl", side_effect=get_keys) as ioctl):
            self.assertEqual(kb.read(), ["x"])
            self.assertEqual(kb.read(), [])
            ioctl.assert_not_called()
            self.assertEqual(kb.read(), [])
            ioctl.assert_called_once()
            self.assertEqual(kb.read(), ["?"])
            self.assertEqual(kb.read(), ["enter"])

    def test_keyboard_propagates_device_loss_during_resync(self):
        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_KEYBOARD_DEVICE": "/dev/input/configured"}),
              patch.object(z.os, "open", return_value=42)):
            kb = z.Keyboard()
        dropped = struct.pack("llHHi", 0, 0, 0, 3, 0)
        report = struct.pack("llHHi", 0, 0, 0, 0, 0)
        with (patch.object(z.os, "read", return_value=dropped + report),
              patch.object(z.fcntl, "ioctl", side_effect=OSError("device lost"))):
            with self.assertRaisesRegex(OSError, "device lost"):
                kb.read()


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
