#!/usr/bin/env python3
"""
usb_forward.py - reach the Phone Proxy app over the USB cable, no hotspot.

Listens on 127.0.0.1:8180 on this computer and tunnels each connection
through Apple's USB multiplexer to the proxy port on the iPhone. On Windows
that's the "Apple Mobile Device Service" that iTunes / Apple Devices
installs; macOS has it built in (usbmuxd).

With Personal Hotspot OFF, the computer has no route to the internet over
the phone except through this tunnel, so nothing can leak out as hotspot data.

Works on Windows and macOS.

Usage:
    python pc/usb_forward.py --system-proxy  # forward :8180 and manage the system proxy
    python pc/usb_forward.py --port 1080     # the port set in the app
    python pc/usb_forward.py                 # forward only; point apps at 127.0.0.1:8180
"""

import argparse
import asyncio
import ctypes
import json
import os
import plistlib
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time

USBMUX = ("127.0.0.1", 27015)          # Windows: Apple Mobile Device Service
USBMUX_SOCKET = "/var/run/usbmuxd"     # macOS (and Linux with usbmuxd)
BUF = 64 * 1024

CONNECT_RESULTS = {
    1: "bad command",
    2: "iPhone not connected",
    3: "connection refused - is the proxy started in the app, and on this port?",
    6: "bad usbmux protocol version",
}


class UsbmuxError(Exception):
    pass


def log(msg):
    try:
        print(time.strftime("%H:%M:%S"), msg, flush=True)
    except (OSError, ValueError):
        pass  # the Terminal window is gone; cleanup must go on regardless


# --------------------------------------------------------------------------- #
# usbmux (Apple Mobile Device Service)
# --------------------------------------------------------------------------- #

async def usbmux_request(reader, writer, message, tag):
    """Send one plist message to usbmuxd and return its plist reply."""
    body = plistlib.dumps(dict(message, ClientVersionString="usb_forward",
                               ProgName="usb_forward"))
    writer.write(struct.pack("<IIII", 16 + len(body), 1, 8, tag) + body)
    await writer.drain()
    header = await reader.readexactly(16)
    length = struct.unpack("<I", header[:4])[0]
    return plistlib.loads(await reader.readexactly(length - 16))


def usbmux_connect():
    if sys.platform == "win32":
        return asyncio.open_connection(*USBMUX)
    return asyncio.open_unix_connection(USBMUX_SOCKET)


async def find_device():
    try:
        reader, writer = await usbmux_connect()
    except OSError:
        if sys.platform == "win32":
            raise UsbmuxError("Apple Mobile Device Service isn't reachable. "
                              "Install iTunes or Apple Devices and make sure the service is running.")
        raise UsbmuxError("Can't reach usbmuxd at %s." % USBMUX_SOCKET)
    try:
        reply = await usbmux_request(reader, writer, {"MessageType": "ListDevices"}, 1)
    finally:
        writer.close()
    for device in reply.get("DeviceList", []):
        if device["Properties"].get("ConnectionType") == "USB":
            return device["DeviceID"], device["Properties"].get("SerialNumber", "?")
    raise UsbmuxError("No iPhone found over USB. Plug it in, unlock it and tap Trust.")


async def open_phone_port(device_id, port):
    """Open a raw TCP stream to `port` on the iPhone, over USB."""
    reader, writer = await usbmux_connect()
    reply = await usbmux_request(reader, writer, {
        "MessageType": "Connect",
        "DeviceID": device_id,
        "PortNumber": socket.htons(port),  # usbmuxd wants network byte order
    }, 2)
    result = reply.get("Number", -1)
    if result != 0:
        writer.close()
        raise UsbmuxError(CONNECT_RESULTS.get(result, "usbmux error %d" % result))
    return reader, writer  # from here on it's a plain byte stream


async def pipe(reader, writer):
    try:
        while True:
            data = await reader.read(BUF)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, OSError):
        pass
    finally:
        try:
            writer.close()
        except Exception:
            pass


PHONE_CONNECT_WAIT = 10  # seconds a new connection may wait for usbmuxd to open it to the phone
HALF_OPEN_GRACE = 30  # seconds the other direction may go on once one side has finished


async def splice(a_reader, a_writer, b_reader, b_writer):
    """Pipe both ways. Once one side has finished, the other gets
    HALF_OPEN_GRACE seconds to finish too, then both are closed. Waiting on it
    forever leaked a connection (two open files) for every stalled download
    part, until the forwarder ran out of files and crashed."""
    tasks = [asyncio.ensure_future(pipe(a_reader, b_writer)),
             asyncio.ensure_future(pipe(b_reader, a_writer))]
    try:
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if pending:
            await asyncio.wait(pending, timeout=HALF_OPEN_GRACE)
    finally:
        for task in tasks:
            task.cancel()
        for writer in (a_writer, b_writer):
            try:
                writer.close()
            except Exception:
                pass


