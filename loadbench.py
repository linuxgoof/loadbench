#!/usr/bin/env python3
"""loadbench.py - per-case reloading log for a whole brass lot, on one screen,
with the Creedmoor TRX-925 scale built in.

Every case in the lot gets an ID from its ammo-box position: B1-001 ... B4-097
(box 1-N, slot 1-box size; slot 1 = bottom left, rows left to right, going up).

The screen shows the whole process left to right, each step with its own next case:
  1 SIZE    headspace sized (shoulder bump = fired ref - sized), sized neck OD
            (after the mandrel), case length (flags anything over trim-to)
  2 PRIME   primer depth
  3 CHARGE  live scale: READY/OVER/UNDER alerts; lifting the cup logs the charge to
            the next case. Charges outside +/- "Case ID window" of Target (check
            weights) are logged without an ID.
  4 SEAT    CBTO every case, loaded neck OD on sample cases (neck tension = loaded -
            sized), runout optional
Size and Prime are sampled: Save jumps to the next sample case (every Nth). Fill
what you have; Enter moves to the next field; Enter on the last field or "Save
case" saves. Blank fields are skipped. Values far from the lot median get flagged.

Across the top, the process bar shows the whole cycle in order (0 fired ref ...
9 seat): green = marked done for this firing, yellow = readings coming in,
blue = next, gray = doesn't apply this firing (anneal before "anneal from
firing"). Click a step for what to do, what to measure and the target, and
"Mark done" when the whole lot is through it. Each firing has its own marks.

Below: every entry from every step, Undo last, and the box grid for the step you
are working in (click a slot or a box button and every step moves there; "Stay on case
after save" keeps every step on that case until you pick another). Lot… holds lot ID, case count, box
size, firing #, load ID, fired ref, sample interval, trim-to and the tools used;
"Start next firing cycle" warns if cases were left behind. Settings… holds the
scale settings and the debug log.

Data (plain CSV, nothing goes online): ~/loadbench/charges.csv,
~/loadbench/measurements.csv, ~/loadbench/lot.json, ~/loadbench/debug.csv

Install (Ubuntu):  sudo apt install python3-tk python3-serial
Run:               python3 loadbench.py        (--sim for a fake scale, --debug)
"""
import argparse, collections, csv, json, math, os, queue, random, re, shutil, statistics
import struct, subprocess, sys, tempfile, threading, time, wave
from datetime import datetime
import tkinter as tk
import tkinter.font as tkfont
from tkinter import ttk, messagebox, simpledialog

__version__ = "0.6.3"

NUMBER = re.compile(r"[-+]?\s*\d+\.\d+")
# Normal TRX output has 2 decimals ("+0031.80 GN"). While the scale's own CAL
# routine runs it sends a frozen placeholder with 3 decimals ("-000.000 GN").
SCALE_CAL = re.compile(r"[-+]?\s*\d+\.\d{3}\b")


def parse_weight(line):
    m = NUMBER.search(line)
    return float(m.group().replace(" ", "")) if m else None


# ---------------------------------------------------------------- data sources
def serial_reader(port, baud, q, stop, holder):
    try:
        import serial
    except ImportError:
        q.put(("error", "pyserial is missing: sudo apt install python3-serial"))
        return
    try:
        s = serial.Serial(port, baud, bytesize=8, parity="N", stopbits=1, timeout=0.5)
    except Exception as e:
        q.put(("error", f"Can't open {port}: {e}"))
        return
    holder["port"] = s
    with s:
        while not stop.is_set():
            try:
                line = s.readline().decode("ascii", "replace").strip()
            except Exception as e:
                q.put(("error", f"Serial read failed: {e}"))
                return
            if line:
                q.put(("line", time.monotonic(), line))


def sim_reader(q, stop):
    """Fake TRX: ~4 value updates/sec, each line repeated ~7x (like the real scale)."""
    cup = 133.27

    def emit(w, secs):
        end = time.monotonic() + secs
        while time.monotonic() < end and not stop.is_set():
            line = f"{'+' if w >= 0 else '-'}{abs(w):07.2f} GN"
            for _ in range(7):
                q.put(("line", time.monotonic(), line))
                time.sleep(1 / 29)

    while not stop.is_set():
        w = 0.0
        emit(w, 2)
        throw = random.uniform(30.6, 31.2)
        for step in range(8):                       # thrown charge lands
            emit(throw * (step + 1) / 8, 0.25)
        w = throw
        emit(w, 1)
        final = 31.80 + random.choice([-0.02, 0, 0, 0, 0.02])
        while w < final - 0.001:                    # trickle
            w = round(min(final, w + random.choice([0.02, 0.02, 0.04])), 2)
            emit(w, 0.25)
            if random.random() < 0.03:
                emit(w, 2.0)                        # a pause mid-trickle
        emit(w, random.uniform(2.5, 4))
        emit(-cup, 3)                               # cup lifted, charge dumped
        emit(round(random.choice([0.0, 0.0, 0.02, -0.02]), 2), 0.5)



