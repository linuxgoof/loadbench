# LoadBench

A per-case reloading log for a whole brass lot, on one screen, with the Creedmoor TRX-925 scale built in. Built from [trx925](https://github.com/linuxgoof/trx925); its data feeds [BarrelBook](https://github.com/linuxgoof/barrelbook).

## How cases are named

Every case gets an ID from its ammo-box position: `B1-001` … `B4-097` (box number, then slot). Slot 1 is bottom left, rows run left to right, going up. IDs are reassigned each cycle after tumbling, and you fire in slot order.

## Screen

- **Process bar**: the whole cycle in order (0 fired ref … 9 seat). Click a step for what to do and the target, and mark it done for this firing.
- **Step cards**: Size (headspace, sized neck OD, case length), Prime (primer depth), Charge (live scale), Seat (CBTO, loaded neck OD, runout). Each card keeps its own place in the lot, so you can run the whole lot through one step at a time.
- **Sampling**: sampled fields are measured on every Nth case; the card jumps to the next sample case after Save.
- **Charge**: READY / OVER / UNDER alerts; lifting the cup logs the charge to the next case. Charges far from the target (check weights) are logged without a case ID.
- **Flags**: shoulder bump out of range, neck tension out of range, length over trim-to, and readings far from the lot median.
- **Box grid**: click a slot, or a B1/B2/… box button, and every step moves to that case.
- **Stay on case**: tick it to keep every step on the same brass after saving, for taking one case through every step. Leave it off to run the whole lot through one step at a time.
- **Undo last**, **Lot…** (lot ID, case count, box size, firing #, load ID, fired ref, sample interval, trim-to, tools), **Settings…** (scale and debug log).

## Screenshot

![LoadBench main screen](screenshots/main.png)

## Install (Ubuntu / Debian)

```
sudo apt install python3-tk python3-serial
python3 loadbench.py            # --sim for a fake scale, --debug, --version
```

## Data

Plain CSV, nothing goes online: `~/loadbench/charges.csv`, `measurements.csv`, `lot.json`, `debug.csv`.
