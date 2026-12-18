# International (ITR) 3-Wire Impulse Clock Controller

A Raspberry Pi master clock for **International Time Recording Co. (ITR)** 3-wire minute-impulse secondary clocks. It drives the A and B lines through a relay board, keeps the clocks self-correcting every hour, and gives you a web page to set them, fast-forward them, or silence them.

ITR was founded in 1900. In 1911 it merged into the Computing-Tabulating-Recording Company, which renamed itself International Business Machines (IBM) in 1924. Its electric time systems carried on as IBM time equipment for decades. This project brings those clocks back into service without the original master clock.

---

## Theory of operation

### The 3-wire system

Each secondary clock has one impulse coil and three wires:

| Line | Function |
|---|---|
| **A** | Normal minute line |
| **B** | "Hold" line used around the top of the hour |
| **C** | Common return (never switched) |

Each pulse on the line the coil is connected to advances the minute hand one step. Inside the movement, a **cam on the minute arbor** decides which line the coil listens to:

- For most of the hour, the coil is connected to **A**.
- When the minute hand reaches **:59**, the cam moves the coil over to **B**.

That cam is what lets one master correct every clock on the circuit each hour, without any clock having to report its position.

### Pulse schedule

| Real time | Line A | Line B |
|---|---|---|
| Minutes :00 to :49 | 1 pulse at :00 seconds | 1 pulse right after the A pulse |
| Minutes :50 to :58 | 1 pulse | — (silent) |
| Minute :59 | 1 pulse, then a **correction burst** of 17 pulses, 2 s apart | — (silent) |

A clock that's on time is on line A until its hand reaches :59. Each minute's A pulse moves it forward, and the B pulse that follows does nothing because the coil isn't connected to B. At :59 the cam moves it to B, so the correction burst on A doesn't affect it. At :00 the A pulse is ignored, the B pulse moves the hand to :00, and the cam puts the coil back on A.

### Hourly self-correction

**Slow clocks (up to 17 minutes slow).** At real minute :59 a slow clock is still on line A, short of its :59 position. The 17-pulse burst advances it until it reaches :59. There the cam moves it to B and it ignores the rest of the burst. At :00 it gets the same B pulse as every other clock, and it's back in step.

**Watch it:** an ITR clock running about 10 minutes slow is swept to :59 by the correction burst, then steps to :00 on the hour.

[![ITR hourly correction burst](media/itr_correction_thumb.jpg)](media/itr_correction.mp4)

**Fast clocks (up to 9 minutes fast).** A fast clock reaches its :59 position early, somewhere between real :50 and :58. It's now on line B, which stays silent through those minutes, so the hand waits at :59. At real :00 the B pulse moves it to :00 along with everything else.

A clock off by more than that, or off by whole hours, needs the **Fast Set** function below. Hourly correction only fixes the minute hand within the hour.

### Why Fast Set pulses A and B together

During Fast Set the controller pulses **A and B at the same time**, every 2 seconds. Whatever position the cam is in, the coil gets the pulse, so every pulse advances every clock exactly one minute. That makes advancing a known number of minutes reliable, including through the :59 position.

### How the software knows where the hands are

The clocks don't report their position, so the program **models** it:

```
estimated dial = system time + offset      (in minutes, on a 12-hour dial)
```

- **Set Dial:** you type what the dial reads, and the program stores the offset.
- **Normal minute tick:** the dial and real time both advance one minute, so the offset doesn't change.
- **Fast Set pulse:** the dial advances and real time doesn't, so offset +1.
- **A minute with no pulse** (stall, quiet mode, or a minute spent during Fast Set): real time advances and the dial doesn't, so offset −1.

When you press **Fast Set**, the program looks at how far the dial is from real time:

- **Slow by up to 6 hours:** it sends A+B pulses until the estimate matches real time. It keeps recalculating while it runs, so the minutes that pass during the fast set get made up too. A 6-hour catch-up takes about 12½ minutes.
- **Fast (slow by more than 6 hours):** it sends no pulses. It **stalls**, holding the dial while real time catches up.

**STOP CORRECTION** cancels a fast set or a stall that's in progress.

### Persistence, outages and restarts

After every change, the program writes the **estimated dial reading** (not just the offset) to `international_state.json`. It writes to a temporary file first and swaps it in, so a power cut can't leave a half-written file.

If the Pi loses power or restarts, the clocks stop too, because nothing is pulsing them. On startup the program reloads the last dial reading, works out how far behind the clocks now are, and starts a fast set automatically (`AUTO_CATCH_UP_ON_START`).

### Quiet mode

**Suspend** stops all pulses, including the hourly correction, so the clocks are silent. The program keeps counting the minutes, so the dial estimate stays right. After **Resume**, press **Fast Set** to catch up.

### Daylight saving time

