#!/bin/bash
# Phone Proxy (USB) for macOS: double-click to start, close the window to stop.
# Set PORT to the port shown in the iPhone app.
PORT=8180
# 1 = send ALL of this Mac's traffic through the phone (needs sing-box:
#     brew install sing-box, and your Mac password when it starts).
# 0 = only apps that follow the macOS proxy setting.
CAPTURE_ALL=1

cd "$(dirname "$0")"
printf '\033]0;Phone Proxy (USB)\007'
PY=$(command -v python3)
args=(pc/usb_forward.py --port "$PORT" --system-proxy --fallback-direct)
if [ "$CAPTURE_ALL" = 1 ]; then
    echo "Full capture needs admin rights: enter your Mac password if asked."
    sudo PYTHONDONTWRITEBYTECODE=1 "$PY" "${args[@]}" --capture-all
else
    "$PY" "${args[@]}"
fi
status=$?
if [ $status -ne 0 ]; then
    read -n 1 -s -r -p "Press any key to close..."
fi
exit $status
