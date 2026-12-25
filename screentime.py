#!/usr/bin/env python3
"""
Screen Time - ONE app: tracks your computer screen time + unlocks, shows a daily summary
notification, shows day/week/month charts, and lets you see friends' screen time as
CONTACTS (no server, no accounts).

  python screentime.py                 open the app (also starts the background tracker)
  python screentime.py --tracker       background tracker only (no window)
  python screentime.py --summary       print yesterday's summary
  python screentime.py --test-notify   send a test notification
  python screentime.py --export FILE   write my shareable stats file
  python screentime.py --import FILE   add a contact from a file
  python screentime.py --install-startup   start the tracker at login

Python 3.8+, no extra packages. Data: ~/.screentime/
"""
import argparse, ctypes, datetime as dt, json, os, queue, re, sqlite3, subprocess, sys, threading, time, uuid, webbrowser
from pathlib import Path
from urllib.parse import quote

APP_DIR = Path(os.environ.get("SCREENTIME_HOME", Path.home() / ".screentime"))
DB, CONFIG = APP_DIR / "screentime.db", APP_DIR / "config.json"
IS_WIN, IS_MAC = sys.platform == "win32", sys.platform == "darwin"
DEFAULTS = {
    "notify_enabled": True, "notify_time": "08:00",   # when to show the "yesterday" summary
    "idle_seconds": 300,                               # no input for this long = not counted
    "display_name": "", "my_id": "", "share": False, "shared_folder": "",
}


# ---------------- config + storage ----------------
def load_cfg():
    cfg = dict(DEFAULTS)
    try:
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    except Exception:
        pass
    if not cfg["my_id"] or not cfg["display_name"]:
        cfg["my_id"] = cfg["my_id"] or uuid.uuid4().hex
        cfg["display_name"] = cfg["display_name"] or os.environ.get("USERNAME") or os.environ.get("USER") or "Me"
        save_cfg(cfg)
    return cfg


def save_cfg(cfg):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def sql(query, args=()):
    APP_DIR.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB, timeout=10)
    try:
        c.execute("CREATE TABLE IF NOT EXISTS daily(date TEXT PRIMARY KEY, seconds REAL NOT NULL DEFAULT 0, unlocks INTEGER NOT NULL DEFAULT 0)")
        c.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        rows = c.execute(query, args).fetchall()
        c.commit()
        return rows
    finally:
        c.close()


def add_usage(date, seconds, unlocks):
    sql("INSERT INTO daily(date,seconds,unlocks) VALUES(?,?,?) ON CONFLICT(date) DO UPDATE SET "
        "seconds=seconds+excluded.seconds, unlocks=unlocks+excluded.unlocks", (date, seconds, unlocks))


def get_days(start, end):
    rows = sql("SELECT date,seconds,unlocks FROM daily WHERE date BETWEEN ? AND ?", (start.isoformat(), end.isoformat()))
    return {d: (s, u) for d, s, u in rows}


def meta_get(k):
    r = sql("SELECT v FROM meta WHERE k=?", (k,))
    return r[0][0] if r else None


def meta_set(k, v):
    sql("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (k, str(v)))


def fmt_dur(sec):
    m = int(round(sec / 60))
    return f"{m // 60}h {m % 60:02d}m"


# ---------------- platform: idle + lock detection ----------------
if IS_WIN:
    class _LII(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]
    _u32, _k32 = ctypes.windll.user32, ctypes.windll.kernel32
    _u32.OpenInputDesktop.restype = ctypes.c_void_p
    _u32.CloseDesktop.argtypes = [ctypes.c_void_p]


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=5).stdout


def idle_seconds():
    if IS_WIN:
        li = _LII(); li.cbSize = ctypes.sizeof(li)
        _u32.GetLastInputInfo(ctypes.byref(li))
        return ((_k32.GetTickCount() - li.dwTime) & 0xFFFFFFFF) / 1000
    if IS_MAC:
        m = re.search(r'"HIDIdleTime" = (\d+)', _run(["ioreg", "-c", "IOHIDSystem"]))
        return int(m.group(1)) / 1e9 if m else 0
    try:
        return int(_run(["xprintidle"]).strip()) / 1000
    except Exception:
        return 0