class Forwarder:
    """Accepts local connections and tunnels each one to the phone over USB.

    With fallback_direct, connections that arrive while the phone is
    unavailable are served by a local copy of the proxy (phone_proxy.py) over
    this computer's own internet instead of being dropped. Some apps keep the proxy
    address after it's switched off: the Claude desktop app bakes HTTPS_PROXY
    into each session at start. They'd otherwise fail until the phone returns."""

    def __init__(self, phone_port, fallback_direct=False):
        self.phone_port = phone_port
        self.device_id = None
        self.serial = None
        self.app_up = False
        self.direct = None
        self.wifi_warned = False
        self.exit_ip = None
        self.next_exit_check = 0
        self.misses = 0
        if fallback_direct:
            sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            import phone_proxy
            phone_proxy.log = lambda msg: None  # it logs every connection; too noisy here
            self.direct = phone_proxy.make_handler(None)

    async def status(self):
        """'no-device', 'no-app' or 'ready'. Cheap enough to poll every few
        seconds: it only test-connects to the app when something changed."""
        try:
            device_id, self.serial = await find_device()
        except (UsbmuxError, OSError, asyncio.IncompleteReadError):
            self.device_id, self.app_up = None, False
            return "no-device"
        if device_id != self.device_id or not self.app_up:
            self.device_id = device_id
            try:
                _, w = await asyncio.wait_for(open_phone_port(device_id, self.phone_port), PHONE_CONNECT_WAIT)
                w.close()
                self.app_up = True
            except (UsbmuxError, OSError, asyncio.IncompleteReadError, asyncio.TimeoutError):
                self.app_up = False
        return "ready" if self.app_up else "no-app"

    async def handle(self, c_reader, c_writer):
        try:
            if self.device_id is None:
                raise UsbmuxError("iPhone not connected")
            # (A burst of connections can leave usbmuxd's answer hanging; without a limit those piled up.)
            p_reader, p_writer = await asyncio.wait_for(open_phone_port(self.device_id, self.phone_port), PHONE_CONNECT_WAIT)
        except asyncio.TimeoutError:
            c_writer.close()  # (not the direct fallback: the phone is there, just busy; the app retries)
            return
        except (UsbmuxError, OSError, asyncio.IncompleteReadError):
            self.app_up = False  # the watcher re-checks and reports what's wrong
            if self.direct:
                await self.direct(c_reader, c_writer)  # serve it from this computer instead
            else:
                c_writer.close()
            return
        await splice(c_reader, c_writer, p_reader, p_writer)

    async def phone_exit_ip(self):
        """The public IP the phone's traffic leaves from, asked through the app
        itself (HTTP proxy mode). None if it can't tell, e.g. the app wants a login."""
        reader, writer = await asyncio.wait_for(
            open_phone_port(self.device_id, self.phone_port), PHONE_CONNECT_WAIT)
        try:
            writer.write(b"GET http://" + IP_ECHO.encode() + b"/ HTTP/1.1\r\nHost: " + IP_ECHO.encode()
                         + b"\r\nConnection: close\r\n\r\n")
            await writer.drain()
            reply = await asyncio.wait_for(reader.read(-1), 20)
        finally:
            writer.close()
        head, _, body = reply.partition(b"\r\n\r\n")
        if b" 200 " not in head.split(b"\r\n", 1)[0] + b" ":
            return None
        return body.strip().decode("ascii", "replace") or None


IP_ECHO = "api.ipify.org"
APP_MISSES_BEFORE_OFF = 4  # checks (3 s apart) the app may miss before switching off
WIFI_CHECK_EVERY = 60  # seconds


def own_exit_ip():
    """This computer's own public IP, never through any proxy. (With full
    capture on, sing-box lets this process out directly.)"""
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open("http://%s/" % IP_ECHO, timeout=15) as r:
        return r.read().decode("ascii", "replace").strip()


async def check_exit(fwd):
    """Warn when the phone sends traffic out over Wi-Fi instead of mobile
    data: then its public IP is the same as this computer's. The app can't
    always prevent it (an older build, or a VPN such as WARP riding Wi-Fi)."""
    try:
        phone_ip, own_ip = await asyncio.gather(fwd.phone_exit_ip(), asyncio.to_thread(own_exit_ip))
    except Exception:
        return  # couldn't tell this time; the next check tries again
    if not phone_ip:
        return
    on_wifi = phone_ip == own_ip
    if on_wifi != fwd.wifi_warned or fwd.exit_ip != phone_ip:
        if on_wifi:
            log("\a" + "!" * 70)
            log("WARNING: traffic is leaving through YOUR HOME INTERNET (%s), not mobile data." % phone_ip)
            log("The iPhone is sending it over Wi-Fi. Turn the phone's Wi-Fi off, or update the app.")
            log("!" * 70)
        else:
            log("Phone traffic leaves from %s (mobile data, not this computer's %s)." % (phone_ip, own_ip))
    fwd.wifi_warned, fwd.exit_ip = on_wifi, phone_ip


