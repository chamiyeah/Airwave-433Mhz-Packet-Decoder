import asyncio
import ctypes
import ctypes.util
import hashlib
import heapq
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import struct
import sys
import threading
from collections import defaultdict, deque
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field


# PyInstaller unpacks bundled files to sys._MEIPASS; from source they sit next to this file.
BASE_DIR = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))


def read_version() -> str:
    try:
        return (BASE_DIR / "VERSION").read_text(encoding="utf-8").strip() or "dev"
    except OSError:
        return "dev"


APP_VERSION = read_version()
HOST_PATTERN = re.compile(r"(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?|\[[0-9A-Fa-f:.%]+\])\Z")
MEASUREMENT_PATTERN = re.compile(r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)(?:\s+(.+?))?\s*$")
POSTGRES_SSL_REQUEST_CODE = 80877103
CaptureMode = Literal["433", "315", "418", "868", "915", "utility"]


class ConnectRequest(BaseModel):
    source: Literal["remote", "usb"] = "remote"
    host: str | None = Field(default=None, max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    device_index: int = Field(default=0, ge=0, le=255)
    bias_tee: bool = False
    mode: CaptureMode = "433"
    meter_profile: Literal["ert", "wmbus"] = "ert"
    tuning_mode: Literal["auto", "manual"] = "manual"
    gain_db: float | None = None
    ppm: int | None = Field(default=None, ge=-200, le=200)
    offset_tune: bool = False
    digital_agc: bool = False
    scan_dwell_seconds: int = Field(default=3, ge=1, le=120)


class TunerProbeRequest(BaseModel):
    source: Literal["remote", "usb"]
    host: str | None = Field(default=None, max_length=253)
    port: int | None = Field(default=None, ge=1, le=65535)
    device_index: int = Field(default=0, ge=0, le=255)


class ManualTuningRequest(BaseModel):
    gain_db: float | None = None
    ppm: int | None = Field(default=None, ge=-200, le=200)
    offset_tune: bool = False
    digital_agc: bool = False


class AutoTuningRequest(BaseModel):
    scan_dwell_seconds: int = Field(default=3, ge=1, le=120)


class BiasTeeRequest(BaseModel):
    enabled: bool


class HistorySettingsRequest(BaseModel):
    save_history: bool = True
    storage: Literal["json", "postgres"] = "json"
    host: str = Field(default="127.0.0.1", min_length=1, max_length=253)
    port: int = Field(default=5432, ge=1, le=65535)
    database: str = Field(default="airwave", min_length=1, max_length=63)
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=512)
    sslmode: Literal["require", "verify-full", "disable"] = "require"
    create_database: bool = False


class HistoryClearRequest(BaseModel):
    clear_all: bool = False
    start_at: datetime | None = None
    end_at: datetime | None = None


TUNER_NAMES = {
    0: "Unknown tuner",
    1: "E4000",
    2: "FC0012",
    3: "FC0013",
    4: "FC2580",
    5: "R820T",
    6: "R828D",
}
TUNER_GAIN_TABLES_TENTH_DB = {
    1: (-10, 15, 40, 65, 90, 115, 140, 165, 190, 215, 240, 290, 340, 420),
    2: (-99, -40, 71, 179, 192),
    3: (-99, -73, -65, -63, -60, -58, -54, 58, 61, 63, 65, 67, 68, 70, 71, 179, 181, 182, 184, 186, 188, 191, 197),
    5: (0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197, 207, 229, 254, 280, 297, 328, 338, 364, 372, 386, 402, 421, 434, 439, 445, 480, 496),
    6: (0, 9, 14, 27, 37, 77, 87, 125, 144, 157, 166, 197, 207, 229, 254, 280, 297, 328, 338, 364, 372, 386, 402, 421, 434, 439, 445, 480, 496),
}


def gain_values_for_tuner(tuner_type: int, gain_count: int) -> list[float]:
    gains = TUNER_GAIN_TABLES_TENTH_DB.get(tuner_type, ())
    if len(gains) != gain_count:
        return []
    return [gain / 10 for gain in gains]


def probe_remote_tuner(host: str, port: int) -> dict[str, Any]:
    connect_host = host[1:-1] if host.startswith("[") and host.endswith("]") else host
    with socket.create_connection((connect_host, port), timeout=3) as connection:
        connection.settimeout(3)
        header = bytearray()
        while len(header) < 12:
            chunk = connection.recv(12 - len(header))
            if not chunk:
                break
            header.extend(chunk)
    if len(header) != 12 or bytes(header[:4]) != b"RTL0":
        raise ValueError("The RTL-TCP server did not return a valid device header.")
    tuner_type, gain_count = struct.unpack("!II", header[4:12])
    gains = gain_values_for_tuner(tuner_type, gain_count)
    return {
        "source": "remote",
        "tuner_type": tuner_type,
        "tuner_name": TUNER_NAMES.get(tuner_type, "Unknown tuner"),
        "gain_count": gain_count,
        "gains_db": gains,
        "gain_table_source": "standard RTL-SDR table" if gains else None,
        "note": None if gains else "RTL-TCP reports the tuner and gain count, but not its gain values.",
    }