def is_locked():
    if IS_WIN:
        h = _u32.OpenInputDesktop(0, False, 0x0100)   # fails while the workstation is locked
        if not h:
            return True
        _u32.CloseDesktop(h)
        return False
    if IS_MAC:
        return bool(re.search(r'CGSSessionScreenIsLocked"?\s*=\s*(Yes|1|true)', _run(["ioreg", "-n", "Root", "-d1"])))
    try:
        return "LockedHint=yes" in _run(["loginctl", "show-session", "auto", "-p", "LockedHint"])
    except Exception:
        return False


# ---------------- summary + notification ----------------
def summary(today=None):
    today = today or dt.date.today()
    y = today - dt.timedelta(days=1)
    ys, yu = get_days(y, y).get(y.isoformat(), (0, 0))
    wk = get_days(y - dt.timedelta(days=6), y)
    wsec, wun = sum(s for s, _ in wk.values()), sum(u for _, u in wk.values())
    n = max(1, sum(1 for s, _ in wk.values() if s > 0))
    title = f"Yesterday: {fmt_dur(ys)} on screen · {yu} unlocks" if ys else "No screen time recorded yesterday"
    body = f"Last 7 days: {fmt_dur(wsec)} total · {fmt_dur(wsec / n)}/day · {wun} unlocks"
    return title, body


def notify(title, body):
    try:
        exe = sys.executable
        if IS_WIN and Path(exe).with_name("pythonw.exe").exists():
            exe = str(Path(exe).with_name("pythonw.exe"))
        kw = {"creationflags": 0x08000000} if IS_WIN else {"start_new_session": True}
        subprocess.Popen([exe, str(Path(__file__).resolve()), "--show-summary", title, body],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)
    except Exception as e:
        print("summary window failed:", e)


def show_summary_window(title, body):
    import tkinter as tk
    from tkinter import ttk

    root = tk.Tk()
    root.title("Screen Time Summary")
    root.resizable(False, False)
    root.attributes("-topmost", True)
    root.protocol("WM_DELETE_WINDOW", lambda: None)
    frame = ttk.Frame(root, padding=24)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text=title, font=("", 14, "bold"), wraplength=460).pack(anchor="w")
    ttk.Label(frame, text=body, wraplength=460, justify="left").pack(anchor="w", pady=(12, 20))
    ttk.Button(frame, text="Exit", command=root.destroy).pack(anchor="e")
    root.update_idletasks()
    width, height = root.winfo_width(), root.winfo_height()
    x = (root.winfo_screenwidth() - width) // 2
    y = (root.winfo_screenheight() - height) // 2
    root.geometry(f"{width}x{height}+{x}+{y}")
    root.lift()
    root.focus_force()
    root.mainloop()


def maybe_notify(cfg):
    if not cfg["notify_enabled"]:
        return
    now = dt.datetime.now()
    if now.strftime("%H:%M") < cfg["notify_time"] or meta_get("last_notified") == now.date().isoformat():
        return
    meta_set("last_notified", now.date().isoformat())   # once per day, even if the PC was off at the scheduled time
    notify(*summary(now.date()))


# ---------------- contacts & sharing (no server needed) ----------------
# Each person's app writes a small file with ONLY daily totals (date, seconds, unlocks).
# Contacts are those files: either dropped in a shared folder (OneDrive / Google Drive /
# Dropbox / network drive -> updates automatically) or sent to you (WhatsApp, email) and
# added with "Add contact from file".
CONTACTS = APP_DIR / "contacts"
DATE_RE = re.compile(r"\d{4}-\d\d-\d\d")


def snapshot(cfg, days=90):
    today = dt.date.today()
    data = get_days(today - dt.timedelta(days=days - 1), today)
    return {"app": "screentime", "v": 1, "id": cfg["my_id"], "name": cfg["display_name"],
            "updated": dt.datetime.now().isoformat(timespec="seconds"),
            "days": {k: [int(s), u] for k, (s, u) in data.items()}}