# --------------------------------------------------------------------------- #
# Windows system proxy
# --------------------------------------------------------------------------- #

class WindowsProxy:
    """Points the Windows system proxy at the forwarder, and puts the user's
    original settings back afterwards."""

    name = "Windows proxy"

    KEY = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"
    NAMES = ("ProxyEnable", "ProxyServer", "ProxyOverride")
    LOCAL = ["localhost", "127.*", "10.*", "192.168.*", "<local>"]

    def __init__(self, address, extra_bypass=()):
        import winreg
        self.winreg = winreg
        self.address = address
        self.bypass = ";".join(list(extra_bypass) + self.LOCAL)  # <local> must be last
        self.active = False
        self.lock = threading.Lock()
        self.saved = self._read()
        # A previous run that was killed may have left our setting behind;
        # don't "restore" that.
        if self.saved["ProxyServer"] and self.saved["ProxyServer"][0] == address:
            self.saved["ProxyEnable"] = (0, winreg.REG_DWORD)

    def _read(self):
        wr = self.winreg
        values = {}
        with wr.OpenKey(wr.HKEY_CURRENT_USER, self.KEY) as key:
            for name in self.NAMES:
                try:
                    values[name] = wr.QueryValueEx(key, name)
                except FileNotFoundError:
                    values[name] = None
        return values

    def _write(self, values):
        wr = self.winreg
        with wr.OpenKey(wr.HKEY_CURRENT_USER, self.KEY, 0, wr.KEY_SET_VALUE) as key:
            for name, value in values.items():
                if value is None:
                    try:
                        wr.DeleteValue(key, name)
                    except FileNotFoundError:
                        pass
                else:
                    wr.SetValueEx(key, name, 0, value[1], value[0])
        # Tell running apps the settings changed (SETTINGS_CHANGED, REFRESH).
        import ctypes
        ctypes.windll.wininet.InternetSetOptionW(None, 39, None, 0)
        ctypes.windll.wininet.InternetSetOptionW(None, 37, None, 0)

    def enable(self):
        wr = self.winreg
        with self.lock:
            if self.active:
                return
            self._write({
                "ProxyServer": (self.address, wr.REG_SZ),
                "ProxyOverride": (self.bypass, wr.REG_SZ),
                "ProxyEnable": (1, wr.REG_DWORD),
            })
            self.active = True

    def restore(self):
        with self.lock:
            if not self.active:
                return
            self._write(self.saved)
            self.active = False