def make_wav(path, tones, rate=22050):
    """tones: list of (freq_hz, seconds); freq 0 = silence."""
    frames = bytearray()
    for freq, secs in tones:
        n = int(rate * secs)
        for i in range(n):
            env = min(1.0, i / 200, (n - i) / 200)          # soften clicks
            v = 0.5 * env * math.sin(2 * math.pi * freq * i / rate) if freq else 0.0
            frames += struct.pack("<h", int(v * 32767))
    with wave.open(path, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(bytes(frames))


class Sounds:
    def __init__(self, root):
        self.root = root
        self.dir = tempfile.mkdtemp(prefix="trx_gui_")
        self.files = {}
        for name, tones in {"ready": [(1400, 0.09), (0, 0.07), (1400, 0.09)],
                            "over": [(380, 0.45)],
                            "cal": [(1000, 0.06)]}.items():
            path = os.path.join(self.dir, name + ".wav")
            make_wav(path, tones)
            self.files[name] = path
        self.player = next(([c] + extra for c, extra in (("paplay", []), ("pw-play", []), ("aplay", ["-q"]))
                            if shutil.which(c)), None)

    def play(self, name):
        if self.player:
            try:
                subprocess.Popen(self.player + [self.files[name]],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                return
            except OSError:
                pass
        self.root.bell()

    def cleanup(self):
        shutil.rmtree(self.dir, ignore_errors=True)



# ================================================================ data / lot
DATA_DIR = os.path.expanduser("~/loadbench")
CONFIG = os.path.expanduser("~/.config/loadbench.json")
LOT_FILE = os.path.join(DATA_DIR, "lot.json")
CHARGES = os.path.join(DATA_DIR, "charges.csv")
MEASURES = os.path.join(DATA_DIR, "measurements.csv")
DEBUG_LOG = os.path.join(DATA_DIR, "debug.csv")

CHARGE_HEADER = ["timestamp", "lot", "firing", "load_id", "case_id", "weight_gr", "target_gr",
                 "delta_gr", "plateau_avg_gr", "plateau_s", "scale_gr", "zero_offset_gr", "raw"]
MEASURE_HEADER = ["timestamp", "lot", "firing", "load_id", "case_id", "step", "measurement",
                  "value_in", "flag", "tool"]
DEBUG_HEADER = ["time", "event", "raw", "scale_gr", "net_gr", "offset_gr", "held_s", "settled"]

# The loading process, in order. Each measured field: (name, hint, outlier threshold in
# inches vs the lot median, sampled?). Sampled fields are meant for every Nth case.
STEPS = [
    {"key": "Size", "title": "1  SIZE", "sample": True, "fields": [
        ("Headspace sized", "tool:headspace", 0.001, True),
        ("Sized neck OD", "after mandrel", 0.001, True),
        ("Case length", "trim-to", 0.003, True)]},
    {"key": "Prime", "title": "2  PRIME", "sample": True, "fields": [
        ("Primer depth", "", 0.001, True)]},
    {"key": "Charge", "title": "3  CHARGE"},
    {"key": "Seat", "title": "4  SEAT", "sample": False, "fields": [
        ("CBTO", "tool:cbto", 0.002, False),
        ("Loaded neck OD", "sample cases", 0.001, True),
        ("Runout", "optional", 0.002, False)]},
]
STEP = {s["key"]: s for s in STEPS}
FIELD_STEP = {f[0]: s["key"] for s in STEPS for f in s.get("fields", [])}
TOL = {f[0]: f[2] for s in STEPS for f in s.get("fields", [])}
BUMP_OK = (0.0005, 0.0025)       # shoulder bump / neck tension outside this get flagged
TENSION_OK = (0.0005, 0.0025)

# The whole cycle in order: (number, short name, what to do, what to measure / target, how it
# shows progress). Progress "field:X" counts sample readings of X; "charge" counts charges;
# "fired_ref" is done once the Lot has a fired ref. Every step can be marked done for the lot.
PROCESS = [
    (0, "Fired ref", "Before sizing: measure a few FIRED cases through the headspace bushing, average "
                     "them, and enter it as Fired ref in Lot…", "Bump = fired ref − sized", "fired_ref"),
    (1, "Clean", "Deprime and clean the whole lot (your usual tumble).", "—", ""),
    (2, "Anneal", "Anneal the whole lot.", "—", "anneal"),
    (3, "FL size", "Full-length size every case.", "Headspace sized on sample cases (Size card); "
                   "bump target 0.001–0.002", "field:Headspace sized"),
    (4, "Mandrel", "Run the expander mandrel on every case.", "Sized neck OD on sample cases (Size card), "
                   "AFTER the mandrel", "field:Sized neck OD"),
    (5, "Trim", "Trim to trim-to, chamfer and deburr.", "Case length on sample cases (Size card); "
                "flags anything over trim-to", "field:Case length"),
    (6, "Lube off", "Clean the sizing lube off.", "—", ""),
    (7, "Prime", "Prime every case.", "Primer depth on sample cases (Prime card)", "field:Primer depth"),
    (8, "Charge", "Charge every case on the scale (Charge card).", "Charge weight, automatic; "
                  "target in the Charge card", "charge"),
    (9, "Seat", "Seat every case.", "CBTO every case; loaded neck OD on the same sample cases "
                "(Seat card); tension target 0.0015–0.002", "field:CBTO"),
]

LOT_DEFAULTS = {"lot": "LOT-1", "cases": 100, "box_size": 100, "firing": 1, "load_id": "",
                "cursor": {}, "fired_ref": "", "sample_every": 20, "trim_to": "",
                "tool_headspace": "", "tool_cbto": "", "anneal_from": 3, "process": {}}
CFG_DEFAULTS = {"port": "/dev/ttyUSB0", "baud": 9600, "settle": 1.5, "min": 5.0,
                "target": 0.0, "kernel": 0.02, "id_window": 0.5, "zero_win": 0.10,
                "auto_zero": True, "sound": True, "stay": False}


def load_json(path, defaults):
    d = json.loads(json.dumps(defaults))
    try:
        d.update(json.load(open(path)))
    except Exception:
        pass
    return d


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, path)


def case_id(idx, box_size):
    return f"B{idx // box_size + 1}-{idx % box_size + 1:03d}"


def parse_case_id(text, box_size):
    m = re.fullmatch(r"\s*[Bb]?(\d+)\s*-\s*(\d+)\s*", text)
    if not m:
        return None
    box, slot = int(m.group(1)), int(m.group(2))
    if box < 1 or not 1 <= slot <= box_size:
        return None
    return (box - 1) * box_size + slot - 1


def short(x):
    """0.0017 -> .0017, -0.0012 -> -.0012 (fits the narrow cards)."""
    return f"{x:.4f}".replace("0.", ".", 1)


def check_header(path, header):
    """Move a CSV written by an older version aside, so columns never get mixed."""
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return None
    with open(path, newline="") as f:
        head = next(csv.reader(f), [])
    if head == header:
        return None
    old = path.replace(".csv", f"-old-{datetime.now():%Y%m%d-%H%M%S}.csv")
    os.replace(path, old)
    return old


def append_row(path, header, row):
    """Append one row; returns the file offset before it (for Undo)."""
    new = not os.path.exists(path) or os.path.getsize(path) == 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", newline="") as f:
        if new:
            csv.writer(f).writerow(header)
        f.flush()
        start = f.tell()
        csv.writer(f).writerow(row)
    return start


# ================================================================ app
class App:
    def __init__(self, root, args):
        self.root, self.args = root, args
        self.cfg = load_json(CONFIG, CFG_DEFAULTS)
        self.lot = load_json(LOT_FILE, LOT_DEFAULTS)
        moved = [p for p in (check_header(CHARGES, CHARGE_HEADER), check_header(MEASURES, MEASURE_HEADER)) if p]
        self.q, self.stop, self.thread = queue.Queue(), threading.Event(), None
        # scale state
        self.value = self.since = self.last_rx = self.scale_w = None
        self.raw = ""
        self.settled_done = False
        self.offset = 0.0
        self.zero_armed = True
        self.pending = None
        self.alert = self._last_alert = None
        self.scale_cal = False
        self.skip_until_lift = False
        self.history = collections.deque(maxlen=29 * 120)
        self.debug_f = self.debug_w = None
        self.sounds = Sounds(root)
        self.undo_stack = []          # (path, start offset, station, cursor before, n rows, label)
        self.session_w = []
        self.active = "Charge"        # step the grid shows

        root.title(f"LoadBench v{__version__}")
        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self.v = {}
        self.build()
        self.refresh_all()
        self.root.after(50, self.tick)
        self.root.after(1000, self.flush_debug)
        if args.debug:
            self.debug.set(True)
            self.toggle_debug()
        if args.sim:
            self.connect()
        if moved:
            messagebox.showinfo("Older data moved aside",
                                "These files were from an older LoadBench with different columns and were "
                                "renamed so nothing gets mixed:\n\n" + "\n".join(moved))

    # ------------------------------------------------------------ helpers
    def num(self, key, fallback):
        try:
            return float(self.v[key].get())
        except (tk.TclError, ValueError, KeyError):
            return fallback

    def box(self):
        return int(self.lot["box_size"])

    def cases(self):
        return int(self.lot["cases"])

    def station(self, step):
        return "charge" if step == "Charge" else "step:" + step

    def cursor_key(self, station):
        # each lot + firing keeps its own place, so switching lots or firings starts at B1-001
        return f"{self.lot['lot']}/{self.lot['firing']}/{station}"

    def cursor(self, station):
        return int(self.lot["cursor"].get(self.cursor_key(station), 0))

    def set_cursor(self, station, idx):
        self.lot["cursor"][self.cursor_key(station)] = max(0, min(int(idx), self.cases()))
        save_json(LOT_FILE, self.lot)

    def lot_done(self, idx):
        return idx >= self.cases()

    def sample_n(self):
        try:
            return max(1, int(self.lot.get("sample_every", 20)))
        except (TypeError, ValueError):
            return 20

    def is_sample(self, idx):
        return idx % self.sample_n() == 0

    def tool(self, key):
        return self.lot.get("tool_" + key, "") or ""

    # ------------------------------------------------------------ layout
    def build(self):
        r = self.root
        r.columnconfigure(0, weight=1)
        r.rowconfigure(3, weight=1)
        lh = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        st = ttk.Style()
        st.configure("Treeview", rowheight=int(lh * 1.5))
        st.configure("Treeview.Heading", padding=(4, int(lh * 0.25)))
        self.build_settings_vars()

        # --- top bar: scale readout + lot summary
        top = tk.Frame(r, bg="#222")
        top.grid(row=0, column=0, sticky="ew")
        top.columnconfigure(0, weight=1)
        self.weight_lbl = tk.Label(top, text="--.--", font=("DejaVu Sans Mono", 48, "bold"),
                                   bg="#222", fg="#888", anchor="e", padx=12)
        self.weight_lbl.grid(row=0, column=0, sticky="ew")
        self.next_lbl = tk.Label(top, text="", font=("DejaVu Sans Mono", 24, "bold"), bg="#222",
                                 fg="#8ab4ff", padx=12)
        self.next_lbl.grid(row=0, column=1)
        info = tk.Frame(top, bg="#222", padx=12)
        info.grid(row=0, column=2, sticky="e")
        self.lot_head = tk.Label(info, text="", font=("DejaVu Sans", 12, "bold"), bg="#222", fg="white",
                                 justify="right")
        self.lot_head.pack(anchor="e")
        btns = tk.Frame(info, bg="#222")
        btns.pack(anchor="e", pady=(4, 0))
        ttk.Button(btns, text="Lot…", command=self.show_lot, takefocus=False).pack(side="left", padx=2)
        ttk.Button(btns, text="Settings…", command=self.show_settings, takefocus=False).pack(side="left", padx=2)
        self.conn_btn = ttk.Button(btns, text="Connect", command=self.toggle_connect, takefocus=False)
        self.conn_btn.pack(side="left", padx=2)
        self.status_lbl = tk.Label(r, text="NOT CONNECTED", font=("DejaVu Sans", 14, "bold"),
                                   bg="#444", fg="white", pady=3)
        self.status_lbl.grid(row=1, column=0, sticky="new")
        self.delta_lbl = tk.Label(top, text="", font=("DejaVu Sans Mono", 14), bg="#222", fg="#ccc")
        self.delta_lbl.grid(row=1, column=0, sticky="e", padx=12)
        self.bar = ttk.Progressbar(top, maximum=100)
        self.bar.grid(row=2, column=0, columnspan=3, sticky="ew")

        # --- body: step cards across, then log + grid
        body = ttk.Frame(r, padding=(6, 4, 6, 4))
        body.grid(row=3, column=0, sticky="nsew")
        self.build_process(r)
        body.columnconfigure(0, weight=1)
        body.rowconfigure(1, weight=1)
        cards = ttk.Frame(body)
        cards.grid(row=0, column=0, columnspan=2, sticky="ew")
        self.cards = {}
        for i, s in enumerate(STEPS):
            cards.columnconfigure(i, weight=1, uniform="cards")
            if s["key"] == "Charge":
                self.build_charge_card(cards, i, s)
            else:
                self.build_step_card(cards, i, s)

        bottom = ttk.Frame(body)
        bottom.grid(row=1, column=0, sticky="nsew", pady=(6, 0))
        bottom.columnconfigure(0, weight=1)
        bottom.rowconfigure(1, weight=1)
        bar = ttk.Frame(bottom)
        bar.grid(row=0, column=0, sticky="ew")
        ttk.Label(bar, text="Recent entries (all steps)", font=("DejaVu Sans", 11, "bold")).pack(side="left")
        ttk.Button(bar, text="Undo last", command=self.undo, takefocus=False).pack(side="right")
        self.log_tv = ttk.Treeview(bottom, columns=("time", "step", "case", "field", "val", "flag"),
                                   show="headings", height=6)
        for key, title, w in (("time", "Time", 80), ("step", "Step", 70), ("case", "Case", 80),
                              ("field", "Field", 140), ("val", "Value", 90), ("flag", "Flag / note", 200)):
            self.log_tv.heading(key, text=title)
            self.log_tv.column(key, width=w, anchor="e" if key in ("val",) else "w")
        self.log_tv.tag_configure("flag", foreground="#c62828")
        self.log_tv.grid(row=1, column=0, sticky="nsew")
        self.build_grid(body)
        ttk.Label(r, text=f"LoadBench v{__version__}   ·   data: {DATA_DIR}", foreground="#888").grid(
            row=4, column=0, sticky="e", padx=8, pady=(0, 2))
        self.build_lot_window()
        self.build_settings_window()

    def card_frame(self, parent, col, s):
        f = tk.Frame(parent, bd=2, relief="groove", padx=6, pady=4)
        f.grid(row=0, column=col, sticky="nsew", padx=3)
        f.bind("<Button-1>", lambda e, k=s["key"]: self.set_active(k))
        title = tk.Label(f, text=s["title"], font=("DejaVu Sans", 13, "bold"), anchor="w")
        title.grid(row=0, column=0, columnspan=4, sticky="w")
        title.bind("<Button-1>", lambda e, k=s["key"]: self.set_active(k))
        head = tk.Frame(f)
        head.grid(row=1, column=0, columnspan=4, sticky="w", pady=(2, 4))
        case = tk.Label(head, text="", font=("DejaVu Sans Mono", 20, "bold"), fg="#3d5a99")
        case.pack(side="left")
        st = self.station(s["key"])
        ttk.Button(head, text="◀", width=2, takefocus=False,
                   command=lambda k=s["key"]: self.step(k, -1)).pack(side="left", padx=(8, 1))
        ttk.Button(head, text="▶", width=2, takefocus=False,
                   command=lambda k=s["key"]: self.step(k, 1)).pack(side="left", padx=1)
        ttk.Button(head, text="Go…", width=4, takefocus=False,
                   command=lambda k=s["key"]: self.goto_case(k)).pack(side="left", padx=1)
        note = tk.Label(f, text="", font=("DejaVu Sans", 10, "bold"), fg="#8a6d00", anchor="w")
        note.grid(row=2, column=0, columnspan=4, sticky="w")
        card = {"frame": f, "title": title, "case": case, "note": note, "station": st}
        self.cards[s["key"]] = card
        return f, card

    def build_step_card(self, parent, col, s):
        f, card = self.card_frame(parent, col, s)
        card["rows"] = {}
        names = [x[0] for x in s["fields"]]
        for i, (name, hint, tol, sampled) in enumerate(s["fields"], start=3):
            lbl = tk.Label(f, text=name, font=("DejaVu Sans", 10, "bold"), anchor="w")
            lbl.grid(row=i, column=0, sticky="w")
            e = tk.Entry(f, font=("DejaVu Sans Mono", 14), width=7, justify="right")
            e.grid(row=i, column=1, sticky="w", padx=4, pady=1)
            j = i - 3
            e.bind("<Return>", lambda ev, k=s["key"], j=j: self.enter(k, j))
            e.bind("<KP_Enter>", lambda ev, k=s["key"], j=j: self.enter(k, j))
            e.bind("<FocusIn>", lambda ev, k=s["key"]: self.set_active(k))
            cell = tk.Frame(f)                     # recorded value, with bump/tension/TRIM under it
            cell.grid(row=i, column=2, sticky="w")
            rec = tk.Label(cell, text="", font=("DejaVu Sans Mono", 9), fg="#555", anchor="w", pady=0)
            rec.pack(anchor="w")
            calc = tk.Label(cell, text="", font=("DejaVu Sans Mono", 9, "bold"), anchor="w", pady=0)
            calc.pack(anchor="w")
            card["rows"][name] = {"label": lbl, "entry": e, "rec": rec, "calc": calc,
                                  "sampled": sampled, "hint": hint}
        bot = tk.Frame(f)
        bot.grid(row=3 + len(names), column=0, columnspan=4, sticky="ew", pady=(4, 0))
        ttk.Button(bot, text="Save case ▶", takefocus=False,
                   command=lambda k=s["key"]: self.save_case(k)).pack(side="left")
        card["mode"] = tk.Label(bot, text="", fg="#555", font=("DejaVu Sans", 9))
        card["mode"].pack(side="left", padx=6)
        card["hints"] = tk.Label(f, text="", fg="#666", font=("DejaVu Sans", 9), anchor="w", justify="left")
        card["hints"].grid(row=4 + len(names), column=0, columnspan=4, sticky="w")

    def build_charge_card(self, parent, col, s):
        f, card = self.card_frame(parent, col, s)
        row = tk.Frame(f)
        row.grid(row=3, column=0, columnspan=4, sticky="w")
        ttk.Label(row, text="Target gr").pack(side="left")
        ttk.Spinbox(row, textvariable=self.v["target"], from_=0, to=200, increment=0.02, width=7,
                    format="%.2f", takefocus=False).pack(side="left", padx=4)
        self.logging = tk.BooleanVar(value=True)
        ttk.Checkbutton(f, text="Logging ON", variable=self.logging, takefocus=False).grid(
            row=4, column=0, columnspan=4, sticky="w", pady=2)
        self.charge_stats = tk.Label(f, text="", font=("DejaVu Sans Mono", 10), anchor="w", justify="left")
        self.charge_stats.grid(row=5, column=0, columnspan=4, sticky="w")
        tk.Label(f, text="Lift the cup to log the charge\nto the case shown.", fg="#666",
                 font=("DejaVu Sans", 9), justify="left").grid(row=6, column=0, columnspan=4, sticky="w")

    # --- process bar
    def build_process(self, r):
        f = ttk.Frame(r, padding=(6, 4, 6, 0))
        f.grid(row=2, column=0, sticky="ew")
        chips = ttk.Frame(f)
        chips.pack(fill="x")
        self.chips = {}
        for n, name, *_ in PROCESS:
            c = tk.Label(chips, text="", font=("DejaVu Sans", 10, "bold"), relief="solid", bd=1,
                         padx=6, pady=3, cursor="hand2")
            c.pack(side="left", padx=2, expand=True, fill="x")
            c.bind("<Button-1>", lambda e, n=n: self.select_process(n))
            self.chips[n] = c
        line = ttk.Frame(f)
        line.pack(fill="x", pady=(3, 0))
        self.proc_text = tk.Label(line, text="", anchor="w", justify="left", font=("DejaVu Sans", 10))
        self.proc_text.pack(side="left", fill="x", expand=True)
        self.proc_btn = ttk.Button(line, text="Mark done", takefocus=False, command=self.toggle_process)
        self.proc_btn.pack(side="right")
        self.proc_sel = None            # None = follow the next step

    def proc_marks(self):
        return self.lot.setdefault("process", {}).setdefault(str(self.lot["firing"]), {})

    def proc_applies(self, kind):
        if kind == "anneal":
            try:
                return int(self.lot.get("firing", 1)) >= int(self.lot.get("anneal_from") or 0)
            except (TypeError, ValueError):
                return True
        return True

    def proc_state(self, done):
        """step number -> (state, progress text). state: done / active / todo / na."""
        marks, cases, out = self.proc_marks(), self.cases(), {}
        for n, name, what, measure, kind in PROCESS:
            prog = ""
            if kind.startswith("field:"):
                k = len(done.get('field:' + kind[6:], ()))
                prog = f"({k})" if k else ""
            elif kind == "charge":
                prog = f"{len(done.get('Charge', ()))}/{cases}"
            elif kind == "fired_ref":
                prog = "set" if self.fired_ref() is not None else ""
            if str(n) in marks:
                st = "done"
            elif not self.proc_applies(kind):
                st = "na"
            elif (kind == "fired_ref" and self.fired_ref() is not None) or (prog and prog != f"0/{cases}"):
                st = "active"
            else:
                st = "todo"
            out[n] = (st, prog)
        return out

    def next_process(self, states):
        for n, *_ in PROCESS:
            if states[n][0] in ("todo", "active"):
                return n
        return None

    def select_process(self, n):
        self.proc_sel = n
        self.refresh_all()

    def toggle_process(self):
        n = self.proc_shown
        if n is None:
            return
        marks = self.proc_marks()
        name = PROCESS[n][1]
        if str(n) in marks:
            if not messagebox.askyesno("Process", f"Un-mark step {n} ({name}) for firing #{self.lot['firing']}?"):
                return
            del marks[str(n)]
            self.dbg(f"PROCESS_UNMARK {n} {name}")
        else:
            marks[str(n)] = datetime.now().isoformat(timespec="minutes")
            self.dbg(f"PROCESS_DONE {n} {name}")
            self.proc_sel = None            # move on to the next step
        save_json(LOT_FILE, self.lot)
        self.refresh_all()

    def refresh_process(self, done):
        states = self.proc_state(done)
        nxt = self.next_process(states)
        colors = {"done": ("#8fcf8f", "#1d4d1d"), "active": ("#fff1b8", "#7a5c00"),
                  "todo": ("#f4f4f4", "#555"), "na": ("#ddd", "#999")}
        for n, name, *_ in PROCESS:
            st, prog = states[n]
            bg, fg = ("#2f6fdf", "white") if (n == nxt and st != "done") else colors[st]
            mark = {"done": " ✓", "na": " –"}.get(st, "")
            extra = f" {prog}" if prog and st != "na" and PROCESS[n][4] != "fired_ref" else ""
            self.chips[n].config(text=f"{n} {name}{mark}{extra}", bg=bg, fg=fg,
                                 relief="sunken" if n == self.proc_sel else "solid")
        shown = self.proc_sel if self.proc_sel is not None else nxt
        self.proc_shown = shown
        if shown is None:
            self.proc_text.config(text=f"Every step is marked done for firing #{self.lot['firing']}. "
                                       "Lot… → Start next firing cycle when the lot is shot.")
            self.proc_btn.config(state="disabled", text="Mark done")
            return
        n, name, what, measure, kind = PROCESS[shown]
        st = states[shown][0]
        when = self.proc_marks().get(str(shown))
        text = f"Step {n} · {name}:  {what}"
        if kind == "anneal" and st == "na":
            text += f"   (not this firing: annealing starts at firing #{self.lot.get('anneal_from')})"
        if measure != "—":
            text += f"\n      Measure: {measure}"
        if when:
            text += f"\n      Marked done {when.replace('T', ' ')}"
        self.proc_text.config(text=text)
        self.proc_btn.config(state="normal", text="Un-mark" if when else "Mark done")

    # --- box grid
    GRID_COLS = 10

    def build_grid(self, parent):
        f = ttk.Frame(parent, padding=(8, 6, 0, 0))
        f.grid(row=1, column=1, sticky="n")
        self.grid_title = tk.Label(f, text="", font=("DejaVu Sans", 12, "bold"))
        self.grid_title.pack(anchor="w")
        self.box_bar = ttk.Frame(f)
        self.box_bar.pack(anchor="w", pady=(2, 0))
        self.box_btns_for = None
        ttk.Checkbutton(self.box_bar, text="Stay on case", variable=self.v["stay"],
                        takefocus=False).pack(side="right", padx=(10, 0))
        sel = ttk.Frame(f)
        sel.pack(anchor="w", pady=(2, 4))
        self.grid_sel = tk.StringVar(value=self.active)
        for s in STEPS:
            ttk.Radiobutton(sel, text=s["key"], value=s["key"], variable=self.grid_sel, takefocus=False,
                            command=lambda: self.set_active(self.grid_sel.get())).pack(side="left")
        lh = tkfont.nametofont("TkDefaultFont").metrics("linespace")
        self.cell = max(22, int(lh * 1.45))
        self.label_w = int(self.cell * 1.2)
        self.grid_cv = tk.Canvas(f, highlightthickness=0, bg=self.root.cget("bg"))
        self.grid_cv.pack()
        self.grid_cv.bind("<Button-1>", self.grid_click)
        key = tk.Frame(f)
        key.pack(anchor="w", pady=(4, 0))
        for text, bg, fg in (("to do", "#f4f4f4", "#666"), ("done", "#8fcf8f", "#1d4d1d"),
                             ("sample", "#fff1b8", "#7a5c00"), ("next", "#2f6fdf", "white")):
            tk.Label(key, text=f" {text} ", bg=bg, fg=fg, relief="solid", bd=1).pack(side="left", padx=(0, 4))
        tk.Label(f, justify="left", fg="#555", text="slot 1 = bottom left · rows L→R, bottom up\n"
                                                    "click a slot: every step moves to that case").pack(anchor="w")

    def draw_box_buttons(self):
        """One button per box; rebuilt when the lot's case count or box size changes."""
        n = -(-self.cases() // self.box())
        if self.box_btns_for == (n, self.box()):
            return
        self.box_btns_for = (n, self.box())
        for w in self.box_bar.winfo_children():
            if not isinstance(w, ttk.Checkbutton):
                w.destroy()
        ttk.Label(self.box_bar, text="Box:").pack(side="left")
        for b in range(n):
            ttk.Button(self.box_bar, text=f"B{b + 1}", width=4, takefocus=False,
                       command=lambda b=b: self.move_all(b * self.box())).pack(side="left", padx=1)

    def move_all(self, g):
        """Put every step on case index g (grid click, box buttons)."""
        g = max(0, min(int(g), self.cases() - 1))
        for st in {self.station(x["key"]) for x in STEPS}:
            self.lot["cursor"][self.cursor_key(st)] = g
        save_json(LOT_FILE, self.lot)
        self.refresh_all()
        if self.active != "Charge":
            self.focus_first(self.active)

    def grid_geom(self):
        box = self.box()
        cols = min(self.GRID_COLS, box)
        return box, cols, -(-box // cols)

    def slot_xy(self, slot, cols, rows):
        r, c = divmod(slot - 1, cols)
        return self.label_w + c * self.cell, (rows - 1 - r) * self.cell

    def draw_grid(self, done):
        self.draw_box_buttons()
        step = self.active
        station = self.station(step)
        box, cols, rows = self.grid_geom()
        cases = self.cases()
        idx = self.cursor(station)
        cur_box = min(idx, cases - 1) // box
        d = done.get(step, set())
        sampled = STEP[step].get("sample", False)
        cv, cs = self.grid_cv, self.cell
        cv.delete("all")
        cv.config(width=self.label_w + cols * cs + 2, height=rows * cs + 2)
        for r in range(rows):
            cv.create_text(self.label_w - 6, (rows - 1 - r) * cs + cs / 2, text=str(r * cols + 1),
                           anchor="e", font=("DejaVu Sans", 8), fill="#555")
        for slot in range(1, box + 1):
            x, y = self.slot_xy(slot, cols, rows)
            g = cur_box * box + slot - 1
            cid = case_id(g, box)
            if g >= cases:
                fill, outline, fg = "#bbb", "#999", "#bbb"
            elif g == idx:
                fill, outline, fg = "#2f6fdf", "#173d82", "white"
            elif cid in d:
                fill, outline, fg = "#8fcf8f", "#4f8f4f", "#1d4d1d"
            elif sampled and self.is_sample(g):
                fill, outline, fg = "#fff1b8", "#b89a2e", "#7a5c00"
            else:
                fill, outline, fg = "#f4f4f4", "#999", "#666"
            cv.create_rectangle(x + 1, y + 1, x + cs - 1, y + cs - 1, fill=fill, outline=outline,
                                width=3 if g == idx else 1)
            cv.create_text(x + cs / 2, y + cs / 2, text=str(slot), fill=fg, font=("DejaVu Sans", 7))
        n_box = sum(1 for c in d if c.startswith(f"B{cur_box + 1}-"))
        self.grid_title.config(text=f"Box B{cur_box + 1} · {STEP[step]['title'].split()[-1].title()} · "
                                    f"{n_box}/{min(box, cases - cur_box * box)}")

    def grid_click(self, e):
        box, cols, rows = self.grid_geom()
        c = int((e.x - self.label_w) // self.cell)
        r = rows - 1 - int(e.y // self.cell)
        if not (0 <= c < cols and 0 <= r < rows):
            return
        slot = r * cols + c + 1
        station = self.station(self.active)
        cur_box = min(self.cursor(station), self.cases() - 1) // box
        g = cur_box * box + slot - 1
        if slot <= box and g < self.cases():
            self.move_all(g)                  # every step moves to this case

    # ------------------------------------------------------------ lot / settings windows
    def popup(self, title):
        w = tk.Toplevel(self.root)
        w.title(title)
        w.withdraw()
        w.protocol("WM_DELETE_WINDOW", w.withdraw)
        w.transient(self.root)
        return w

    def build_lot_window(self):
        w = self.lot_win = self.popup("Lot")
        f = ttk.Frame(w, padding=10)
        f.pack(fill="both", expand=True)
        self.lv = {}
        rows = (("lot", "Lot ID"), ("cases", "Case count"), ("box_size", "Box size"), ("firing", "Firing #"),
                ("load_id", "Load ID"), ("fired_ref", "Fired ref (headspace, fired case)"),
                ("sample_every", "Sample every N cases"), ("trim_to", "Trim-to length"),
                ("tool_headspace", "Headspace tool"), ("tool_cbto", "CBTO tool"),
                ("anneal_from", "Anneal from firing #"))
        for i, (key, label) in enumerate(rows):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="e", padx=4, pady=2)
            self.lv[key] = tk.StringVar(value=self.lot.get(key, ""))
            ttk.Entry(f, textvariable=self.lv[key], width=22).grid(row=i, column=1, sticky="w")
        b = ttk.Frame(f)
        b.grid(row=len(rows), column=1, sticky="w", pady=8)
        ttk.Button(b, text="Save", command=self.save_lot).pack(side="left")
        ttk.Button(b, text="Start next firing cycle…", command=self.next_firing).pack(side="left", padx=6)
        self.lot_lbl = tk.Label(f, text="", font=("DejaVu Sans Mono", 10), justify="left", anchor="nw")
        self.lot_lbl.grid(row=0, column=2, rowspan=len(rows) + 1, sticky="nw", padx=16)

    def show_lot(self):
        for k, var in self.lv.items():
            var.set(self.lot.get(k, ""))
        self.refresh_all()
        self.lot_win.deiconify()
        self.lot_win.lift()

    def build_settings_vars(self):
        c = self.cfg
        for key in ("port", "baud", "settle", "min", "kernel", "id_window", "zero_win", "target"):
            self.v[key] = tk.StringVar(value=c[key])
        for key in ("auto_zero", "sound", "stay"):
            self.v[key] = tk.BooleanVar(value=bool(c.get(key, CFG_DEFAULTS[key])))
        self.debug = tk.BooleanVar(value=False)

    def build_settings_window(self):
        w = self.settings_win = self.popup("Settings")
        f = ttk.Frame(w, padding=10)
        f.pack(fill="both", expand=True)
        ttk.Label(f, text="Port").grid(row=0, column=0, sticky="e", padx=4)
        ttk.Combobox(f, textvariable=self.v["port"], values=self.list_ports(), width=14).grid(row=0, column=1, sticky="w")
        ttk.Label(f, text="Baud").grid(row=0, column=2, sticky="e", padx=4)
        ttk.Combobox(f, textvariable=self.v["baud"], values=[1200, 2400, 4800, 9600, 19200], width=7).grid(row=0, column=3, sticky="w")
        spins = (("Settle (s)", "settle", 0.25, 5, 0.25), ("Min gr", "min", -500, 500, 1),
                 ("Kernel gr", "kernel", 0, 0.2, 0.01), ("Case ID window ± gr", "id_window", 0.05, 5, 0.05),
                 ("Zero window ± gr", "zero_win", 0.01, 0.5, 0.01))
        for i, (label, key, lo, hi, inc) in enumerate(spins):
            r, c = 1 + i // 2, (i % 2) * 2
            ttk.Label(f, text=label).grid(row=r, column=c, sticky="e", padx=4, pady=3)
            ttk.Spinbox(f, textvariable=self.v[key], from_=lo, to=hi, increment=inc, width=7).grid(row=r, column=c + 1, sticky="w")
        ttk.Checkbutton(f, text="Auto-zero", variable=self.v["auto_zero"]).grid(row=4, column=0, sticky="w", padx=4)
        ttk.Checkbutton(f, text="Sound", variable=self.v["sound"]).grid(row=4, column=1, sticky="w")
        ttk.Button(f, text="Zero now", command=self.zero_now).grid(row=4, column=3, sticky="w")
        ttk.Checkbutton(f, text=f"Debug log ({DEBUG_LOG})", variable=self.debug,
                        command=self.toggle_debug).grid(row=5, column=0, columnspan=4, sticky="w", padx=4, pady=6)
        ttk.Label(f, foreground="#666", justify="left", text=(
            "Case ID window: a charge only gets a case ID (and moves to the next case) if it is\n"
            "within this many grains of Target. Check weights are logged without one.")).grid(
            row=6, column=0, columnspan=4, sticky="w", padx=4)

    def show_settings(self):
        self.settings_win.deiconify()
        self.settings_win.lift()

    def list_ports(self):
        try:
            from serial.tools import list_ports
            return [p.device for p in list_ports.comports()] or [self.cfg["port"]]
        except Exception:
            return [self.cfg["port"]]

    def save_lot(self):
        try:
            cases, box = int(self.lv["cases"].get()), int(self.lv["box_size"].get())
            firing, every = int(self.lv["firing"].get()), int(self.lv["sample_every"].get())
            anneal_from = int(self.lv["anneal_from"].get() or 0)
            assert cases > 0 and box > 0 and firing > 0 and every > 0
            if self.lv["fired_ref"].get().strip():
                float(self.lv["fired_ref"].get())
            if self.lv["trim_to"].get().strip():
                float(self.lv["trim_to"].get())
        except (ValueError, AssertionError):
            messagebox.showerror("Lot", "Case count, box size, firing # and sample every must be whole numbers "
                                        "above 0; fired ref and trim-to must be numbers (or blank).",
                                 parent=self.lot_win)
            return
        for k, var in self.lv.items():
            self.lot[k] = var.get().strip()
        self.lot.update(cases=cases, box_size=box, firing=firing, sample_every=every, anneal_from=anneal_from,
                        lot=self.lot["lot"] or "LOT-1")
        save_json(LOT_FILE, self.lot)
        self.refresh_all()

    def next_firing(self):
        charged = len(self.counts().get("Charge", ()))
        msg = (f"Start firing #{int(self.lot['firing']) + 1} for lot {self.lot['lot']}?\n\n"
               "Every step restarts at B1-001, and the fired reference is cleared "
               "(measure fired cases again).")
        if charged < self.cases():
            msg += (f"\n\nWarning: only {charged} of {self.cases()} cases were charged this firing. "
                    "Starting now breaks firing-count parity for the rest.")
        if not messagebox.askyesno("Next firing", msg, parent=self.lot_win):
            return
        self.lot["firing"] = int(self.lot["firing"]) + 1
        self.lot["fired_ref"] = ""
        save_json(LOT_FILE, self.lot)
        for k, var in self.lv.items():
            var.set(self.lot.get(k, ""))
        self.refresh_all()

    # ------------------------------------------------------------ data
    def lot_rows(self):
        rows = []
        if os.path.exists(MEASURES):
            lot, firing = str(self.lot["lot"]), str(self.lot["firing"])
            for r in csv.DictReader(open(MEASURES, newline="")):
                if r["lot"] == lot and r["firing"] == firing:
                    rows.append(r)
        return rows

    @staticmethod
    def values(rows, name):
        """Latest value per case for one field -> {case_id: value}."""
        out = {}
        for r in rows:
            if r["measurement"] == name:
                try:
                    out[r["case_id"]] = float(r["value_in"])
                except ValueError:
                    pass
        return out

    def counts(self):
        """step -> set of case IDs done this lot/firing (measured, or charged)."""
        done = collections.defaultdict(set)
        lot, firing = str(self.lot["lot"]), str(self.lot["firing"])
        if os.path.exists(CHARGES):
            for r in csv.DictReader(open(CHARGES, newline="")):
                if r["lot"] == lot and r["firing"] == firing and r["case_id"]:
                    done["Charge"].add(r["case_id"])
        for r in self.lot_rows():
            if r["case_id"]:
                done[r.get("step") or FIELD_STEP.get(r["measurement"], "?")].add(r["case_id"])
                done["field:" + r["measurement"]].add(r["case_id"])
        return done

    def fired_ref(self):
        try:
            return float(self.lot.get("fired_ref"))
        except (TypeError, ValueError):
            return None

    def trim_to(self):
        try:
            return float(self.lot.get("trim_to"))
        except (TypeError, ValueError):
            return None

    # ------------------------------------------------------------ step cards
    def set_active(self, step):
        if step != self.active:
            self.active = step
            self.grid_sel.set(step)
            self.refresh_all()

    def field_names(self, step):
        return [f[0] for f in STEP[step]["fields"]]

    def enter(self, step, j):
        names = self.field_names(step)
        if j + 1 < len(names):
            self.cards[step]["rows"][names[j + 1]]["entry"].focus_set()
        else:
            self.save_case(step)
        return "break"

    def advance(self, step, idx, d):
        """Next case for a step: sampled steps jump to the next sample case."""
        if STEP[step].get("sample"):
            n = self.sample_n()
            if d > 0:
                return (idx // n + 1) * n
            return max(0, ((idx - 1) // n) * n) if idx > 0 else 0
        return idx + d

    def step(self, step, d):
        st = self.station(step)
        self.set_cursor(st, self.advance(step, self.cursor(st), d) if step != "Charge" else self.cursor(st) + d)
        self.set_active(step)
        self.refresh_all()

    def goto_case(self, step):
        text = simpledialog.askstring("Go to case", "Case ID (e.g. B2-045):", parent=self.root)
        if not text:
            return
        idx = parse_case_id(text, self.box())
        if idx is None or idx >= self.cases():
            messagebox.showerror("Go to case", f"'{text}' isn't a case in this lot.")
            return
        self.set_cursor(self.station(step), idx)
        self.set_active(step)
        self.refresh_all()

    def focus_first(self, step):
        card = self.cards[step]
        idx = self.cursor(card["station"])
        for name in self.field_names(step):
            r = card["rows"][name]
            if not r["sampled"] or self.is_sample(idx):
                r["entry"].focus_set()
                return

    def save_case(self, step):
        card = self.cards[step]
        st = card["station"]
        idx = self.cursor(st)
        if self.lot_done(idx):
            messagebox.showinfo("Lot complete", f"{step}: that was the last case in the lot.")
            return "break"
        readings, bad = {}, []
        for name in self.field_names(step):
            e = card["rows"][name]["entry"]
            text = e.get().strip()
            e.config(bg="white")
            if text:
                try:
                    readings[name] = float(text)
                except ValueError:
                    bad.append(e)
        if bad:
            for e in bad:
                e.config(bg="#ffd6d6")
            bad[0].focus_set()
            self.root.bell()
            return "break"
        cid = case_id(idx, self.box())
        rows = self.lot_rows()
        ts = datetime.now().isoformat(timespec="seconds")
        start, flagged = None, False
        sized_neck = self.values(rows, "Sized neck OD").get(cid)
        for name, val in readings.items():
            others = [v for c, v in self.values(rows, name).items() if c != cid]
            dev = val - statistics.median(others) if len(others) >= 3 else None
            flags = []
            if dev is not None and abs(dev) > TOL[name] + 1e-9:
                flags.append(f"CHECK {dev:+.4f} vs median")
            if name == "Headspace sized" and self.fired_ref() is not None:
                bump = self.fired_ref() - val
                if not BUMP_OK[0] <= bump <= BUMP_OK[1]:
                    flags.append(f"BUMP {bump:.4f}")
            if name == "Loaded neck OD" and sized_neck is not None:
                t = val - sized_neck
                if not TENSION_OK[0] <= t <= TENSION_OK[1]:
                    flags.append(f"TENSION {t:.4f}")
            if name == "Case length" and self.trim_to() is not None and val > self.trim_to() + 1e-9:
                flags.append(f"TRIM (+{val - self.trim_to():.4f})")
            flag = "  ".join(flags)
            flagged |= bool(flag)
            tool = {"Headspace sized": self.tool("headspace"), "CBTO": self.tool("cbto")}.get(name, "")
            pos = append_row(MEASURES, MEASURE_HEADER, [ts, self.lot["lot"], self.lot["firing"],
                                                        self.lot["load_id"], cid, step, name,
                                                        f"{val:.4f}", flag, tool])
            start = pos if start is None else start
            self.dbg(f"MEASURE {step} {cid} {name} {val:.4f} {flag}".strip())
            self.log_insert(ts, step, cid, name, f"{val:.4f}", flag)
        if readings:
            self.undo_stack.append((MEASURES, start, st, idx, len(readings), f"{step} {cid}"))
        if flagged and self.v["sound"].get():
            self.sounds.play("over")
        for name in self.field_names(step):
            card["rows"][name]["entry"].delete(0, "end")
        if not self.v["stay"].get():
            self.set_cursor(st, self.advance(step, idx, 1))
        self.refresh_all()
        self.focus_first(step)
        return "break"

    def log_insert(self, ts, step, cid, field, val, flag):
        self.log_tv.insert("", "end", tags=("flag",) if flag else (),
                           values=(ts[11:], step, cid or "-", field, val, flag))
        self.log_tv.yview_moveto(1)

    def undo(self):
        if not self.undo_stack:
            return
        path, start, st, idx, n, label = self.undo_stack[-1]
        if not messagebox.askyesno("Undo", f"Remove the last entry ({label}, {n} row(s))?"):
            return
        self.undo_stack.pop()
        with open(path, "r+") as f:
            f.truncate(start)
        for k in self.log_tv.get_children()[-n:]:
            self.log_tv.delete(k)
        if st is not None:
            self.set_cursor(st, idx)
            if st == "charge" and self.session_w:
                self.session_w.pop()
        self.refresh_all()

    # ------------------------------------------------------------ refresh everything
    def refresh_all(self):
        box, cases = self.box(), self.cases()
        rows = self.lot_rows()
        done = self.counts()
        fired, trim = self.fired_ref(), self.trim_to()
        self.lot_head.config(text=f"Lot {self.lot['lot']}  ·  firing #{self.lot['firing']}  ·  "
                                  f"load {self.lot['load_id'] or '-'}")
        for s in STEPS:
            k = s["key"]
            card = self.cards[k]
            idx = self.cursor(card["station"])
            fin = self.lot_done(idx)
            cid = None if fin else case_id(idx, box)
            card["case"].config(text="DONE" if fin else cid)
            card["frame"].config(highlightthickness=2, highlightbackground="#2f6fdf" if k == self.active else "#ccc")
            card["title"].config(fg="#2f6fdf" if k == self.active else "black")
            n_done = len(done.get(k, ()))
            if k == "Charge":
                lube_off = "6" in self.proc_marks()
                card["note"].config(text=f"{n_done}/{cases} charged" +
                                         ("" if lube_off else "  ·  step 6 (lube off) not marked done"),
                                    fg="#8a6d00" if lube_off else "#c25e00")
                continue
            sample = not fin and self.is_sample(idx)
            card["note"].config(text=(f"SAMPLE CASE  ·  " if sample else "") + f"{n_done}/{cases} done")
            card["mode"].config(text=f"next: {'every ' + str(self.sample_n()) + 'th case' if s.get('sample') else 'every case'}")
            hints = []
            for name in self.field_names(k):
                r = card["rows"][name]
                want = sample or not r["sampled"]
                r["label"].config(fg="black" if want else "#999")
                r["entry"].config(bg="#fff6cc" if (want and r["sampled"]) else "white")
                v = self.values(rows, name).get(cid)
                r["rec"].config(text=f"{v:.4f}" if v is not None else "")
                calc, bad = "", False
                if name == "Headspace sized" and v is not None and fired is not None:
                    bump = fired - v
                    calc, bad = f"bump {short(bump)}", not BUMP_OK[0] <= bump <= BUMP_OK[1]
                if name == "Loaded neck OD" and v is not None:
                    sz = self.values(rows, "Sized neck OD").get(cid)
                    if sz is not None:
                        t = v - sz
                        calc, bad = f"tension {short(t)}", not TENSION_OK[0] <= t <= TENSION_OK[1]
                if name == "Case length" and v is not None and trim is not None and v > trim:
                    calc, bad = f"TRIM +{short(v - trim)}", True
                r["calc"].config(text=calc, fg="#c62828" if bad else "#1a7f37")
                h = r["hint"]
                if h.startswith("tool:"):
                    h = self.tool(h[5:]) or ""
                elif h == "trim-to" and trim is not None:
                    h = f"trim-to {trim:.3f}"
                if h:
                    hints.append(f"{name}: {h}")
            if k == "Size":
                hints.insert(0, f"fired ref: {fired:.4f}" if fired is not None else "fired ref: not set (Lot…)")
            card["hints"].config(text="\n".join(hints))
        ci = self.cursor("charge")
        self.next_lbl.config(text="DONE" if self.lot_done(ci) else case_id(ci, box))
        self.update_charge_stats()
        self.draw_grid(done)
        self.refresh_lot_summary(rows, done)
        self.refresh_process(done)

    def refresh_lot_summary(self, rows, done):
        if not hasattr(self, "lot_lbl"):
            return
        box, cases = self.box(), self.cases()
        lines = [f"Lot {self.lot['lot']}  firing #{self.lot['firing']}  load {self.lot['load_id'] or '-'}",
                 f"{cases} cases, boxes of {box} (B1-001 … {case_id(cases - 1, box)})", "",
                 f"{'Step':<10}{'next':>9}{'done':>10}"]
        for s in STEPS:
            k = s["key"]
            nxt = self.cursor(self.station(k))
            lines.append(f"{s['title']:<10}{('DONE' if nxt >= cases else case_id(nxt, box)):>9}"
                         f"{len(done.get(k, ())):>6}/{cases}")
        lines += ["", f"{'Field':<17}{'n':>4}{'median':>9}{'SD':>8}"]
        for name in TOL:
            vals = list(self.values(rows, name).values())
            if vals:
                sd = statistics.stdev(vals) if len(vals) > 1 else 0.0
                lines.append(f"{name:<17}{len(vals):>4}{statistics.median(vals):>9.4f}{sd:>8.4f}")
            else:
                lines.append(f"{name:<17}{0:>4}")
        self.lot_lbl.config(text="\n".join(lines))

    # ------------------------------------------------------------ connection
    def toggle_connect(self):
        self.disconnect() if self.thread else self.connect()

    def connect(self):
        self.stop.clear()
        if self.args.sim:
            target, a = sim_reader, (self.q, self.stop)
        else:
            target, a = serial_reader, (self.v["port"].get(), int(self.num("baud", 9600)), self.q, self.stop, {})
        self.thread = threading.Thread(target=target, args=a, daemon=True)
        self.thread.start()
        self.conn_btn.config(text="Disconnect")
        self.last_rx = time.monotonic()
        self.zero_armed = True

    def disconnect(self):
        self.stop.set()
        self.thread = None
        self.conn_btn.config(text="Connect")
        self.set_status("NOT CONNECTED", "#444")

    # ------------------------------------------------------------ scale engine
    def tick(self):
        try:
            while True:
                msg = self.q.get_nowait()
                if msg[0] == "error":
                    self.disconnect()
                    self.set_status(msg[1][:60], "#a33")
                    continue
                _, t, line = msg
                if parse_weight(line) is None:
                    continue
                if SCALE_CAL.search(line):
                    self.last_rx, self.raw = t, line
                    if not self.scale_cal:
                        self.scale_cal, self.pending, self.alert = True, None, None
                        self.dbg("SCALE_CAL_START", line)
                    continue
                if self.scale_cal:
                    self.scale_cal, self.skip_until_lift = False, True
                    self.dbg("SCALE_CAL_END", line)
                self.feed(t, parse_weight(line), line)
        except queue.Empty:
            pass
        self.refresh()
        self.root.after(50, self.tick)

    def feed(self, t, scale_w, line):
        self.last_rx, self.raw, self.scale_w = t, line, scale_w
        w = round(scale_w - self.offset, 2) + 0.0
        self.history.append((t, w))
        if w < self.num("min", 5.0):                 # cup off / empty
            self.alert = None
            self.skip_until_lift = False
            if self.pending is not None:
                self.log_charge(*self.pending)
            self.pending = None
            if w < -1:
                self.zero_armed = True
        if self.value is None or abs(w - self.value) > 1e-9:
            self.since, self.settled_done, self.alert = t, False, None
        self.value = w
        if not self.settled_done and t - self.since >= self.num("settle", 1.5):
            self.settled_done = True
            self.on_settled(w, line)
        self.dbg("", line)

    def on_settled(self, w, line):
        if self.zero_armed and self.v["auto_zero"].get() and abs(w) <= self.num("zero_win", 0.10) + 1e-9:
            self.zero_armed = False
            self.dbg("AUTO_ZERO_CHECK")
            if w != 0:
                self.apply_zero(w)
            return
        if w < self.num("min", 5.0) or self.skip_until_lift:
            return
        target, kernel = self.num("target", 0), self.num("kernel", 0.02)
        if not target or abs(w - target) <= kernel + 1e-9:
            alert = "ready"
        elif w > target:
            alert = "over"
        else:
            alert = None
        if alert and alert != self._last_alert:        # once per charge
            self.dbg(f"{alert.upper()} {w:.2f}")
            if self.v["sound"].get():
                self.sounds.play(alert)
        self.alert = self._last_alert = alert
        self.pending = (w, line, self.scale_w, self.offset)

    def apply_zero(self, by):
        self.offset = round(self.offset + by, 2)
        if self.value is not None:
            self.value = round(self.value - by, 2)
        self.dbg(f"ZERO_BY {by:+.2f}")

    def zero_now(self):
        if self.value is not None:
            self.apply_zero(self.value)

    def plateau(self, w):
        band = max(self.num("kernel", 0.02), 0.01) + 1e-9
        vals, t_end, t_start, started = [], None, None, False
        for t, x in reversed(self.history):
            if abs(x - w) <= band:
                started = True
                vals.append(x)
                t_end = t_end or t
                t_start = t
            elif started:
                break
        return (statistics.mean(vals), t_end - t_start) if vals else (None, 0.0)

    # ------------------------------------------------------------ charges
    def log_charge(self, w, line, scale_w, offset):
        self._last_alert = None
        if not self.logging.get():
            return
        target = self.num("target", 0)
        in_window = target and abs(w - target) <= self.num("id_window", 0.5) + 1e-9
        idx = self.cursor("charge")
        cid = case_id(idx, self.box()) if in_window and not self.lot_done(idx) else ""
        avg, secs = self.plateau(w)
        ts = datetime.now().isoformat(timespec="seconds")
        row = [ts, self.lot["lot"], self.lot["firing"], self.lot["load_id"], cid, f"{w:.2f}",
               f"{target:.2f}" if target else "", f"{w - target:+.2f}" if target else "",
               f"{avg:.3f}" if avg is not None else "", f"{secs:.1f}",
               f"{scale_w:.2f}", f"{offset:+.2f}", line]
        try:
            start = append_row(CHARGES, CHARGE_HEADER, row)
        except OSError as e:
            self.logging.set(False)
            messagebox.showerror("Can't write charges.csv", str(e))
            return
        self.undo_stack.append((CHARGES, start, "charge" if cid else None, idx, 1, f"charge {cid or '(no case id)'}"))
        self.dbg(f"LOGGED {cid or '(no case id)'} {w:.2f}")
        note = f"avg {avg:.3f}" if avg is not None else ""
        if not cid:
            note = (note + "  no case ID (off target)").strip()
        self.log_insert(ts, "Charge", cid, "charge gr", f"{w:.2f}", note if not cid else "")
        if cid:
            self.session_w.append(w)
            if not self.v["stay"].get():
                self.set_cursor("charge", idx + 1)
            self.set_active("Charge")
            if self.lot_done(idx + 1) and not self.v["stay"].get():
                messagebox.showinfo("Lot complete", f"That was the last case ({cid}).")
        self.refresh_all()

    def update_charge_stats(self):
        s = self.session_w
        if not s:
            self.charge_stats.config(text="session: n 0")
            return
        sd = statistics.stdev(s) if len(s) > 1 else 0.0
        self.charge_stats.config(text=f"session: n {len(s)}\navg {statistics.mean(s):.3f}  SD {sd:.3f}\n"
                                      f"ES {max(s) - min(s):.2f}")

    # ------------------------------------------------------------ display
    def refresh(self):
        if not self.thread:
            return
        now = time.monotonic()
        quiet = None if self.last_rx is None else now - self.last_rx
        if self.scale_cal and quiet is not None and quiet <= 2:
            self.weight_lbl.config(text="CAL", fg="#8ab4ff")
            self.set_status("TRX CALIBRATING  ·  follow the scale's prompts", "#3d5a99")
            return
        if quiet is None or quiet > 2:
            self.weight_lbl.config(fg="#888")
            if quiet is not None and self.value is not None and abs(self.value) <= self.num("zero_win", 0.10):
                self.set_status(f"IDLE AT ZERO  ·  scale quiet {int(quiet)}s", "#555")
            else:
                self.set_status("NO DATA FROM SCALE", "#a33")
            return
        w = self.value
        if w is None:
            return
        self.weight_lbl.config(text=f"{w:.2f}")
        settle = self.num("settle", 1.5)
        held = now - (self.since or now)
        settled = held >= settle
        self.bar["value"] = min(100, 100 * held / settle) if settle else 100
        target, kernel = self.num("target", 0), self.num("kernel", 0.02)
        if w >= self.num("min", 5.0) and target:
            d = w - target
            self.delta_lbl.config(text=f"{d:+.2f} gr from {target:.2f}",
                                  fg="#6fdc8c" if abs(d) <= kernel + 1e-9 else ("#f2c94c" if d < 0 else "#ff6b6b"))
        else:
            self.delta_lbl.config(text="")
        off = "" if self.logging.get() else "  ·  logging off"
        if w < self.num("min", 5.0):
            self.weight_lbl.config(fg="#888")
            self.set_status("CUP OFF / EMPTY" if w < -1 else "EMPTY PAN", "#444")
        elif self.skip_until_lift:
            self.weight_lbl.config(fg="#8ab4ff")
            self.set_status("CAL WEIGHT  ·  lift it off (not logged)", "#3d5a99")
        elif not settled:
            self.weight_lbl.config(fg="#f2c94c")
            self.set_status("MOVING", "#8a6d00")
        elif self.alert == "ready":
            self.weight_lbl.config(fg="#3fdc6a")
            self.set_status("READY  -  LIFT CUP" + off, "#0a8f3c")
        elif self.alert == "over":
            self.weight_lbl.config(fg="#ff6b6b")
            self.set_status(f"OVER  {w - target:+.2f} gr" + off, "#b3261e")
        elif target and w < target - kernel:
            self.weight_lbl.config(fg="#f2c94c")
            self.set_status(f"UNDER  {w - target:+.2f} gr  ·  keep trickling", "#8a6d00")
        else:
            self.weight_lbl.config(fg="#3fdc6a")
            self.set_status("SETTLED" + off, "#1a7f37")

    def set_status(self, text, bg):
        self.status_lbl.config(text=text, bg=bg)

    # ------------------------------------------------------------ debug log
    def toggle_debug(self):
        if self.debug.get() and not self.debug_f:
            os.makedirs(DATA_DIR, exist_ok=True)
            new = not os.path.exists(DEBUG_LOG) or os.path.getsize(DEBUG_LOG) == 0
            self.debug_f = open(DEBUG_LOG, "a", newline="")
            self.debug_w = csv.writer(self.debug_f)
            if new:
                self.debug_w.writerow(DEBUG_HEADER)
            self.dbg(f"DEBUG_ON v{__version__}")
        elif not self.debug.get() and self.debug_f:
            self.dbg("DEBUG_OFF")
            self.debug_f.close()
            self.debug_f = self.debug_w = None

    def dbg(self, event, raw=""):
        if not self.debug_w:
            return
        held = (self.last_rx - self.since) if (self.last_rx is not None and self.since is not None) else 0
        self.debug_w.writerow([datetime.now().isoformat(timespec="milliseconds"), event, raw,
                               "" if self.scale_w is None else f"{self.scale_w:.2f}",
                               "" if self.value is None else f"{self.value:.2f}",
                               f"{self.offset:+.2f}", f"{held:.2f}", int(self.settled_done)])

    def flush_debug(self):
        if self.debug_f:
            self.debug_f.flush()
        self.root.after(1000, self.flush_debug)

    # ------------------------------------------------------------ close
    def on_close(self):
        for k, var in self.v.items():
            try:
                self.cfg[k] = var.get()
            except tk.TclError:
                pass
        try:
            save_json(CONFIG, self.cfg)
        except OSError:
            pass
        self.stop.set()
        self.sounds.cleanup()
        if self.debug_f:
            self.dbg("APP_CLOSE")
            self.debug_f.close()
        self.root.destroy()


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--version", action="version", version=f"loadbench {__version__}")
    p.add_argument("--sim", action="store_true", help="fake scale data for testing")
    p.add_argument("--debug", action="store_true", help="start with Debug log on")
    a = p.parse_args()
    root = tk.Tk()
    App(root, a)
    root.mainloop()


if __name__ == "__main__":
    main()
