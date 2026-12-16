# CardputerZero App Store

The release file is `dist/zeroday_0.4.0-1_all.deb`. It installs `/usr/bin/zeroday`, the Python app, its license, and a launcher entry and icon. APT handles Python, Pillow, qrcode, DejaVu Sans Mono and HTTPS certificates.

## Build from source

From the repository root on Debian, run the package builder.

```sh
SOURCE_DATE_EPOCH=1797379200 ./packaging/build-deb.sh
```

On a Mac with Docker, use the Debian image.

```sh
docker run --rm -e SOURCE_DATE_EPOCH=1797379200 -v "$PWD:/src" -w /src debian:trixie-slim ./packaging/build-deb.sh
```

The timestamp is fixed at midnight UTC on December 16, 2026 for this release. Rebuilding with the same Debian tools and timestamp produced identical bytes. The builder accepts an optional Debian version as its first argument and writes to `dist/` by default.

## Check the release on a CardputerZero

If you installed from source, run `./install.sh --remove` from that checkout to avoid two ZeroDay icons. Both installs use the same saved stories, settings and cache. If you already have the Debian package, APT upgrades it in place.

Copy the package to the device. From the directory containing the file, run the following.

```sh
sudo apt install ./zeroday_0.4.0-1_all.deb
zeroday --version
```

Expect `ZeroDay 0.4.0`. Open **ZeroDay** from APPLaunch.

1. Move a few stories ahead, then press `r`. The counter should return to `01`. A newer headline arriving during a pause should wait until you resume with `p`.
2. Find a headline with a `+1` or higher. Press Enter twice, scan the QR code, then press `x` and check the other publisher's link.
3. Press `i` to open Reading. Use `i` or `x` to flip to Nib and Display. Check that both pages are readable, then press Esc.
4. Press `m` to save a headline. Press `l` and open its report. Press Esc twice to return to the live feed. Try `b` to pet Nib, `d` for brightness and `n` for the night clock. If a Friday Squid Blogging story is in the feed, check that Ink stays clear of the title.
5. Wake the screen, quit with `q` and check that APPLaunch redraws. Reopen offline and check that `l` still shows the saved story. The live header should say `NO UPLINK` after a failed refresh. Try the launcher's long Esc press.
6. Reopen online after new stories arrive. Press `a` to play just those stories. Check that you return to the regular feed after the last one.

To remove the package, run `sudo apt remove zeroday`. The reader's saved stories, cache and settings stay in your home directory.

## Submit

Sign in to the [Developer Center](https://dev.cardputer.cc/) as `jeffctl` and select the `.deb`. Review the local package checks before submitting.

Use [app-builder.json](../app-builder.json) for the listing. The source URL is [github.com/jeffctl/zeroday](https://github.com/jeffctl/zeroday). Once the manifest and assets are on the public default branch, the portal can import them. Otherwise use the local files. Check the title **ZeroDay**, share code **ZDAY**, categories **Security** and **Media**, MIT license, and the **Network** permission. Leave email privacy enabled.

Use the [256×256 icon](../store/icon.png) and the six [320×170 screenshots](../store/screenshots/) in manifest order. The Store takes the original PNGs.

For the [first release](https://github.com/CardputerZero/packages/blob/main/.github/workflows/process-web-submission.yml#L492-L546), attach a short video of the app running on a real CardputerZero to the Store review pull request. Start filming on a headline with a `+1` so the boot screen's network addresses stay out of the clip. Press Enter twice to show the report and QR code, then X for the second publisher. Press Esc twice to return to the headline, B to pet Nib and Q to show the launcher again.

## Checks for 0.4.0-1

All 69 tests passed on macOS and in a 512 MB Debian 13 ARM64 container. The Debian run covered the source installer, a clean package install and upgrades from `0.3.0-2`, `0.3.1-1` and `0.3.1-2`. The installed app rendered both help pages and the launcher icon as a regular user. A saved story reopened with both source links. Saved stories, cache and settings kept the same checksums after removal.

Two refreshes reached all nine publishers. The sample contained 90 articles, 79 in the reading window and 72 grouped headlines. The first headline matched the newest eligible timestamp. ZBar decoded all 79 links from the rendered screens. A simulated RGB565 framebuffer matched the full image across 635 writes.

On a CardputerZero running Gh0st OS 0.7.1, all 69 tests passed. Building [the same commit](https://github.com/jeffctl/zeroday/commit/ad750bdfeb8f558d753e6028c49afa5822618935) on the device produced a byte-for-byte match for the release package. The reader loaded a copy of the original cache, refreshed all nine feeds and put the newest eligible story first. ZBar decoded all 79 links on the device. After installation, `zeroday --shots` rendered 14 screens. Both help pages matched the images in the README.

Those checks ran over SSH with the backlight off. The physical key presses, LCD readability, brightness controls and return to the launcher still need a hands-on check.

The Store's [listing](https://github.com/CardputerZero/packages/blob/main/.github/scripts/store_meta_policy.py) and [install path](https://github.com/CardputerZero/packages/blob/main/.github/scripts/install_path_policy.py) checks passed locally. The Store checks name and share code availability again at submission.
