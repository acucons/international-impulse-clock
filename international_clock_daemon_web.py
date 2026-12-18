#!/usr/bin/env python3
"""
ITR 3-wire impulse clock controller for Raspberry Pi
====================================================

Drives International Time Recording Co. (ITR) style 3-wire minute-impulse
secondary clocks from a Raspberry Pi, with a small web UI for setting,
fast-set, quiet mode and pulse testing.

Wiring model (see README.md for the full theory of operation):
  - Line C is the common return. It is never switched by the Pi.
  - Relay A applies 24 VDC to line A while energized.
  - Relay B applies 24 VDC to line B while energized.
  - A cam in each clock movement connects its coil to line A for most of the
    hour and to line B at the :59 position.

Pulse schedule (normal running):
  - Every minute at :00 seconds: one A pulse.
  - Minutes 00-49: a B pulse follows the A pulse.
  - Minute 59: after the minute pulse, a burst of correction pulses on A
    advances any slow clock up to :59, where its cam parks it on line B.

Web UI: http://<pi-ip>:8081
"""

import datetime
import json
import os
import signal
import sys
import threading
import time
from dataclasses import dataclass

import gpiozero

# ---------------------------------------------------------------------------
# SITE CONFIGURATION - edit these for your installation
# ---------------------------------------------------------------------------

# Waveshare RPi Relay Board: CH1 = GPIO26, CH2 = GPIO20, CH3 = GPIO21 (spare)
A_GPIO = "GPIO26"
B_GPIO = "GPIO20"
RELAY_ACTIVE_HIGH = False          # Waveshare relay board: LOW = relay ON

WEB_BIND = "0.0.0.0"
WEB_PORT = 8081

MINUTE_PULSE_WIDTH_SEC = 1.0       # width of each normal A or B minute pulse

CORRECTION_PULSES = 17             # A pulses in the minute-59 correction burst
CORRECTION_INTERVAL_SEC = 2.0      # start-to-start spacing of burst pulses
CORRECTION_PULSE_WIDTH_SEC = 0.5

FAST_SET_INTERVAL_SEC = 2.0        # start-to-start spacing of fast-set pulses
FAST_SET_PULSE_WIDTH_SEC = 0.6
FAST_SET_MAX_PULSES = 400          # safety cap
FAST_SET_MAX_SECONDS = 40 * 60     # safety cap

AUTO_DST = True                    # re-align automatically at DST changes
AUTO_CATCH_UP_ON_START = True      # fast-set/stall after a restart or outage

TEST_PULSE_MIN_SEC = 0.1
TEST_PULSE_MAX_SEC = 3.0

# State file lives next to this script unless overridden by environment.
STATE_FILE = os.environ.get(
    "INTL_CLOCK_STATE",
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "international_state.json"),
)
LOG_PREFIX = "ITRClock"

# ---------------------------------------------------------------------------

try:
    from flask import Flask, request, redirect, url_for, render_template_string
    WEB_ENABLED = True
    FLASK_IMPORT_ERROR = ""
except Exception as e:  # pragma: no cover
    WEB_ENABLED = False
    FLASK_IMPORT_ERROR = str(e)

A_RELAY = gpiozero.OutputDevice(A_GPIO, active_high=RELAY_ACTIVE_HIGH, initial_value=False)
B_RELAY = gpiozero.OutputDevice(B_GPIO, active_high=RELAY_ACTIVE_HIGH, initial_value=False)

# LOCK guards STATE. It is re-entrant so helpers can be called with it held.
LOCK = threading.RLock()
# PULSE_LOCK serialises relay operations (scheduler vs. web test buttons).
PULSE_LOCK = threading.Lock()


def log(msg: str) -> None:
    now = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{now}  {LOG_PREFIX}: {msg}", flush=True)


# ---------------------------------------------------------------------------
# Relay primitives
# ---------------------------------------------------------------------------

def all_relays_off() -> None:
    A_RELAY.off()
    B_RELAY.off()


def _pulse(relays, width_sec: float) -> None:
    with PULSE_LOCK:
        try:
            for r in relays:
                r.on()
            time.sleep(width_sec)
        finally:
            for r in relays:
                r.off()


def pulse_a(width_sec: float) -> None:
    _pulse((A_RELAY,), width_sec)


def pulse_b(width_sec: float) -> None:
    _pulse((B_RELAY,), width_sec)


def pulse_ab(width_sec: float) -> None:
    _pulse((A_RELAY, B_RELAY), width_sec)


