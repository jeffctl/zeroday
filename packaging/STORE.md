# CardputerZero App Store

ZeroDay is packaged as `zeroday_0.3.0-2_all.deb`. The package installs its APPLaunch entry, icon, and `/usr/bin/zeroday`. APT installs Python, Pillow, qrcode, DejaVu Sans Mono, and the HTTPS certificates.

## Build

From the checkout on Debian, run `./packaging/build-deb.sh`. The same build runs in Docker on a Mac.

```sh
docker run --rm -v "$PWD:/src" -w /src debian:trixie-slim ./packaging/build-deb.sh
```

The package lands in `dist/`. The builder accepts an optional Debian version as its first argument. Use the same Debian image and `SOURCE_DATE_EPOCH` for repeatable builds.

## Candidate checks

On Debian 13 ARM64, all 42 regression tests passed. The first candidate upgraded to revision 2 and removed cleanly, with user files intact. Two live refreshes reached all nine publishers. The second reused five feeds with HTTP 304. Replaying an earlier capture preserved all 90 parsed articles and 69 story groups.

The second review fixed stale or oversized cache writes, redirect response handling, keyboard overruns, and headline spacing on Debian's DejaVu font. In an earlier Mac run, rendering to a mock framebuffer peaked at 43.4 MiB of process RAM. The on-device checks below cover the physical screen and controls.

## Test on the CardputerZero

If the checkout-installed copy is on the device, run `./install.sh --remove` from that checkout first. The installer and package have separate launcher entries and share the same cache. Removing either copy preserves the cache and settings.

Copy the `.deb` to the device. From its directory, run:

```sh
sudo apt install ./zeroday_0.3.0-2_all.deb
```

Open ZeroDay from APPLaunch and check the following on the device.

1. Refresh with Wi-Fi online, then open again offline with those results cached.
2. Open a report, scan its QR code, and test `x` on a story with alternate outlets.
3. Try brightness and the night clock. Quit with `q`, then reopen and hold Esc to check the launcher's exit and home redraw.
4. Compare the app's peak RAM and swap while idle, refreshing, and showing the terminal animation. `/proc/<pid>/status` reports `VmHWM` and `VmSwap`.

Remove the test package with `sudo apt remove zeroday`. [Linux process memory fields](https://docs.kernel.org/filesystems/proc.html)

## Submit after the device check

Sign in as `jeffctl` at the Developer Center and select the `.deb`. Fill in the listing fields from `app-builder.json`, including share code `ZDAY`. Add `store/icon.png` and the five PNGs in `store/screenshots/`. Use `https://github.com/jeffctl/zeroday` for the source URL and leave the email privacy checkbox enabled. [CardputerZero Developer Center](https://dev.cardputer.cc/)

Record a short video of ZeroDay running on the CardputerZero during the device check. Attach it to the pull request the Store opens for first-release review. A phone recording works. [First-release review workflow](https://github.com/CardputerZero/dev-portal/blob/main/packages-workflows/process-web-submission.yml#L493-L546)
