"""Regression checks that run without the CardputerZero or a live feed."""
import io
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

    def test_zero_day_comments_do_not_claim_exploitation(self):
        item = story("Vendor says zero-day vulnerability was not actively exploited")
        old_claims = ("exploited in the wild. don't wait on this one.",
                      "the bad guys found it first. again.", "being exploited right now. patch it.")
        candidates = [text for _, text, _ in z.note_candidates(z.categorize(item))]
        for claim in old_claims:
            with self.subTest(claim=claim):
                self.assertNotIn(claim, candidates)
                notes = {z.skey(item): [claim, claim]}
                head, = z.build_view([item], notes)
                self.assertIn(head["note"], candidates)
                self.assertEqual(notes[z.skey(item)][0], head["note"])

    def test_corrected_headline_drops_previous_tag_comment(self):
        row = story("Vendor says Gateway vulnerability is not a zero-day", id="bulletin")
        old = z.LINES["0day"][2]
        notes = {z.skey(row): [old, old]}
        head, = z.build_view([row], notes)
        self.assertEqual(head["cat"], "vuln")
        self.assertNotEqual(head["note"], old)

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

    def test_third_outlet_cannot_join_conflicting_bulletins(self):
        now = 1_800_000_000
        title = "Acme publishes a Gateway security update"
        one = dict(story(title, stamp=now - 1), s="CVE-2099-12345")
        two = story(title, "TWO", stamp=now - 2)
        three = dict(story(title, "THREE", stamp=now - 3), s="CVE-2099-67890")
        for unnumbered in (now, now - 2, now - 4):
            with self.subTest(unnumbered=unnumbered):
                view = z.build_view([one, dict(two, ts=unnumbered), three], {}, now)
                self.assertEqual(sorted(row["n"] for row in view), [1, 2])
                for row in view:
                    sources = {row["src"], *(alt["src"] for alt in row["alts"])}
                    self.assertFalse({"ONE", "THREE"} <= sources)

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
    def test_feed_limit_keeps_newest_unique_articles_regardless_of_xml_order(self):
        def entry(i):
            return (f"<item><title>Bulletin {i}</title><guid isPermaLink='false'>{i}</guid>"
                    f"<pubDate>Sun, 06 Dec 2026 12:{i:02d}:00 GMT</pubDate></item>").encode()

        rows = [entry(i) for i in range(z.PER_FEED + 1)]
        # The same newer article appears twice, with its time expressed in a different zone.
        latest = entry(40).replace(b"12:40:00 GMT", b"05:40:00 -0700")
        for entries in (rows + [latest, latest], [latest, latest] + rows[::-1]):
            xml = RSS[:RSS.index(b"<item>")] + b"".join(entries) + b"</channel></rss>"
            with patch.object(z.time, "time", return_value=z.parse_date("2026-12-06T12:45:00Z")):
                parsed = z.parse_feed(xml, "ONE", ONE)
            self.assertEqual([it["id"] for it in parsed], ["40", *map(str, range(z.PER_FEED, 1, -1))])

    def test_atom_cap_prioritizes_published_time_and_eligible_stories(self):
        data = b"""<feed xmlns="http://www.w3.org/2005/Atom">
          <title>Release notes</title><id>urn:feed</id><updated>2026-12-06T11:00:00Z</updated>
          <entry><title>Future</title><updated>2026-12-07T11:00:00Z</updated></entry>
          <entry><title>Undated</title></entry>
          <entry><title>Old</title><updated>2026-12-06T11:00:00Z</updated>
            <published>2026-12-06T09:00:00Z</published></entry>
          <entry><title>New</title><published>2026-12-06T11:30:00+01:00</published>
            <updated>2026-12-06T10:00:00Z</updated></entry>
          </feed>"""
        with (patch.object(z.time, "time", return_value=z.parse_date("2026-12-06T11:00:00Z")),
              patch.object(z, "PER_FEED", 3)):
            self.assertEqual([row["t"] for row in z.parse_feed(data, "ONE")], ["New", "Old", "Undated"])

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

    def test_upgrade_rechecks_full_old_feed_once_and_keeps_offline_copy(self):
        now = time.time()
        rows = [story(f"Post {i}", link=f"{ONE}/{i}", stamp=now - 900 + i)
                for i in range(z.PER_FEED)]
        latest = story("Latest article", link=ONE + "/new", stamp=now - 1)
        before = z.publisher_snapshot(ONE, rows, now - 20, '"same"', resolved_url=ONE)
        partial = z.publisher_snapshot(TWO, [], now - 20, '"small"', resolved_url=TWO)
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({"schema": 2, "feeds": {"ONE": before, "TWO": partial}}))
        f = z.Fetcher()
        self.assertEqual(f.items[0]["t"], rows[-1]["t"])
        with patch.object(z, "fetch_all", return_value=[None, None]):
            f.refresh()
        self.assertEqual(len(z.Fetcher().items), z.PER_FEED)

        requests = []

        def serve(batch):
            requests.append(batch)
            body = None if batch[0][2] else [latest] + rows[:0:-1]
            return [z.FeedResult(body, '"same"', "", now, ONE), z.FeedResult(None, '"small"', "", now, TWO)]

        with patch.object(z, "fetch_all", side_effect=serve):
            f.refresh()
            restarted = z.Fetcher()
            restarted.refresh()
        self.assertEqual(restarted.items[0]["t"], latest["t"])
        self.assertEqual([[req[2] for req in batch] for batch in requests],
                         [["", '"small"'], ['"same"', '"small"']])

    def test_legacy_flat_cache_orders_before_limiting(self):
        now = time.time()
        rows = [story(f"Post {i}", link=f"{ONE}/{i}", stamp=now - 900 + i)
                for i in range(z.PER_FEED + 1)]
        self.cache.parent.mkdir()
        self.cache.write_text(json.dumps({"items": rows}))
        self.assertEqual(z.Fetcher().items[0]["t"], rows[-1]["t"])

    def test_scheduled_articles_after_the_cutoff_on_an_unchanged_feed(self):
        entries = (f"<item><title>Story {i}</title><pubDate>Sun, 06 Dec 2026 12:{i:02d}:00 GMT</pubDate></item>"
                   for i in (14, 11, 12))
        data = RSS[:RSS.index(b"<item>")] + "".join(entries).encode() + b"</channel></rss>"
        start = z.parse_date("2026-12-06T12:11:50Z")
        replies = []

        def serve(req, timeout):
            if req.has_header("If-none-match") or req.has_header("If-modified-since"):
                replies.append(304)
                raise z.urllib.error.HTTPError(ONE, 304, "Not modified", {}, io.BytesIO())
            replies.append(200)
            response = io.BytesIO(data)
            response.url, response.status = ONE, 200
            response.headers = {"ETag": '"one"', "Last-Modified": "Sun, 06 Dec 2026 12:11:00 GMT"}
            return response

        with (patch.multiple(z, PER_FEED=1, FEEDS=(("ONE", ONE),)),
              patch.object(z.urllib.request, "build_opener") as opener, patch.object(z.time, "time") as clock):
            opener.return_value.open.side_effect = serve
            for offset, expected in [(0, 11), (9, 11), (10, 12), (60, 12), (130, 14), (150, 14)]:
                clock.return_value = start + offset
                f = z.Fetcher()  # Reopen the cache between polls.
                f.refresh()
                self.assertEqual([it["t"] for it in f.items], [f"Story {expected}"])
        self.assertEqual(replies, [200, 304, 200, 304, 200, 304])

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

    def test_new_lead_replaces_cached_story_at_boot_and_during_rotation(self):
        now = time.time()
        old = story("Local event", stamp=now - 2000)
        new = story("Weather today", "TWO", stamp=now - 100)
        z.save_cache({"ONE": z.publisher_snapshot(ONE, [old], now - 900)}, {})
        for phase in ("boot", "reading", "timer due"):
            with self.subTest(phase=phase), patch.object(z, "save_cache"):
                f = z.Fetcher()
                app = z.App(f, z.NoBacklight(), 0)
                if phase != "boot":
                    app.on_key("x", 1)
                self.assertEqual(app.cur()["t"], old["t"])
                replies = [z.FeedResult(None, "", ""), z.FeedResult([new], "", "")]
                with patch.object(z, "fetch_all", return_value=replies):
                    f.refresh()
                app.tick({"boot": app.boot_len + 1, "reading": 2, "timer due": app.advance_at + 1}[phase])
                self.assertEqual((app.mode, app.idx, app.cur()["t"]), ("main", 0, new["t"]))
                self.assertEqual(app.lay.lines, [new["t"]])
                app.tick(app.advance_at + 0.1)
                self.assertEqual(app.cur()["t"], old["t"])

    def test_new_coverage_takes_the_lead_even_when_the_group_is_known(self):
        now = time.time()
        lead = story("Local event", stamp=now - 120)
        old = story("Northbridge announces an update", "TWO", stamp=now - 600)
        new = story(old["t"], link=ONE + "/update", stamp=now - 10)
        z.save_cache({"ONE": z.publisher_snapshot(ONE, [lead], now - 90),
                      "TWO": z.publisher_snapshot(TWO, [old], now - 90)}, {})
        f = z.Fetcher()
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        replies = [z.FeedResult([lead, new], "", ""), z.FeedResult(None, "", "")]
        with patch.object(z, "fetch_all", return_value=replies):
            f.refresh()
        self.assertEqual(f.new, 0)
        app.tick(2)
        self.assertEqual((app.idx, app.cur()["l"], app.cur()["n"]), (0, new["l"], 2))

    def test_new_lead_with_same_publication_time_follows_feed_order(self):
        stamp = time.time() - 30
        old = story("Local event", "TWO", stamp=stamp)
        first = story("Weather today", stamp=stamp)
        f = z.Fetcher()
        f.items = z.build_view([old], {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        f.items = z.build_view([first, old], {})
        f.version += 1
        app.tick(2)
        self.assertEqual((app.idx, app.cur()["t"]), (0, first["t"]))

    def test_paused_story_waits_for_resume_before_showing_new_lead(self):
        now = time.time()
        old = story("Local event", stamp=now - 120)
        new = story("Weather today", "TWO", stamp=now - 60)
        f = z.Fetcher()
        f.items = z.build_view([old], {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        app.on_key("p", 2)
        f.items = z.build_view([new, old], {})
        f.version += 1
        app.tick(3)
        self.assertEqual(app.cur()["t"], old["t"])
        app.on_key("p", 4)
        app.tick(4)
        self.assertEqual(app.cur()["t"], new["t"])

    def test_backfill_keeps_position_and_manual_refresh_returns_to_first(self):
        now = time.time()
        rows = [story("Local event", stamp=now - 20),
                story("Weather today", "TWO", stamp=now - 60)]
        f = z.Fetcher()
        f.items = z.build_view(rows, {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        app.on_key("x", 2)
        rows.append(story("Earlier bulletin", link=ONE + "/old", stamp=now - 600))
        f.items = z.build_view(rows, {})
        f.version += 1
        app.tick(3)
        self.assertEqual(app.idx, 1)
        app.on_key("r", 4)
        self.assertTrue(f.wake.is_set())
        self.assertEqual(app.idx, 0)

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
        # The original group can return below a newer headline while the QR is open.
        incoming = story("Another story", id="d", link=ONE + "/new", stamp=old["ts"] + 30)
        f.items = z.build_view([old, alternate, incoming], {})
        f.version += 1
        app.tick(5.6)
        app.frame(5.7)
        self.assertEqual(app.qr[0], alternate["l"])
        app.on_key("q", 6)
        app.on_key("esc", 7)
        self.assertEqual(app.mode, "main")
        self.assertEqual(app.cur()["id"], "d")
        self.assertFalse(app.report_sources)

    def test_ink_only_visits_schneiers_friday_squid_posts(self):
        title = "Friday Squid Blogging: A very small squid"
        f = z.Fetcher()
        for src, text, visitor in (("SCHNEIER", title, True), ("TWO", title, False),
                                   ("SCHNEIER", "Squid proxy gets an update", False)):
            with self.subTest(source=src, text=text):
                f.items = z.build_view([story(text, src)], {})
                app = z.App(f, z.NoBacklight(), 0)
                app.on_key("x", 1)
                self.assertEqual(app.ink, visitor)
                app.on_key("b", 8)
                self.assertEqual(app.pet_line == z.INK_PET, visitor)
                self.assertEqual(app.mood(8, app.cur()), "love")

    def test_ink_keeps_text_and_meter_clear_at_both_headline_lengths(self):
        for length in (1, 15):
            title = "Friday Squid Blogging: " + "Giant squid " * length
            f = z.Fetcher()
            f.items = z.build_view([story(title, "SCHNEIER")], {})
            app = z.App(f, z.NoBacklight(), 0)
            app.on_key("x", 1)
            start = app.head_done + 0.4
            bottom = 33 + len(app.lay.lines) * app.lay.lh
            self.assertEqual(bottom > 81, length > 1)
            areas = [(z.X0, 18, z.W, bottom), (0, 114, 92, 154), (0, 0, z.W, 15)]
            with patch.object(z.time, "time", return_value=f.items[0]["ts"] + 5):
                app.bat = None
                with patch.object(z.time, "strftime", return_value="10:00am"):
                    base = app.render_main(start)
                    for i in range(216):
                        now = start + i / 10
                        if i == 53:
                            app.on_key("b", now)
                        frame = app.render_main(now)
                        for box in areas:
                            self.assertEqual(frame.crop(box).tobytes(), base.crop(box).tobytes(),
                                             (length, i, box))

    def test_blue_splat_only_changes_the_laptop(self):
        nib = z.Nib()
        dark = nib.render("idle", 0.1)
        light = nib.render("idle", 0.6)
        for image in (dark, light):
            r, g, b, _ = image.getpixel((8 * 4, 15 * 4))
            self.assertGreater(b, g)
            self.assertGreater(g, r)
            self.assertEqual(image.getpixel((5 * 4, 14 * 4))[:3], z.ART_COLORS["P"])
        self.assertNotEqual(dark.getpixel((32, 60)), light.getpixel((32, 60)))

    def test_catchup_counts_stories_once_and_returns_to_latest(self):
        now = time.time()
        f = z.Fetcher()
        old = story("Original story", stamp=now - 600)
        f.items = z.build_view([old], {})
        z.App(f, z.NoBacklight(), 0).save_session()
        also = story(old["t"], "TWO", stamp=now - 180)
        first = story("New weather report", link=ONE + "/sun", stamp=now - 120)
        second = story("City council vote", link=ONE + "/vote", stamp=now - 60)
        f.items = z.build_view([old, also, first, second], {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        self.assertGreater(app.welcome_until, 1)
        app.on_key("a", 2)
        self.assertEqual([i["t"] for i in app.items], [second["t"], first["t"]])
        app.tick(app.advance_at + 1)
        self.assertEqual(app.cur()["t"], first["t"])
        newer = story("Traffic report", link=ONE + "/traffic", stamp=now - 10)
        f.items = z.build_view([newer, first, second, old], {})
        f.version += 1
        app.tick(app.advance_at - 1)
        self.assertEqual(app.cur()["t"], first["t"])
        app.tick(app.advance_at + 1)
        self.assertIsNone(app.collection)
        self.assertEqual(app.cur()["t"], newer["t"])

    def test_first_visit_and_empty_session_do_not_invent_a_backlog(self):
        f = z.Fetcher()
        f.items = z.build_view([story("Only article")], {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        app.on_key("a", 2)
        self.assertFalse(app.away)
        self.assertIsNone(app.collection)
        app.save_session()
        z.App(z.Fetcher(), z.NoBacklight(), 0).save_session()
        restarted = z.App(f, z.NoBacklight(), 0)
        self.assertFalse(restarted.away)
        self.assertEqual(restarted.welcome_until, 0)

    def test_saved_group_survives_offline_restart_with_both_links(self):
        path = self.cache.parent / "saved.json"
        f = z.Fetcher()
        lead = story("Two sources on this story", id="one")
        alt = story(lead["t"], "TWO", stamp=lead["ts"] - 60)
        f.items = z.build_view([lead, alt], {})
        app = z.App(f, z.NoBacklight(), 0, saved_path=path)
        app.on_key("x", 1)
        app.on_key("m", 2)
        self.assertTrue(app.marked)
        with patch.object(z.time, "time", return_value=time.time() + 10 * z.DAY):
            offline = z.App(z.Fetcher(), z.NoBacklight(), 0, saved_path=path)
            offline.on_key("x", 1)
            self.assertIsNone(offline.cur())
            offline.on_key("l", 2)
            self.assertEqual(offline.cur()["t"], lead["t"])
            offline.on_key("enter", 3)
            offline.on_key("enter", 4)
            offline.frame(4.1)
            self.assertEqual(offline.qr[0], lead["l"])
            offline.on_key("x", 5)
            offline.frame(5.1)
            self.assertEqual(offline.qr[0], alt["l"])
            offline.on_key("q", 6)
            offline.on_key("q", 7)
            offline.on_key("m", 8)
            self.assertIsNone(offline.cur())
            self.assertIsNone(offline.collection)
            self.assertEqual(z.load_saved(path), [])

    def test_regrouping_refreshes_saved_marker_and_removes_only_one_copy(self):
        now = time.time()
        one = story("Article North", stamp=now - 10)
        two = story("Article South", "TWO", stamp=now - 30)
        for save_both in (False, True):
            with self.subTest(save_both=save_both):
                f = z.Fetcher()
                f.items = z.build_view([one, two], {})
                app = z.App(f, z.NoBacklight(), 0)
                app.on_key("x", 1)
                if save_both:
                    app.on_key("m", 2)
                for t, k in enumerate(("x", "m", "f"), 3):
                    app.on_key(k, t)
                self.assertEqual(app.marked, save_both)
                f.items = z.build_view([one, dict(two, t=one["t"])], {})
                f.version += 1
                app.tick(6)
                self.assertEqual(app.cur()["n"], 2)
                self.assertTrue(app.marked)
                app.on_key("m", 7)
                self.assertEqual([it["l"] for it in app.saved], [two["l"]] if save_both else [])
                self.assertEqual(app.marked, save_both)
                if save_both:
                    app.on_key("l", 8)
                    app.on_key("m", 9)
                    self.assertFalse(app.marked)
                    self.assertIsNone(app.collection)

    def test_saved_and_paused_rotation_survive_a_refresh(self):
        f = z.Fetcher()
        a, b = story("Existing article"), story("Earlier article", link=ONE + "/old", stamp=time.time() - 300)
        f.items = z.build_view([a, b], {})
        app = z.App(f, z.NoBacklight(), 0)
        for t, k in enumerate(("x", "m", "x", "p", "l"), 1):
            app.on_key(k, t)
        new = story("New first headline", link=ONE + "/new", stamp=time.time() - 5)
        f.items = z.build_view([new, a, b], {})
        f.version += 1
        app.tick(6)
        self.assertEqual(app.cur()["t"], a["t"])
        app.on_key("esc", 7)
        self.assertEqual(app.cur()["t"], b["t"])
        app.on_key("p", 8)
        self.assertEqual(app.cur()["t"], new["t"])
        self.assertTrue(app.running)

    def test_saved_list_does_not_overwrite_on_error_or_evict_at_limit(self):
        path = self.cache.parent / "saved.json"
        path.parent.mkdir()
        path.write_text("broken")
        f = z.Fetcher()
        f.items = z.build_view([story("A"), story("B", link=ONE + "/b")], {})
        app = z.App(f, z.NoBacklight(), 0, saved_path=path)
        app.on_key("x", 1)
        app.on_key("m", 2)
        self.assertIn("ERROR", app.banner)
        self.assertEqual(path.read_text(), "broken")
        path.write_text("[]")
        app = z.App(f, z.NoBacklight(), 0, saved_path=path)
        app.on_key("x", 1)
        with patch.object(z, "write_json", side_effect=OSError("full")):
            app.on_key("m", 2)
        self.assertFalse(app.marked)
        self.assertEqual(path.read_text(), "[]")
        app.on_key("m", 3)
        app.on_key("x", 4)
        with patch.object(z, "SAVED_LIMIT", 1):
            app.on_key("m", 5)
        self.assertIn("FULL", app.banner)
        self.assertEqual([it["t"] for it in z.load_saved(path)], [f.items[0]["t"]])

    def test_help_has_two_readable_pages_and_returns_to_the_same_story(self):
        f = z.Fetcher()
        f.items = z.build_view([story("One"), story("Two", link=ONE + "/two")], {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        app.on_key("x", 2)
        for now, (key, page) in enumerate((("i", 0), ("i", 1), ("x", 0), ("f", 1)), 3):
            app.on_key(key, now)
            self.assertEqual((app.mode, app.help_page), ("help", page))
            with patch.object(z, "Draw") as draw:
                app.render_help(now)
            labels = [call.args for call in draw.return_value.text.call_args_list]
            self.assertEqual(len(labels), 18)
            self.assertIn("B" if page else "M", [text for _, text, *_ in labels])
            right = {}
            for (x, y), text, font, _ in labels:
                self.assertIs(font, z.F_HEAD[13])
                self.assertGreater(x, right.get(y, -1))
                right[y] = x + z.tl(font, text)
                self.assertLessEqual(right[y], z.W)
                self.assertLessEqual(y + sum(font.getmetrics()), z.H)
        app.on_key("esc", 7)
        self.assertEqual((app.mode, app.idx), ("main", 1))
        app.on_key("i", 8)
        self.assertEqual(app.help_page, 0)

    def test_catchup_and_saved_views_do_not_replace_the_live_session(self):
        f = z.Fetcher()
        original = story("Original", stamp=time.time() - 1000)
        f.items = z.build_view([original], {})
        app = z.App(f, z.NoBacklight(), 0)
        app.on_key("x", 1)
        app.on_key("m", 2)
        app.on_key("l", 3)
        recent = story("Traffic update", link=ONE + "/traffic")
        f.items = z.build_view([original, recent], {})
        f.version += 1
        app.tick(4)
        self.assertEqual(app.collection, "saved")
        self.assertEqual(app.cur()["l"], original["l"])
        app.save_session()
        self.assertNotIn(original["l"], self.conf.read_text())
        self.assertEqual(z.App(f, z.NoBacklight(), 0).away, [])
        app.on_key("l", 5)
        self.assertEqual(app.cur()["l"], recent["l"])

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


class StoreTests(unittest.TestCase):
    def test_icons_match_the_reader_sprite(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        with tempfile.TemporaryDirectory() as folder:
            output = pathlib.Path(folder) / "icon.png"
            for path, size in (("icon.png", 100), ("store/icon.png", 256)):
                z.make_icon(output, size)
                with self.subTest(path=path), z.Image.open(output) as fresh, z.Image.open(root / path) as saved:
                    self.assertEqual(saved.size, (size, size))
                    self.assertEqual(saved.convert("RGBA").tobytes(), fresh.tobytes())

    def test_listing_matches_app_and_store_dimensions(self):
        root = pathlib.Path(__file__).resolve().parents[1]
        manifest = json.loads((root / "app-builder.json").read_text())
        self.assertEqual(manifest["version"].rsplit("-", 1)[0], z.VERSION)
        self.assertEqual(manifest["bin_name"], manifest["package_name"])
        listing = manifest["store"]
        self.assertTrue(1 <= len(listing["summary"]) <= 80)
        self.assertRegex(listing["share_code"], r"^[A-Z0-9]{4}$")
        self.assertTrue(1 <= len(listing["screenshots"]) <= 6)
        self.assertEqual(len(set(listing["screenshots"])), len(listing["screenshots"]))
        for path in [listing["icon"], *listing["screenshots"]]:
            with self.subTest(path=path), z.Image.open(root / path) as image:
                self.assertEqual(image.format, "PNG")
                self.assertEqual(image.size, (256, 256) if path == listing["icon"] else (z.W, z.H))
                image.verify()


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

    def test_holding_a_collection_key_cannot_toggle_or_remove_twice(self):
        with (patch.dict(z.os.environ, {"APPLAUNCH_LINUX_KEYBOARD_DEVICE": "/dev/input/configured"}),
              patch.object(z.os, "open", return_value=42)):
            kb = z.Keyboard()
        events = b"".join(kb.EVENT.pack(0, 0, 1, code, value)
                          for code in (30, 23, 38, 50, 45) for value in (1, 2, 0))
        with patch.object(z.os, "read", return_value=events):
            self.assertEqual(kb.read(), ["a", "i", "l", "m", "x", "x"])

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
