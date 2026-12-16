# ZeroDay

[![Tests](https://github.com/jeffctl/zeroday/actions/workflows/tests.yml/badge.svg)](https://github.com/jeffctl/zeroday/actions/workflows/tests.yml)

I keep an [M5Stack CardputerZero](https://docs.m5stack.com/en/CardputerZero) on my desk. ZeroDay is what I leave running on it. Nib, the little guy behind the laptop, types out the latest headlines from nine cybersecurity feeds.

![Nib shows a headline and both publishers' QR codes, then meets Ink and saves a story](docs/zeroday.gif)

The `+1` beside The Register means another outlet covered the story. In this example, BleepingComputer published its report almost 12 hours earlier. The newer headline leads, and I can still get to both articles.

Press **Enter** for the summary and **Enter** again for the QR code. Press **X** to switch publishers. If a refresh comes in while you're reaching for your phone, the code stays put.

On Bruce Schneier's Friday Squid Blogging posts, [Ink swims over to the laptop](docs/ink.gif). Press **B** to pet them both.

[Headline](docs/story.png) · [Report](docs/report.png) · [QR code](docs/qr.png) · [Nib and Ink](docs/pet.png) · [Night clock](docs/clock.png)

## Where the news comes from

ZeroDay checks [BleepingComputer](https://www.bleepingcomputer.com/feed/), [The Hacker News](https://feeds.feedburner.com/TheHackersNews), [Krebs on Security](https://krebsonsecurity.com/feed/), [SecurityWeek](https://www.securityweek.com/feed/), [Dark Reading](https://www.darkreading.com/rss.xml), [The Record](https://therecord.media/feed), [SANS ISC](https://isc.sans.edu/rssfeed.xml), [Schneier on Security](https://www.schneier.com/feed/atom/), and [The Register](https://www.theregister.com/security/headlines.atom) every 15 minutes.

Each publisher has its own cache. A failed request leaves the last good copy in place. `PARTIAL` means some feeds failed. `NO UPLINK` means none answered successfully.

## How a story gets to the screen

**Which story goes first?** ZeroDay reads each feed to the end, keeping up to 12 articles per outlet. Publication time wins over feed order. The reader shows up to 90 groups, newest first, with a seven-day window for dated articles. Future dates wait and undated stories go last. A new lead takes over the rotation unless you've paused it.

One [regression test](dev/logic_test.py) starts at 12:11:50 with a full cache and a story dated 12:12. The story isn't due yet. On the next check the publisher can return HTTP 304 because the feed hasn't changed. The clock has. ZeroDay remembers the earliest publication time it skipped and requests a fresh copy of that feed once the story is due.

**What counts as the same story?** Within a feed, article IDs and URLs catch revisions. Across publishers, ZeroDay compares titles, summaries and CVE IDs. It gives uncommon words more weight. A group gets one link per publisher. Two reports that name different single CVEs stay separate even if a third outlet runs a similar headline without an ID. Grouping is a heuristic, so I keep the source links handy.

**What does the meter mean?** Nib tags headlines by keyword. The meter averages the strongest tag weight for each story covered in the last 24 hours. A story that ran on five sites counts once. `NO DATA` means there were no dated stories in that window. The score describes the headlines. It can't tell whether a particular system is affected.

**How does it fit?** The CardputerZero has 512 MB of RAM and a 320×170 screen. Two background workers stream RSS and Atom responses with a 3 MB limit per feed. HTTP 304 reuses the cached articles. The display code caches text and writes only the rectangle that changed to the Linux framebuffer.

## Install on the CardputerZero

[Download the latest ZeroDay release](https://github.com/jeffctl/zeroday/releases/latest) for the Debian package, SHA-256 checksum and install command. If you're switching from a source install, follow the [migration steps](packaging/STORE.md#check-the-release-on-a-cardputerzero) to avoid a second launcher icon.

To install from source on Debian 13 with APPLaunch, run the following on the device.

```sh
sudo apt install ca-certificates git python3-pil python3-qrcode fonts-dejavu-mono
git clone https://github.com/jeffctl/zeroday.git
cd zeroday
./install.sh
```

Open **ZeroDay** from APPLaunch. The source installer copies the app to `/usr/local/lib/zeroday`. Run `./install.sh --remove` to remove that copy. Your saved stories, cache and settings stay in your home directory.

## Catch up or read later

After you quit and reopen ZeroDay, the [welcome message](docs/welcome.png) shows how many stories arrived. Press **A** for [one pass through those stories](docs/catchup.png). If a new outlet joins a story from the last session, it counts as the same story. The first run starts with the regular feed.

Press **M** on a headline to keep the summary and all its source links. A blue asterisk marks a saved story. Press **L** to open [your list](docs/saved.png). The 20 slots are yours to manage. When they're full, press **M** on a saved story to free a slot. Saved stories stay on the device past the seven-day cutoff. You still need a connection on your phone to open the original article.

## Controls

| Key | Action |
| --- | --- |
| `x`, `c`, Space | Next headline or switch sources on the QR screen |
| `f`, `z` | Previous headline |
| `f`, `x` in a report | Scroll up or down |
| Enter | Open the report, then the QR code |
| `a` | Play the new stories or return to the main feed |
| `m` | Save or remove the current headline |
| `l` | Open or close the saved list |
| `r` | Refresh now and return to the latest headline unless paused |
| `p` | Pause or resume the rotation |
| `d`, `n` | Change brightness or open the night clock |
| `b` | Pet Nib and, when visiting, Ink |
| `h`, `s` | Play the [terminal animation](docs/hack.png) or toggle scanlines |
| `i` | Open [Reading](docs/keys.png). Press `i` or `x` to flip to [Nib and Display](docs/display.png) |
| Esc, `q` | Go back or quit from the headline screen |

When the screen dims, the first key press restores brightness.

## Try it without the hardware

On Linux or macOS with Python 3.11+, Pillow 10.1+ and qrcode 7.4+, the following commands run offline. The tests use local fixtures and two loopback HTTP servers. The demo replays four dated feed entries through the app's renderer without reading your cache or settings.

```sh
python3 dev/logic_test.py
python3 dev/demo.py /tmp/zeroday-demo
```

Open `/tmp/zeroday-demo/docs/zeroday.gif` or look in `/tmp/zeroday-demo/store/screenshots/` for the six screens at device resolution. The checked-in preview uses Debian's DejaVu Sans Mono.

To check the publishers live and render screens from your own headlines, run the following.

```sh
python3 zeroday.py --fetch
python3 zeroday.py --shots /tmp/zeroday-shots
```

The [ARM64 test workflow](.github/workflows/tests.yml) also decodes the demo QR code and checks both installers on Debian 13.

## Local files

- `~/.cache/zeroday/headlines.json` holds feed results and Nib's comments.
- `~/.cache/zeroday/zeroday.log` records errors.
- `~/.config/zeroday.json` stores the scanline setting and hashes of article IDs and links from the last session.
- `~/.local/share/zeroday/saved.json` holds your saved headlines, summaries and links.

Headlines and excerpts belong to their publishers. ZeroDay links to the original articles. The code is [MIT licensed](LICENSE).