class MacProxy:
    """Points the macOS system proxy (web, secure web and SOCKS) of every
    enabled network service at the forwarder, and puts the user's original
    settings back afterwards. networksetup needs no admin rights for this."""

    name = "macOS proxy"
    KINDS = ("webproxy", "securewebproxy", "socksfirewallproxy")
    LOCAL = ["localhost", "127.0.0.1", "::1", "*.local", "169.254/16",
             "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]

    def __init__(self, address, extra_bypass=()):
        self.host, port = address.rsplit(":", 1)
        self.port = int(port)
        self.address = address
        self.bypass = list(extra_bypass) + self.LOCAL
        self.active = False
        self.lock = threading.Lock()
        self.services = self._services()
        if not self.services:
            raise RuntimeError("networksetup lists no enabled network services")
        self.saved = {svc: self._read(svc) for svc in self.services}

    @staticmethod
    def _ns(*args):
        out = subprocess.run(["networksetup"] + list(args), capture_output=True, text=True)
        text = (out.stdout + out.stderr).strip()
        if out.returncode != 0 or text.startswith("**"):
            raise RuntimeError("networksetup %s: %s" % (" ".join(args), text))
        return text

    def _services(self):
        lines = self._ns("-listallnetworkservices").splitlines()[1:]  # first line is a note
        return [l for l in lines if l and not l.startswith("*")]   # "*" = disabled

    def _read(self, svc):
        state = {}
        for kind in self.KINDS:
            info = {}
            for line in self._ns("-get" + kind, svc).splitlines():
                key, _, value = line.partition(":")
                info[key.strip()] = value.strip()
            enabled = info.get("Enabled") == "Yes"
            server, port = info.get("Server", ""), int(info.get("Port") or 0)
            # A previous run that was killed may have left our setting behind;
            # don't "restore" that.
            if server == self.host and port == self.port:
                enabled, server, port = False, "", 0
            state[kind] = (enabled, server, port)
        domains = self._ns("-getproxybypassdomains", svc).splitlines()
        state["bypass"] = [] if domains and domains[0].startswith("There aren't") else domains
        return state

    def _write(self, svc, state):
        for kind in self.KINDS:
            enabled, server, port = state[kind]
            # Also when server is "": that clears what we stored, so restoring
            # an unset proxy doesn't leave 127.0.0.1 behind (switched off).
            self._ns("-set" + kind, svc, server, str(port))
            self._ns("-set" + kind + "state", svc, "on" if enabled else "off")
        self._ns("-setproxybypassdomains", svc, *(state["bypass"] or ["Empty"]))

    def enable(self):
        with self.lock:
            if self.active:
                return
            ours = {kind: (True, self.host, self.port) for kind in self.KINDS}
            for svc in self.services:
                self._write(svc, dict(ours, bypass=self.bypass))
            self.active = True

    def restore(self):
        with self.lock:
            if not self.active:
                return
            for svc in self.services:
                try:
                    self._write(svc, self.saved[svc])
                except RuntimeError as e:
                    log("warning: couldn't restore %s: %s" % (svc, e))
            self.active = False


class ProxiFyre:
    """Runs ProxiFyre.exe (per-app SOCKS redirector) as a child process in its
    own hidden console while the phone is ready, and stops it with Ctrl+C,
    the only way it cleans up its packet filter. Its Windows service times out
    on start on some PCs; the console mode works. Needs an elevated launcher."""

    name = "ProxiFyre"
    DEFAULT_EXE = r"C:\Program Files\ProxiFyre\ProxiFyre.exe"

    def __init__(self, exe, port):
        self.exe = exe or self.DEFAULT_EXE
        self.port = port
        self.proc = None
        self.log_path = os.path.join(tempfile.gettempdir(), "proxifyre-console.log")
        self.available = os.path.exists(self.exe)
        if self.available:
            self._ensure_config()

    def _ensure_config(self):
        """ProxiFyre won't start without app-config.json next to its exe.
        Install ours the first time. Afterwards only *add* apps from our
        template (pc/proxifyre-app-config.json) to the rule that points at this
        forwarder, so apps added to the template reach existing installs
        while anything the user added or changed is kept."""
        target = os.path.join(os.path.dirname(self.exe), "app-config.json")
        endpoint = "127.0.0.1:%d" % self.port
        template = os.path.join(os.path.dirname(os.path.abspath(__file__)), "proxifyre-app-config.json")
        with open(template, encoding="utf-8") as f:
            wanted = json.load(f)
        wanted_apps = [app for rule in wanted["proxies"] for app in rule["appNames"]]

        if os.path.exists(target):
            with open(target, encoding="utf-8-sig") as f:
                config = json.load(f)
            ours = [r for r in config.get("proxies", []) if r.get("socks5ProxyEndpoint") == endpoint]
            if not ours:
                log("warning: %s doesn't point at %s; apps it redirects won't reach the phone."
                    % (target, endpoint))
                return
            have = {app.lower() for app in ours[0].get("appNames", [])}
            added = [app for app in wanted_apps if app.lower() not in have]
            if not added:
                return
            ours[0].setdefault("appNames", []).extend(added)
            message = "ProxiFyre config: added %s" % ", ".join(added)
        else:
            config = wanted
            for rule in config["proxies"]:
                rule["socks5ProxyEndpoint"] = endpoint
            message = "Installed ProxiFyre config: %s -> %s" % (", ".join(wanted_apps), endpoint)
        try:
            with open(target, "w", encoding="utf-8") as f:
                json.dump(config, f, indent=2)
            log(message)
        except PermissionError:
            log("warning: no permission to write %s (run as administrator)." % target)

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def last_output(self):
        try:
            with open(self.log_path, encoding="utf-8", errors="replace") as f:
                lines = [l.strip() for l in f if l.strip()]
            return lines[-1] if lines else "no output"
        except OSError:
            return "no output"

    def set(self, on):
        """Start or stop ProxiFyre. Returns (changed, error message or None)."""
        if not self.available or self.running() == on:
            return False, None
        if on:
            out = open(self.log_path, "w", encoding="utf-8")
            # Its own hidden console, so Ctrl+C can be sent to it alone (see
            # stop_cleanly). Children inherit "ignore Ctrl+C" from their parent,
            # so make sure that's off first or the Ctrl+C would be ignored.
            ctypes.windll.kernel32.SetConsoleCtrlHandler(None, False)
            hidden = subprocess.STARTUPINFO()
            hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            hidden.wShowWindow = 0  # SW_HIDE
            self.proc = subprocess.Popen(
                [self.exe], cwd=os.path.dirname(self.exe), stdin=subprocess.DEVNULL,
                stdout=out, stderr=subprocess.STDOUT,
                creationflags=subprocess.CREATE_NEW_CONSOLE, startupinfo=hidden)
            out.close()
            try:
                self.proc.wait(timeout=4)  # a startup failure exits quickly
                self.proc = None
                return False, "exited at startup: %s (log: %s)" % (self.last_output(), self.log_path)
            except subprocess.TimeoutExpired:
                return True, None
        if not stop_cleanly(self.proc.pid, wait=lambda: self.proc.wait(timeout=15)):
            self.proc.kill()
            self.proc.wait(timeout=5)
            log("warning: ProxiFyre didn't stop cleanly and was killed. If connections "
                "misbehave, plug the phone back in or restart the PC.")
        self.proc = None
        return True, None

    def stop_strays(self):
        """Cleanly stop ProxiFyre instances left behind by a launcher that was
        killed. A stray one keeps redirecting Steam to a forwarder that's gone."""
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq ProxiFyre.exe", "/FO", "CSV", "/NH"],
                             capture_output=True, text=True, creationflags=subprocess.CREATE_NO_WINDOW).stdout
        for row in out.splitlines():
            fields = [f.strip('"') for f in row.split('","')]
            if len(fields) > 1 and fields[1].isdigit():
                pid = int(fields[1])
                log("Stopping a leftover ProxiFyre (pid %d)..." % pid)
                if not stop_cleanly(pid, wait=lambda: wait_for_exit(pid, 15)):
                    subprocess.run(["taskkill", "/F", "/PID", str(pid)], capture_output=True,
                                   creationflags=subprocess.CREATE_NO_WINDOW)

    def died(self):
        """True once if ProxiFyre exited on its own while it should be running."""
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
            return True
        return False