def snapshot_name(cfg):
    return re.sub(r"[^\w\-]+", "_", cfg["display_name"]) + "-" + cfg["my_id"][:6] + ".screentime.json"


def write_snapshot(cfg, path):
    path = Path(path)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(snapshot(cfg)), encoding="utf-8")
    os.replace(tmp, path)


def parse_snapshot(path):
    try:
        d = json.loads(Path(path).read_text(encoding="utf-8"))
        assert d["app"] == "screentime" and re.fullmatch(r"[0-9a-f]{8,64}", d["id"])
        assert isinstance(d["name"], str) and 0 < len(d["name"]) <= 40 and isinstance(d["days"], dict) and len(d["days"]) <= 400
        days = {}
        for k, v in d["days"].items():
            assert DATE_RE.fullmatch(k) and 0 <= float(v[0]) <= 86400 and 0 <= int(v[1]) <= 5000
            days[k] = [float(v[0]), int(v[1])]
        return {"id": d["id"], "name": d["name"].strip(), "updated": str(d.get("updated", ""))[:19], "days": days}
    except Exception:
        raise ValueError("That isn't a valid Screen Time file.")


def import_snapshot(cfg, path):
    snap = parse_snapshot(path)
    if snap["id"] == cfg["my_id"]:
        raise ValueError("That's your own file.")
    CONTACTS.mkdir(parents=True, exist_ok=True)
    target = CONTACTS / (snap["id"] + ".json")
    if target.exists() and json.loads(target.read_text(encoding="utf-8")).get("updated", "") > snap["updated"]:
        return snap["name"]                      # we already have newer data
    target.write_text(json.dumps({"app": "screentime", "v": 1, **snap}), encoding="utf-8")
    return snap["name"]


def sync_shared_folder(cfg):
    """Write my file (if sharing is on) and pull in everybody else's. Returns number of contact files found."""
    folder = Path(cfg["shared_folder"])
    if not folder.is_dir():
        raise ValueError("Shared folder not found.")
    if cfg["share"]:
        write_snapshot(cfg, folder / snapshot_name(cfg))
    n = 0
    for f in folder.glob("*.screentime.json"):
        try:
            import_snapshot(cfg, f)
            n += 1
        except (ValueError, OSError):
            pass
    return n


def load_contacts():
    out = []
    for f in CONTACTS.glob("*.json") if CONTACTS.exists() else []:
        try:
            out.append(parse_snapshot(f))
        except ValueError:
            pass
    return sorted(out, key=lambda c: c["name"].lower())


def remove_contact(cid):
    try:
        (CONTACTS / (cid + ".json")).unlink()
    except OSError:
        pass


def range_stats(data, start, end):
    tot = unl = n = 0
    d = start
    while d <= end:
        v = data.get(d.isoformat())
        if v and v[0] > 0:
            tot, unl, n = tot + v[0], unl + v[1], n + 1
        d += dt.timedelta(days=1)
    return tot, unl, n


def leaderboard(cfg, days):
    """Me + all contacts over the last `days` completed days. Least screen time per day ranks first."""
    end = dt.date.today() - dt.timedelta(days=1)
    start = end - dt.timedelta(days=days - 1)
    people = [(cfg["display_name"] + " (you)", get_days(start, end), True)] + [(c["name"], c["days"], False) for c in load_contacts()]
    rows = []
    for name, data, me in people:
        t, u, n = range_stats(data, start, end)
        rows.append({"name": name, "total": t, "unlocks": u, "days": n, "avg": t / n if n else 0, "me": me})
    return sorted(rows, key=lambda r: (r["days"] == 0, r["avg"]))


# ---------------- background tracker ----------------
def tracker_alive():
    hb = meta_get("heartbeat")
    return bool(hb) and time.time() - float(hb) < 20


def start_tracker():
    if tracker_alive():
        return
    exe = sys.executable
    if IS_WIN and Path(exe).with_name("pythonw.exe").exists():
        exe = str(Path(exe).with_name("pythonw.exe"))
    kw = {"creationflags": 0x08000008} if IS_WIN else {"start_new_session": True}
    subprocess.Popen([exe, str(Path(__file__).resolve()), "--tracker"], stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, **kw)


