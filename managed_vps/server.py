"""Authenticated Windows managed-VPS connector for LM AUTO TRADER.

Run behind an HTTPS reverse proxy (Caddy recommended). Only Vercel's
authenticated backend should know LM_MT5_VPS_SECRET. The connector stores
broker passwords encrypted with LM_MT5_VPS_ENCRYPTION_KEY.
"""
from __future__ import annotations

import base64
import hmac
import json
import multiprocessing as mp
import os
import re
import shutil
import subprocess
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from cryptography.fernet import Fernet, InvalidToken

from managed_vps.worker import account_worker


MAX_BODY_BYTES = 64 * 1024
from managed_vps.settings import RISK_DEFAULTS, validate_risk_settings


def _safe_user_id(value: Any) -> str:
    text = str(value or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", text):
        raise ValueError("Authenticated user identifier is invalid.")
    return text.lower()


def _json_response(handler, status: int, payload: dict):
    body = json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    handler.send_response(status)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("Cache-Control", "no-store")
    handler.send_header("X-Content-Type-Options", "nosniff")
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    try:
        handler.wfile.write(body)
    except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError, OSError):
        # The app or upstream proxy may close a slow connect request. The
        # worker-startup diagnostic remains in the VPS console; do not emit a
        # second traceback for the already-aborted HTTP response.
        return


class AccountStore:
    def __init__(self, root: Path, key: str):
        if not key:
            raise RuntimeError("LM_MT5_VPS_ENCRYPTION_KEY must be set.")
        self.root = root
        self.root.mkdir(parents=True, exist_ok=True)
        try:
            self.fernet = Fernet(key.encode("ascii"))
        except Exception as exc:
            raise RuntimeError("LM_MT5_VPS_ENCRYPTION_KEY must be a valid Fernet key.") from exc
        self.lock = threading.RLock()

    def _path(self, user_id: str) -> Path:
        return self.root / (user_id + ".json")

    def save(self, user_id: str, account: dict, password: str, risk: dict):
        user_id = _safe_user_id(user_id)
        encrypted_password = self.fernet.encrypt(password.encode("utf-8")).decode("ascii")
        record = {
            "user_id": user_id,
            "account": {key: value for key, value in account.items() if key != "password"},
            "encrypted_password": encrypted_password,
            "risk_config": validate_risk_settings(risk),
            "updated_at": int(time.time()),
        }
        path = self._path(user_id)
        temp = path.with_suffix(".tmp")
        with self.lock:
            temp.write_text(json.dumps(record, separators=(",", ":")), encoding="utf-8")
            os.replace(temp, path)

    def load(self, user_id: str) -> dict | None:
        user_id = _safe_user_id(user_id)
        path = self._path(user_id)
        if not path.exists():
            return None
        with self.lock:
            record = json.loads(path.read_text(encoding="utf-8"))
        try:
            password = self.fernet.decrypt(record["encrypted_password"].encode("ascii")).decode("utf-8")
        except (InvalidToken, KeyError, UnicodeDecodeError) as exc:
            raise RuntimeError("Stored MT5 credentials cannot be decrypted. Reconnect the account.") from exc
        record["password"] = password
        return record

    def list_user_ids(self):
        with self.lock:
            return [path.stem for path in self.root.glob("*.json") if re.fullmatch(r"[0-9a-f-]{36}", path.stem)]

    def delete(self, user_id: str):
        path = self._path(_safe_user_id(user_id))
        with self.lock:
            try:
                path.unlink()
            except FileNotFoundError:
                pass