At a DST change the Pi's clock jumps an hour but the hands don't. The program notices that the UTC offset changed, adjusts its estimate, and starts a fast set automatically (`AUTO_DST`):

- **Spring forward:** the dial is now an hour slow, so it advances 60 minutes.
- **Fall back:** the dial is now an hour fast, so it stalls for 60 minutes.

The Pi's time zone must be set correctly (`sudo raspi-config` → Localisation → Timezone), and the Pi needs NTP for accurate time.

---

## Hardware

- Raspberry Pi with Raspberry Pi OS (Bookworm or later; Python 3.10+)
- **Waveshare RPi Relay Board** (3-channel HAT)
- **24 VDC** power supply sized for the total coil current of all the clocks on the circuit
- ITR 3-wire minute-impulse secondary clock(s)

### Relay assignments

| Waveshare channel | Pi GPIO (BCM) | Function |
|---|---|---|
| CH1 | GPIO26 | Line A |
| CH2 | GPIO20 | Line B |
| CH3 | GPIO21 | Spare |

The Waveshare board is **active-low**: a LOW GPIO energizes the relay. That's set with `RELAY_ACTIVE_HIGH = False`.

### Wiring

```
 24 VDC (+) ──┬── CH1 COM      CH1 NO ─────────── Line A ─┐
              └── CH2 COM      CH2 NO ─────────── Line B ─┤  clock(s)
 24 VDC (−) ───────────────────────────────────── Line C ─┘
```

Clocks are wired in **parallel** on A, B and C.

**Recommended:** put a flyback diode (for example 1N4007) from each of A and B to C, **cathode toward A/B**. The impulse coils are inductive, and without suppression the relay contacts arc each time they open.

---

## Installation

```bash
sudo apt update
sudo apt install -y python3-gpiozero python3-flask git

cd ~
git clone https://github.com/acucons/international-impulse-clock.git
cd international-impulse-clock
```

Test it in the foreground first:

```bash
python3 international_clock_daemon_web.py
```

Open `http://<pi-ip>:8081`, use **Pulse test** to confirm A and B fire the right relays, then stop with Ctrl-C.

### Run as a service

Edit `international-clock.service` and set `User=` and the paths to match your install. Then:

```bash
sudo cp international-clock.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now international-clock.service
journalctl -u international-clock.service -f      # live log
```

---

## Using it

1. Open `http://<pi-ip>:8081`.
2. Under **Enter what the dial reads now**, type the time shown on the clock face (for example `4:37`) and press **Set Dial**.
3. Press **FAST SET**. A slow clock is advanced and a fast clock is held until real time catches up.
4. From then on the clock runs and corrects itself every hour.

**Pulse test** fires A, B or A+B so you can check the wiring. Test pulses move the hands without updating the estimate, so enter the dial reading again afterwards.

---

## Configuration

All settings are constants at the top of `international_clock_daemon_web.py`:

| Setting | Default | Meaning |
|---|---|---|
| `A_GPIO` / `B_GPIO` | GPIO26 / GPIO20 | Relay pins for lines A and B |
| `RELAY_ACTIVE_HIGH` | False | False for the Waveshare board |
| `MINUTE_PULSE_WIDTH_SEC` | 1.0 | Width of each normal minute pulse |
| `CORRECTION_PULSES` | 17 | Pulses in the :59 correction burst (the most minutes slow it can fix) |
| `CORRECTION_INTERVAL_SEC` / `_PULSE_WIDTH_SEC` | 2.0 / 0.5 | Burst timing |
| `FAST_SET_INTERVAL_SEC` / `_PULSE_WIDTH_SEC` | 2.0 / 0.6 | Fast Set timing |
| `FAST_SET_MAX_PULSES` / `_MAX_SECONDS` | 400 / 2400 | Safety limits |
| `AUTO_DST` | True | Re-align automatically at DST changes |
| `AUTO_CATCH_UP_ON_START` | True | Catch up automatically after a restart or outage |
| `WEB_PORT` | 8081 | Web UI port |

The state file location can be overridden with the `INTL_CLOCK_STATE` environment variable.

---

## Limitations

- **The dial position is estimated, not measured.** If the hands are moved by hand, or a clock misses pulses, enter the dial reading again.
- **The 24 VDC supply isn't monitored.** If it fails while the Pi stays up, the program keeps counting minutes the clocks never received. Hourly correction recovers up to 17 minutes; beyond that, enter the dial reading again.
- **The web UI has no login.** Keep it on a trusted LAN.
- The model covers a 12-hour dial.

---

## Credits

Invaluable ITR operational details provided by J. Alan Bloore from his numerous YouTube postings.

See also [hharte/master-clock](https://github.com/hharte/master-clock), a Raspberry Pi controller for Standard Electric Time Co. AR2A impulse movements.

## License

MIT. See `LICENSE.txt`. See also `disclaimer.txt`.
