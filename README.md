# iPhone → PC proxy

Run a small proxy server on your iPhone and send your PC's traffic through it.
The traffic then leaves from the phone's cellular connection as the phone's own traffic.

```
 PC ──(hotspot Wi-Fi / USB)──► iPhone proxy :1080 ──(cellular)──► internet
```

There are two ways to run the proxy on the phone:

| | Native app (`ios/`) | Python script (`phone_proxy.py`) |
|---|---|---|
| Speed | Close to full cellular speed | Slower, because iSH emulates a PC processor |
| Setup | Built on GitHub, installed with Sideloadly | Install iSH, copy the script over |
| Upkeep | Re-install every 7 days with a free Apple ID | None |

| File | Runs on | What it does |
|---|---|---|
| `ios/` | iPhone | SwiftUI app with a SOCKS5 + HTTP proxy, traffic stats, and background keep-alive |
| `.github/workflows/build-ios.yml` | GitHub | Builds the app into an `.ipa` file on a free macOS runner |
| `phone_proxy.py` | iPhone (iSH) | The same proxy as a Python script. Uses only the standard library. |
| `pc/set-proxy.ps1` | Windows | Turns the Windows system proxy on or off and tests the connection. |
| `pc/usb_forward.py` | Windows, macOS | Reaches the app over the USB cable and turns the system proxy on while the phone is ready. |
| `Phone Proxy.bat` / `Phone Proxy.command` | Windows / macOS | One-click launchers for USB mode. |
| `mac/set-proxy.sh` | macOS | Turns the macOS system proxy on or off and tests the connection (hotspot mode). |

## 1a. Native app (recommended)

### Build it on GitHub
1. Create a GitHub repo and push this folder to it.
   A **public** repo gets free macOS build minutes. A private one has a limited monthly allowance, but each build only takes a few minutes.
2. The **Build iOS app** workflow runs on every push that changes `ios/`.
   You can also start it by hand: open **Actions → Build iOS app → Run workflow**.
3. When the run turns green, open it and download the **PhoneProxy-ipa** artifact.
   Unzip it to get `PhoneProxy.ipa`.