class SingBox:
    """macOS: captures ALL of this Mac's traffic with sing-box (a TUN device)
    and sends it to the forwarder, so apps that ignore the system proxy
    (Terminal tools, App Store helpers, games' launchers) use the phone too.
    Runs only while the phone is ready. Needs root (the launcher uses sudo).

    - DNS queries that reach the capture are answered through the phone
      (TCP to 1.1.1.1). Real answers, so nothing is left broken after it stops.
    - The forwarder's own connections (the direct fallback, the Wi-Fi check)
      are let out directly, or they'd loop back into the capture.
    - Local network addresses stay local. QUIC (UDP 443) is refused, so
      browsers fall back to TCP, which the phone carries. Other UDP (games,
      calls) goes out over this Mac's own internet: the phone proxy is TCP only."""

    name = "Full capture (sing-box)"
    WRAPPER = ('exec 3<&0; "$0" run -c "$1" </dev/null & sb=$!; '
               '{ read _ <&3; kill $sb 2>/dev/null; } & watcher=$!; '
               'wait $sb; status=$?; kill $watcher 2>/dev/null; exit $status')
    CANDIDATES = ("/opt/homebrew/bin/sing-box", "/usr/local/bin/sing-box")

    def __init__(self, exe, port):
        import shutil
        self.exe = exe or next((c for c in self.CANDIDATES if os.path.exists(c)), None) \
            or shutil.which("sing-box")
        self.available = bool(self.exe) and os.path.exists(self.exe)
        self.port = port
        self.proc = None
        base = os.path.join(tempfile.gettempdir(), "phone-proxy-sing-box")
        self.config_path, self.log_path = base + ".json", base + ".log"

    @staticmethod
    def own_path():
        """This process's executable as the kernel sees it (for Homebrew's
        Python that's inside Python.app, not the python3 symlink)."""
        out = subprocess.run(["ps", "-o", "comm=", "-p", str(os.getpid())],
                             capture_output=True, text=True).stdout.strip()
        return os.path.realpath(out or sys.executable)

    def config(self):
        return {
            "log": {"level": "warn", "timestamp": True},
            "dns": {
                "servers": [
                    # Through the phone, over TCP (the phone proxy has no UDP).
                    {"type": "tcp", "tag": "phone-dns", "server": "1.1.1.1", "detour": "phone"},
                    {"type": "udp", "tag": "direct-dns", "server": "1.1.1.1"},
                ],
                "final": "phone-dns",
            },
            "inbounds": [{
                "type": "tun", "tag": "tun",
                "address": ["172.19.0.1/30", "fdfe:dcba:9876::1/126"],
                "auto_route": True, "strict_route": True,
            }],
            "outbounds": [
                {"type": "socks", "tag": "phone", "server": "127.0.0.1",
                 "server_port": self.port, "version": "5"},
                {"type": "direct", "tag": "direct"},
            ],
            "route": {
                "rules": [
                    {"action": "sniff"},
                    {"protocol": "dns", "action": "hijack-dns"},
                    {"process_path": [self.own_path()], "outbound": "direct"},
                    {"ip_is_private": True, "outbound": "direct"},
                    {"network": "udp", "port": 443, "action": "reject"},
                    {"network": "udp", "outbound": "direct"},
                ],
                "final": "phone",
                "auto_detect_interface": True,
                "find_process": True,
                "default_domain_resolver": "direct-dns",
            },
        }

    def write_config(self):
        with open(self.config_path, "w", encoding="utf-8") as f:
            json.dump(self.config(), f, indent=2)
        out = subprocess.run([self.exe, "check", "-c", self.config_path], capture_output=True, text=True)
        if out.returncode != 0:
            raise RuntimeError("sing-box rejected its config: %s" % (out.stdout + out.stderr).strip())

    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def last_output(self):
        try:
            with open(self.log_path, encoding="utf-8", errors="replace") as f:
                lines = [l.strip() for l in f if l.strip()]
            return lines[-1] if lines else "no output"
        except OSError:
            return "no output"

    def set(self, on):
        """Start or stop sing-box. Returns (changed, error message or None)."""
        if not self.available or self.running() == on:
            return False, None
        if on:
            out = open(self.log_path, "w", encoding="utf-8")
            # A small shell wrapper holds the read end of a pipe from us. When
            # this process ends in any way (window closed, crash, kill -9),
            # the pipe closes and the wrapper stops sing-box. Otherwise a
            # leftover sing-box keeps sending every connection to a forwarder
            # that's gone, and nothing on the Mac gets through.
            self.proc = subprocess.Popen(
                ["/bin/sh", "-c", self.WRAPPER, self.exe, self.config_path],
                stdin=subprocess.PIPE, stdout=out, stderr=subprocess.STDOUT,
                start_new_session=True)  # Ctrl+C in the window is ours to handle
            out.close()
            try:
                self.proc.wait(timeout=3)  # a startup failure exits quickly
                self.proc = None
                return False, "exited at startup: %s (log: %s)" % (self.last_output(), self.log_path)
            except subprocess.TimeoutExpired:
                return True, None
        self.proc.stdin.close()  # the wrapper SIGTERMs sing-box, which removes its routes
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.proc = None
        return True, None

    def stop_strays(self):
        """Stop a sing-box left behind by a launcher that was killed: it would
        keep sending everything to a forwarder that's gone."""
        out = subprocess.run(["pgrep", "-f", "sing-box run -c " + self.config_path],
                             capture_output=True, text=True).stdout.split()
        for pid in out:
            if int(pid) == os.getpid():
                continue
            log("Stopping a leftover sing-box (pid %s)..." % pid)
            subprocess.run(["kill", pid])

    def died(self):
        """True once if sing-box exited on its own while it should be running."""
        if self.proc is not None and self.proc.poll() is not None:
            self.proc = None
            return True
        return False


