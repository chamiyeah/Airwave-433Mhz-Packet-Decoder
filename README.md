# Airwave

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

Open <http://127.0.0.1:8000>, choose a capture mode, enter the RTL-TCP host and port (usually `1234`), then connect. The 433 MHz mode tunes to 433.92 MHz. Utility mode offers two profiles:

- ERT for North American utility meters at 915 MHz, with the ERT SCM/IDM decoders enabled.
- Wireless M-Bus for European meters, centered at 868.65 MHz with supported C/T/S/R/F decoders.

Each profile selects its own sample rate and decoder set. Confirm the meter's radio standard and local frequency regulations before use. Decoded packets appear as JSON events arrive; disconnecting stops the `rtl_433` process.

Bias-tee power starts requested OFF. The switch sends RTL-TCP command `0x0e` through `rtl_433`; changing it briefly restarts capture, and disconnect makes a best-effort OFF request. The RTL-TCP protocol does not report the physical bias-tee state, so use a server build that supports the command and verify the LNA and RF path are suitable before enabling it. The ON action requires confirmation in the interface.

The web server binds to loopback by default. Keep it local unless you intentionally configure network access and protect the interface; it can start a receiver process for the host and port entered in the page.