class WorkerHandle:
    def __init__(self, process, connection):
        self.process = process
        self.connection = connection
        self.lock = threading.RLock()

    def request(self, action: str, payload: dict | None = None, timeout: float = 12.0) -> dict:
        request_id = uuid.uuid4().hex
        with self.lock:
            if not self.process.is_alive():
                raise RuntimeError("The managed MT5 worker is not running. Reconnect the account.")
            self.connection.send({"id": request_id, "action": action, "payload": payload or {}})
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                if self.connection.poll(0.25):
                    try:
                        result = self.connection.recv()
                    except EOFError as exc:
                        raise RuntimeError("The managed MT5 worker disconnected unexpectedly.") from exc
                    if result.get("id") != request_id:
                        continue
                    if not result.get("ok"):
                        raise RuntimeError(str(result.get("error") or "Managed MT5 command failed."))
                    return result.get("data") or {}
            raise TimeoutError("The managed MT5 worker did not respond in time.")

    def stop(self):
        with self.lock:
            try:
                if self.process.is_alive():
                    request_id = uuid.uuid4().hex
                    try:
                        self.connection.send({"id": request_id, "action": "shutdown", "payload": {}})
                        deadline = time.monotonic() + 5.0
                        while time.monotonic() < deadline and self.process.is_alive():
                            if self.connection.poll(0.2):
                                response = self.connection.recv()
                                if response.get("id") == request_id:
                                    break
                    except (BrokenPipeError, EOFError, OSError):
                        pass
                    self.process.join(timeout=8)
                    if self.process.is_alive():
                        self.process.terminate()
                        self.process.join(timeout=5)
            finally:
                try:
                    self.connection.close()
                except Exception:
                    pass


