import asyncio
import ipaddress
import json
import re
import shutil
from collections import deque
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field


BASE_DIR = Path(__file__).resolve().parent
HOST_PATTERN = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.%]+\])\Z")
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
        self.stderr_lines: deque[str] = deque(maxlen=12)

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
app = FastAPI(title="Airwave 433")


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