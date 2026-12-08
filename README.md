# ZeroDay

[![Tests](https://github.com/jeffctl/zeroday/actions/workflows/tests.yml/badge.svg)](https://github.com/jeffctl/zeroday/actions/workflows/tests.yml)

ZeroDay is a security news reader for the M5Stack CardputerZero. It pulls nine feeds onto the 320×170 display and groups repeat coverage. Open a story to see which outlets covered it, then scan the QR code for the source you want to read.

![ZeroDay headline screen](docs/story.png)

| Article summary | QR code |
| --- | --- |
| ![Article summary with alternate coverage](docs/report.png) | ![QR code for the selected outlet](docs/qr.png) |

## Install

On a CardputerZero with APPLaunch, run these commands in a terminal.

```sh
sudo apt install git python3-pil python3-qrcode fonts-dejavu-mono
git clone https://github.com/jeffctl/zeroday.git
cd zeroday
./install.sh
```

Open **ZeroDay** from APPLaunch. The installer copies the app to `/usr/local/lib/zeroday`. Run `./install.sh --remove` to remove it. Your cache and settings stay in your home directory.

To build and try the Debian package, see the [App Store test guide](packaging/STORE.md).

## Feeds

ZeroDay checks BleepingComputer, The Hacker News, Krebs on Security, SecurityWeek, Dark Reading, The Record, SANS ISC, Schneier on Security, and The Register every 15 minutes. Press `r` to check now. A failed request leaves that publisher's last successful results available offline.

The reader shows up to seven days of dated headlines. Undated stories are labeled. The threat meter counts each story once using the strongest category across its coverage in the last 24 hours. It reads `NO DATA` when there are no dated headlines in that window.

The counter next to a headline shows how many other outlets are in the group. Press `x` on the QR screen to switch outlets.

## Design

The CardputerZero has 512 MB of RAM. ZeroDay fetches two feeds at a time and parses each response as it arrives, with a 3 MB limit per response. When a publisher returns HTTP 304, ZeroDay reuses its cached articles and skips parsing that feed. [CardputerZero hardware specs](https://docs.m5stack.com/en/CardputerZero)

Within a feed, item IDs and article URLs catch revised copies of the same article. Across feeds, ZeroDay compares recent coverage and keeps one article per publisher in a group. The report and QR keep their original story and links if a refresh arrives while you are reading.

## Controls

| Key | Action |
| --- | --- |
| `x`, `c`, Space | Next story |
| `f`, `z` | Previous story |
| Enter | Summary, then QR code |
| `r` | Refresh feeds |
| `p` | Pause or resume auto-advance |
| `d` | Change brightness |
| `n` | Night clock |
| `b` | Pet Nib |
| `h` | Hack animation |
| `s` | Toggle scanlines |
| `i` | Help |
| Esc, `q` | Back or quit from the headline screen |

When the screen dims, the first key press restores brightness.

## Testing

```sh
python3 dev/logic_test.py
python3 zeroday.py --fetch
python3 zeroday.py --shots /tmp/zeroday-shots
```

GitHub Actions runs the regression tests and checks both installers on Debian 13 ARM64. The tests use local fixtures and run without display hardware. `--fetch` checks the live feeds and prints the headlines. `--shots` renders sample screens using recent headlines from the cache or a feed refresh.

## Local files

- `~/.cache/zeroday/headlines.json` holds the last feed results and story comments.
- `~/.cache/zeroday/zeroday.log` records errors.
- `~/.config/zeroday.json` stores the scanline setting.

Headlines and excerpts belong to their publishers. ZeroDay links to each original article. The app is MIT licensed. [LICENSE](LICENSE)
