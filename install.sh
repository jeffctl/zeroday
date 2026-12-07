#!/bin/sh
set -eu

case ${1-} in
    ""|--remove) ;;
    *) echo "Usage: $0 [--remove]" >&2; exit 2 ;;
esac

here=$(CDPATH='' cd "$(dirname "$0")" && pwd)
destdir=${DESTDIR:-}
apps=$destdir${APPS:-/usr/share/APPLaunch/applications}
icons=$destdir${ICONS:-/usr/share/APPLaunch/share/images}
appdir=$destdir/usr/local/lib/zeroday

install_as_root() {
    if [ -n "$destdir" ] || [ "$(id -u)" -eq 0 ]; then
        "$@"
    else
        sudo "$@"
    fi
}

if [ "${1-}" = "--remove" ]; then
    install_as_root rm -f "$apps/zeroday.desktop" "$icons/zeroday.png" "$appdir/zeroday.py"
    echo "ZeroDay removed. Cache and settings are still in your home directory."
    exit 0
fi

[ -d "$apps" ] || { echo "APPLaunch applications directory missing: $apps" >&2; exit 1; }
if [ -z "$destdir" ] && ! /usr/bin/python3 -c "from PIL import Image, ImageChops, ImageDraw, ImageFont; import qrcode" 2>/dev/null; then
    echo "Install python3-pil, python3-qrcode, and fonts-dejavu-mono with apt first." >&2
    exit 1
fi

install_as_root install -d -m 755 "$appdir" "$icons"
install_as_root install -m 644 "$here/zeroday.py" "$appdir/zeroday.py"
install_as_root install -m 644 "$here/icon.png" "$icons/zeroday.png"
install_as_root install -m 644 "$here/zeroday.desktop" "$apps/zeroday.desktop"
echo "ZeroDay installed. Open it from APPLaunch."