def stop_cleanly(pid, wait):
    """Send Ctrl+C to a console program running in its own console, then
    call wait() (which raises TimeoutExpired if it doesn't exit). ProxiFyre
    only removes its packet filter on Ctrl+C; Ctrl+Break or a kill skips that
    and can leave the PC's connections broken until a reboot.

    Raising Ctrl+C in our own console would hit us too, so a throwaway helper
    process attaches to the target's console, ignores Ctrl+C itself, and
    raises it there."""
    helper = ("import ctypes,sys;k=ctypes.windll.kernel32;k.FreeConsole();"
              "ok=k.AttachConsole(%d) and k.SetConsoleCtrlHandler(None,1) "
              "and k.GenerateConsoleCtrlEvent(0,0);sys.exit(0 if ok else 1)" % pid)
    try:
        sent = subprocess.run([sys.executable, "-c", helper], timeout=10,
                              creationflags=subprocess.CREATE_NO_WINDOW).returncode == 0
        if sent:
            wait()
            return True
    except subprocess.TimeoutExpired:
        pass
    return False


def wait_for_exit(pid, timeout):
    """wait() for a process we didn't start (no Popen object)."""
    SYNCHRONIZE = 0x00100000
    handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, pid)
    if not handle:
        return  # already gone
    try:
        if ctypes.windll.kernel32.WaitForSingleObject(handle, int(timeout * 1000)) != 0:
            raise subprocess.TimeoutExpired("pid %d" % pid, timeout)
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def on_console_close(callback):
    """Run `callback` if the console window is closed or Windows logs off /
    shuts down. (Ctrl+C arrives as KeyboardInterrupt instead.)"""
    import ctypes
    from ctypes import wintypes

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.DWORD)
    def handler(event):
        if event in (2, 5, 6):  # CLOSE, LOGOFF, SHUTDOWN
            callback()
        return False

    ctypes.windll.kernel32.SetConsoleCtrlHandler(handler, True)
    return handler  # caller must keep a reference, or it gets garbage-collected