### Install it with Sideloadly (Windows)
1. Install **iTunes** and **iCloud** from Apple's website, not the Microsoft Store versions. Sideloadly needs their drivers.
   Then install [Sideloadly](https://sideloadly.io).
2. Plug in the iPhone and tap **Trust** on it.
3. Drag `PhoneProxy.ipa` into Sideloadly, enter your Apple ID, and click **Start**.
   A free Apple ID works. Sideloadly signs the app with it.
4. On the iPhone, open **Settings → Privacy & Security → Developer Mode** and turn it on. The phone restarts.
5. Open **Settings → General → VPN & Device Management**, tap your Apple ID, and tap **Trust**.
6. Open **Phone Proxy** and tap **Start proxy**. It shows the address for your PC, usually `172.20.10.1:1080`.

With a free Apple ID, the app stops opening after 7 days. To renew it, re-install it with Sideloadly; your settings are kept.
A paid developer account ($99/year) makes the app last a year.

### App settings
- **Keep alive: silent audio** (on by default) plays silence, so iOS doesn't pause the app in the background. No permission is needed.
  A phone call can interrupt it, and the app resumes afterwards.
- **Keep alive: location** is the most reliable option. It shows the blue location indicator while it runs.
  If the proxy stops when the screen locks, turn this on.
- The proxy **never uses Wi-Fi**, even when the phone is on it: outgoing traffic always leaves as mobile data.
  The exception is a VPN such as Cloudflare WARP: its tunnel rides whatever the phone uses, so with WARP on, turn the phone's Wi-Fi off.
- **Only use cellular** goes one step further and skips VPNs too.
  With it on, the PC and the phone can both be on the same Wi-Fi network, and you don't need the hotspot.
- **Require login** sets a username and password for both SOCKS5 and the HTTP proxy.

After the app is running, continue at **step 2** below. The PC side is the same for the app and the script.

## 1b. Python script on the iPhone (iSH, free)

1. Install **iSH Shell** from the App Store. It's a small Linux shell for iOS.
2. In iSH, install Python:
   ```sh
   apk add python3
   ```
3. Copy `phone_proxy.py` to the phone. The easiest way:
   - Turn on **Personal Hotspot** on the iPhone and connect the PC to it.
   - On the PC, in this folder, run: `python -m http.server 8000`
   - Find the PC's IP with `ipconfig`. On a hotspot it looks like `172.20.10.x`.
   - In iSH, run: `wget http://172.20.10.x:8000/phone_proxy.py`
4. Keep iSH running in the background. iOS suspends apps otherwise.
   ```sh
   cat /dev/location > /dev/null &
   ```
   Give iSH location permission when asked ("Always" works best).
5. Start the proxy:
   ```sh
   python3 phone_proxy.py
   ```
   It prints the addresses to use. The hotspot address is usually `172.20.10.1`.

> Other iOS apps work too: **a-Shell** has Python built in, and **Pythonista** is paid.
> But iOS suspends them after a few minutes in the background. iSH's location trick is what keeps it alive.

## USB mode: no hotspot at all (recommended)

In this mode, Personal Hotspot is off and the PC reaches the app over the USB cable.
It uses the Apple Mobile Device Service that iTunes / Apple Devices installs.
The PC has no route to the internet except through the proxy, so nothing can go out as hotspot data.
That includes Windows DNS lookups, background updates, and apps that ignore the proxy.

1. Turn **Personal Hotspot off** and plug in the iPhone.
2. In the app, start the proxy and note its port, for example `8180`.
3. On the PC, double-click **`Phone Proxy.bat`** and leave the window open.
   If the app uses a port other than 8180, edit the `PORT` line in the file first.
   - It turns the Windows system proxy **on** when the phone is plugged in and the app's proxy is running.
     It turns it **off** again if you unplug the phone or stop the app.
   - When you close the window or press Ctrl+C, your original proxy settings are restored.

   - While the phone is unplugged, anything still pointed at `127.0.0.1:8180` goes out over the PC's own internet instead of failing (`--fallback-direct`).
     This matters for the **Claude desktop app**: each session copies the Windows proxy setting when it starts (as `HTTPS_PROXY`) and keeps it until the session ends.
     If you close the launcher completely, restart any Claude desktop sessions that were started while the proxy was on.

   The same thing from a terminal: `python pc\usb_forward.py --port 8180 --system-proxy`.
   Leave off `--system-proxy` to only forward the port and set up your apps yourself.

Windows will show "No internet" on the network icon. That's expected: apps that use the proxy work, and anything that ignores the proxy is blocked instead of leaking.
To get those other apps working too, point Proxifier or sing-box at `127.0.0.1:8180` (SOCKS5).

### On a Mac

USB mode works the same way on macOS. macOS has Apple's USB service built in, so nothing needs to be installed. It uses the `python3` that comes with the Command Line Tools.

1. Turn **Personal Hotspot off**, plug in the iPhone, unlock it and tap **Trust**.
2. Start the proxy in the app and note its port.
3. Double-click **`Phone Proxy.command`** and leave the Terminal window open. Enter your Mac password when it asks (see full capture below).
   If the app uses a port other than 8180, edit the `PORT` line in the file first.
   - The first time, macOS may block it because it was downloaded. Right-click it, choose **Open**, then **Open** again.
     Or run this once in the folder: `xattr -d com.apple.quarantine "Phone Proxy.command"`.
   - It turns the macOS proxy (web, secure web and SOCKS) **on** for every enabled network service (Wi-Fi, Ethernet...) while the phone is ready.
     It turns it **off** again when you unplug the phone or stop the app.
   - When you close the window or press Ctrl+C, your original proxy settings are restored.
   - `--fallback-direct` works the same as on Windows.
   - Every minute it checks where the phone's traffic leaves from. If that's your home internet (the phone is sending it over Wi-Fi), it prints a big **WARNING**.

**Full capture (on by default):** some apps ignore the macOS proxy setting, such as Terminal tools (`brew`, `git`, `curl`), App Store helpers and game launchers.
The launcher uses [sing-box](https://sing-box.sagernet.org) to send **all** of the Mac's traffic through the phone while it's ready, so those apps use it too.
- Install it once: `brew install sing-box`. It needs admin rights, so the launcher asks for your Mac password.
- Names are looked up on the phone, so DNS doesn't leak to your home network either.
- Local network addresses (printers, NAS, `192.168.*`) stay local.
- QUIC (UDP 443) is refused, so browsers use TCP, which the phone carries. Other UDP (game traffic, FaceTime calls) uses your home internet, because the phone proxy only carries TCP.
- It runs only while the phone is ready, and stops when you unplug it, stop the app or close the window.
- To turn it off, set `CAPTURE_ALL=0` in `Phone Proxy.command`. Then only apps that follow the macOS proxy use the phone, and no password is needed.

The same thing from a terminal: `sudo python3 pc/usb_forward.py --port 8180 --system-proxy --capture-all`.
ProxiFyre is Windows-only, so on a Mac full capture replaces the Steam setup below.

### Apps that ignore the Windows proxy (e.g. Steam and Riot downloads)

Some apps ignore the Windows proxy setting. Steam's store pages (`steamwebhelper.exe`) follow it, but its login and game downloads (`steam.exe`) connect directly.
To force a specific program through the phone, use [ProxiFyre](https://github.com/wiresock/proxifyre). It's free and captures one app's connections, whatever the app's own settings say.

1. Install ProxiFyre from its GitHub Releases page (the `win-x64-setup.exe`). It installs a packet-filter driver.
2. That's all. `Phone Proxy.bat` asks for admin rights and then manages ProxiFyre for you:
   - It sets up ProxiFyre with the apps listed in [`pc/proxifyre-app-config.json`](pc/proxifyre-app-config.json), sent over TCP to the phone:
     - `steam.exe`: Steam's login and game downloads.
     - `RiotClientServices.exe`: Riot's downloads and patches for Valorant, League and TFT, plus login and chat.
       The games themselves (`VALORANT-Win64-Shipping.exe` etc.) and Vanguard aren't listed, so gameplay stays on home internet.
     - `Battle.net\Agent\`: Blizzard's downloader. The launcher window and the games (`Wow.exe` etc.) aren't included.

     To add another app, put its `.exe` name in that file and restart the launcher.
     An entry with a backslash matches part of the program's folder path, which is safer for generic names like `Agent.exe`. Write each backslash twice in the JSON.
     The launcher only *adds* missing apps to ProxiFyre's config, so anything you change there yourself is kept.
   - It runs `ProxiFyre.exe` directly, only while the phone is ready.
     It stops it when you unplug the phone, stop the app, or close the window, so Steam always has a working connection.
     It doesn't use ProxiFyre's Windows service, because on some PCs that service times out on start.
   - ProxiFyre's output is saved to `%TEMP%\proxifyre-console.log`.
3. Restart Steam after the launcher says `ProxiFyre ON`.

Games themselves (`cs2.exe` etc.) aren't in the list, so they keep home-internet latency.
Game downloads use the phone's mobile data, so watch your data allowance.

**If Steam downloads crawl at ~250 KB/s while other downloads are fast:** your carrier is throttling Valve's download servers. AT&T does this.
Turn on **Cloudflare WARP** in the **1.1.1.1** app on the iPhone. That took Steam from ~2 to 117–185 Mbit/s.
Leave the app's **Only use cellular** off, because it bypasses VPNs. To check that WARP is being used:
`curl --proxy socks5h://127.0.0.1:8180 https://www.cloudflare.com/cdn-cgi/trace` should show `warp=on`.
Keep the PC's Wi-Fi on: Steam's name lookups and ProxiFyre's redirection need the home network, even though the downloads go through the phone.

## 2. Connect the PC (hotspot mode)

The PC has to be on the phone's network. Use one of these:
- **Wi-Fi:** join the iPhone's Personal Hotspot.
- **USB:** plug in the iPhone with Personal Hotspot on. This needs the Apple Devices / iTunes driver.

Then check that the proxy works:
```powershell
.\pc\set-proxy.ps1 -Test
```
It should print your phone's carrier IP.

## 3. Send traffic through it

Choose how much of the PC's traffic should use the proxy.

**Whole system (most apps):**
```powershell
.\pc\set-proxy.ps1            # on
.\pc\set-proxy.ps1 -Off       # off
```
On a Mac:
```sh
mac/set-proxy.sh               # on, 172.20.10.1:1080
mac/set-proxy.sh off           # off
mac/set-proxy.sh test          # prints your phone's carrier IP
```
This sets the Windows proxy setting, which uses the proxy's HTTP mode. Browsers, Windows Update, the Store and most apps follow this setting. Some games and apps that don't use HTTP ignore it.

**Firefox only:** Settings → Network Settings → Manual proxy.
Set SOCKS Host to `172.20.10.1`, port `1080`, and choose SOCKS v5.
Also tick **Proxy DNS when using SOCKS v5**.

**Chrome/Edge only:**
```
chrome.exe --proxy-server="socks5://172.20.10.1:1080"
```

**Everything, including games and UDP:** use a tool that captures all traffic and sends it to the SOCKS5 proxy, such as Proxifier or a tun2socks client like sing-box or v2rayN.
Point it at `172.20.10.1:1080` (SOCKS5).

## Options

```sh
python3 phone_proxy.py --port 8888                   # different port
python3 phone_proxy.py --user me --password secret   # require a login
python3 phone_proxy.py --stats 0                     # no traffic reports
```
`set-proxy.ps1 -Test` doesn't send a login. If you set one, test with curl instead:
`curl.exe --proxy socks5h://me:secret@172.20.10.1:1080 https://api.ipify.org`.
Windows' system proxy prompts for the login.

## Limitations

- **Speed:** iSH emulates an x86 CPU, so expect lower speeds than a direct hotspot connection.
  Browsing and streaming work fine. Very large downloads will hit a CPU limit on the phone.
- **TCP only:** SOCKS5 `CONNECT` is supported, UDP isn't. So QUIC and HTTP/3 fall back to TCP, which works fine, and most online-game UDP won't go through.
- **Carrier rules:** some plans don't allow tethering. Check yours if you're using this to avoid hotspot limits.