def load_rtlsdr_library() -> ctypes.CDLL:
    library_names = [ctypes.util.find_library("rtlsdr")]
    library_names.extend((
        "/opt/homebrew/opt/rtl-sdr/lib/librtlsdr.0.dylib",
        "/usr/local/opt/rtl-sdr/lib/librtlsdr.0.dylib",
        "librtlsdr.so.0",
        "librtlsdr.dll",
    ))
    library = None
    for library_name in library_names:
        if not library_name:
            continue
        try:
            library = ctypes.CDLL(library_name)
            break
        except OSError:
            continue
    if library is None:
        raise RuntimeError("Could not load librtlsdr. Install the RTL-SDR library and check device permissions.")
    library.rtlsdr_get_device_count.argtypes = []
    library.rtlsdr_get_device_count.restype = ctypes.c_uint32
    library.rtlsdr_get_device_name.argtypes = [ctypes.c_uint32]
    library.rtlsdr_get_device_name.restype = ctypes.c_char_p
    library.rtlsdr_get_device_usb_strings.argtypes = [ctypes.c_uint32, ctypes.c_char_p, ctypes.c_char_p, ctypes.c_char_p]
    library.rtlsdr_get_device_usb_strings.restype = ctypes.c_int
    library.rtlsdr_open.argtypes = [ctypes.POINTER(ctypes.c_void_p), ctypes.c_uint32]
    library.rtlsdr_open.restype = ctypes.c_int
    library.rtlsdr_get_tuner_type.argtypes = [ctypes.c_void_p]
    library.rtlsdr_get_tuner_type.restype = ctypes.c_int
    library.rtlsdr_get_tuner_gains.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int)]
    library.rtlsdr_get_tuner_gains.restype = ctypes.c_int
    library.rtlsdr_close.argtypes = [ctypes.c_void_p]
    library.rtlsdr_close.restype = ctypes.c_int
    return library


# libusb error codes returned by rtlsdr_open when another process holds the device.
LIBUSB_ERROR_ACCESS = -3
LIBUSB_ERROR_BUSY = -6


def list_usb_devices() -> list[dict[str, Any]]:
    library = load_rtlsdr_library()
    devices = []
    for index in range(library.rtlsdr_get_device_count()):
        manufacturer = ctypes.create_string_buffer(256)
        product = ctypes.create_string_buffer(256)
        serial = ctypes.create_string_buffer(256)
        library.rtlsdr_get_device_usb_strings(index, manufacturer, product, serial)
        name = (library.rtlsdr_get_device_name(index) or b"").decode(errors="replace")
        entry: dict[str, Any] = {
            "index": index,
            "name": name or "RTL-SDR",
            "chip": "RTL2832U",
            "manufacturer": manufacturer.value.decode(errors="replace").strip() or None,
            "product": product.value.decode(errors="replace").strip() or None,
            "serial": serial.value.decode(errors="replace").strip() or None,
            "tuner_name": None,
            "available": False,
            "reason": None,
        }
        device = ctypes.c_void_p()
        result = library.rtlsdr_open(ctypes.byref(device), index)
        if result == 0:
            try:
                entry["tuner_name"] = TUNER_NAMES.get(library.rtlsdr_get_tuner_type(device), "Unknown tuner")
                entry["available"] = True
            finally:
                library.rtlsdr_close(device)
        elif result == LIBUSB_ERROR_BUSY or (result == LIBUSB_ERROR_ACCESS and sys.platform == "darwin"):
            entry["reason"] = "Device claimed by another process"
        elif result == LIBUSB_ERROR_ACCESS:
            entry["reason"] = "Permission denied; check USB device permissions"
        else:
            entry["reason"] = f"Could not open device (error {result})"
        devices.append(entry)
    return devices