# --------------------------------------------------------------------------- #
# Main
# --------------------------------------------------------------------------- #

class Switches:
    """Everything that should be on only while the phone is ready: the
    system proxy setting and, optionally, ProxiFyre (Windows) or sing-box
    (macOS full capture)."""

    def __init__(self, proxy, redirector):
        self.proxy = proxy
        self.redirector = redirector
        self.lock = threading.Lock()

    def set(self, on):
        with self.lock:
            if not on and self.redirector:
                self._redirector(False)  # first: it routes everything to us
            if self.proxy:
                if on and not self.proxy.active:
                    self.proxy.enable()
                    log("%s ON  -> %s" % (self.proxy.name, self.proxy.address))
                elif not on and self.proxy.active:
                    self.proxy.restore()
                    log("%s OFF (restored your previous settings)" % self.proxy.name)
            if on and self.redirector:
                self._redirector(True)

    def _redirector(self, on):
        try:
            changed, error = self.redirector.set(on)
        except Exception as e:
            changed, error = False, "%s: %s" % (type(e).__name__, e)
        if error:
            log("couldn't %s %s: %s" % ("start" if on else "stop", self.redirector.name, error))
        elif changed:
            log("%s %s" % (self.redirector.name,
                           "ON  (apps it redirects now use the phone)" if on else "OFF"))

    def off(self):
        self.set(False)


async def watch(fwd, switches, interval=3):
    last = None
    while True:
        try:
            last = await watch_once(fwd, switches, last)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # a hiccup is logged and retried, never the end of the forwarder
            log("check failed (%s: %s); trying again in %d s" % (type(e).__name__, e, interval))
        await asyncio.sleep(interval)


async def watch_once(fwd, switches, last):
    """One look at the phone, switching the proxy to match. Returns the state."""
    state = await fwd.status()
    # Under heavy load (a speed test, a many-part download) one connection to
    # the app can fail while the app is fine. Switching off then would drop
    # every open connection, and switching back on a few seconds later made
    # downloads crawl. So while ready, the app must miss a few checks in a
    # row first. Unplugging (no-device) still switches off at once.
    if last == "ready" and state == "no-app":
        fwd.misses += 1
        if fwd.misses < APP_MISSES_BEFORE_OFF:
            fwd.app_up = False  # re-test it on the next check
            return "ready"
    fwd.misses = 0
    if state != last:
        if state == "ready":
            log("Ready: iPhone (%s) is proxying on port %d." % (fwd.serial, fwd.phone_port))
        elif state == "no-app":
            log("iPhone connected, but Phone Proxy isn't answering on port %d. "
                "Start it in the app." % fwd.phone_port)
        else:
            log("Waiting for the iPhone on USB (plug it in, unlock it, tap Trust)...")
        if state != "ready" and fwd.direct:
            log("Meanwhile, apps still using 127.0.0.1:%d go out over this computer's own internet."
                % fwd.local_port)
        # Starting/stopping ProxiFyre can take a moment; keep traffic moving.
        await asyncio.to_thread(switches.set, state == "ready")
        fwd.next_exit_check = 0  # check where traffic leaves right away
    elif switches.redirector and switches.redirector.died():
        log("%s stopped unexpectedly: %s. Restart the launcher to try again."
            % (switches.redirector.name, switches.redirector.last_output()))
    if state == "ready" and time.monotonic() >= fwd.next_exit_check:
        fwd.next_exit_check = time.monotonic() + WIFI_CHECK_EVERY
        asyncio.ensure_future(check_exit(fwd))  # in the background: it takes a few seconds
    return state


