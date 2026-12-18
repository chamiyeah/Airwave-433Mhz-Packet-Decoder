import asyncio
import ipaddress
import json
import math
import os
import re
import shutil
import sys
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field


BASE_DIR = Path(__file__).resolve().parent
HOST_PATTERN = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.%]+\])\Z")
MEASUREMENT_PATTERN = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?:\s+(.+?))?\s*$")
CaptureMode = Literal["433", "315", "418", "868", "915", "utility"]


class ConnectRequest(BaseModel):
    source: Literal["remote", "usb"] = "remote"
    host: str | None = Field(default=None, max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    device_index: int = Field(default=0, ge=0, le=255)
    bias_tee: bool = False
    mode: CaptureMode = "433"
    meter_profile: Literal["ert", "wmbus"] = "ert"


class BiasTeeRequest(BaseModel):
    enabled: bool


def default_history_path() -> Path:
    configured_dir = os.environ.get("AIRWAVE_DATA_DIR")
    if configured_dir:
        return Path(configured_dir).expanduser() / "packets.jsonl"
    if sys.platform == "darwin":
        data_dir = Path.home() / "Library" / "Application Support" / "Airwave"
    elif os.name == "nt":
        data_dir = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local")) / "Airwave"
    else:
        data_dir = Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local" / "share")) / "airwave"
    return data_dir / "packets.jsonl"


class PacketHistoryStore:
    EXCLUDED_FIELDS = {
        "time", "model", "protocol", "id", "channel", "frequency", "mic",
        "mod", "modulation", "repeat", "rssi", "snr", "noise",
    }
    RANGES = {
        "1h": timedelta(hours=1),
        "24h": timedelta(hours=24),
        "7d": timedelta(days=7),
        "30d": timedelta(days=30),
    }

    def __init__(self, path: Path | None = None) -> None:
        self.path = path or default_history_path()

    @staticmethod
    def device_key(packet: dict[str, Any]) -> str:
        model = str(packet.get("model") or packet.get("protocol") or "Unknown device")
        identity = packet.get("id")
        fallback_frequency = packet.get("frequency") if identity is None else None
        return json.dumps(
            [model, identity, packet.get("channel"), fallback_frequency],
            separators=(",", ":"),
            ensure_ascii=True,
        )

    @staticmethod
    def _parse_time(value: Any, fallback: str) -> datetime:
        try:
            parsed = datetime.fromisoformat(str(value or fallback).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            parsed = datetime.fromisoformat(fallback.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    @staticmethod
    def _parse_measurement(value: Any) -> tuple[float, str] | None:
        unit = ""
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            raw_number = value
        elif isinstance(value, str):
            match = MEASUREMENT_PATTERN.fullmatch(value)
            if not match:
                return None
            raw_number = match.group(1)
            unit = (match.group(2) or "").strip()
        else:
            return None
        try:
            number = float(raw_number)
        except (OverflowError, ValueError):
            return None
        if not math.isfinite(number):
            return None
        return number, unit

    def _records(self):
        if not self.path.exists():
            return
        with self.path.open("r", encoding="utf-8") as history_file:
            for line in history_file:
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(record, dict) and isinstance(record.get("packet"), dict):
                    yield record.get("saved_at", ""), record["packet"]

    async def append(self, packet: dict[str, Any]) -> None:
        saved_at = datetime.now(timezone.utc).isoformat()
        record = {"saved_at": saved_at, "packet": packet}
        line = json.dumps(record, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n"
        await asyncio.to_thread(self._append_line, line)

    def _append_line(self, line: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        descriptor = os.open(self.path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        if os.name != "nt":
            try:
                os.fchmod(descriptor, 0o600)
            except OSError:
                os.close(descriptor)
                raise
        with os.fdopen(descriptor, "a", encoding="utf-8") as history_file:
            history_file.write(line)

    def devices(self, search: str = "") -> dict[str, Any]:
        devices: dict[str, dict[str, Any]] = {}
        packet_count = 0
        normalized_search = search.casefold().strip()
        for saved_at, packet in self._records() or ():
            packet_count += 1
            model = str(packet.get("model") or packet.get("protocol") or "Unknown device")
            key = self.device_key(packet)
            last_seen = self._parse_time(packet.get("time"), saved_at)
            device = devices.setdefault(key, {
                "key": key,
                "model": model,
                "id": packet.get("id"),
                "channel": packet.get("channel"),
                "frequency": packet.get("frequency"),
                "count": 0,
                "last_seen": last_seen.isoformat(),
            })
            device["count"] += 1
            if last_seen.isoformat() > device["last_seen"]:
                device["last_seen"] = last_seen.isoformat()

        matches = [
            device for device in devices.values()
            if not normalized_search or normalized_search in " ".join(
                str(device.get(field) or "") for field in ("model", "id", "channel", "frequency")
            ).casefold()
        ]
        matches.sort(key=lambda device: (-device["count"], device["model"].casefold(), device["last_seen"]))
        return {"devices": matches, "packet_count": packet_count, "storage_path": str(self.path)}

    def fields(self, device_key: str) -> list[dict[str, Any]]:
        fields: dict[str, dict[str, Any]] = {}
        for _, packet in self._records() or ():
            if self.device_key(packet) != device_key:
                continue
            for key, value in packet.items():
                if key in self.EXCLUDED_FIELDS or key.endswith("_u"):
                    continue
                parsed = self._parse_measurement(value)
                if parsed is None:
                    continue
                _, embedded_unit = parsed
                explicit_unit = packet.get(f"{key}_u")
                unit = str(explicit_unit or embedded_unit)
                field = fields.setdefault(key, {
                    "key": key,
                    "label": key.replace("_", " "),
                    "unit": unit,
                    "count": 0,
                })
                field["count"] += 1
                if explicit_unit:
                    field["unit"] = str(explicit_unit)
                elif not field["unit"] and embedded_unit:
                    field["unit"] = embedded_unit
        return sorted(fields.values(), key=lambda field: (-field["count"], field["label"].casefold()))

    def series(self, device_key: str, field: str, time_range: str) -> list[dict[str, Any]]:
        if time_range != "all" and time_range not in self.RANGES:
            raise HTTPException(status_code=422, detail="Choose a supported history time range.")
        now = datetime.now(timezone.utc)
        cutoff = now - self.RANGES[time_range] if time_range != "all" else None
        points = []
        for saved_at, packet in self._records() or ():
            if self.device_key(packet) != device_key:
                continue
            parsed = self._parse_measurement(packet.get(field))
            if parsed is None:
                continue
            value, _ = parsed
            timestamp = self._parse_time(packet.get("time"), saved_at)
            if cutoff and timestamp < cutoff:
                continue
            points.append({"time": timestamp.isoformat(), "value": value})
        points.sort(key=lambda point: point["time"])
        return points[-2000:]


class CaptureManager:
    def __init__(self) -> None:
        self.process: asyncio.subprocess.Process | None = None
        self.reader_task: asyncio.Task[None] | None = None
        self.stderr_task: asyncio.Task[None] | None = None
        self.subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self.history: deque[dict[str, Any]] = deque(maxlen=200)
        self.state = "idle"
        self.source = "remote"
        self.host: str | None = None
        self.port: int | None = None
        self.device_index = 0
        self.bias_tee = False
        self.mode = "433"
        self.meter_profile = "ert"
        self.packet_count = 0
        self.last_error: str | None = None
        self.history_error: str | None = None
        self.stderr_lines: deque[str] = deque(maxlen=12)
        self.packet_history = PacketHistoryStore()

    def status(self) -> dict[str, Any]:
        return {
            "type": "status",
            "state": self.state,
            "source": self.source,
            "host": self.host,
            "port": self.port,
            "device_index": self.device_index,
            "bias_tee": self.bias_tee,
            "mode": self.mode,
            "meter_profile": self.meter_profile,
            "packet_count": self.packet_count,
            "error": self.last_error,
            "history_error": self.history_error,
        }

    def publish(self, event: dict[str, Any]) -> None:
        self.history.append(event)
        for queue in tuple(self.subscribers):
            if queue.full():
                try:
                    queue.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            queue.put_nowait(event)

    async def start(
        self,
        source: Literal["remote", "usb"],
        host: str | None,
        port: int | None,
        device_index: int,
        bias_tee: bool = False,
        mode: CaptureMode = "433",
        meter_profile: Literal["ert", "wmbus"] = "ert",
    ) -> dict[str, Any]:
        if source == "remote":
            host = (host or "").strip()
            if not port:
                raise HTTPException(status_code=422, detail="Enter a valid RTL-TCP port.")
            if not HOST_PATTERN.fullmatch(host):
                raise HTTPException(status_code=422, detail="Enter a valid hostname or IP address.")
            if host.startswith("["):
                try:
                    ipaddress.IPv6Address(host[1:-1].split("%", 1)[0])
                except ipaddress.AddressValueError as exc:
                    raise HTTPException(status_code=422, detail="Enter a valid IPv6 address.") from exc
        else:
            host = None
            port = None

        if self.process and self.process.returncode is None:
            raise HTTPException(status_code=409, detail="A capture is already running.")
        executable = shutil.which("rtl_433")
        if not executable:
            raise HTTPException(status_code=503, detail="rtl_433 was not found. Install it and restart this app.")

        self.last_error = None
        self.stderr_lines.clear()
        self.packet_count = 0
        self.host = host
        self.port = port
        self.source = source
        self.device_index = device_index
        self.bias_tee = bias_tee
        self.mode = mode
        self.meter_profile = meter_profile
        return await self._launch()

    async def _launch(self) -> dict[str, Any]:
        executable = shutil.which("rtl_433")
        if not executable:
            raise HTTPException(status_code=503, detail="rtl_433 was not found. Install it and restart this app.")
        mode_options: list[str]
        if self.mode == "utility" and self.meter_profile == "ert":
            mode_options = ["-f", "915M", "-s", "1024k", "-R", "149", "-R", "160", "-R", "161"]
        elif self.mode == "utility":
            mode_options = ["-f", "868.65M", "-s", "1200k", "-R", "104", "-R", "105", "-R", "106", "-R", "107"]
        else:
            frequency, sample_rate = {
                "433": ("433.92M", None),
                "315": ("315M", None),
                "418": ("418M", None),
                "868": ("868.3M", "1024k"),
                "915": ("915M", "1024k"),
            }[self.mode]
            mode_options = ["-f", frequency]
            if sample_rate:
                mode_options.extend(["-s", sample_rate])
        device = f"rtl_tcp:{self.host}:{self.port}" if self.source == "remote" else str(self.device_index)
        try:
            self.process = await asyncio.create_subprocess_exec(
                executable,
                "-d",
                device,
                "-t",
                f"biastee={int(self.bias_tee)}",
                "-F",
                "json",
                "-M",
                "time:iso:utc",
                *mode_options,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            self.process = None
            raise HTTPException(status_code=503, detail=f"Could not start rtl_433: {exc}") from exc

        self.state = "running"
        self.reader_task = asyncio.create_task(self._read_output(self.process))
        self.stderr_task = asyncio.create_task(self._read_errors(self.process))
        self.publish(self.status())
        return self.status()

    async def set_bias_tee(self, enabled: bool) -> dict[str, Any]:
        if self.state != "running" or not self.process:
            raise HTTPException(status_code=409, detail="Connect a receiver before changing bias-tee power.")
        if enabled == self.bias_tee:
            return self.status()

        process = self.process
        self.process = None
        self.bias_tee = enabled
        self.state = "switching"
        self.publish(self.status())
        await self._terminate(process)
        self.stderr_lines.clear()
        self.last_error = None
        try:
            return await self._launch()
        except HTTPException as exc:
            self.state = "error"
            self.last_error = str(exc.detail)
            self.publish(self.status())
            raise

    async def stop(self) -> dict[str, Any]:
        process = self.process
        source = self.source
        host, port, device_index = self.host, self.port, self.device_index
        bias_was_on = self.bias_tee
        self.process = None
        self.state = "stopping"
        self.publish(self.status())
        await self._terminate(process)
        self.last_error = None
        if bias_was_on:
            self.last_error = await self._request_bias_tee_off(source, host, port, device_index)
        self.state = "idle"
        self.host = None
        self.port = None
        self.bias_tee = False
        self.publish(self.status())
        return self.status()

    @staticmethod
    async def _terminate(process: asyncio.subprocess.Process | None) -> None:
        if process and process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=3)
            except asyncio.TimeoutError:
                process.kill()
                await process.wait()

    async def _request_bias_tee_off(
        self,
        source: str,
        host: str | None,
        port: int | None,
        device_index: int,
    ) -> str | None:
        executable = shutil.which("rtl_433")
        if not executable:
            return "Capture stopped, but rtl_433 was unavailable to request bias-tee OFF."
        try:
            process = await asyncio.create_subprocess_exec(
                executable,
                "-d",
                f"rtl_tcp:{host}:{port}" if source == "remote" else str(device_index),
                "-t",
                "biastee=0",
                "-T",
                "1",
                "-F",
                "null",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            return_code = await asyncio.wait_for(process.wait(), timeout=4)
        except (OSError, asyncio.TimeoutError):
            if "process" in locals():
                await self._terminate(process)
            return "Capture stopped, but bias-tee OFF could not be requested. Verify the receiver directly."
        if return_code:
            return "Capture stopped, but bias-tee OFF could not be requested. Verify the receiver directly."
        return None

    async def _read_output(self, process: asyncio.subprocess.Process) -> None:
        assert process.stdout is not None
        async for line in process.stdout:
            try:
                packet = json.loads(line)
            except (json.JSONDecodeError, UnicodeDecodeError):
                continue
            if isinstance(packet, dict):
                self.packet_count += 1
                try:
                    await self.packet_history.append(packet)
                    self.history_error = None
                except (OSError, ValueError) as exc:
                    self.history_error = f"Could not save packet history: {exc}"
                    self.publish({"type": "history_error", "message": self.history_error})
                self.publish({"type": "packet", "packet": packet})

        return_code = await process.wait()
        if self.process is process:
            self.process = None
            self.state = "error" if return_code else "idle"
            self.last_error = next(
                (line for line in reversed(self.stderr_lines) if re.search(r"error|fail|unable|refused", line, re.I)),
                "rtl_433 stopped unexpectedly." if return_code else None,
            ) if return_code else None
            self.publish(self.status())

    async def _read_errors(self, process: asyncio.subprocess.Process) -> None:
        assert process.stderr is not None
        async for line in process.stderr:
            text = line.decode("utf-8", errors="replace").strip()
            if text:
                self.stderr_lines.append(text)


manager = CaptureManager()


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    if manager.process is not None:
        await manager.stop()


app = FastAPI(title="Airwave RF Monitor", lifespan=lifespan)


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html")


@app.get("/api/status")
async def status() -> dict[str, Any]:
    return manager.status()


@app.post("/api/connect")
async def connect(payload: ConnectRequest) -> dict[str, Any]:
    return await manager.start(
        payload.source,
        payload.host,
        payload.port,
        payload.device_index,
        payload.bias_tee,
        payload.mode,
        payload.meter_profile,
    )


@app.post("/api/bias-tee")
async def bias_tee(payload: BiasTeeRequest) -> dict[str, Any]:
    return await manager.set_bias_tee(payload.enabled)


@app.post("/api/disconnect")
async def disconnect() -> dict[str, Any]:
    return await manager.stop()


@app.get("/api/history/devices")
async def history_devices(search: str = Query(default="", max_length=100)) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(manager.packet_history.devices, search)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not read packet history: {exc}") from exc


@app.get("/api/history/fields")
async def history_fields(device_key: str = Query(min_length=1, max_length=512)) -> dict[str, Any]:
    try:
        return {"fields": await asyncio.to_thread(manager.packet_history.fields, device_key)}
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not read packet history: {exc}") from exc


@app.get("/api/history/series")
async def history_series(
    device_key: str = Query(min_length=1, max_length=512),
    field: str = Query(min_length=1, max_length=100),
    time_range: str = Query(default="24h", alias="range", max_length=10),
) -> dict[str, Any]:
    try:
        points = await asyncio.to_thread(manager.packet_history.series, device_key, field, time_range)
    except OSError as exc:
        raise HTTPException(status_code=500, detail=f"Could not read packet history: {exc}") from exc
    return {"points": points, "storage_path": str(manager.packet_history.path)}


@app.get("/api/events")
async def events(request: Request) -> StreamingResponse:
    async def stream():
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=100)
        manager.subscribers.add(queue)
        try:
            for event in manager.history:
                yield f"data: {json.dumps(event, separators=(',', ':'))}\n\n"
            while not await request.is_disconnected():
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {json.dumps(event, separators=(',', ':'))}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            manager.subscribers.discard(queue)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})