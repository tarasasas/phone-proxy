#!/bin/bash
# Point macOS's system proxy at the iPhone (hotspot mode), or turn it back off.
#
#   mac/set-proxy.sh                      # on, 172.20.10.1:1080 (default hotspot IP)
#   mac/set-proxy.sh 192.168.1.50 1080    # another address / port
#   mac/set-proxy.sh off
#   mac/set-proxy.sh test                 # check the phone proxy answers
#
# Applies to every enabled network service (Wi-Fi, Ethernet, ...).

ADDRESS=172.20.10.1
PORT=1080
ACTION=on
case "$1" in
    off|test) ACTION=$1 ;;
    "") ;;
    *) ADDRESS=$1; PORT=${2:-$PORT} ;;
esac

services() {
    networksetup -listallnetworkservices | tail -n +2 | grep -v '^\*'
}

case "$ACTION" in
    on)
        while IFS= read -r svc; do
            networksetup -setwebproxy "$svc" "$ADDRESS" "$PORT"
            networksetup -setsecurewebproxy "$svc" "$ADDRESS" "$PORT"
            networksetup -setsocksfirewallproxy "$svc" "$ADDRESS" "$PORT"
            networksetup -setproxybypassdomains "$svc" localhost 127.0.0.1 ::1 '*.local' 169.254/16 \
                10.0.0.0/8 172.16.0.0/12 192.168.0.0/16
            echo "$svc: proxy ON -> $ADDRESS:$PORT"
        done < <(services)
        ;;
    off)
        while IFS= read -r svc; do
            networksetup -setwebproxystate "$svc" off
            networksetup -setsecurewebproxystate "$svc" off
            networksetup -setsocksfirewallproxystate "$svc" off
            echo "$svc: proxy OFF"
        done < <(services)
        ;;
    test)
        echo "Public IP through $ADDRESS:$PORT:"
        curl -s --max-time 10 --proxy "socks5h://$ADDRESS:$PORT" https://api.ipify.org \
            && echo || echo "No answer. Is the proxy running in the app, and is this Mac on the phone's network?"
        ;;
esac