def tracker():
    if tracker_alive():
        print("Tracker already running.")
        return
    cfg, cfg_t, last, flush_t, sync_t = load_cfg(), time.time(), time.time(), time.time(), 0
    prev_locked, secs, unl, cur = None, 0.0, 0, dt.date.today().isoformat()
    while True:
        time.sleep(3)
        now = time.time()
        step, last = now - last, now
        if step > 30:                      # computer was asleep/suspended: don't count the gap
            step = 0
        try:
            locked, idle = is_locked(), idle_seconds()
        except Exception:
            locked, idle = False, 0
        if prev_locked and not locked:
            unl += 1                       # lock -> unlock transition
        prev_locked = locked
        if not locked and idle < cfg["idle_seconds"]:
            secs += step
        today = dt.date.today().isoformat()
        if today != cur or now - flush_t >= 15:
            add_usage(cur, secs, unl)
            secs, unl, cur, flush_t = 0.0, 0, today, now
            meta_set("heartbeat", now)
            if now - cfg_t > 30:
                cfg, cfg_t = load_cfg(), now
            maybe_notify(cfg)
            if cfg["shared_folder"] and now - sync_t > 300:
                sync_t = now
                try:
                    sync_shared_folder(cfg)
                except Exception:
                    pass


def install_startup():
    if not IS_WIN:
        print(f"Add this to your login items / startup applications:\n  python3 {Path(__file__).resolve()} --tracker")
        return
    startup = Path(os.environ["APPDATA"]) / "Microsoft/Windows/Start Menu/Programs/Startup"
    pyw = Path(sys.executable).with_name("pythonw.exe")
    (startup / "screentime.bat").write_text(f'@echo off\nstart "" "{pyw}" "{Path(__file__).resolve()}" --tracker\n')
    print("Installed: the tracker will start silently at login.")