class ManagedVps:
    def __init__(self):
        self.secret = os.environ.get("LM_MT5_VPS_SECRET", "")
        if len(self.secret) < 32:
            raise RuntimeError("LM_MT5_VPS_SECRET must contain at least 32 characters.")
        self.live_authorized = os.environ.get("LM_MT5_LIVE_TRADING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
        self.root = Path(os.environ.get("LM_MT5_VPS_DATA_DIR", r"C:\LM_AUTO_TRADER"))
        self.store = AccountStore(
            self.root / "accounts",
            os.environ.get("LM_MT5_VPS_ENCRYPTION_KEY", ""),
        )
        self.base_terminal = Path(os.environ.get("MT5_TERMINAL_PATH", ""))
        if not self.base_terminal.is_file() or self.base_terminal.name.casefold() != "terminal64.exe":
            raise RuntimeError("MT5_TERMINAL_PATH must point to the installed terminal64.exe.")
        self.workers: dict[str, WorkerHandle] = {}
        self.records: dict[str, dict] = {}
        self.lock = threading.RLock()
        self.context = mp.get_context("spawn")
        self._restore_accounts()

    def _stop_isolated_terminal(self, terminal_path: Path):
        """Stop only a connector-owned isolated terminal; never the broker installation."""
        if os.name != "nt":
            return
        expected_path = terminal_path.resolve()
        managed_root = (self.root / "terminals").resolve()
        try:
            expected_key = os.path.normcase(str(expected_path))
            managed_key = os.path.normcase(str(managed_root))
            if os.path.commonpath([expected_key, managed_key]) != managed_key:
                print(
                    "LM MT5 CLEANUP: leaving the broker's installed terminal running",
                    flush=True,
                )
                return
        except (OSError, ValueError):
            print("LM MT5 CLEANUP: refusing to stop a terminal outside the managed folder", flush=True)
            return
        expected = str(expected_path).replace("'", "''")
        script = """
$expected = [System.IO.Path]::GetFullPath('__EXPECTED__')
Get-CimInstance Win32_Process -Filter "Name='terminal64.exe'" |
    Where-Object {
        $_.ExecutablePath -and
        [System.String]::Equals(
            [System.IO.Path]::GetFullPath($_.ExecutablePath),
            $expected,
            [System.StringComparison]::OrdinalIgnoreCase
        )
    } |
    ForEach-Object {
        Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue
    }
""".replace("__EXPECTED__", expected)
        encoded = base64.b64encode(script.encode("utf-16le")).decode("ascii")
        try:
            subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
                check=False,
            )
        except Exception as exc:
            print("LM MT5 isolated-terminal cleanup warning: {}".format(str(exc)[:180]), flush=True)

    @staticmethod
    def _path_key(value: str) -> str:
        return os.path.normcase(os.path.normpath(str(value).strip())).rstrip("\\/")

    def _seed_terminal_config(self, destination: Path):
        """Copy broker server definitions and terminal permissions into portable data."""
        expected_origin = self._path_key(str(self.base_terminal.parent))
        appdata = os.environ.get("APPDATA", "")
        source_configs = []
        if appdata:
            data_root = Path(appdata) / "MetaQuotes" / "Terminal"
            if data_root.is_dir():
                for origin_file in data_root.glob("*/origin.txt"):
                    try:
                        origin = origin_file.read_text(encoding="utf-8-sig", errors="ignore").strip()
                        if self._path_key(origin) == expected_origin:
                            config_dir = origin_file.parent / "Config"
                            servers_file = config_dir / "servers.dat"
                            if servers_file.is_file() and servers_file.stat().st_size > 0:
                                source_configs.append(config_dir)
                    except OSError:
                        continue

        if source_configs:
            source_config = max(
                source_configs,
                key=lambda item: (item / "servers.dat").stat().st_mtime,
            )
        else:
            install_config = self.base_terminal.parent / "Config"
            if (install_config / "servers.dat").is_file():
                source_config = install_config
            else:
                raise RuntimeError(
                    "The isolated MT5 terminal has no broker server list. "
                    "The normal MT5 installation must first discover and connect to your broker server."
                )

        destination_config = destination / "Config"
        destination_config.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source_config / "servers.dat", destination_config / "servers.dat")
        # Carry over the working terminal's external-Python permission and other
        # platform options, without copying saved account credentials.
        common_ini = source_config / "common.ini"
        if common_ini.is_file():
            shutil.copy2(common_ini, destination_config / "common.ini")
        print("LM MT5 TERMINAL CONFIG: broker server list and terminal options seeded", flush=True)

    def _prepare_terminal(self, user_id: str) -> Path:
        # Reuse the broker terminal that has already been opened and authenticated
        # in this Windows desktop session. Fresh portable copies can launch but
        # fail the MT5 Python IPC handshake until a broker account is initialized
        # interactively. Reusing the established installation avoids that failure.
        print(
            "LM MT5 TERMINAL: reusing authenticated broker installation at {}".format(self.base_terminal),
            flush=True,
        )
        return self.base_terminal

    def _start_worker(self, user_id: str, record: dict) -> WorkerHandle:
        terminal_path = self._prepare_terminal(user_id)
        parent, child = self.context.Pipe(duplex=True)
        account = dict(record["account"])
        password = record["password"]
        risk = validate_risk_settings(record.get("risk_config") or {})
        process = self.context.Process(
            target=account_worker,
            args=(child, account, password, str(terminal_path), self.live_authorized, risk),
            name="LM-MT5-" + user_id[:8],
            daemon=False,
        )
        process.start()
        child.close()
        if not parent.poll(45):
            process.terminate()
            process.join(timeout=5)
            self._stop_isolated_terminal(terminal_path)
            parent.close()
            raise TimeoutError(
                "MT5 initialization timed out. The isolated terminal was cleaned up; "
                "the normal MT5 installation was left running."
            )
        try:
            ready = parent.recv()
        except EOFError as exc:
            process.join(timeout=2)
            self._stop_isolated_terminal(terminal_path)
            parent.close()
            raise RuntimeError("The MT5 worker exited during account initialization.") from exc
        if ready.get("kind") != "ready" or not ready.get("ok"):
            process.join(timeout=2)
            self._stop_isolated_terminal(terminal_path)
            parent.close()
            raise RuntimeError(str(ready.get("error") or "The broker account could not be initialized."))
        handle = WorkerHandle(process, parent)
        self.workers[user_id] = handle
        self.records[user_id] = record
        return handle

    def _restore_accounts(self):
        for user_id in self.store.list_user_ids():
            try:
                record = self.store.load(user_id)
                if record:
                    # Migrate an untouched pre-starter-account default only.
                    # Older default values were 0.25% per trade / 2% daily;
                    # the agreed $5-account model is 5% / 5% (about $0.25
                    # planned risk per trade on $5 equity, with the worker's
                    # 15% execution-cost buffer applied).
                    risk = dict(record.get("risk_config") or {})
                    old_risk = float(risk.get("risk_per_trade", -1))
                    old_daily = float(risk.get("max_daily_loss_percent", -1))
                    if abs(old_risk - 0.25) < 1e-9 and abs(old_daily - 2.0) < 1e-9:
                        risk["risk_per_trade"] = 5.0
                        risk["max_daily_loss_percent"] = 5.0
                        risk = validate_risk_settings(risk)
                        record["risk_config"] = risk
                        self.store.save(
                            user_id, record["account"], record["password"], risk
                        )
                        print(
                            "LM VPS RISK MIGRATION: starter-account settings set to 5% per trade / 5% daily",
                            flush=True,
                        )
                    self._start_worker(user_id, record)
            except Exception as exc:
                print("LM VPS restore failed for {}: {}".format(user_id[:8], str(exc)[:220]), flush=True)

    def _worker(self, user_id: str) -> WorkerHandle:
        user_id = _safe_user_id(user_id)
        # Prevent simultaneous dashboard/start requests from spawning two
        # MT5 terminals for the same LM Analyzer user.
        with self.lock:
            worker = self.workers.get(user_id)
            if worker is None or not worker.process.is_alive():
                if worker is not None:
                    worker.stop()
                    self.workers.pop(user_id, None)
                record = self.store.load(user_id)
                if not record:
                    raise RuntimeError("No MT5 account is connected to this LM Analyzer user.")
                worker = self._start_worker(user_id, record)
            return worker

    def _connect(self, user_id: str, payload: dict) -> dict:
        broker = str(payload.get("broker_name", "")).strip()[:100]
        server = str(payload.get("broker_server", "")).strip()[:160]
        password = payload.get("password")
        # Account type is authoritative only after MT5 authenticates and
        # returns account_info(). Never infer demo/real from a UI default.
        mode = "auto"
        try:
            login_float = float(payload.get("account_login"))
            if not login_float.is_integer():
                raise ValueError
            login = int(login_float)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("Enter a valid MT5 account login number.")
        if not broker or not server or login <= 0:
            raise ValueError("Broker, exact MT5 server and account login are required.")
        if not isinstance(password, str) or not password or len(password) > 256:
            raise ValueError("Enter a valid MT5 trading password.")
        account = {
            "broker_name": broker,
            "broker_server": server,
            "account_login": login,
            "account_mode": mode,
        }
        risk = self.records.get(user_id, {}).get("risk_config") or dict(RISK_DEFAULTS)
        record = {"user_id": user_id, "account": account, "password": password, "risk_config": risk}
        # Start and verify the terminal before saving the encrypted password.
        with self.lock:
            old = self.workers.get(user_id)
            if old and old.process.is_alive():
                try:
                    prior = old.request("dashboard")
                    if prior.get("open_positions"):
                        raise ValueError("Close the existing LM Gold positions before connecting a different MT5 account.")
                except ValueError:
                    raise
                except Exception:
                    pass
                old.stop()
                self.workers.pop(user_id, None)
            handle = self._start_worker(user_id, record)
        dashboard = handle.request("dashboard", timeout=12)
        live_account = dashboard.get("account") if isinstance(dashboard.get("account"), dict) else {}
        detected_mode = str(live_account.get("account_mode") or "").strip().lower()
        if detected_mode not in ("demo", "real"):
            handle.stop()
            self.workers.pop(user_id, None)
            self.records.pop(user_id, None)
            raise RuntimeError("MT5 connected but did not return a verifiable demo/real account type.")
        if detected_mode == "real" and payload.get("confirm_real_account") is not True:
            handle.stop()
            self.workers.pop(user_id, None)
            self.records.pop(user_id, None)
            raise ValueError("MT5 detected a REAL account. Confirm that this is your own real MT5 account, then connect again.")
        account["account_mode"] = detected_mode
        record["account"] = account
        self.records[user_id] = record
        self.store.save(user_id, account, password, risk)
        return {
            "connected": True,
            "configured": True,
            "account_mode": detected_mode,
            "account": dashboard.get("account"),
            "device": dashboard.get("device"),
            "message": "MT5 real account connected to the isolated managed VPS terminal." if detected_mode == "real"
                       else "MT5 demo account connected to the isolated managed VPS terminal.",
        }

    def action(self, user_id: str, action: str, payload: dict) -> dict:
        user_id = _safe_user_id(user_id)
        if action == "dashboard":
            worker = self.workers.get(user_id)
            if worker is None or not worker.process.is_alive():
                record = self.store.load(user_id)
                if not record:
                    return {
                        "configured": True, "vps_configured": True, "vps_online": True,
                        "connected": False, "vps_status": "ONLINE",
                        "session": {"status": "stopped"}, "account": None,
                        "risk_config": None,
                        "message": "Managed VPS connector is online. Connect your MT5 broker account.",
                    }
                worker = self._worker(user_id)
            data = worker.request("dashboard")
            if data.get("disconnect_pending") and not data.get("connected"):
                worker.stop()
                self.workers.pop(user_id, None)
                self.records.pop(user_id, None)
                self.store.delete(user_id)
            data["message"] = data.get("message") or "Managed MT5 terminal is online."
            return data

        if action == "broker_servers":
            broker = str(payload.get("broker_name", "")).strip()[:100]
            if not broker:
                raise ValueError("Choose a broker first.")
            return {"broker_name": broker, "servers": [],
                    "message": "Use the exact MT5 server displayed in your broker account portal or MT5 login screen."}

        if action == "connect":
            return self._connect(user_id, payload)

        worker = self._worker(user_id)
        if action == "configure":
            risk = validate_risk_settings(payload)
            data = worker.request("configure", risk)
            record = self.store.load(user_id)
            if record:
                self.store.save(user_id, record["account"], record["password"], data["risk_config"])
            return data
        if action == "session_start":
            live_authorized = os.environ.get("LM_MT5_LIVE_TRADING_ENABLED", "false").strip().lower() in ("1", "true", "yes", "on")
            data = worker.request("start", {"live_authorized": live_authorized})
            record = self.store.load(user_id)
            if record:
                self.store.save(user_id, record["account"], record["password"], record["risk_config"])
            return data
        if action == "session_stop":
            return worker.request("stop")
        if action == "disconnect":
            data = worker.request("disconnect")
            if data.get("disconnect_pending"):
                return data
            worker.stop()
            self.workers.pop(user_id, None)
            self.records.pop(user_id, None)
            self.store.delete(user_id)
            return data
        raise ValueError("Unsupported managed VPS action: " + action)


