# Airwave

![Airwave RF monitoring dashboard](src/screenshots/Screenshot%201.jpg)

A small local web interface for connecting to an `rtl_tcp` server and viewing live `rtl_433` decodes. The app runs `rtl_433` on the same machine as the web server and streams its JSON output to the browser.

## Requirements

- Python 3.10 or newer
- [`rtl_433`](https://github.com/merbanan/rtl_433) installed and available on `PATH`
- An `rtl_tcp` server reachable from the machine running this app

On macOS, install the decoder with Homebrew:

```sh
brew install rtl_433
```

## Run

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m uvicorn app:app --host 127.0.0.1 --port 8000
```

## Install a release

Download and extract an Airwave release archive, then install its isolated Python environment:

```sh
cd airwave
sudo ./install.sh
cd /opt/airwave
./start.sh
```

Open <http://127.0.0.1:8000>. Run `start.sh` as your regular user, not with `sudo`. `rtl_433` must already be installed and available on that user's `PATH`. Use `AIRWAVE_PORT=8080 ./start.sh` to choose another port. To expose the web UI to other machines, set `AIRWAVE_HOST=0.0.0.0`; only do this on a trusted network.

To package the current source for release, run `./release.sh`. It creates `dist/airwave-0.1.0.tar.gz`; set `AIRWAVE_VERSION` to change the archive version.

Open <http://127.0.0.1:8000>, choose a receiver source and capture mode, then connect. Remote RTL-TCP uses the server address and port (usually `1234`). Local USB opens an RTL-SDR attached to the machine running this app; select its device index (usually `0`). The device cannot be in use by another process. The 433 MHz mode tunes to 433.92 MHz. **Other RF band** adds general-purpose presets centered at 315, 418, 868.3, and 915 MHz; the 868 and 915 profiles use a 1.024 MS/s sample rate. Utility mode offers two protocol-focused profiles:

- ERT for North American utility meters at 915 MHz, with the ERT SCM/IDM decoders enabled.
- Wireless M-Bus for European meters, centered at 868.65 MHz with supported C/T/S/R/F decoders.

Each profile selects its own sample rate and decoder set. Confirm the meter's radio standard and local frequency regulations before use. Decoded packets appear as JSON events arrive; disconnecting stops the `rtl_433` process.

Decoded packets are appended to a local JSON Lines history file. On macOS it is stored at `~/Library/Application Support/Airwave/packets.jsonl`; Linux uses `${XDG_DATA_HOME:-~/.local/share}/airwave/packets.jsonl`, and Windows uses `%LOCALAPPDATA%\Airwave\packets.jsonl`. Set `AIRWAVE_DATA_DIR` to choose another local directory. History data is not included in the repository or release archive.


## History and Graphing data

Open the **History** tab to search saved devices, select one of its numeric measurements, and graph the values over the last hour, 24 hours, 7 days, 30 days, or all saved history. The device list is sorted by the number of recorded packets.

## Bias Tee

Bias-tee power starts requested OFF. The switch uses the `rtl_433` tuner setting to request bias-tee power directly for USB or through RTL-TCP command `0x0e` remotely. Changing it briefly restarts capture, and disconnect makes a best-effort OFF request. RTL-TCP does not report the physical bias-tee state, so use a compatible server build and verify the LNA and RF path are suitable before enabling power. The ON action requires confirmation in the interface.

The web server binds to loopback by default. Keep it local unless you intentionally configure network access and protect the interface; it can start a receiver process for the host and port entered in the page.