# ---------------- GUI ----------------
def run_gui():
    import tkinter as tk
    from tkinter import filedialog, messagebox, ttk

    cfg = load_cfg()
    start_tracker()
    root = tk.Tk()
    root.title("Screen Time")
    root.geometry("900x820")
    jobs = queue.Queue()

    def bg(fn, ok, err=None):
        def work():
            try:
                jobs.put((ok, fn()))
            except Exception as e:
                jobs.put((err, e))
        threading.Thread(target=work, daemon=True).start()

    def pump():
        while not jobs.empty():
            cb, val = jobs.get()
            if cb:
                cb(val)
        root.after(150, pump)

    class BarChart(tk.Canvas):
        def __init__(self, parent, title, fmt, color, height=170):
            super().__init__(parent, height=height, bg="white", highlightthickness=1, highlightbackground="#ddd")
            self.title, self.fmt, self.color, self.data = title, fmt, color, []
            self.bind("<Configure>", lambda e: self.redraw())

        def set(self, data):
            self.data = data
            self.redraw()

        def redraw(self):
            self.delete("all")
            w, h = self.winfo_width(), self.winfo_height()
            self.create_text(10, 12, text=self.title, anchor="w", font=("", 9, "bold"))
            n = len(self.data)
            if not n:
                return
            slot, top, bottom = (w - 20) / n, 34, 20
            mx = max(v for _, v, _ in self.data) or 1
            for i, (label, v, hi) in enumerate(self.data):
                x0 = 10 + i * slot + slot * 0.18
                bh = (h - top - bottom) * v / mx
                self.create_rectangle(x0, h - bottom - bh, x0 + slot * 0.64, h - bottom, fill="#e07b00" if hi else self.color, width=0)
                if n <= 16 and v > 0:
                    self.create_text(x0 + slot * 0.32, h - bottom - bh - 8, text=self.fmt(v), font=("", 8))
                self.create_text(x0 + slot * 0.32, h - 9, text=label, font=("", 7 if n > 16 else 8))

    class PeriodTab(ttk.Frame):
        def __init__(self, parent, kind):
            super().__init__(parent, padding=8)
            self.kind, self.off = kind, 0
            nav = ttk.Frame(self); nav.pack(fill="x")
            ttk.Button(nav, text="◀", width=3, command=lambda: self.move(1)).pack(side="left")
            self.title = ttk.Label(nav, font=("", 11, "bold"), anchor="center"); self.title.pack(side="left", expand=True, fill="x")
            self.nxt = ttk.Button(nav, text="▶", width=3, command=lambda: self.move(-1)); self.nxt.pack(side="right")
            self.stats = ttk.Label(self); self.stats.pack(anchor="w", pady=8)
            self.c1 = BarChart(self, "Screen time (hours)", lambda s: f"{s / 3600:.1f}h", "#3b82f6"); self.c1.pack(fill="both", expand=True, pady=4)
            self.c2 = BarChart(self, "Unlocks", lambda v: f"{v:.0f}", "#10b981"); self.c2.pack(fill="both", expand=True, pady=4)
            self.refresh()

        def move(self, d):
            self.off = max(0, self.off + d)
            self.refresh()

        def dates(self):
            today = dt.date.today()
            if self.kind == "days":
                end = today - dt.timedelta(days=14 * self.off)
                ds = [end - dt.timedelta(days=13 - i) for i in range(14)]
                return ("Last 14 days" if not self.off else f"{ds[0]:%d %b} – {ds[-1]:%d %b %Y}"), ds, "%a %d"
            if self.kind == "week":
                mon = today - dt.timedelta(days=today.weekday() + 7 * self.off)
                ds = [mon + dt.timedelta(days=i) for i in range(7)]
                return ("This week" if not self.off else f"Week of {mon:%d %b %Y}"), ds, "%a %d"
            y, m = today.year, today.month - self.off
            while m < 1:
                y, m = y - 1, m + 12
            first = dt.date(y, m, 1)
            nxt = dt.date(y + (m == 12), m % 12 + 1, 1)
            return f"{first:%B %Y}", [first + dt.timedelta(days=i) for i in range((nxt - first).days)], "%d"

        def refresh(self):
            title, ds, f = self.dates()
            data = get_days(ds[0], ds[-1])
            vals = [data.get(d.isoformat(), (0, 0)) for d in ds]
            today = dt.date.today()
            self.title.config(text=title)
            self.nxt.config(state="normal" if self.off else "disabled")
            tot, unl = sum(v[0] for v in vals), sum(v[1] for v in vals)
            n = max(1, sum(1 for v in vals if v[0] > 0))
            self.stats.config(text=f"Total {fmt_dur(tot)}    Avg/day {fmt_dur(tot / n)}    Unlocks {unl}    Avg unlocks/day {unl / n:.0f}")
            self.c1.set([(d.strftime(f), v[0], d == today) for d, v in zip(ds, vals)])
            self.c2.set([(d.strftime(f), v[1], d == today) for d, v in zip(ds, vals)])

    # --- header: today card ---
    head = ttk.Frame(root, padding=(10, 8)); head.pack(fill="x")
    today_lbl = ttk.Label(head, font=("", 13, "bold")); today_lbl.pack(side="left")
    status_lbl = ttk.Label(head, foreground="#666"); status_lbl.pack(side="right")
    nb = ttk.Notebook(root); nb.pack(fill="both", expand=True, padx=8, pady=(0, 8))
    tabs = [PeriodTab(nb, "days"), PeriodTab(nb, "week"), PeriodTab(nb, "month")]
    for t, name in zip(tabs, ["Days", "Weeks", "Months"]):
        nb.add(t, text=name)

    def tick():
        s, u = get_days(dt.date.today(), dt.date.today()).get(dt.date.today().isoformat(), (0, 0))
        today_lbl.config(text=f"Today: {fmt_dur(s)} · {u} unlocks")
        alive = tracker_alive()
        status_lbl.config(text="● tracking" if alive else "○ tracker stopped")
        if not alive:
            start_tracker()
        for t in tabs:
            if t.off == 0:
                t.refresh()
        reload_contacts()
        root.after(15000, tick)

    # --- contacts tab ---
    ct = ttk.Frame(nb, padding=8); nb.add(ct, text="Contacts")
    name_v, share_v, folder_v = tk.StringVar(value=cfg["display_name"]), tk.BooleanVar(value=cfg["share"]), tk.StringVar(value=cfg["shared_folder"])
    note = ttk.Label(ct, text="", wraplength=800)
    def say(t, bad=False):
        note.config(text=t, foreground="#b00020" if bad else "#1a7f37")

    def persist():
        cfg.update(display_name=name_v.get().strip() or cfg["display_name"], share=bool(share_v.get()), shared_folder=folder_v.get().strip())
        save_cfg(cfg)

    box = ttk.LabelFrame(ct, text="Sharing", padding=8); box.pack(fill="x")
    ttk.Label(box, text="My name").grid(row=0, column=0, sticky="w")
    ttk.Entry(box, textvariable=name_v, width=22).grid(row=0, column=1, sticky="w", padx=6)
    ttk.Checkbutton(box, text="Share my daily totals automatically", variable=share_v, command=persist).grid(row=0, column=2, padx=12, sticky="w")
    ttk.Label(box, text="Shared folder").grid(row=1, column=0, sticky="w", pady=4)
    ttk.Entry(box, textvariable=folder_v, width=44).grid(row=1, column=1, columnspan=2, sticky="w", padx=6)

    def pick_folder():
        d = filedialog.askdirectory()
        if d:
            folder_v.set(d); persist(); sync_now()

    def sync_now():
        persist()
        if not cfg["shared_folder"]:
            say("Pick a shared folder first, or use Export / Add contact from file.", True); return
        try:
            n = sync_shared_folder(cfg); reload_contacts(); say(f"Synced. Found {n} Screen Time file(s) in the folder.")
        except Exception as e:
            say(str(e), True)

    def export_mine():
        persist()
        p = filedialog.asksaveasfilename(initialfile=snapshot_name(cfg), defaultextension=".json", filetypes=[("Screen Time file", "*.json")])
        if p:
            write_snapshot(cfg, p); say("Saved. Send this file to your friend (WhatsApp, email...). They use 'Add contact from file'.")

    def whatsapp():
        persist(); t, b = summary()
        webbrowser.open("https://wa.me/?text=" + quote(f"{t}\n{b}"))

    def add_from_file():
        added = []
        for p in filedialog.askopenfilenames(filetypes=[("Screen Time file", "*.json")]):
            try:
                added.append(import_snapshot(cfg, p))
            except Exception as e:
                say(f"{Path(p).name}: {e}", True); return
        if added:
            reload_contacts(True); say("Added: " + ", ".join(added))

    ttk.Button(box, text="Choose…", command=pick_folder).grid(row=1, column=3)
    br = ttk.Frame(box); br.grid(row=2, column=0, columnspan=4, sticky="w", pady=(4, 0))
    ttk.Button(br, text="Sync now", command=sync_now).pack(side="left")
    ttk.Button(br, text="Export my stats file…", command=export_mine).pack(side="left", padx=6)
    ttk.Button(br, text="Share yesterday on WhatsApp", command=whatsapp).pack(side="left")
    ttk.Label(box, foreground="#666", wraplength=800, text=(
        "Easiest: everyone points 'Shared folder' at the same folder in OneDrive / Google Drive / Dropbox (or a network drive). "
        "Contacts then appear and update by themselves. No shared folder? Export your file, send it on WhatsApp, and your friend adds it as a contact. "
        "Only daily totals are shared, never app names or activity.")).grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
    note.pack(anchor="w", pady=4)

    body = ttk.Frame(ct); body.pack(fill="both", expand=True)
    left = ttk.Frame(body); left.pack(side="left", fill="y")
    lb = tk.Listbox(left, width=24, exportselection=False, activestyle="none"); lb.pack(fill="both", expand=True)
    ttk.Button(left, text="Add contact from file…", command=add_from_file).pack(fill="x", pady=(6, 0))
    def remove_sel():
        s = lb.curselection()
        if s and s[0] > 0 and messagebox.askyesno("Remove", f"Remove {state['contacts'][s[0] - 1]['name']}?"):
            remove_contact(state["contacts"][s[0] - 1]["id"]); reload_contacts(True)
    ttk.Button(left, text="Remove selected", command=remove_sel).pack(fill="x", pady=2)
    right = ttk.Frame(body); right.pack(side="left", fill="both", expand=True, padx=(10, 0))

    cp = ttk.Frame(right)   # one contact
    cp_title = ttk.Label(cp, font=("", 11, "bold")); cp_title.pack(anchor="w")
    cp_stats = ttk.Label(cp, wraplength=560, justify="left"); cp_stats.pack(anchor="w", pady=6)
    cc1 = BarChart(cp, "Screen time (hours) - last 14 days", lambda s: f"{s / 3600:.1f}h", "#3b82f6", 130); cc1.pack(fill="both", expand=True, pady=3)
    cc2 = BarChart(cp, "Unlocks - last 14 days", lambda v: f"{v:.0f}", "#10b981", 130); cc2.pack(fill="both", expand=True, pady=3)

    lp = ttk.Frame(right)   # leaderboard
    period = tk.StringVar(value="Last 7 days")
    pc = ttk.Combobox(lp, textvariable=period, values=["Yesterday", "Last 7 days", "Last 30 days"], state="readonly", width=14); pc.pack(anchor="w")
    tree = ttk.Treeview(lp, columns=("rank", "name", "total", "avg", "unl"), show="headings", height=6)
    for col, t, w in [("rank", "#", 36), ("name", "Name", 170), ("total", "Total", 100), ("avg", "Avg/day", 100), ("unl", "Unlocks", 80)]:
        tree.heading(col, text=t); tree.column(col, width=w, anchor="center")
    tree.pack(fill="x", pady=6)
    lchart = BarChart(lp, "Average screen time per day (hours) - least ranks first", lambda s: f"{s / 3600:.1f}h", "#8b5cf6", 150); lchart.pack(fill="both", expand=True)

    state = {"contacts": [], "sig": None}

    def render_board(*_):
        rows = leaderboard(cfg, {"Yesterday": 1, "Last 7 days": 7, "Last 30 days": 30}[period.get()])
        tree.delete(*tree.get_children())
        for i, r in enumerate(rows, 1):
            tree.insert("", "end", values=(i, r["name"], fmt_dur(r["total"]) if r["days"] else "-", fmt_dur(r["avg"]) if r["days"] else "-", r["unlocks"] if r["days"] else "-"))
        lchart.set([(r["name"].replace(" (you)", ""), r["avg"], r["me"]) for r in rows])
    pc.bind("<<ComboboxSelected>>", render_board)

    def render_contact(c):
        today = dt.date.today(); y = today - dt.timedelta(days=1)
        ds = [today - dt.timedelta(days=13 - i) for i in range(14)]
        vals = [c["days"].get(d.isoformat(), [0, 0]) for d in ds]
        ys, yu = c["days"].get(y.isoformat(), [0, 0])
        mt, _, mn = range_stats(get_days(y - dt.timedelta(days=6), y), y - dt.timedelta(days=6), y)
        tt, _, tn = range_stats(c["days"], y - dt.timedelta(days=6), y)
        cp_title.config(text=f"{c['name']}    (data from {c['updated'].replace('T', ' ') or 'unknown'})")
        txt = f"Yesterday: {fmt_dur(ys)} · {yu} unlocks"
        if tn:
            txt += f"\nLast 7 days: {fmt_dur(tt / tn)}/day" + (f"  (you: {fmt_dur(mt / mn)}/day)" if mn else "")
            if mn:
                d = tt / tn - mt / mn
                txt += f"\n{c['name']} uses their screen {fmt_dur(abs(d))}/day {'more' if d > 0 else 'less'} than you."
        cp_stats.config(text=txt)
        cc1.set([(d.strftime("%a %d"), v[0], d == today) for d, v in zip(ds, vals)])
        cc2.set([(d.strftime("%a %d"), v[1], d == today) for d, v in zip(ds, vals)])

    def show_selection(*_):
        s = lb.curselection(); i = s[0] if s else 0
        cp.pack_forget(); lp.pack_forget()
        if i == 0 or i > len(state["contacts"]):
            lp.pack(fill="both", expand=True); render_board()
        else:
            cp.pack(fill="both", expand=True); render_contact(state["contacts"][i - 1])
    lb.bind("<<ListboxSelect>>", show_selection)

    def reload_contacts(force=False):
        cs = load_contacts(); sig = [(c["id"], c["updated"]) for c in cs]
        if sig == state["sig"] and not force:
            return
        s = lb.curselection()
        keep = state["contacts"][s[0] - 1]["id"] if s and s[0] > 0 and s[0] <= len(state["contacts"]) else None
        state.update(contacts=cs, sig=sig)
        lb.delete(0, "end"); lb.insert("end", "Leaderboard")
        for c in cs:
            lb.insert("end", c["name"])
        lb.selection_set(next((i + 1 for i, c in enumerate(cs) if c["id"] == keep), 0))
        show_selection()

    # --- settings tab ---
    st = ttk.Frame(nb, padding=14); nb.add(st, text="Settings")
    en = tk.BooleanVar(value=cfg["notify_enabled"]); tm = tk.StringVar(value=cfg["notify_time"]); idle = tk.IntVar(value=cfg["idle_seconds"] // 60)
    ttk.Checkbutton(st, text="Show me a daily summary window", variable=en).grid(row=0, column=0, columnspan=2, sticky="w")
    ttk.Label(st, text="Time to send it (24h, HH:MM)").grid(row=1, column=0, sticky="w", pady=8)
    ttk.Entry(st, textvariable=tm, width=8).grid(row=1, column=1, sticky="w")
    ttk.Label(st, text="Stop counting after no input for (minutes)").grid(row=2, column=0, sticky="w")
    ttk.Spinbox(st, from_=1, to=60, textvariable=idle, width=6).grid(row=2, column=1, sticky="w")
    sm = ttk.Label(st, text=""); sm.grid(row=5, column=0, columnspan=3, sticky="w", pady=8)

    def save_settings():
        if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", tm.get().strip()):
            messagebox.showerror("Invalid time", "Use 24-hour HH:MM, e.g. 08:00 or 21:30"); return
        cfg.update(notify_enabled=bool(en.get()), notify_time=tm.get().strip(), idle_seconds=int(idle.get()) * 60)
        save_cfg(cfg); sm.config(text="Saved. The tracker picks this up within 30 seconds.")
    bf = ttk.Frame(st); bf.grid(row=3, column=0, columnspan=3, sticky="w", pady=10)
    ttk.Button(bf, text="Save", command=save_settings).pack(side="left")
    ttk.Button(bf, text="Show test summary", command=lambda: notify(*summary())).pack(side="left", padx=6)
    ttk.Button(bf, text="Start tracker at login", command=install_startup).pack(side="left")
    ttk.Label(st, text="Tip: the tracker keeps running when you close this window.", foreground="#666").grid(row=4, column=0, columnspan=3, sticky="w")

    pump(); tick(); reload_contacts(True)
    root.mainloop()


def main():
    p = argparse.ArgumentParser()
    for f in ["--tracker", "--summary", "--test-notify", "--install-startup"]:
        p.add_argument(f, action="store_true")
    p.add_argument("--show-summary", nargs=2, metavar=("TITLE", "BODY"))
    p.add_argument("--export"); p.add_argument("--import", dest="imp")
    a = p.parse_args()
    if a.tracker:
        tracker()
    elif a.export:
        write_snapshot(load_cfg(), a.export); print("Wrote", a.export)
    elif a.imp:
        try:
            print("Added contact:", import_snapshot(load_cfg(), a.imp))
        except ValueError as e:
            print("Error:", e)
    elif a.show_summary:
        show_summary_window(*a.show_summary)
    elif a.summary:
        print("\n".join(summary()))
    elif a.test_notify:
        notify(*summary())
    elif a.install_startup:
        install_startup()
    else:
        run_gui()


if __name__ == "__main__":
    main()