def probe_usb_tuner(device_index: int) -> dict[str, Any]:
    library = load_rtlsdr_library()
    device = ctypes.c_void_p()
    result = library.rtlsdr_open(ctypes.byref(device), device_index)
    if result != 0:
        raise RuntimeError(f"Could not open RTL-SDR device {device_index} (error {result}).")
    try:
        tuner_type = library.rtlsdr_get_tuner_type(device)
        gain_count = library.rtlsdr_get_tuner_gains(device, None)
        gains = (ctypes.c_int * gain_count)() if gain_count > 0 else None
        if gains is not None:
            gain_count = library.rtlsdr_get_tuner_gains(device, gains)
            gains_db = [gains[index] / 10 for index in range(gain_count)]
        else:
            gains_db = []
        return {
            "source": "usb",
            "device_index": device_index,
            "tuner_type": tuner_type,
            "tuner_name": TUNER_NAMES.get(tuner_type, "Unknown tuner"),
            "gain_count": gain_count,
            "gains_db": gains_db,
            "gain_table_source": "device query",
            "note": None if gains_db else "This tuner does not report discrete gain values.",
        }
    finally:
        library.rtlsdr_close(device)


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
        self.settings_path = self.path.parent / "settings.json"
        self._settings_lock = threading.RLock()
        self._file_lock = threading.Lock()
        self._write_lock = threading.Lock()
        self._write_connection: Any = None
        self._write_connection_key: str | None = None
        self.settings = self._load_settings()

    @staticmethod
    def _default_settings() -> dict[str, Any]:
        return {
            "save_history": True,
            "storage": "json",
            "host": "127.0.0.1",
            "port": 5432,
            "database": "airwave",
            "username": "",
            "sslmode": "require",
        }

    def _load_settings(self) -> dict[str, Any]:
        if not self.settings_path.exists():
            return self._default_settings()
        try:
            loaded = json.loads(self.settings_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"Could not read history settings at {self.settings_path}: {exc}") from exc
        if not isinstance(loaded, dict):
            raise RuntimeError(f"History settings at {self.settings_path} must contain a JSON object.")
        settings = self._default_settings()
        settings.update({key: loaded[key] for key in settings if key in loaded})
        if settings["storage"] not in ("json", "postgres") or not isinstance(settings["save_history"], bool):
            raise RuntimeError(f"History settings at {self.settings_path} contain invalid storage options.")
        return settings

    def _write_settings(self, settings: dict[str, Any]) -> None:
        self.settings_path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary_path = self.settings_path.with_suffix(".tmp")
        descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as settings_file:
                json.dump(settings, settings_file, separators=(",", ":"), ensure_ascii=True)
                settings_file.flush()
                os.fsync(settings_file.fileno())
            os.replace(temporary_path, self.settings_path)
            if os.name != "nt":
                os.chmod(self.settings_path, 0o600)
        except OSError:
            try:
                temporary_path.unlink()
            except OSError:
                pass
            raise

    def public_settings(self) -> dict[str, Any]:
        with self._settings_lock:
            return {
                **self.settings,
                "password_saved": self._password_is_saved() if self.settings["storage"] == "postgres" else False,
                "json_size_bytes": self.path.stat().st_size if self.path.exists() else 0,
                "json_path": str(self.path),
                "settings_path": str(self.settings_path),
            }

    @staticmethod
    def _credential_account(settings: dict[str, Any]) -> str:
        identity = "\0".join(str(settings.get(key) or "") for key in ("host", "port", "database", "username"))
        return hashlib.sha256(identity.encode("utf-8")).hexdigest()

    @staticmethod
    def _keyring():
        try:
            import keyring
        except ImportError as exc:
            raise RuntimeError("The secure credential-store package is unavailable. Reinstall Airwave with its dependencies.") from exc
        backend = keyring.get_keyring()
        secure_prefixes = (
            "keyring.backends.macOS",
            "keyring.backends.Windows",
            "keyring.backends.SecretService",
            "keyring.backends.kwallet",
        )
        if not any(type(backend).__module__.startswith(prefix) for prefix in secure_prefixes):
            raise RuntimeError("No supported secure OS credential store is available. Configure Keychain, Windows Credential Manager, Secret Service, or KWallet.")
        return keyring

    def _get_saved_password(self, settings: dict[str, Any]) -> str | None:
        keyring = self._keyring()
        try:
            return keyring.get_password("Airwave PostgreSQL", self._credential_account(settings))
        except keyring.errors.KeyringError as exc:
            raise RuntimeError(f"Could not read the PostgreSQL password from the OS credential store: {exc}") from exc

    def _password_is_saved(self) -> bool:
        try:
            return self._get_saved_password(self.settings) is not None
        except RuntimeError:
            return False

    def _database_password(self, settings: dict[str, Any]) -> str:
        password = self._get_saved_password(settings)
        if password is None:
            raise RuntimeError("The PostgreSQL password is not available in the OS credential store. Re-enter it in App settings.")
        return password

    @staticmethod
    def _connect_postgres(settings: dict[str, Any], password: str, database: str | None = None):
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError("The PostgreSQL driver is unavailable. Reinstall Airwave with its dependencies.") from exc
        try:
            host = settings["host"]
            if host.startswith("[") and host.endswith("]"):
                host = host[1:-1]
            return psycopg.connect(
                host=host,
                port=settings["port"],
                dbname=database or settings["database"],
                user=settings["username"],
                password=password,
                sslmode=settings["sslmode"],
                connect_timeout=5,
                application_name="Airwave",
            )
        except psycopg.Error as exc:
            raise RuntimeError(f"Could not connect to PostgreSQL: {exc}") from exc

    @classmethod
    def _initialize_postgres(cls, settings: dict[str, Any], password: str, create_database: bool) -> None:
        try:
            import psycopg
            from psycopg import sql
        except ImportError as exc:
            raise RuntimeError("The PostgreSQL driver is unavailable. Reinstall Airwave with its dependencies.") from exc

        try:
            if create_database:
                with cls._connect_postgres(settings, password, "postgres") as connection:
                    connection.autocommit = True
                    exists = connection.execute(
                        "SELECT 1 FROM pg_database WHERE datname = %s",
                        (settings["database"],),
                    ).fetchone()
                    if not exists:
                        connection.execute(
                            sql.SQL("CREATE DATABASE {}").format(sql.Identifier(settings["database"]))
                        )
            with cls._connect_postgres(settings, password) as connection:
                connection.execute(
                    """
                    CREATE TABLE IF NOT EXISTS airwave_packet_history (
                        id BIGINT GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
                        saved_at TIMESTAMPTZ NOT NULL,
                        packet JSONB NOT NULL
                    )
                    """
                )
                connection.execute(
                    "CREATE INDEX IF NOT EXISTS airwave_packet_history_saved_at_idx "
                    "ON airwave_packet_history (saved_at)"
                )
                connection.commit()
        except psycopg.Error as exc:
            raise RuntimeError(f"Could not prepare PostgreSQL history storage: {exc}") from exc

    def save_settings(self, request: HistorySettingsRequest) -> dict[str, Any]:
        with self._settings_lock:
            new_settings = {
                "save_history": request.save_history,
                "storage": request.storage,
                "host": request.host.strip(),
                "port": request.port,
                "database": request.database.strip(),
                "username": request.username.strip(),
                "sslmode": request.sslmode,
            }
            if request.storage == "postgres":
                if not HOST_PATTERN.fullmatch(new_settings["host"]):
                    raise ValueError("Enter a valid PostgreSQL hostname or IP address.")
                if not new_settings["database"] or not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_$-]{0,62}", new_settings["database"]):
                    raise ValueError("Use a PostgreSQL database name with up to 63 letters, numbers, underscores, or hyphens.")
                if not new_settings["username"]:
                    raise ValueError("Enter a PostgreSQL username.")
                if request.sslmode == "disable":
                    parsed_host = new_settings["host"]
                    if parsed_host.startswith("[") and parsed_host.endswith("]"):
                        parsed_host = parsed_host[1:-1]
                    try:
                        local_host = ipaddress.ip_address(parsed_host).is_loopback
                    except ValueError:
                        local_host = parsed_host.casefold() == "localhost"
                    if not local_host:
                        raise ValueError("Unencrypted PostgreSQL connections are allowed only to localhost.")
                password = request.password
                if not password and self._credential_account(new_settings) == self._credential_account(self.settings):
                    password = self._database_password(self.settings)
                if not password:
                    raise ValueError("Enter the PostgreSQL password.")
                keyring = self._keyring()
                self._initialize_postgres(new_settings, password, request.create_database)
                try:
                    keyring.set_password("Airwave PostgreSQL", self._credential_account(new_settings), password)
                except keyring.errors.KeyringError as exc:
                    raise RuntimeError(f"Could not save the PostgreSQL password to the OS credential store: {exc}") from exc
            self._write_settings(new_settings)
            self.settings = new_settings
            return self.public_settings()

    @contextmanager
    def _active_database(self):
        try:
            import psycopg
        except ImportError as exc:
            raise RuntimeError("The PostgreSQL driver is unavailable. Reinstall Airwave with its dependencies.") from exc
        with self._settings_lock:
            settings = dict(self.settings)
        if settings["storage"] != "postgres":
            raise RuntimeError("PostgreSQL storage is not selected.")
        try:
            with self._connect_postgres(settings, self._database_password(settings)) as connection:
                yield connection
        except psycopg.Error as exc:
            raise RuntimeError(f"PostgreSQL history operation failed: {exc}") from exc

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
        if self.settings["storage"] == "postgres":
            with self._active_database() as connection:
                with connection.cursor(name="airwave_history_records") as cursor:
                    cursor.execute("SELECT saved_at, packet FROM airwave_packet_history ORDER BY id")
                    while rows := cursor.fetchmany(500):
                        for saved_at, packet in rows:
                            if isinstance(packet, dict):
                                yield saved_at.isoformat(), packet
            return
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
        with self._settings_lock:
            settings = dict(self.settings)
        if not settings["save_history"]:
            if self._write_connection is not None:
                await asyncio.to_thread(self.close)
            return
        saved_at = datetime.now(timezone.utc).isoformat()
        record = {"saved_at": saved_at, "packet": packet}
        if settings["storage"] == "postgres":
            await asyncio.to_thread(self._append_postgres, saved_at, packet)
        else:
            if self._write_connection is not None:
                await asyncio.to_thread(self.close)
            line = json.dumps(record, separators=(",", ":"), ensure_ascii=False, allow_nan=False) + "\n"
            await asyncio.to_thread(self._append_line, line)

    def _append_postgres(self, saved_at: str, packet: dict[str, Any]) -> None:
        try:
            import psycopg
            from psycopg.types.json import Jsonb
        except ImportError as exc:
            raise RuntimeError("The PostgreSQL driver is unavailable. Reinstall Airwave with its dependencies.") from exc

        with self._write_lock:
            with self._settings_lock:
                settings = dict(self.settings)
            password = self._database_password(settings)
            connection_key = hashlib.sha256(
                json.dumps([settings, password], sort_keys=True).encode("utf-8")
            ).hexdigest()
            if self._write_connection is None or self._write_connection_key != connection_key:
                self._close_write_connection_locked()
                self._write_connection = self._connect_postgres(settings, password)
                self._write_connection_key = connection_key
            try:
                self._write_connection.execute(
                    "INSERT INTO airwave_packet_history (saved_at, packet) VALUES (%s, %s)",
                    (saved_at, Jsonb(packet)),
                )
                self._write_connection.commit()
            except psycopg.Error as exc:
                self._close_write_connection_locked()
                raise RuntimeError(f"Could not save packet history to PostgreSQL: {exc}") from exc

    def sync_json_to_postgres(self) -> dict[str, int]:
        with self._settings_lock:
            if self.settings["storage"] != "postgres":
                raise RuntimeError("Select PostgreSQL as the history destination before syncing JSON history.")

        imported = 0
        valid_records = 0
        invalid_records = 0
        with self._active_database() as connection:
            if not self.path.exists():
                return {"imported": 0, "skipped": 0, "invalid": 0}
            connection.execute("SELECT pg_advisory_xact_lock(%s, %s)", (0x415757, 1))
            with connection.cursor() as cursor, self._file_lock:
                cursor.execute(
                    """
                    CREATE TEMP TABLE airwave_json_history_sync (
                        saved_at TIMESTAMPTZ NOT NULL,
                        packet JSONB NOT NULL
                    ) ON COMMIT DROP
                    """
                )
                with cursor.copy(
                    "COPY airwave_json_history_sync (saved_at, packet) FROM STDIN"
                ) as copy:
                    with self.path.open("r", encoding="utf-8") as history_file:
                        for line in history_file:
                            try:
                                record = json.loads(line)
                                if not isinstance(record, dict) or not isinstance(record.get("packet"), dict):
                                    raise ValueError("Invalid history record.")
                                saved_at = record.get("saved_at")
                                if not isinstance(saved_at, str):
                                    raise ValueError("History record has no saved timestamp.")
                                timestamp = datetime.fromisoformat(saved_at.replace("Z", "+00:00"))
                                if timestamp.tzinfo is None:
                                    timestamp = timestamp.replace(tzinfo=timezone.utc)
                                packet_json = json.dumps(
                                    record["packet"],
                                    separators=(",", ":"),
                                    ensure_ascii=False,
                                    allow_nan=False,
                                )
                            except (json.JSONDecodeError, TypeError, ValueError, OverflowError):
                                invalid_records += 1
                                continue
                            copy.write_row((timestamp.astimezone(timezone.utc), packet_json))
                            valid_records += 1

                cursor.execute(
                    """
                    INSERT INTO airwave_packet_history (saved_at, packet)
                    SELECT source.saved_at, source.packet
                    FROM (
                        SELECT DISTINCT saved_at, packet
                        FROM airwave_json_history_sync
                    ) AS source
                    WHERE NOT EXISTS (
                        SELECT 1
                        FROM airwave_packet_history AS existing
                        WHERE existing.saved_at = source.saved_at
                          AND existing.packet = source.packet
                    )
                    """
                )
                imported = cursor.rowcount

        return {
            "imported": imported,
            "skipped": valid_records - imported,
            "invalid": invalid_records,
        }

    def _close_write_connection_locked(self) -> None:
        connection = self._write_connection
        self._write_connection = None
        self._write_connection_key = None
        if connection is not None:
            connection.close()

    def close(self) -> None:
        with self._write_lock:
            self._close_write_connection_locked()

    def _append_line(self, line: str) -> None:
        with self._file_lock:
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
        storage_path = str(self.path) if self.settings["storage"] == "json" else (
            f"PostgreSQL · {self.settings['host']}:{self.settings['port']}/{self.settings['database']}"
        )
        return {
            "devices": matches,
            "packet_count": packet_count,
            "storage": self.settings["storage"],
            "storage_path": storage_path,
        }

    def clear(self, clear_all: bool, start_at: datetime | None, end_at: datetime | None) -> int:
        if not clear_all:
            if start_at is None or end_at is None:
                raise ValueError("Choose both a start date and an end date, or select clear all.")
            if start_at.tzinfo is None or end_at.tzinfo is None:
                raise ValueError("Date range values must include a timezone.")
            start_at = start_at.astimezone(timezone.utc)
            end_at = end_at.astimezone(timezone.utc)
            if start_at >= end_at:
                raise ValueError("The start date must be on or before the end date.")
        if self.settings["storage"] == "postgres":
            with self._active_database() as connection:
                if clear_all:
                    result = connection.execute("DELETE FROM airwave_packet_history")
                else:
                    result = connection.execute(
                        "DELETE FROM airwave_packet_history WHERE saved_at >= %s AND saved_at < %s",
                        (start_at, end_at),
                    )
                return result.rowcount

        if not self.path.exists():
            return 0
        if clear_all:
            start = end = None
        else:
            assert start_at is not None and end_at is not None
            start, end = start_at, end_at
        removed = 0
        with self._file_lock:
            temporary_path = self.path.with_suffix(".tmp")
            descriptor = os.open(temporary_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as history_file:
                    with self.path.open("r", encoding="utf-8") as source_file:
                        for line in source_file:
                            try:
                                record = json.loads(line)
                                saved_value = record.get("saved_at") if isinstance(record, dict) else None
                                saved_at = datetime.fromisoformat(str(saved_value).replace("Z", "+00:00")) if saved_value else None
                                if saved_at is not None and saved_at.tzinfo is None:
                                    saved_at = saved_at.replace(tzinfo=timezone.utc)
                                if saved_at is not None:
                                    saved_at = saved_at.astimezone(timezone.utc)
                            except (json.JSONDecodeError, TypeError, ValueError):
                                saved_at = None
                            should_remove = clear_all
                            if not clear_all and saved_at is not None and start is not None and end is not None:
                                should_remove = start <= saved_at < end
                            if should_remove:
                                removed += 1
                            else:
                                history_file.write(line)
                    history_file.flush()
                    os.fsync(history_file.fileno())
                os.replace(temporary_path, self.path)
                if os.name != "nt":
                    os.chmod(self.path, 0o600)
            except OSError:
                try:
                    temporary_path.unlink()
                except OSError:
                    pass
                raise
        return removed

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

    def search_packets(
        self,
        device_key: str,
        start_at: datetime,
        end_at: datetime,
        before_at: datetime | None = None,
        before_id: int | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        if start_at.tzinfo is None or end_at.tzinfo is None:
            raise ValueError("Search time range values must include a timezone.")
        start_at = start_at.astimezone(timezone.utc)
        end_at = end_at.astimezone(timezone.utc)
        if start_at >= end_at:
            raise ValueError("The start time must be before the end time.")
        if (before_at is None) != (before_id is None):
            raise ValueError("Both packet cursor values must be provided together.")
        if before_at is not None:
            if before_at.tzinfo is None or before_id is None or before_id < 1:
                raise ValueError("The packet cursor is invalid.")
            before_at = before_at.astimezone(timezone.utc)
        if limit < 1 or limit > 100:
            raise ValueError("Search page size must be between 1 and 100.")

        page: list[dict[str, Any]] = []
        if self.settings["storage"] == "postgres":
            query = (
                "SELECT id, saved_at, packet FROM airwave_packet_history "
                "WHERE saved_at >= %s AND saved_at < %s"
            )
            parameters: list[Any] = [start_at, end_at]
            if before_at is not None:
                query += " AND (saved_at, id) < (%s, %s)"
                parameters.extend((before_at, before_id))
            query += " ORDER BY saved_at DESC, id DESC"
            with self._active_database() as connection:
                with connection.cursor(name="airwave_packet_search") as cursor:
                    cursor.execute(query, parameters)
                    while rows := cursor.fetchmany(500):
                        for row_id, saved_at, packet in rows:
                            if not isinstance(packet, dict) or self.device_key(packet) != device_key:
                                continue
                            page.append({
                                "id": row_id,
                                "saved_at": saved_at.isoformat(),
                                "packet": packet,
                            })
                            if len(page) > limit:
                                break
                        if len(page) > limit:
                            break
        elif self.path.exists():
            newest_matches: list[tuple[datetime, int, str, dict[str, Any]]] = []
            with self.path.open("r", encoding="utf-8") as history_file:
                for row_id, line in enumerate(history_file, start=1):
                    try:
                        record = json.loads(line)
                        packet = record.get("packet") if isinstance(record, dict) else None
                        saved_value = record.get("saved_at") if isinstance(record, dict) else None
                        if not isinstance(packet, dict) or not saved_value or self.device_key(packet) != device_key:
                            continue
                        saved_at = datetime.fromisoformat(str(saved_value).replace("Z", "+00:00"))
                        if saved_at.tzinfo is None:
                            saved_at = saved_at.replace(tzinfo=timezone.utc)
                        saved_at = saved_at.astimezone(timezone.utc)
                    except (json.JSONDecodeError, TypeError, ValueError):
                        continue
                    if not start_at <= saved_at < end_at:
                        continue
                    if before_at is not None and (saved_at, row_id) >= (before_at, before_id):
                        continue
                    item = (saved_at, row_id, saved_at.isoformat(), packet)
                    if len(newest_matches) < limit + 1:
                        heapq.heappush(newest_matches, item)
                    elif item[:2] > newest_matches[0][:2]:
                        heapq.heapreplace(newest_matches, item)
            for saved_at, row_id, saved_at_text, packet in sorted(
                newest_matches, key=lambda match: (match[0], match[1]), reverse=True
            ):
                page.append({"id": row_id, "saved_at": saved_at_text, "packet": packet})
        else:
            return {"packets": [], "has_more": False, "next_cursor": None}

        has_more = len(page) > limit
        page = page[:limit]
        next_cursor = (
            {"saved_at": page[-1]["saved_at"], "id": page[-1]["id"]}
            if has_more and page else None
        )
        return {"packets": page, "has_more": has_more, "next_cursor": next_cursor}


class CaptureManager:
    # (offset_tune, digital_agc) tried at each gain, most likely first: zero-IF tuners
    # such as the FC0012 need both on to clear the centre spike and level the signal.
    SCAN_FRONTEND_COMBOS = ((True, True), (True, False), (False, True), (False, False))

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
        self.tuning_mode = "manual"
        self.gain_db: float | None = None
        self.ppm: int | None = None
        self.offset_tune = False
        self.digital_agc = False
        self.scan_dwell_seconds = 3
        self.tuner_capabilities: dict[str, Any] | None = None
        self.tuner_capability_key: tuple[Any, ...] | None = None
        self.tuner_scan_state = "idle"
        self.tuner_scan_progress = 0
        self.tuner_scan_total = 0
        self.tuner_scan_message: str | None = None
        self.offset_tune_before_scan = False
        self.digital_agc_before_scan = False
        self.scan_task: asyncio.Task[None] | None = None
        self.scan_packet_event: asyncio.Event | None = None
        self.scan_cancel_event: asyncio.Event | None = None
        self.packet_count = 0
        self.last_error: str | None = None
        self.history_error: str | None = None
        self.stderr_lines: deque[str] = deque(maxlen=12)
        self.packet_history = PacketHistoryStore()

    def status(self) -> dict[str, Any]:
        return {
            "type": "status",
            "version": APP_VERSION,
            "state": self.state,
            "source": self.source,
            "host": self.host,
            "port": self.port,
            "device_index": self.device_index,
            "bias_tee": self.bias_tee,
            "mode": self.mode,
            "meter_profile": self.meter_profile,
            "tuning_mode": self.tuning_mode,
            "gain_db": self.gain_db,
            "ppm": self.ppm,
            "offset_tune": self.offset_tune,
            "digital_agc": self.digital_agc,
            "tuner_capabilities": self.tuner_capabilities,
            "tuner_scan_state": self.tuner_scan_state,
            "tuner_scan_progress": self.tuner_scan_progress,
            "tuner_scan_total": self.tuner_scan_total,
            "tuner_scan_message": self.tuner_scan_message,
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

    @staticmethod
    def _capability_key(
        source: str,
        host: str | None,
        port: int | None,
        device_index: int,
    ) -> tuple[Any, ...]:
        return source, host, port, device_index

    async def probe_capabilities(
        self,
        source: Literal["remote", "usb"],
        host: str | None,
        port: int | None,
        device_index: int,
    ) -> dict[str, Any]:
        if self.process and self.process.returncode is None:
            key = self._capability_key(source, host, port, device_index)
            if self.tuner_capability_key == key and self.tuner_capabilities:
                return self.tuner_capabilities
            raise HTTPException(status_code=409, detail="Disconnect before probing a different tuner.")

        if source == "remote":
            host = (host or "").strip()
            if not port:
                raise HTTPException(status_code=422, detail="Enter a valid RTL-TCP port before probing.")
            if not HOST_PATTERN.fullmatch(host):
                raise HTTPException(status_code=422, detail="Enter a valid hostname or IP address before probing.")
            if host.startswith("["):
                try:
                    ipaddress.IPv6Address(host[1:-1].split("%", 1)[0])
                except ipaddress.AddressValueError as exc:
                    raise HTTPException(status_code=422, detail="Enter a valid IPv6 address.") from exc
            probe = lambda: probe_remote_tuner(host, port)
        else:
            host = None
            port = None
            probe = lambda: probe_usb_tuner(device_index)

        try:
            capabilities = await asyncio.to_thread(probe)
        except (OSError, ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=502, detail=f"Could not read tuner capabilities: {exc}") from exc
        self.tuner_capabilities = capabilities
        self.tuner_capability_key = self._capability_key(source, host, port, device_index)
        self.publish(self.status())
        return capabilities

    async def start(
        self,
        source: Literal["remote", "usb"],
        host: str | None,
        port: int | None,
        device_index: int,
        bias_tee: bool = False,
        mode: CaptureMode = "433",
        meter_profile: Literal["ert", "wmbus"] = "ert",
        tuning_mode: Literal["auto", "manual"] = "auto",
        gain_db: float | None = None,
        ppm: int | None = None,
        offset_tune: bool = False,
        scan_dwell_seconds: int = 3,
        digital_agc: bool = False,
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
        capability_key = self._capability_key(source, host, port, device_index)
        if self.tuner_capability_key != capability_key:
            try:
                await self.probe_capabilities(source, host, port, device_index)
            except HTTPException:
                if tuning_mode == "auto":
                    raise
        if tuning_mode == "auto" and not (self.tuner_capabilities or {}).get("gains_db"):
            raise HTTPException(status_code=422, detail="Auto Lock requires reported tuner gain values. Use Manual mode instead.")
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
        self.tuning_mode = tuning_mode
        self.gain_db = gain_db
        self.ppm = ppm
        self.offset_tune = offset_tune
        self.digital_agc = digital_agc
        self.scan_dwell_seconds = scan_dwell_seconds
        self.tuner_scan_state = "idle"
        self.tuner_scan_progress = 0
        self.tuner_scan_message = None
        if tuning_mode == "auto":
            self.gain_db = self.tuner_capabilities["gains_db"][0]
        self.scan_task = None
        status = await self._launch()
        if tuning_mode == "auto":
            self.start_tuner_scan(
                scan_dwell_seconds,
                fallback_gain_db=None,
                fallback_mode="auto",
                fallback_offset_tune=offset_tune,
                fallback_digital_agc=digital_agc,
            )
            status = self.status()
        return status

    async def _launch(self, preserve_bias_tee: bool = False) -> dict[str, Any]:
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
        device_options = ["-d", device]
        settings = [f"offset_tune={int(self.offset_tune)}", f"digital_agc={int(self.digital_agc)}"]
        if not preserve_bias_tee:
            settings.insert(0, f"biastee={int(self.bias_tee)}")
        device_options.extend(["-t", ",".join(settings)])
        tuning_options = ["-g", "auto" if self.gain_db is None else f"{self.gain_db:g}"]
        if self.ppm is not None:
            tuning_options.extend(["-p", str(self.ppm)])
        try:
            self.process = await asyncio.create_subprocess_exec(
                executable,
                *device_options,
                *tuning_options,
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

    def start_tuner_scan(
        self,
        scan_dwell_seconds: int,
        fallback_gain_db: float | None,
        fallback_mode: Literal["auto", "manual"],
        fallback_offset_tune: bool,
        fallback_digital_agc: bool = False,
    ) -> dict[str, Any]:
        if self.state != "running" or not self.process:
            raise HTTPException(status_code=409, detail="Connect a receiver before scanning tuner settings.")
        if self.scan_task and not self.scan_task.done():
            raise HTTPException(status_code=409, detail="A tuner scan is already running.")
        if not (self.tuner_capabilities or {}).get("gains_db"):
            raise HTTPException(status_code=422, detail="This tuner has no verified discrete gain values to scan.")
        pair_count = len(self.tuner_capabilities["gains_db"]) * len(self.SCAN_FRONTEND_COMBOS)
        if pair_count > 300:
            raise HTTPException(
                status_code=422,
                detail=f"This search has {pair_count} gain/offset/AGC combinations, exceeding the 300-pair limit.",
            )
        self.scan_dwell_seconds = scan_dwell_seconds
        self.tuner_mode_before_scan = fallback_mode
        self.gain_before_scan = fallback_gain_db
        self.offset_tune_before_scan = fallback_offset_tune
        self.digital_agc_before_scan = fallback_digital_agc
        self.scan_packet_event = asyncio.Event()
        self.scan_cancel_event = asyncio.Event()
        self.tuner_scan_state = "scanning"
        self.tuner_scan_progress = 0
        self.tuner_scan_total = pair_count
        self.tuner_scan_message = "Trying each gain with offset tuning and RTL AGC on and off; lock occurs after a decoded packet."
        self.tuning_mode = "auto"
        self.scan_task = asyncio.create_task(self._run_tuner_scan())
        self.publish(self.status())
        return self.status()

    async def _restart_for_tuning(self) -> None:
        process = self.process
        self.process = None
        await self._terminate(process)
        self.stderr_lines.clear()
        self.last_error = None
        await self._launch(preserve_bias_tee=True)

    async def _wait_for_scan_packet(self) -> bool | None:
        assert self.scan_packet_event is not None
        assert self.scan_cancel_event is not None
        packet_wait = asyncio.create_task(self.scan_packet_event.wait())
        cancel_wait = asyncio.create_task(self.scan_cancel_event.wait())
        done, pending = await asyncio.wait(
            {packet_wait, cancel_wait},
            timeout=self.scan_dwell_seconds,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if cancel_wait in done and cancel_wait.result():
            return None
        return packet_wait in done and packet_wait.result()

    async def _run_tuner_scan(self) -> None:
        original_gain = self.gain_before_scan
        original_mode = self.tuner_mode_before_scan
        original_offset_tune = self.offset_tune_before_scan
        original_digital_agc = self.digital_agc_before_scan
        gains = sorted((self.tuner_capabilities or {}).get("gains_db", []), reverse=True)
        candidates = [
            (gain, offset_tune, digital_agc)
            for gain in gains
            for offset_tune, digital_agc in self.SCAN_FRONTEND_COMBOS
        ]
        try:
            for index, (gain, offset_tune, digital_agc) in enumerate(candidates, start=1):
                if self.scan_cancel_event and self.scan_cancel_event.is_set():
                    self.tuner_scan_state = "cancelled"
                    self.tuner_scan_message = "Tuner scan stopped."
                    return
                self.gain_db = gain
                self.offset_tune = offset_tune
                self.digital_agc = digital_agc
                self.tuner_scan_progress = index
                if self.scan_packet_event:
                    self.scan_packet_event.clear()
                self.publish(self.status())
                await self._restart_for_tuning()
                packet_found = await self._wait_for_scan_packet()
                if packet_found is None:
                    self.tuner_scan_state = "cancelled"
                    self.tuner_scan_message = "Tuner scan stopped."
                    return
                if packet_found:
                    self.tuner_scan_state = "locked"
                    offset_label = "on" if offset_tune else "off"
                    agc_label = "on" if digital_agc else "off"
                    ppm_note = f"; manual PPM {self.ppm:+d}" if self.ppm is not None else "; no PPM correction"
                    self.tuner_scan_message = f"Decoded packet at {gain:g} dB with offset tuning {offset_label}, RTL AGC {agc_label}{ppm_note}."
                    self.publish(self.status())
                    return

            self.gain_db = original_gain
            self.offset_tune = original_offset_tune
            self.digital_agc = original_digital_agc
            self.tuning_mode = original_mode
            await self._restart_for_tuning()
            self.tuner_scan_state = "not_found"
            self.tuner_scan_message = "No decoded packet found; previous tuning settings restored."
        except Exception as exc:
            self.tuner_scan_state = "error"
            self.tuner_scan_message = f"Tuner scan failed: {exc}"
        finally:
            self.scan_task = None
            self.publish(self.status())

    async def _cancel_tuner_scan(self) -> None:
        task = self.scan_task
        if task and not task.done():
            if self.scan_cancel_event:
                self.scan_cancel_event.set()
            await task
        self.scan_task = None

    async def apply_manual_tuning(
        self, gain_db: float | None, ppm: int | None, offset_tune: bool, digital_agc: bool = False
    ) -> dict[str, Any]:
        if self.state != "running" or not self.process:
            raise HTTPException(status_code=409, detail="Connect a receiver before applying manual tuner settings.")
        await self._cancel_tuner_scan()
        self.tuning_mode = "manual"
        self.gain_db = gain_db
        self.ppm = ppm
        self.offset_tune = offset_tune
        self.digital_agc = digital_agc
        self.tuner_scan_state = "idle"
        self.tuner_scan_message = None
        await self._restart_for_tuning()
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
        await self._cancel_tuner_scan()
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
                if self.tuner_scan_state == "scanning" and self.scan_packet_event:
                    self.scan_packet_event.set()
                try:
                    await self.packet_history.append(packet)
                    self.history_error = None
                except (OSError, TypeError, ValueError, RuntimeError) as exc:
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


def scan_local_postgres_ports() -> list[dict[str, Any]]:
    instances = []
    for port in range(5432, 5440):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2) as connection:
                connection.settimeout(0.2)
                connection.sendall(struct.pack("!II", 8, POSTGRES_SSL_REQUEST_CODE))
                if connection.recv(1) in (b"S", b"N"):
                    instances.append({"host": "127.0.0.1", "port": port})
        except OSError:
            continue
    return instances


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    try:
        if manager.process is not None:
            await manager.stop()
    finally:
        manager.packet_history.close()


app = FastAPI(title="Airwave RF Monitor", version=APP_VERSION, lifespan=lifespan)


def require_local_request(request: Request) -> None:
    client_host = request.client.host if request.client else ""
    try:
        is_local = ipaddress.ip_address(client_host).is_loopback
    except ValueError:
        is_local = client_host.casefold() == "localhost"
    if not is_local:
        raise HTTPException(status_code=403, detail="This settings action is available only from a local browser connection.")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(BASE_DIR / "index.html")


@app.get("/api/status")
async def status() -> dict[str, Any]:
    return manager.status()


@app.get("/api/settings")
async def history_settings(request: Request) -> dict[str, Any]:
    require_local_request(request)
    try:
        return await asyncio.to_thread(manager.packet_history.public_settings)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not read app settings: {exc}") from exc


@app.post("/api/settings")
async def save_history_settings(payload: HistorySettingsRequest, request: Request) -> dict[str, Any]:
    require_local_request(request)
    try:
        return await asyncio.to_thread(manager.packet_history.save_settings, payload)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/history/sync-json")
async def sync_json_history(request: Request) -> dict[str, int]:
    require_local_request(request)
    try:
        return await asyncio.to_thread(manager.packet_history.sync_json_to_postgres)
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not sync JSON packet history: {exc}") from exc


@app.get("/api/history/database/scan")
async def scan_history_databases(request: Request) -> dict[str, Any]:
    require_local_request(request)
    return {"instances": await asyncio.to_thread(scan_local_postgres_ports)}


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
        payload.tuning_mode,
        payload.gain_db,
        payload.ppm,
        payload.offset_tune,
        payload.scan_dwell_seconds,
        payload.digital_agc,
    )


@app.get("/api/usb/devices")
async def usb_devices() -> dict[str, Any]:
    try:
        devices = await asyncio.to_thread(list_usb_devices)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    capturing = manager.source == "usb" and manager.process is not None and manager.process.returncode is None
    for device in devices:
        if capturing and device["index"] == manager.device_index:
            device["reason"] = "In use by this app"
    return {"devices": devices}


@app.post("/api/tuner/capabilities")
async def tuner_capabilities(payload: TunerProbeRequest) -> dict[str, Any]:
    return await manager.probe_capabilities(
        payload.source,
        payload.host,
        payload.port,
        payload.device_index,
    )


@app.post("/api/tuner/manual")
async def manual_tuning(payload: ManualTuningRequest) -> dict[str, Any]:
    return await manager.apply_manual_tuning(
        payload.gain_db, payload.ppm, payload.offset_tune, payload.digital_agc
    )


@app.post("/api/tuner/scan")
async def tuner_scan(payload: AutoTuningRequest) -> dict[str, Any]:
    return manager.start_tuner_scan(
        payload.scan_dwell_seconds,
        fallback_gain_db=manager.gain_db,
        fallback_mode=manager.tuning_mode,
        fallback_offset_tune=manager.offset_tune,
        fallback_digital_agc=manager.digital_agc,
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
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not read packet history: {exc}") from exc


@app.get("/api/history/fields")
async def history_fields(device_key: str = Query(min_length=1, max_length=512)) -> dict[str, Any]:
    try:
        return {"fields": await asyncio.to_thread(manager.packet_history.fields, device_key)}
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not read packet history: {exc}") from exc


@app.get("/api/history/series")
async def history_series(
    device_key: str = Query(min_length=1, max_length=512),
    field: str = Query(min_length=1, max_length=100),
    time_range: str = Query(default="24h", alias="range", max_length=10),
) -> dict[str, Any]:
    try:
        points = await asyncio.to_thread(manager.packet_history.series, device_key, field, time_range)
    except (OSError, RuntimeError) as exc:
        raise HTTPException(status_code=500, detail=f"Could not read packet history: {exc}") from exc
    settings = manager.packet_history.settings
    storage_path = str(manager.packet_history.path) if settings["storage"] == "json" else (
        f"PostgreSQL · {settings['host']}:{settings['port']}/{settings['database']}"
    )
    return {"points": points, "storage_path": storage_path}


@app.get("/api/history/packets")
async def history_packets(
    device_key: str = Query(min_length=1, max_length=512),
    start_at: datetime = Query(...),
    end_at: datetime = Query(...),
    before_at: datetime | None = Query(default=None),
    before_id: int | None = Query(default=None, ge=1),
    limit: int = Query(default=100, ge=1, le=100),
) -> dict[str, Any]:
    try:
        return await asyncio.to_thread(
            manager.packet_history.search_packets,
            device_key,
            start_at,
            end_at,
            before_at,
            before_id,
            limit,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not search packet history: {exc}") from exc


@app.post("/api/history/clear")
async def clear_history(payload: HistoryClearRequest, request: Request) -> dict[str, Any]:
    require_local_request(request)
    try:
        removed = await asyncio.to_thread(
            manager.packet_history.clear,
            payload.clear_all,
            payload.start_at,
            payload.end_at,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Could not clear packet history: {exc}") from exc
    return {"deleted": removed, "settings": manager.packet_history.public_settings()}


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