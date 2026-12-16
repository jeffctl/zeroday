"""Render the README and Store preview with the real UI and an offline feed sample."""
import argparse
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import zeroday as z


# Four feed entries from December 2026. Keep the original publication times
# so the app selects the lead, groups the two outlets and builds both QR codes.
SAMPLE = (
    ("THE REGISTER", "2026-12-16T03:50:45Z",
     "Security vendor Trend Micro’s Japanese operation succumbs to NemesIIS attack",
     "https://www.theregister.com/security/2026/12/16/"
     "security-vendor-trend-micros-japanese-operation-succumbs-to-nemesiis-attack/5316920",
     "Fixed 50,000 vulnerable servers. Attackers found one it missed"),
    ("BLEEPINGCOMPUTER", "2026-12-15T16:00:30Z",
     "Trend Micro discloses data breach after NemesIIS attacks",
     "https://www.bleepingcomputer.com/news/security/trend-micro-discloses-data-breach-after-nemesiis-attacks/", ""),
    ("KREBS", "2026-12-16T03:00:29Z",
     "AI Attack Tools are Making Margin Calls on Tech Debt",
     "https://krebsonsecurity.com/2026/12/ai-attack-tools-are-making-margin-calls-on-tech-debt/", ""),
    ("SCHNEIER", "2026-12-11T22:06:33Z",
     "Friday Squid Blogging: Giant Squid Photo from Antarctic Ocean",
     "https://www.schneier.com/blog/archives/2026/12/friday-squid-blogging-giant-squid-photo-from-antarctic-ocean.html", ""),
)


def sample_cache():
    feeds = dict(z.FEEDS)
    snapshots, notes = {}, {}
    for src, published, title, link, summary in SAMPLE:
        row = dict(src=src, ts=z.parse_date(published), t=title, l=link, s=summary)
        snapshots[src] = z.publisher_snapshot(feeds[src], [row])
        note = z.LINES[z.categorize(dict(row))["cat"]][0]
        if src == "THE REGISTER":
            note = z.COVER_LINES[0].format(k="two")
        notes[z.skey(row)] = [note, note]
    return snapshots, notes


def render(out):
    docs, screens = out / "docs", out / "store" / "screenshots"
    docs.mkdir(parents=True, exist_ok=True)
    screens.mkdir(parents=True, exist_ok=True)
    z.make_icon(out / "icon.png")
    z.make_icon(out / "store" / "icon.png", size=256)
    now = z.parse_date("2026-12-16T03:55:00Z")
    local = time.gmtime(now - 7 * 3600)
    clock = SimpleNamespace(time=lambda: now, localtime=lambda: local,
                            strftime=lambda fmt: time.strftime(fmt, local))
    info = dict(cpus=4, ram=352, bat=82, wifi=("wlan0", "192.0.2.1"), vpn=None)
    with patch.multiple(z, time=clock, load_cache=sample_cache, load_conf=dict,
                        sysinfo=lambda: info, battery=lambda: info["bat"], plugged=lambda: True):
        app = z.App(z.Fetcher(), z.NoBacklight(), 0)
        app.rnd.seed(42)

        def frame(t, name=None, store_name=None):
            app.tick(t)
            image = app.frame(t)
            if store_name:
                image.save(screens / (store_name + ".png"))
            large = image.resize((z.W * 2, z.H * 2), z.Image.Resampling.NEAREST)
            if name:
                large.save(docs / (name + ".png"))
            return large

        frame(app.boot_len - 0.3, "boot")
        app.on_key("x", 4)
        keys = {16: "enter", 47: "enter", 72: "x", 96: "esc", 97: "esc", 98: "f",
                164: "b", 194: "m", 211: "l", 272: "l", 273: "x"}
        shots = {0: ("story", "headlines"), 30: ("report", "report"), 50: ("qr", "qr"),
                 167: ("pet", "pet"), 271: ("saved", None)}
        frames = []
        for step in range(285):
            t = 9 + step / 10
            if step in keys:
                app.on_key(keys[step], t)
            image = frame(t, *shots.get(step, ()))
            frames.append(image.convert("P", palette=z.Image.Palette.ADAPTIVE))
        for name, clip in (("zeroday", frames), ("ink", frames[98:194])):
            clip[0].save(docs / (name + ".gif"), save_all=True, append_images=clip[1:],
                         duration=100, loop=0, optimize=True)

        app.on_key("i", 38)
        frame(39, "keys")
        app.on_key("i", 40)
        frame(41, "display")
        app.on_key("esc", 42)
        app.on_key("n", 43)
        frame(44, "clock", "clock")
        app.on_key("x", 45)
        app.on_key("h", 46)
        for step in range(24):
            app.rain.step(46 + step / 12)
        frame(48, "hack", "terminal")

        # Replay a session in which only the oldest story was already present.
        with patch.object(z, "load_conf", return_value={"previous": sorted(z.story_ids(app.live[-1]))}):
            app = z.App(z.Fetcher(), z.NoBacklight(), 0)
            app.rnd.seed(42)
            app.on_key("x", 4)
            frame(9, "welcome")
            app.on_key("a", 10)
            frame(15, "catchup")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="output root for docs/ and store/screenshots/")
    render(parser.parse_args().directory)