# ---------------------------------------------------------------------------
# Time helpers (all dial arithmetic is in minutes on a 12-hour dial, 0..719)
# ---------------------------------------------------------------------------

def to_12h_minutes(dt: datetime.datetime) -> int:
    return ((dt.hour * 60) + dt.minute) % 720


def minute_key(dt: datetime.datetime) -> tuple:
    return (dt.year, dt.month, dt.day, dt.hour, dt.minute)


def utc_offset_minutes(dt: datetime.datetime) -> int:
    off = dt.astimezone().utcoffset()
    return int(off.total_seconds() // 60) if off is not None else 0


def parse_hhmm(s: str) -> tuple[int, int]:
    s = s.strip()
    if ":" not in s:
        raise ValueError("Time must be HH:MM")
    hh, mm = s.split(":", 1)
    h, m = int(hh), int(mm)
    if not (0 <= h <= 23):
        raise ValueError("HH must be 0..23")
    if not (0 <= m <= 59):
        raise ValueError("MM must be 0..59")
    return h, m


def minutes_to_hhmm_12h(m: int) -> str:
    m %= 720
    hh = (m // 60) % 12
    return f"{12 if hh == 0 else hh:02d}:{m % 60:02d}"


# ---------------------------------------------------------------------------
# State
# ---------------------------------------------------------------------------

@dataclass
class State:
    # Model: estimated dial = system time + offset_minutes (mod 720).
    offset_minutes: int = 0
    has_offset: bool = False

    last_minute_tick: tuple | None = None
    last_utc_offset: int | None = None

    stall_remaining_minutes: int = 0

    fast_set_requested: bool = False
    fast_set_running: bool = False
    fast_set_cancel_requested: bool = False
    fast_set_status: str = "Idle"

    suspended: bool = False


STATE = State()


def persist_state() -> None:
    """Save the estimated dial reading (not the offset) so downtime is handled."""
    try:
        now = datetime.datetime.now()
        with LOCK:
            data = {
                "has_offset": STATE.has_offset,
                "dial_minutes": (to_12h_minutes(now) + STATE.offset_minutes) % 720,
                "saved_at": now.isoformat(),
            }
        tmp = STATE_FILE + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, STATE_FILE)   # atomic: never leaves a half-written file
    except Exception as e:
        log(f"WARNING: persist failed: {e}")


def restore_state() -> None:
    """Restore the last known dial reading.

    While the Pi is down the dial does not move, so the dial still shows what it
    showed at the last save. The offset is rebuilt from that reading and the
    current time, which makes the downtime show up as a 'slow' dial.
    """
    try:
        with open(STATE_FILE, "r") as f:
            data = json.load(f)
        now = datetime.datetime.now()
        with LOCK:
            STATE.has_offset = bool(data.get("has_offset", False))
            if "dial_minutes" in data:
                dial = int(data["dial_minutes"]) % 720
                STATE.offset_minutes = (dial - to_12h_minutes(now)) % 720
            else:  # older state file format (offset only)
                STATE.offset_minutes = int(data.get("offset_minutes", 0)) % 720
        log(f"State restored: has_offset={STATE.has_offset}, "
            f"estimated dial={minutes_to_hhmm_12h(current_estimated_dial_minutes(now))}")
        if STATE.has_offset and AUTO_CATCH_UP_ON_START:
            with LOCK:
                STATE.fast_set_requested = True
    except FileNotFoundError:
        log("State file not found (first run). Use the web UI to enter the dial reading.")
    except Exception as e:
        log(f"WARNING: restore failed: {e}")


def current_estimated_dial_minutes(now: datetime.datetime | None = None) -> int:
    now = now or datetime.datetime.now()
    sys_m = to_12h_minutes(now)
    with LOCK:
        if not STATE.has_offset:
            return sys_m
        return (sys_m + STATE.offset_minutes) % 720


def adjust_offset(delta: int) -> None:
    """Shift the dial estimate. Negative = a minute passed without the dial moving."""
    with LOCK:
        if not STATE.has_offset or delta == 0:
            return
        STATE.offset_minutes = (STATE.offset_minutes + delta) % 720
    persist_state()


def set_dial_reading(hh: int, mm: int) -> None:
    now = datetime.datetime.now()
    dial_m = ((hh * 60) + mm) % 720
    offset = (dial_m - to_12h_minutes(now)) % 720
    with LOCK:
        STATE.offset_minutes = offset
        STATE.has_offset = True
        STATE.stall_remaining_minutes = 0
    persist_state()
    log(f"Dial set: {hh:02d}:{mm:02d} -> offset={offset} (dial = system + offset)")


def compute_fast_or_stall_plan() -> tuple[int, int]:
    """Return (stall_minutes, advance_minutes); at most one is non-zero.

    Slow by up to 6 h -> advance. Fast (i.e. 'slow' by more than 6 h) -> stall.
    """
    now = datetime.datetime.now()
    delta_forward = (to_12h_minutes(now) - current_estimated_dial_minutes(now)) % 720
    if delta_forward == 0:
        return (0, 0)
    if delta_forward > 360:
        return (720 - delta_forward, 0)
    return (0, delta_forward)


# ---------------------------------------------------------------------------
# Scheduled actions
# ---------------------------------------------------------------------------

def run_correction_burst() -> None:
    log(f"Correction burst: {CORRECTION_PULSES} A-pulses every {CORRECTION_INTERVAL_SEC:.1f}s "
        f"(width {CORRECTION_PULSE_WIDTH_SEC:.1f}s)")
    start = time.monotonic()
    for i in range(CORRECTION_PULSES):
        with LOCK:
            if STATE.suspended:
                log("Correction burst aborted (SUSPENDED).")
                return
        target_t = start + (i * CORRECTION_INTERVAL_SEC)
        while (dt := target_t - time.monotonic()) > 0:
            time.sleep(min(0.05, dt))
        pulse_a(CORRECTION_PULSE_WIDTH_SEC)


def account_skipped_minute(now: datetime.datetime) -> None:
    """Called while fast-set blocks the scheduler: a real minute went by with
    no minute tick, so the dial fell one minute further behind."""
    key = minute_key(now)
    with LOCK:
        if STATE.last_minute_tick == key:
            return
        STATE.last_minute_tick = key
    adjust_offset(-1)


def minute_tick_actions(now: datetime.datetime) -> None:
    # Decide what to do while holding the lock, then pulse without it so the
    # web UI stays responsive during the 35-second correction burst.
    with LOCK:
        key = minute_key(now)
        if STATE.last_minute_tick == key:
            return
        STATE.last_minute_tick = key

        if STATE.suspended:
            action = "suspended"
        elif STATE.stall_remaining_minutes > 0:
            STATE.stall_remaining_minutes -= 1
            action = "stall"
        else:
            action = "tick"

    hhmm = now.strftime("%H:%M")
    if action == "suspended":
        adjust_offset(-1)            # dial holds still while real time moves on
        log(f"Minute tick {hhmm}: SUSPENDED (no pulses).")
        return

    if action == "stall":
        adjust_offset(-1)
        log(f"Minute tick {hhmm}: STALL (dial fast). No minute pulses.")
    else:
        log(f"Minute tick {hhmm}: A pulse" + (" + B pulse" if now.minute <= 49 else ""))
        pulse_a(MINUTE_PULSE_WIDTH_SEC)
        if now.minute <= 49:
            pulse_b(MINUTE_PULSE_WIDTH_SEC)
        persist_state()              # record the new dial reading every minute

    if now.minute == 59:
        time.sleep(0.2)
        run_correction_burst()


def maybe_handle_fast_set() -> None:
    with LOCK:
        if STATE.suspended or not STATE.fast_set_requested or STATE.fast_set_running:
            return
        STATE.fast_set_requested = False
        STATE.fast_set_running = True
        STATE.fast_set_cancel_requested = False
        STATE.fast_set_status = "Starting..."

    try:
        start = time.monotonic()
        pulses_sent = 0
        log(f"FAST SET: A+B every {FAST_SET_INTERVAL_SEC}s, width {FAST_SET_PULSE_WIDTH_SEC}s")

        while True:
            account_skipped_minute(datetime.datetime.now())

            with LOCK:
                if STATE.fast_set_cancel_requested or STATE.suspended:
                    STATE.fast_set_status = "FAST SET cancelled / SUSPENDED."
                    log("FAST SET cancelled by user / SUSPENDED.")
                    return

            stall, adv = compute_fast_or_stall_plan()

            if stall > 0:
                with LOCK:
                    STATE.stall_remaining_minutes = stall
                    STATE.fast_set_status = f"Dial is {stall} min fast: stalling until aligned."
                log(f"FAST SET: dial is {stall} min fast -> stalling (no minute pulses).")
                return

            if adv == 0:
                with LOCK:
                    STATE.fast_set_status = f"FAST SET complete (pulses sent: {pulses_sent})."
                log(f"FAST SET complete. Pulses sent={pulses_sent}")
                return

            if (time.monotonic() - start) > FAST_SET_MAX_SECONDS:
                raise RuntimeError("FAST SET timeout reached")
            if pulses_sent >= FAST_SET_MAX_PULSES:
                raise RuntimeError(f"FAST SET pulse cap reached ({FAST_SET_MAX_PULSES})")

            t0 = time.monotonic()
            pulse_ab(FAST_SET_PULSE_WIDTH_SEC)   # A+B advances regardless of cam position
            adjust_offset(+1)
            pulses_sent += 1

            if pulses_sent % 10 == 0:
                with LOCK:
                    STATE.fast_set_status = f"Advancing... pulses={pulses_sent}, remaining~{adv - 1}"
                log(f"FAST SET progress: pulses={pulses_sent}, remaining~{adv - 1}")

            remaining = FAST_SET_INTERVAL_SEC - (time.monotonic() - t0)
            if remaining > 0:
                time.sleep(remaining)

    except Exception as e:
        with LOCK:
            STATE.fast_set_status = f"FAST SET error: {e}"
        log(f"FAST SET error: {e}")
    finally:
        with LOCK:
            STATE.fast_set_running = False
            STATE.fast_set_cancel_requested = False
        all_relays_off()


def check_dst(now: datetime.datetime) -> None:
    """At a DST change the system clock jumps but the dial does not."""
    off = utc_offset_minutes(now)
    with LOCK:
        prev = STATE.last_utc_offset
        STATE.last_utc_offset = off
    if prev is None or off == prev or not AUTO_DST:
        return
    jump = off - prev                      # +60 spring forward, -60 fall back
    log(f"UTC offset changed by {jump:+d} min (DST). Re-aligning dial.")
    adjust_offset(-jump)
    with LOCK:
        STATE.fast_set_requested = True    # advances (spring) or stalls (fall)


def sleep_until_next_second() -> None:
    now = datetime.datetime.now()
    time.sleep((1_000_000 - now.microsecond) / 1_000_000.0)


def on_signal(sig, _frame) -> None:
    log(f"Caught signal {sig}; shutting down.")
    all_relays_off()
    persist_state()
    sys.exit(0)


def daemon_loop() -> None:
    log("Starting ITR impulse clock daemon.")
    log(f"GPIO: A={A_GPIO}, B={B_GPIO} | minute pulse width={MINUTE_PULSE_WIDTH_SEC}s")
    if WEB_ENABLED:
        log(f"Web UI: http://<pi-ip>:{WEB_PORT}  (bind {WEB_BIND})")
    else:
        log(f"Web UI disabled: Flask import failed: {FLASK_IMPORT_ERROR}")

    all_relays_off()
    now = datetime.datetime.now()
    with LOCK:
        # Don't tick for the minute we start in; the dial already shows it.
        STATE.last_minute_tick = minute_key(now)
        STATE.last_utc_offset = utc_offset_minutes(now)
    restore_state()

    while True:
        maybe_handle_fast_set()
        sleep_until_next_second()
        now = datetime.datetime.now()
        check_dst(now)
        # Tick on any new minute (not only second == 0) so a busy second
        # can never cause a missed minute.
        minute_tick_actions(now)


# ---------------------------------------------------------------------------
# Web UI
# ---------------------------------------------------------------------------
HTML = """
<!doctype html>
<html>
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="refresh" content="10">
  <title>ITR Impulse Clock</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 24px; max-width: 900px; }
    .card { border: 1px solid #ccc; border-radius: 12px; padding: 16px; margin: 14px 0; }
    label { display: inline-block; width: 200px; }
    input { padding: 6px; font-size: 14px; }
    button { padding: 10px 14px; font-size: 14px; cursor: pointer; margin: 4px 8px 4px 0; }
    .mono { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
    .note { color: #555; }
    .stopbtn { background:#c00; color:white; border:none; }
  </style>
</head>
<body>
  <h2>ITR Impulse Clock Controller</h2>

  <div class="card">
    <h3>Status</h3>
    <p>System time: <span class="mono">{{ sys_time }}</span></p>
    <p>Estimated dial: <span class="mono">{{ dial_time }}</span>{% if not has_offset %} (not set){% endif %}</p>
    <p>Offset (dial = system + offset): <span class="mono">{{ offset }}</span> min</p>
    <p>Stall remaining: <span class="mono">{{ stall }}</span> min</p>
    <p>Fast set: <span class="mono">{{ fs_status }}</span></p>
    <p>Quiet mode: <span class="mono">{{ "ON" if suspended else "off" }}</span></p>
  </div>

  <div class="card">
    <h3>1) Enter what the dial reads now</h3>
    <form method="POST" action="{{ url_for('set_dial') }}">
      <label>Dial time (HH:MM):</label>
      <input name="hhmm" placeholder="12:34" required>
      <button type="submit">Set Dial</button>
    </form>
    <p class="note">Then press FAST SET. A slow dial is advanced; a fast dial is held
      until real time catches up.</p>
  </div>

  <div class="card">
    <h3>2) Fast set</h3>
    <form method="POST" action="{{ url_for('fast_set') }}" style="display:inline;">
      <button type="submit">FAST SET</button>
    </form>
    <form method="POST" action="{{ url_for('stop_correction') }}" style="display:inline;">
      <button class="stopbtn" type="submit">STOP CORRECTION</button>
    </form>
  </div>

  <div class="card">
    <h3>3) Quiet mode</h3>
    <form method="POST" action="{{ url_for('toggle_suspend') }}">
      <button type="submit">{{ "Resume Clock" if suspended else "Suspend Clock (Quiet Mode)" }}</button>
    </form>
    <p class="note">While suspended the dial stops. After Resume, press FAST SET to catch up.</p>
  </div>

  <div class="card">
    <h3>Pulse test</h3>
    <form method="POST" action="{{ url_for('pulse_test') }}">
      <label>Pulse width (sec):</label>
      <input name="w" value="1.0" step="0.1" type="number" style="width:70px;">
      <button name="type" value="a" type="submit">Pulse A</button>
      <button name="type" value="b" type="submit">Pulse B</button>
      <button name="type" value="ab" type="submit">Pulse A+B</button>
    </form>
    <p class="note">Test pulses move the dial without updating the estimate.
      Re-enter the dial reading afterwards.</p>
  </div>
</body>
</html>
"""

if WEB_ENABLED:
    app = Flask(__name__)

    @app.route("/")
    def index():
        now = datetime.datetime.now()
        dial_m = current_estimated_dial_minutes(now)
        with LOCK:
            return render_template_string(
                HTML,
                sys_time=now.strftime("%H:%M:%S"),
                dial_time=minutes_to_hhmm_12h(dial_m),
                offset=STATE.offset_minutes,
                has_offset=STATE.has_offset,
                stall=STATE.stall_remaining_minutes,
                fs_status=STATE.fast_set_status,
                suspended=STATE.suspended,
            )

    @app.route("/set_dial", methods=["POST"])
    def set_dial():
        try:
            h, m = parse_hhmm(request.form.get("hhmm", ""))
            set_dial_reading(h, m)
        except Exception as e:
            log(f"Web set_dial error: {e}")
        return redirect(url_for("index"))

    @app.route("/fast_set", methods=["POST"])
    def fast_set():
        with LOCK:
            STATE.fast_set_requested = True
        return redirect(url_for("index"))

    @app.route("/stop_correction", methods=["POST"])
    def stop_correction():
        with LOCK:
            STATE.fast_set_cancel_requested = True
            STATE.stall_remaining_minutes = 0
        return redirect(url_for("index"))

    @app.route("/toggle_suspend", methods=["POST"])
    def toggle_suspend():
        with LOCK:
            STATE.suspended = not STATE.suspended
            log(f"Quiet mode {'ON' if STATE.suspended else 'off'}.")
        return redirect(url_for("index"))

    @app.route("/pulse_test", methods=["POST"])
    def pulse_test():
        try:
            w = float(request.form.get("w", 1.0))
            w = max(TEST_PULSE_MIN_SEC, min(TEST_PULSE_MAX_SEC, w))
            t = request.form.get("type", "a")
            with LOCK:
                busy = STATE.fast_set_running
            fn = {"a": pulse_a, "b": pulse_b, "ab": pulse_ab}.get(t)
            if busy:
                log("Pulse test ignored: FAST SET running.")
            elif fn:
                fn(w)
                log(f"Pulse test {t.upper()} {w:.1f}s")
        except Exception as e:
            log(f"Pulse test error: {e}")
        return redirect(url_for("index"))

    def run_flask() -> None:
        app.run(host=WEB_BIND, port=WEB_PORT, debug=False, use_reloader=False)


if __name__ == "__main__":
    signal.signal(signal.SIGINT, on_signal)
    signal.signal(signal.SIGTERM, on_signal)
    if WEB_ENABLED:
        threading.Thread(target=run_flask, daemon=True).start()
    daemon_loop()
