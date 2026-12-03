"""
website.py - local web control panel for the robot.

What this does
--------------
Runs a small web server (FastAPI + uvicorn) in a background thread. A browser
opens the page, connects over a WebSocket, and:
  * sends drive commands (forward / strafe / rotation) and e-stop / reset requests
  * receives telemetry from the robot ~10 times per second

The robot loop in main.py never talks to the network directly. It only calls
get_command() and set_telemetry(), which exchange data with the web thread
through a few shared variables protected by a lock.

Safety design (the robot stops if any of these is true):
  * the e-stop is latched
  * no browser is connected
  * the last command is older than command_timeout (browser froze / Wi-Fi lag)
  * the WebSocket drops (the command is zeroed immediately)

Usage in main.py:
    website = Website(port=8000)
    website.start()

    forward, strafe, rotation = website.get_command()   # every loop
    website.set_telemetry({...})                        # every loop

    website.stop()                                      # on shutdown

Install:  pip install fastapi "uvicorn[standard]"
Open:     http://<pi-hostname>.local:8000
"""

import asyncio
import csv
import threading
import time
from datetime import datetime
from pathlib import Path

import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse


def _clamp(value):
    """Turn anything into a float between -1 and 1 (bad input becomes 0).

    Never trust values coming from the browser: they could be strings, None,
    NaN-like junk, or out of range. Falling back to 0 means "don't move".
    """
    try:
        return max(-1.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0


class Website:
    """Web control panel. Owns the server thread, the shared state, and the CSV log."""

    def __init__(self, port=8000, command_timeout=0.5, max_speed=1.0,token=None, log_dir="logs", log_period=0.1):
        """
        port             - port the page is served on
        command_timeout  - seconds without a command before the robot is told to stop
        max_speed        - scales every command (0.5 = half speed limit)
        token            - optional password. If set, open the page with ?token=YOURTOKEN
                           (this is a simple shared secret, not real security; it is
                           sent in the URL over plain HTTP, so only use it on a trusted network)
        log_dir          - folder for CSV logs
        log_period       - seconds between log rows (0.1 = 10 rows per second)
        """
        self.port = port
        self.command_timeout = command_timeout
        self.max_speed = max_speed
        self.token = token
        self.log_dir = Path(log_dir)
        self.log_period = log_period
        # The control page lives next to this file so it works from any working directory.
        self._html_path = Path(__file__).with_name("index.html")

        # Shared state. Touched by the web thread and the robot loop, so always use the lock.
        self._lock = threading.Lock()
        self._command = (0.0, 0.0, 0.0)      # forward, strafe, rotation (raw, before max_speed)
        self._command_time = 0.0             # monotonic time of the last command; 0 = "very old", so we start stopped
        self._estop = False                  # latched until the browser sends "reset"
        self._clients = 0                    # number of open WebSocket connections
        self._telemetry = {}                 # latest flattened telemetry, sent to the browser

        # Logging state. Not protected by the lock: only the thread that calls
        # set_telemetry() (the robot loop) touches these, so keep it that way.
        self._log_file = None                # opened lazily on the first log row
        self._log_writer = None
        self._log_keys = None                # CSV columns, fixed by the first row
        self._last_log_time = 0.0

        self._app = self._build_app()
        self._server = None
        self._thread = None

    # ------------------------------------------------------------------
    #region Public API (call these from main.py)
    # ------------------------------------------------------------------

    def start(self):
        """Start the web server in a background thread."""
        # host="0.0.0.0" listens on every network interface so other devices on the
        # network can reach the robot. Use "127.0.0.1" to allow local access only.
        config = uvicorn.Config(self._app, host="0.0.0.0", port=self.port,log_level="warning")
        self._server = uvicorn.Server(config)
        # daemon=True: the thread won't keep Python alive if main.py exits without calling stop().
        self._thread = threading.Thread(target=self._server.run, daemon=True)
        self._thread.start()
        print(f"Control page running on port {self.port}")

    def stop(self):
        """Stop the server and close the log file."""
        # Zero the command first so the robot can't keep moving on a stale command.
        with self._lock:
            self._command = (0.0, 0.0, 0.0)
        if self._server is not None:
            self._server.should_exit = True       # uvicorn's way of asking for a clean shutdown
        if self._thread is not None:
            self._thread.join(timeout=2)          # don't hang forever if shutdown stalls
        if self._log_file is not None:
            self._log_file.close()
            self._log_file = None

    def get_command(self):
        """
        Returns (forward, strafe, rotation), each from -1 to 1 and scaled by max_speed.
        Returns (0, 0, 0) if the e-stop is on, nobody is connected,
        or no command has arrived within command_timeout.

        Call this every loop. The browser keeps re-sending commands while a key or
        joystick is held, so a command that stops refreshing means "let go / lost link".
        """
        with self._lock:
            # time.monotonic() is used (not time.time()) so clock changes can't break the timeout.
            age = time.monotonic() - self._command_time
            if self._estop or self._clients == 0 or age > self.command_timeout:
                return (0.0, 0.0, 0.0)
            forward, strafe, rotation = self._command
        # Scale outside the lock; the values are local copies now.
        return (forward * self.max_speed,
                strafe * self.max_speed,
                rotation * self.max_speed)

    @property
    def estopped(self):
        """True while the e-stop button is latched."""
        with self._lock:
            return self._estop

    @property
    def connected(self):
        """True if at least one browser is connected."""
        with self._lock:
            return self._clients > 0

    def set_telemetry(self, data):
        """
        Send a dictionary to the page and write it to the log.
        Nested dictionaries are flattened:  {"rpm": {"fl": 10}}  becomes  rpm_fl.
        Safe to call every loop. Log rows are written at log_period.

        Note: the CSV columns are decided by the very first row logged. Keys that
        first appear later are shown on the page but are NOT written to the CSV,
        so include every key from the first call onward.
        """
        flat = {"time": round(time.time(), 3)}    # wall-clock timestamp (seconds) for the log
        flat.update(self._flatten(data))
        with self._lock:
            self._telemetry = flat                # replace the whole dict; the sender reads a copy
        self._log(flat)

    # ------------------------------------------------------------------
    #region Logging
    # ------------------------------------------------------------------

    def _log(self, row):
        """Append one row to the CSV, at most once every log_period seconds."""
        # Rate limit: set_telemetry() may run at hundreds of Hz, but we only want ~10 rows/s.
        now = time.monotonic()
        if now - self._last_log_time < self.log_period:
            return
        self._last_log_time = now

        # Create the file on the first row, so no empty log is made if telemetry is never sent.
        # One file per run, named by start time, so runs never overwrite each other.
        if self._log_file is None:
            self.log_dir.mkdir(parents=True, exist_ok=True)
            name = datetime.now().strftime("run_%Y-%m-%d_%H-%M-%S.csv")
            self._log_file = open(self.log_dir / name, "w", newline="")
            self._log_keys = list(row.keys())     # lock in the column order
            # extrasaction="ignore": silently drop keys not in the header.
            # restval="": leave the cell blank if a header key is missing from a row.
            self._log_writer = csv.DictWriter(self._log_file, fieldnames=self._log_keys,
                                              extrasaction="ignore", restval="")
            self._log_writer.writeheader()

        self._log_writer.writerow(row)
        # Flush every row so the data survives a crash or a sudden power cut.
        self._log_file.flush()

    @staticmethod
    def _flatten(data, prefix=""):
        """Flatten nested dicts into one level, joining key names with "_".

        {"rpm": {"fl": 10, "fr": 12}, "battery": 7.4}
            -> {"rpm_fl": 10, "rpm_fr": 12, "battery": 7.4}
        CSV rows and the page's telemetry table both need a flat structure.
        """
        out = {}
        for key, value in data.items():
            name = f"{prefix}{key}"
            if isinstance(value, dict):
                out.update(Website._flatten(value, name + "_"))   # recurse into the sub-dict
            else:
                out[name] = value
        return out

    # ------------------------------------------------------------------
    #region Web server internals
    # ------------------------------------------------------------------

    def _authorized(self, token):
        """True if no token is configured, or the supplied token matches."""
        return self.token is None or token == self.token

    def _handle_message(self, msg):
        """Process one message from the browser.

        Expected JSON shapes:
            {"estop": true}              latch the e-stop and stop the robot
            {"reset": true}              clear the e-stop (does NOT start driving)
            {"x": .., "y": .., "w": ..}  drive command; missing axes count as 0
        """
        with self._lock:
            # Order matters: e-stop wins over everything else in the same message.
            if msg.get("estop"):
                self._estop = True
                self._command = (0.0, 0.0, 0.0)
            elif msg.get("reset"):
                self._estop = False
            elif any(k in msg for k in ("x", "y", "w")):
                # Axis mapping: y = forward/back, x = left/right strafe, w = rotation.
                self._command = (_clamp(msg.get("y", 0)),   # forward
                                 _clamp(msg.get("x", 0)),   # strafe
                                 _clamp(msg.get("w", 0)))   # rotation
                # Stamp the arrival time; get_command() uses it for the timeout.
                self._command_time = time.monotonic()

    def _build_app(self):
        """Create the FastAPI app and register its routes."""
        app = FastAPI()

        @app.get("/")
        def index():
            # Serve the control page (index.html next to this file).
            return FileResponse(self._html_path)

        @app.get("/logs")
        def list_logs(token: str = None):
            """List CSV log file names, newest first (names contain a timestamp)."""
            if not self._authorized(token):
                raise HTTPException(status_code=403)
            if not self.log_dir.exists():
                return []
            return sorted((p.name for p in self.log_dir.glob("*.csv")), reverse=True)

        @app.get("/logs/{name}")
        def download_log(name: str, token: str = None):
            """Download one CSV log file."""
            if not self._authorized(token):
                raise HTTPException(status_code=403)
            # Path(name).name keeps only the final component, so "../../etc/passwd"
            # becomes "passwd" and can't escape log_dir (path traversal protection).
            path = self.log_dir / Path(name).name
            if not path.is_file():
                raise HTTPException(status_code=404)
            return FileResponse(path, filename=path.name)

        @app.websocket("/ws")
        async def ws_endpoint(ws: WebSocket):
            """One connection per browser tab: receives commands, pushes telemetry."""
            # Reject before accepting. 1008 is the WebSocket "policy violation" close code.
            if not self._authorized(ws.query_params.get("token")):
                await ws.close(code=1008)
                return
            await ws.accept()
            with self._lock:
                self._clients += 1

            async def sender():
                """Push the latest state to the browser 10 times per second."""
                while True:
                    with self._lock:
                        # Copy the telemetry so we don't read it while the robot loop replaces it.
                        payload = {"estop": self._estop,
                                   "telemetry": dict(self._telemetry)}
                    await ws.send_json(payload)
                    await asyncio.sleep(0.1)          # 10 updates per second

            # Run the sender in the background while this function listens for incoming messages.
            task = asyncio.create_task(sender())
            try:
                while True:
                    self._handle_message(await ws.receive_json())
            except (WebSocketDisconnect, ValueError):
                # WebSocketDisconnect: browser closed / connection lost.
                # ValueError: the browser sent malformed JSON; we drop that connection.
                pass
            finally:
                # Always runs, however the connection ended.
                task.cancel()
                with self._lock:
                    self._clients -= 1
                    self._command = (0.0, 0.0, 0.0)   # stop when the connection drops

        return app