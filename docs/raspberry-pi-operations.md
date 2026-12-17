# Raspberry Pi operations: updating Brain, flashing the Nucleo, applying calibration

How to keep the car's Raspberry Pi up to date and how to put new firmware on the
Nucleo from the Pi. Everything below runs on the Pi over SSH unless it says
"dashboard".

- Brain on the Pi: `/home/pi/Documents/Brain`
- Dashboard: `http://<pi-ip>:4200` (backend on port `5005`)
- Brain repo: `https://github.com/TraianRos/Brain.git`, branch `master`
- Firmware repo: `https://github.com/TraianRos/Embedded_Platform.git`, branch `master`

The dashboard finds the backend through the address in the browser's address
bar, so the Pi can change networks or IPs without any code change.

---

## 1. Updating Brain

### Normal update (from the dashboard)

1. Settings → **Software & Firmware** → **Brain Software**.
2. Check that the source (top right of the card) is `TraianRos/Brain` and the
   branch is `master`. Change it with the pencil icon if needed.
3. **Check** → **Pull Update**.
4. Restart the car (`sudo reboot`) so the new code is loaded.
5. If the dashboard says dependencies changed, install them before restarting:

   ```bash
   cd ~/Documents/Brain
   .venv/bin/pip install -r requirements.txt
   (cd src/dashboard/frontend && npm install --legacy-peer-deps)
   ```

If the card offers **Discard local changes & update**, someone edited files on
the Pi. Look at `git status` on the Pi first: that button throws those edits away.

### Manual update over SSH

Use this when the dashboard can't update (for example on a Pi still running an
old Brain without the Software & Firmware card).

Stop the dashboard and Brain first. `ng serve` rewrites files under
`src/dashboard/frontend` while it runs, and those edits block `git pull`.

```bash
cd ~/Documents/Brain
sudo systemctl stop angular-dashboard brain-monitor
pkill -f "ng serve"; pkill -f "main.py"; sleep 2

git stash                    # keep local edits, just in case
git remote set-url origin https://github.com/TraianRos/Brain.git
git pull --ff-only origin master && git submodule update --init --recursive && git log --oneline -1
```

Continue only if the last line shows the expected commit:

```bash
.venv/bin/pip install -r requirements.txt && \
(cd src/dashboard/frontend && npm install --legacy-peer-deps) && \
(cd services/brain-autostart && bash install.sh) && \
(cd services/angular-autostart && bash install.sh) && \
sudo reboot
```

Notes:

- No `.venv` yet? Create it with access to the system's camera packages:
  `python3 -m venv --system-site-packages .venv`.
- Run each `install.sh` from its own folder (as above). The angular one
  looks for its files in the current directory.
- `pip` may warn that `pyopenssl requires cryptography<45`. Brain doesn't use
  pyOpenSSL, so you can ignore it.

---

## 2. Flashing the Nucleo firmware

### Before you start

- **Connect the car battery.** The ST-LINK part of the Nucleo is powered from the
  Pi's USB, but the STM32F401 itself needs the car's power. Without it the
  programmer can't see the chip (`chipid: 0x000`, `Failed to enter SWD mode`)
  and the `NOD_F401RE` USB drive shows up as only ~32–40 KB.
- Install the flashing tool once: `sudo apt install -y stlink-tools`.

### Get the firmware file

Either download it from the dashboard (**Nucleo Firmware** → **Check** →
**Download Update**), which saves it to
`~/Documents/Brain/runtime/firmware/robot_car.bin`, or copy a `.bin` you built
yourself to the Pi.

The **LOCAL** value on the Nucleo Firmware card is the version of that
downloaded file, **not** what runs on the Nucleo. "Firmware is up to date"
means the file on the Pi is up to date. Nothing is flashed automatically.

### Flash it

```bash
F=~/Documents/Brain/runtime/firmware/robot_car.bin

st-info --probe                                   # must show chipid 0x433, flash 524288
st-flash --connect-under-reset erase
st-flash --connect-under-reset --reset write $F 0x08000000
```

Success ends with `Flash written and verified! jolly good!` and the Nucleo
restarts by itself. Then check in the dashboard that Nucleo data comes in
(battery level, KL changes). If it doesn't, unplug and replug the Nucleo's USB
cable or reboot the Pi.

Always run the `erase` step. A plain `write` on a board that is running the
old firmware can fail halfway with `Flash loader run error`, which leaves the
board with no firmware until a full write succeeds.

### Why not the dashboard's Flash button (or copying to the USB drive)?

The dashboard's **Flash** button copies the `.bin` to the Nucleo's USB drive at
`/media/pi/NOD_F401RE`. On the Pi that drive isn't mounted automatically,
so the button reports "Nucleo board not detected". You can mount it by hand
(`udisksctl mount -b /dev/sda`). It's still not reliable: if the chip isn't
powered, the drive is too small for the firmware ("No space left on device").
Every failed copy also resets the board and unmounts the drive again. Use
`st-flash`.

### Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| `chipid: 0x000`, `Failed to enter SWD mode` | STM32 not powered, or the CN2 jumpers (next to the Nucleo's USB) are missing | Connect the car battery; check that both CN2 jumpers are in place |
| `NOD_F401RE` is 32–40 KB in `lsblk` | Same as above | Same as above |
| `Flash loader run error` | Old firmware still running while flashing | Run `st-flash --connect-under-reset erase`, then write again |
| `Nucleo board not detected` (dashboard) | USB drive not mounted | Use `st-flash` instead |
| `No space left on device` (dashboard) | STM32 not powered, so the drive is tiny | Connect the battery; use `st-flash` |

---

## 3. Applying a new speed/steering calibration

Calibration values live in the firmware source, not on the Pi. A calibration
only reaches the car through a firmware rebuild:

1. Dashboard → Settings → **Speed and Steer Calibration**. Put the car in
   **KL 30** first: the Nucleo refuses calibration runs otherwise.
2. Do every run, enter the measurements, then press **Save & Download**. The
   browser downloads a zip with `source/drivers/steeringmotor.cpp` and
   `source/drivers/speedingmotor.cpp`.
3. Copy both files over the ones in `Embedded_Platform/source/drivers/`.
4. Rebuild the firmware with Mbed CLI 2, from `Embedded_Platform/`:
   `mbed-tools compile -m NUCLEO_F401RE -t GCC_ARM`. The result is
   `cmake_build/NUCLEO_F401RE/develop/GCC_ARM/robot_car.bin`. Toolchain setup
   is in the official BFMC documentation.
5. Commit and push the drivers and the new `robot_car.bin` to the
   Embedded_Platform fork.
6. On the Pi, download the new `robot_car.bin` (dashboard **Nucleo Firmware**
   card, with its source set to `TraianRos/Embedded_Platform`) and flash it as
   in [section 2](#2-flashing-the-nucleo-firmware).

The generator starts from templates in `runtime/calibration/templates/`. They
must match the current drivers in Embedded_Platform, except for the default
steering limits. `tests/test_calibration.py` fails if they drift apart.
If you change `steeringmotor.cpp` or `speedingmotor.cpp` in the firmware, copy
the change into the templates too.
