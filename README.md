# Airwave

[![Build](https://github.com/chamiyeah/AirDecoded----433Mhz-Packet-Decoder/actions/workflows/build.yml/badge.svg)](https://github.com/chamiyeah/AirDecoded----433Mhz-Packet-Decoder/actions/workflows/build.yml)
[![Latest release](https://img.shields.io/github/v/release/chamiyeah/AirDecoded----433Mhz-Packet-Decoder?label=release)](https://github.com/chamiyeah/AirDecoded----433Mhz-Packet-Decoder/releases/latest)

![Airwave RF monitoring dashboard](src/screenshots/Screenshot%201.jpg)

<p align="center">
  <img src="src/screenshots/app%20settings.jpg" alt="Airwave app settings and PostgreSQL connection" width="49%">
  <img src="src/screenshots/history.jpg" alt="Airwave packet history, graph, and search" width="49%">
</p>

Airwave is a small web dashboard for live [`rtl_433`](https://github.com/merbanan/rtl_433) decodes. Point it at an RTL-SDR, either a remote `rtl_tcp` server or a dongle plugged into the same machine, and it shows decoded sensor packets as they arrive. It also saves them so you can graph readings over time.

Airwave runs `rtl_433` on the machine hosting the web server and streams its JSON output to the browser.

## Requirements

- Python 3.10 or newer
- A recent `rtl_433` on `PATH` (it must support the `digital_agc` tuner setting; 25.x does)
- An RTL-SDR source: an `rtl_tcp` server reachable from this machine, or a USB dongle attached to it
- For Local USB: `librtlsdr`, which is installed with `rtl_433` on most systems

On macOS:

```sh
brew install rtl_433
```

## Download the desktop app

Ready-to-run builds are attached to each [GitHub release](https://github.com/chamiyeah/AirDecoded----433Mhz-Packet-Decoder/releases/latest):

| OS | File | How to run |
|---|---|---|
| Windows | `Airwave-<version>-windows-x64.exe` | Double-click it. |
| macOS (Apple silicon) | `Airwave-<version>-macos-arm64.zip` | Unzip, move `Airwave.app` to Applications, open it. |
| macOS (Intel) | `Airwave-<version>-macos-x64.zip` | Same as above. |
| Linux | `Airwave-<version>-linux-x64.tar.gz` | Extract, then run `./airwave`. |

The app starts the server, opens the dashboard in your browser, and shows a small window with **Open in browser** and **Quit**. Without a display, for example over SSH, it runs in the terminal instead (stop it with Ctrl+C).

`rtl_433` is **not** bundled; install it separately (see [Requirements](#requirements)). On Windows you can also put `rtl_433.exe` in the same folder as `Airwave.exe`.

The builds are not code-signed, so the OS warns on first launch:

- **macOS:** right-click `Airwave.app` and choose **Open**, then **Open** again. Or run `xattr -dr com.apple.quarantine /Applications/Airwave.app`.
- **Windows:** in the SmartScreen dialog, click **More info**, then **Run anyway**.

Command-line options (all builds): `--host`, `--port`, `--headless`, `--no-browser`, `--version`. The `AIRWAVE_HOST` and `AIRWAVE_PORT` settings below also apply. For example, to serve your network from a headless Linux box:

```sh
./airwave --headless --host 0.0.0.0
```

The Windows and macOS builds have no console, so their server log goes to `airwave.log` in the [history](#history) folder.

## Quick start (from source)

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
./start.sh
```

Open <http://127.0.0.1:8000>.

## Install a release

Download and extract a release archive, then:

```sh
cd airwave
sudo ./install.sh        # installs to /opt/airwave with its own Python environment
cd /opt/airwave
./start.sh               # run as your regular user, not with sudo
```

`rtl_433` must be on that user's `PATH`.

## Run on a server (access from other machines)

By default Airwave only listens on `127.0.0.1`, so only the machine running it can open the page. To let other people on your network open it, bind to all interfaces:

```sh
AIRWAVE_HOST=0.0.0.0 ./start.sh
```

Others then open `http://<server-ip>:8000` in their browser. To find the server's IP address:

```sh
hostname -I              # Linux
ipconfig getifaddr en0   # macOS (Wi-Fi; try en1 for Ethernet)
```

If the page doesn't load from another machine, check that the server's firewall allows the port.

> **Security:** Airwave has no login. Anyone who can reach the page can start and stop captures and connect the server to any `rtl_tcp` address they enter. App settings, history sync, and deletion are restricted to local browser connections, but live history and receiver controls remain available to network clients. Only expose it on a trusted network.

### Settings

| Variable | Default | Purpose |
|---|---|---|
| `AIRWAVE_HOST` | `127.0.0.1` | Address to listen on. Use `0.0.0.0` for network access. |
| `AIRWAVE_PORT` | `8000` | Web server port. |
| `AIRWAVE_DATA_DIR` | see [History](#history) | Where the packet history is stored. |

Example: `AIRWAVE_HOST=0.0.0.0 AIRWAVE_PORT=8080 ./start.sh`

## Connecting a receiver

1. Choose a **source**:
   - **Remote RTL-TCP:** enter the server address and port (`rtl_tcp` defaults to `1234`).
   - **Local USB:** click **Scan USB** to list the RTL-SDR dongles attached to this machine, with each one's number, chip, tuner and serial. A dongle that another program (SDR++, `rtl_tcp` and so on) is using is greyed out and labelled *Device claimed by another process*. Close that program and scan again.
2. Choose a **band**:
   - **433 MHz:** 433.92 MHz, the default.
   - **Other RF band:** 315, 418, 868.3 or 915 MHz. The 868 and 915 MHz presets use 1.024 MS/s.
   - **Utility meter:** *ERT* for North American meters (915 MHz, SCM/IDM decoders) or *Wireless M-Bus* for European meters (868.65 MHz, C/T/S/R/F modes). Check your meter's radio standard and local regulations first.
3. Set **Gain & frequency lock** (see below), then click **Connect receiver**. Disconnecting stops `rtl_433`.

## Gain & frequency lock

This panel is collapsed by default and shows a one-line summary of the current settings. Click its title, or the Manual / Auto Lock buttons, to expand it.

**Manual** (default) lets you set:

- **Tuner gain:** click *Read gain options* to load the gains your tuner supports. *Automatic gain* uses the tuner's AGC.
- **Offset tuning:** shifts the tuner slightly off-centre. Turn this on if SDR++ or another waterfall shows a large noise spike at the centre frequency. That spike is typical of zero-IF tuners such as the FC0012 and E4000.
- **RTL AGC (digital):** the RTL2832U's digital gain control (`rtl_433`'s `digital_agc`).
- **PPM:** optional frequency correction. Leave it empty unless you know your dongle's offset.

You can set these before connecting, or change them during a capture with **Apply settings**.

**Auto Lock** tries each supported gain from highest to lowest. At each gain it tries offset tuning and RTL AGC both on first, then the other three on/off combinations. It stops at the first combination that decodes a packet. Set **Listen per pair** longer than your sensors' transmit interval (often 30–60 seconds), or the scan will move on before anything transmits. PPM is never changed by Auto Lock.

## History

The **History** tab lists saved devices and graphs their numeric readings over the last hour, 24 hours, 7 days, 30 days, or all time. Select a device and measurement to view the graph. Use **Find packets** below it to choose a date/time range and explicitly search that device's saved packets; searches run only when you click **Search packets**, and older results can be loaded on demand. **Clear data** below the graph deletes packets by date range or clears the selected destination, after confirmation.

JSON Lines is the default history destination. Each decoded packet is appended to a local `.jsonl` file:

| OS | Location |
|---|---|
| macOS | `~/Library/Application Support/Airwave/packets.jsonl` |
| Linux | `${XDG_DATA_HOME:-~/.local/share}/airwave/packets.jsonl` |
| Windows | `%LOCALAPPDATA%\Airwave\packets.jsonl` |

Set `AIRWAVE_DATA_DIR` to store it elsewhere. Open the green **App settings** button to see the file path and current size, turn packet-history saving on or off, and choose JSON Lines or PostgreSQL. Turning saving off keeps packets in the live view but does not write history.

To connect PostgreSQL:

1. Install and start PostgreSQL. In **App settings**, select **PostgreSQL database**.
2. Click **Scan local** to look for instances on ports 5432–5439, or enter the host and port yourself. Enter the database name and username, then its password.
3. To make a new database, select **Create database if it does not exist** (the account needs permission); otherwise enter an existing database. Airwave creates its packet-history table and timestamp index when settings are saved.
4. Choose the connection-security option and click **Save settings**. Encrypted connections are required by default; certificate/host verification is available, and unencrypted connections are limited to localhost. The password is stored in the OS credential manager, not Airwave's settings file.
5. To copy existing JSONL history, save the PostgreSQL settings, then click **Sync JSON to database**. Sync adds records not already present (matching their saved timestamp and packet contents), skips existing/repeated records, and never overwrites database entries. The JSONL file is retained.

Changing the destination affects future packets only; it does not delete or automatically migrate history. After choosing PostgreSQL, use the sync button whenever you want to import JSONL history. History settings, sync, and deletion require opening Airwave through a local browser connection.

## Bias-tee power

Bias-tee is off by default. It sends DC power to the antenna port for an LNA, and turning it on asks for confirmation. Changing it briefly restarts the capture, and disconnecting makes a best-effort request to turn it off. Over RTL-TCP it uses command `0x0e`, and the server never reports the actual state. Use a compatible server build, and only enable it with hardware that expects power.

## Troubleshooting

**No packets, but SDR++ shows signals.** Open the same receiver in SDR++ and adjust its settings until the signals are clean, then copy them into Manual mode: the same gain, and the same *Offset tuning* and *RTL AGC* on or off. Many cheap "TV tuner" dongles need offset tuning, RTL AGC and the right gain all set together. Any one of them alone is not enough.

**Note on SDR++ gain over RTL-TCP.** SDR++'s RTL-TCP gain slider always has 29 steps, whatever the tuner. On tuners with fewer gain steps (the FC0012 has 5), most slider positions do nothing. Use *Read gain options* in Airwave to see the gains your tuner really supports.

**Remote gain list is empty.** RTL-TCP only reports the tuner type and how many gain steps it has, not the values. Airwave fills in the values for standard tuners (E4000, FC0012, FC0013, R820T, R828D); for other tuners, use *Automatic gain*.

**IQ correction.** SDR++-style IQ correction isn't available through `rtl_433` or RTL-TCP.

## Building and releasing

The version number lives in the `VERSION` file.


## Bias Tee

Bias-tee power starts requested OFF. The switch uses the `rtl_433` tuner setting to request bias-tee power directly for USB or through RTL-TCP command `0x0e` remotely. Changing it briefly restarts capture, and disconnect makes a best-effort OFF request. RTL-TCP does not report the physical bias-tee state, so use a compatible server build and verify the LNA and RF path are suitable before enabling power. The ON action requires confirmation in the interface.

The web server binds to loopback by default. Keep it local unless you intentionally configure network access and protect the interface; it can start a receiver process for the host and port entered in the page.

## License

Copyright (C) 2026 Chamiyeah. Airwave is distributed under the GNU General Public License v3.0; see [LICENSE](./LICENSE).