def quiet_resets(loop, context):
    """Windows' proactor loop logs a traceback whenever it tidies up a socket
    the peer already reset (a closed tab, Steam dropping a connection). That's
    normal for a proxy; don't print it. Anything else is still reported."""
    if isinstance(context.get("exception"), (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return
    loop.default_exception_handler(context)


async def run(args):
    asyncio.get_running_loop().set_exception_handler(quiet_resets)
    local_port = args.local_port or args.port
    fwd = Forwarder(args.port, fallback_direct=args.fallback_direct)
    fwd.local_port = local_port
    try:
        server = await asyncio.start_server(fwd.handle, args.listen, local_port, limit=BUF)
    except OSError as e:
        sys.exit("Can't listen on %s:%d (%s). Is another copy already running?"
                 % (args.listen, local_port, e.strerror or e))

    proxy = None
    if args.system_proxy:
        system_proxy = WindowsProxy if sys.platform == "win32" else MacProxy
        try:
            proxy = system_proxy("127.0.0.1:%d" % local_port, args.bypass)
        except RuntimeError as e:
            server.close()
            sys.exit("Can't manage the system proxy: %s" % e)
    redirector = None
    if args.proxifyre is not None:
        redirector = ProxiFyre(args.proxifyre or None, local_port)
        if redirector.available:
            redirector.stop_strays()
            log("ProxiFyre found; it will run only while the phone is ready.")
        else:
            log("ProxiFyre not found at %s; skipping it." % redirector.exe)
            redirector = None
    if args.capture_all is not None:
        redirector = SingBox(args.capture_all or None, local_port)
        if not redirector.available:
            server.close()
            sys.exit("sing-box not found. Install it with: brew install sing-box")
        try:
            redirector.write_config()
        except RuntimeError as e:
            server.close()
            sys.exit(str(e))
        redirector.stop_strays()
        log("Full capture: ALL of this Mac's traffic will use the phone while it's ready.")
    switches = Switches(proxy, redirector)
    close_handler = None
    if proxy or redirector:
        if sys.platform == "win32":
            close_handler = on_console_close(switches.off)
        else:
            # Closing the Terminal window sends SIGHUP; logout/shutdown SIGTERM.
            # Cancel the main task so the finally below restores the settings.
            import signal
            task = asyncio.current_task()
            for sig in (signal.SIGHUP, signal.SIGTERM):
                asyncio.get_running_loop().add_signal_handler(sig, task.cancel)

    log("Forwarding %s:%d -> iPhone:%d over USB. Press Ctrl+C to stop."
        % (args.listen, local_port, args.port))
    if not proxy:
        log("Point your apps at 127.0.0.1:%d (SOCKS5 or HTTP)." % local_port)
    try:
        await watch(fwd, switches)
    finally:
        # Switch off first, and don't wait for open connections to drain:
        # browsers keep idle keep-alive connections open indefinitely.
        switches.off()
        server.close()
        del close_handler


def raise_file_limit(want=10240):
    """Each proxied connection holds two files (the app's socket and the USB
    stream), and macOS starts a Terminal program with only 256. A many-part
    download (Ollama: 37 parts at once, plus retries) ran that out, and the
    forwarder crashed. 10240 is macOS's per-process maximum."""
    if sys.platform == "win32":
        return
    import resource
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    target = want if hard == resource.RLIM_INFINITY else min(want, hard)
    if soft < target:
        try:
            resource.setrlimit(resource.RLIMIT_NOFILE, (target, hard))
        except (ValueError, OSError) as e:
            log("warning: couldn't raise the open-file limit from %d: %s" % (soft, e))


def main():
    ap = argparse.ArgumentParser(description="Use Phone Proxy over USB, without the hotspot")
    ap.add_argument("--port", type=int, default=8180,
                    help="proxy port set in the iPhone app (default 8180)")
    ap.add_argument("--local-port", type=int, help="port on this PC (default: same as --port)")
    ap.add_argument("--listen", default="127.0.0.1", help="address to listen on (default 127.0.0.1)")
    ap.add_argument("--system-proxy", action="store_true",
                    help="turn the system proxy (Windows or macOS) on while the phone is ready, "
                         "and restore the previous settings on exit")
    ap.add_argument("--fallback-direct", action="store_true",
                    help="while the phone is unavailable, serve connections from this PC's own "
                         "internet instead of dropping them (for apps that keep the proxy setting)")
    ap.add_argument("--bypass", action="append", default=[], metavar="HOST",
                    help="extra host that skips the proxy, e.g. *.example.com (repeatable). "
                         "Local addresses always skip it.")
    ap.add_argument("--capture-all", nargs="?", const="", metavar="EXE",
                    help="macOS: send ALL traffic through the phone with sing-box while it's "
                         "ready, not only apps that follow the system proxy; optional path to "
                         "sing-box. Needs root (sudo).")
    ap.add_argument("--proxifyre", nargs="?", const="", metavar="EXE",
                    help="run ProxiFyre (per-app redirector, e.g. for steam.exe) only while the "
                         "phone is ready; optional path to ProxiFyre.exe. Needs admin.")
    args = ap.parse_args()
    raise_file_limit()
    if args.system_proxy and sys.platform not in ("win32", "darwin"):
        sys.exit("--system-proxy only works on Windows and macOS")
    if args.proxifyre is not None and sys.platform != "win32":
        sys.exit("--proxifyre only works on Windows")
    if args.capture_all is not None:
        if sys.platform != "darwin":
            sys.exit("--capture-all only works on macOS (on Windows, use --proxifyre)")
        if os.geteuid() != 0:
            sys.exit("--capture-all needs root: run it with sudo")
    try:
        asyncio.run(run(args))
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass


if __name__ == "__main__":
    main()
