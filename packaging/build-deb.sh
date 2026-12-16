#!/bin/sh
set -eu
umask 022

if [ "$#" -gt 1 ]; then
    echo "Usage: $0 [version]" >&2
    exit 2
fi
if ! command -v dpkg-deb >/dev/null || ! command -v dpkg >/dev/null; then
    echo "Building the package requires dpkg and dpkg-deb." >&2
    exit 1
fi

root=$(CDPATH='' cd "$(dirname "$0")/.." && pwd)
version=${1:-0.4.0-1}
dpkg --validate-version "$version"
output=${OUTPUT_DIR:-"$root/dist"}
case $output in
    /*) ;;
    *) output=$PWD/$output ;;
esac
mkdir -p "$output"
work=$(mktemp -d "$output/.zeroday-build.XXXXXX")
trap 'rm -rf "$work"' 0
trap 'exit 1' HUP INT TERM

stage=$work/root
app=$stage/usr/share/zeroday
docs=$stage/usr/share/doc/zeroday
launcher=$stage/usr/share/APPLaunch/applications
icons=$stage/usr/share/APPLaunch/share/images
install -d -m 755 "$stage/DEBIAN" "$stage/usr/bin" "$app" "$docs" "$launcher" "$icons"
install -m 644 "$root/zeroday.py" "$app/zeroday.py"
install -m 644 "$root/icon.png" "$icons/zeroday-store.png"
install -m 644 "$root/LICENSE" "$docs/copyright"

cat >"$stage/usr/bin/zeroday" <<'EOF'
#!/bin/sh
exec /usr/bin/python3 /usr/share/zeroday/zeroday.py "$@"
EOF
chmod 755 "$stage/usr/bin/zeroday"

# A different launcher filename lets the package and manual install coexist.
sed -e 's|^Exec=.*|Exec=/usr/bin/zeroday|' \
    -e 's|^Icon=.*|Icon=share/images/zeroday-store.png|' \
    -e 's|^Comment=.*|Comment=Security news reader for CardputerZero|' \
    "$root/zeroday.desktop" >"$launcher/zeroday-store.desktop"

size=$(du -sk "$stage/usr" | cut -f1)
cat >"$stage/DEBIAN/control" <<EOF
Package: zeroday
Version: $version
Section: web
Priority: optional
Architecture: all
Maintainer: jeffctl <110708720+jeffctl@users.noreply.github.com>
Installed-Size: $size
Depends: python3 (>= 3.11), python3-pil (>= 10.1), python3-qrcode (>= 7.4), fonts-dejavu-mono, ca-certificates
Homepage: https://github.com/jeffctl/zeroday
Description: Security news reader for M5Stack CardputerZero
 ZeroDay collects security headlines and groups related coverage from different
 publishers. Read a summary on the device or scan a QR code for the full story.
EOF

name=zeroday_${version}_all.deb
dpkg-deb --root-owner-group --build "$stage" "$work/$name"
mv -f "$work/$name" "$output/$name"
printf '%s\n' "$output/$name"