class ConnectorHandler(BaseHTTPRequestHandler):
    server_version = "LMManagedVPS/1.0"

    def do_POST(self):
        if self.path.rstrip("/") != "/api/lm-mt5":
            _json_response(self, 404, {"error": "Not found."})
            return
        expected = self.server.vps.secret
        supplied = self.headers.get("X-LM-VPS-Secret", "")
        if not supplied or not hmac.compare_digest(supplied, expected):
            _json_response(self, 401, {"error": "Connector authentication failed."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except (TypeError, ValueError):
            _json_response(self, 400, {"error": "Invalid request length."})
            return
        if length <= 0 or length > MAX_BODY_BYTES:
            _json_response(self, 413, {"error": "Request body is empty or too large."})
            return
        try:
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("Request body must be a JSON object.")
            user_id = _safe_user_id(body.get("user_id"))
            action = str(body.get("action", "")).strip().lower()
            payload = body.get("payload") if isinstance(body.get("payload"), dict) else {}
            result = self.server.vps.action(user_id, action, payload)
            _json_response(self, 200, result)
        except (UnicodeDecodeError, json.JSONDecodeError):
            _json_response(self, 400, {"error": "Request body must be valid JSON."})
        except (ValueError, RuntimeError, TimeoutError) as exc:
            _json_response(self, 400, {"error": str(exc)[:500]})
        except Exception as exc:
            print("LM VPS request failed: " + str(exc)[:300], flush=True)
            _json_response(self, 500, {"error": "Managed MT5 service could not complete the request."})

    def do_GET(self):
        if self.path.rstrip("/") == "/health":
            _json_response(self, 200, {"ok": True, "service": "LM Managed MT5 VPS"})
        else:
            _json_response(self, 405, {"error": "Use POST."})

    def log_message(self, *_args):
        return


def main():
    mp.freeze_support()
    vps = ManagedVps()
    host = os.environ.get("LM_MT5_VPS_BIND", "127.0.0.1")
    port = int(os.environ.get("LM_MT5_VPS_PORT", "8765"))
    httpd = ThreadingHTTPServer((host, port), ConnectorHandler)
    httpd.vps = vps
    print("LM managed MT5 VPS connector listening on {}:{}".format(host, port), flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
