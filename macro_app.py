"""
Macro Recorder - record and play back mouse and keyboard, all in one window.

How slots work: you start with one slot. Click "Create next slot" under the list
whenever you need another one. There is no limit.

Hotkeys (work even when the window is hidden or a game is in front):
  F8  = start / stop recording
  F7  = play the macro in the selected slot
  F6  = stop playback
  F4 / F5 = previous / next slot
(F9 is not used on purpose: Roblox opens its Developer Console with F9.)

Install (once):  py -m pip install pynput
Run:             py macro_app.py

Created by Tv_bit.

Privacy: the app only records while you are recording. It does not use the
internet. Macros are saved as plain .json files in the "macros" folder next to
the app.
"""
import ctypes
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from tkinter import messagebox

# Windows display scaling (125 %, 150 %...) can shift the cursor away from the recorded
# position. Making the app DPI-aware keeps recorded and replayed coordinates identical.
if sys.platform == "win32":
    try:
        import ctypes
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass

from pynput import keyboard, mouse

# ---------- paths ----------
if getattr(sys, "frozen", False):          # when running as .exe
    APP_DIR = os.path.dirname(sys.executable)
else:
    APP_DIR = os.path.dirname(os.path.abspath(__file__))
BASE = os.path.join(APP_DIR, "macros")
os.makedirs(BASE, exist_ok=True)
NAMES_FILE = os.path.join(BASE, "names.json")
SETTINGS_FILE = os.path.join(BASE, "settings.json")

CREATOR = "Tv_bit"
COUNTDOWN_MS = 3000   # after pressing Record / Play the window hides and the action starts in 3 s

PREV_KEY = keyboard.Key.f4
NEXT_KEY = keyboard.Key.f5
REC_KEY = keyboard.Key.f8
PLAY_KEY = keyboard.Key.f7
STOP_KEY = keyboard.Key.f6
HOTKEYS = {PREV_KEY, NEXT_KEY, REC_KEY, PLAY_KEY, STOP_KEY}

BUTTONS = {b.name: b for b in mouse.Button}


# ---------- helpers ----------
def key_to_str(key):
    if isinstance(key, keyboard.Key):
        return "special:" + key.name
    if getattr(key, "char", None):
        return "char:" + key.char
    return "vk:" + str(key.vk)


def str_to_key(s):
    kind, _, val = s.partition(":")
    if kind == "special":
        return getattr(keyboard.Key, val)
    if kind == "char":
        return val
    return keyboard.KeyCode.from_vk(int(val))


def read_json(path, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


def write_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)


# ---------- core (recording + playback) ----------
class Core:
    def __init__(self, q):
        self.q = q
        self.events = []
        self.recording = False
        self.playing = False
        self.t0 = 0.0
        self.slot = 1
        self.loops = 1
        self.speed = 1.0
        self.relative = True    # "Compatibility mode": send real mouse-move input events
        self.restore_when_done = False
        self.names = read_json(NAMES_FILE, {})
        self.created = int(read_json(SETTINGS_FILE, {}).get("slot_count", 1))
        self.mouse = mouse.Controller()
        self.kb = keyboard.Controller()

    def say(self, text):
        self.q.put(("status", text))

    # --- slots and names ---
    def slot_file(self, n=None):
        return os.path.join(BASE, f"macro_{n or self.slot}.json")

    def has_macro(self, n):
        return os.path.exists(self.slot_file(n))

    def slot_count(self):
        """Slots the user created, but never fewer than the highest slot that has data."""
        highest = 1
        for fn in os.listdir(BASE):
            if fn.startswith("macro_") and fn.endswith(".json"):
                num = fn[len("macro_"):-len(".json")]
                if num.isdigit():
                    highest = max(highest, int(num))
        for k in self.names:
            if str(k).isdigit():
                highest = max(highest, int(k))
        return max(self.created, highest, 1)

    def create_next_slot(self):
        if self.recording or self.playing:
            return
        self.created = self.slot_count() + 1
        write_json(SETTINGS_FILE, {"slot_count": self.created})
        self.slot = self.created
        self.q.put(("refresh",))

    def save_names(self):
        write_json(NAMES_FILE, self.names)

    def change_slot(self, delta):
        if self.recording or self.playing:
            return
        self.slot = (self.slot - 1 + delta) % self.slot_count() + 1
        self.q.put(("refresh",))

    def clear_slot(self, n):
        """Delete the macro and name. The last slot is removed completely (slot 1 stays)."""
        try:
            os.remove(self.slot_file(n))
        except FileNotFoundError:
            pass
        self.names.pop(str(n), None)
        self.save_names()
        count = self.slot_count()
        if n == count and count > 1:
            self.created = count - 1
            write_json(SETTINGS_FILE, {"slot_count": self.created})
        self.slot = min(self.slot, self.slot_count())

    # --- recording ---
    def _now(self):
        return time.perf_counter() - self.t0

    def start_recording(self):
        if self.recording or self.playing:
            return
        self.events = []
        self.t0 = time.perf_counter()
        x, y = self.mouse.position
        self.events.append({"t": 0.0, "type": "move", "x": x, "y": y})
        self.recording = True
        self.say(f"● Recording to slot {self.slot}... (F8 = stop)")

    def stop_recording(self):
        self.recording = False
        write_json(self.slot_file(), self.events)
        self.say(f"■ Saved to slot {self.slot} ({len(self.events)} events)")
        self.q.put(("refresh",))
        self._maybe_restore()

    def toggle_record(self):
        if self.recording:
            self.stop_recording()
        else:
            self.start_recording()

    def on_move(self, x, y):
        if self.recording:
            self.events.append({"t": self._now(), "type": "move", "x": x, "y": y})

    def on_click(self, x, y, button, pressed):
        if self.recording:
            self.events.append({"t": self._now(), "type": "click", "x": x, "y": y,
                                "button": button.name, "pressed": pressed})

    def on_scroll(self, x, y, dx, dy):
        if self.recording:
            self.events.append({"t": self._now(), "type": "scroll", "x": x, "y": y,
                                "dx": dx, "dy": dy})

    # --- keyboard ---
    def on_press(self, key):
        if key == REC_KEY:
            self.toggle_record()
        elif key == PLAY_KEY:
            self.start_play()
        elif key == STOP_KEY:
            self.stop_play()
        elif key == PREV_KEY:
            self.change_slot(-1)
        elif key == NEXT_KEY:
            self.change_slot(1)
        elif self.recording and key not in HOTKEYS:
            self.events.append({"t": self._now(), "type": "key",
                                "key": key_to_str(key), "pressed": True})

    def on_release(self, key):
        if self.recording and key not in HOTKEYS:
            self.events.append({"t": self._now(), "type": "key",
                                "key": key_to_str(key), "pressed": False})

    # --- playback ---
    def start_play(self):
        if self.recording or self.playing:
            return
        threading.Thread(target=self._play, daemon=True).start()

    def stop_play(self):
        self.playing = False

    def _maybe_restore(self):
        if self.restore_when_done:
            self.restore_when_done = False
            self.q.put(("restore",))

    def _goto(self, x, y):
        """Move the cursor to (x, y).

        Normal mode jumps straight there. Compatibility mode sends a real mouse-move
        input event, which some games need before they react to clicks.
        """
        if not self.relative or sys.platform != "win32":
            self.mouse.position = (x, y)
            return
        # Compatibility mode: send a real mouse-move input event with absolute
        # coordinates (the game receives it like a movement of a physical mouse),
        # then make sure the cursor is on the exact pixel.
        try:
            user32 = ctypes.windll.user32
            left, top = user32.GetSystemMetrics(76), user32.GetSystemMetrics(77)
            width, height = user32.GetSystemMetrics(78), user32.GetSystemMetrics(79)
            nx = int((x - left) * 65535 / max(width - 1, 1))
            ny = int((y - top) * 65535 / max(height - 1, 1))
            MOVE, ABSOLUTE, VIRTUALDESK = 0x0001, 0x8000, 0x4000
            user32.mouse_event(MOVE | ABSOLUTE | VIRTUALDESK, nx, ny, 0, 0)
            time.sleep(0.004)
        except Exception:
            pass
        if tuple(self.mouse.position) != (x, y):
            self.mouse.position = (x, y)

    def _play(self):
        data = read_json(self.slot_file(), None)
        if data is None:
            self.say(f"Slot {self.slot} is empty. Record a macro first (F8).")
            self._maybe_restore()
            return
        if not data:
            self.say("The macro is empty.")
            self._maybe_restore()
            return

        self.playing = True
        self.say(f"▶ Playing slot {self.slot}... (F6 = stop)")
        loop = 0
        while self.playing and (self.loops == 0 or loop < self.loops):
            start = time.perf_counter()
            for ev in data:
                if not self.playing:
                    break
                target = ev["t"] / self.speed
                while self.playing and (time.perf_counter() - start) < target:
                    time.sleep(0.001)
                if not self.playing:
                    break

                if ev["type"] == "move":
                    self._goto(ev["x"], ev["y"])
                elif ev["type"] == "click":
                    self._goto(ev["x"], ev["y"])
                    btn = BUTTONS.get(ev["button"], mouse.Button.left)
                    if ev["pressed"]:
                        # Some games ignore a click right after the cursor "teleports",
                        # so nudge the mouse a little and wait a moment first
                        self.mouse.move(1, 0)
                        time.sleep(0.02)
                        self.mouse.move(-1, 0)
                        # Pointer acceleration can make the two nudges not cancel out exactly,
                        # so put the cursor back on the exact recorded spot before clicking
                        self._goto(ev["x"], ev["y"])
                        time.sleep(0.06)
                        self.mouse.press(btn)
                    else:
                        self.mouse.release(btn)
                elif ev["type"] == "scroll":
                    self._goto(ev["x"], ev["y"])
                    self.mouse.scroll(ev["dx"], ev["dy"])
                elif ev["type"] == "key":
                    k = str_to_key(ev["key"])
                    if ev["pressed"]:
                        self.kb.press(k)
                    else:
                        self.kb.release(k)
            loop += 1
        self.playing = False
        self.say("■ Playback finished.")
        self._maybe_restore()


# ---------- window ----------
class App:
    def __init__(self):
        self.q = queue.Queue()
        self.core = Core(self.q)

        self.root = tk.Tk()
        self.root.title("Macro Recorder")
        self.root.geometry("480x580")
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

        tk.Label(self.root, text="Slots (click a slot to select it):",
                 anchor="w").pack(fill="x", padx=10, pady=(10, 2))

        list_frame = tk.Frame(self.root)
        list_frame.pack(fill="x", padx=10)
        scroll = tk.Scrollbar(list_frame)
        scroll.pack(side="right", fill="y")
        self.listbox = tk.Listbox(list_frame, height=8, font=("Consolas", 11),
                                  exportselection=False, yscrollcommand=scroll.set)
        self.listbox.pack(side="left", fill="x", expand=True)
        scroll.config(command=self.listbox.yview)
        self.listbox.bind("<<ListboxSelect>>", self.on_select)

        # right under the list
        tk.Button(self.root, text="+ Create next slot",
                  command=self.core.create_next_slot).pack(fill="x", padx=10, pady=(4, 0))

        # slot name
        row = tk.Frame(self.root)
        row.pack(fill="x", padx=10, pady=8)
        tk.Label(row, text="Name:").pack(side="left")
        self.name_var = tk.StringVar()
        entry = tk.Entry(row, textvariable=self.name_var)
        entry.pack(side="left", fill="x", expand=True, padx=6)
        entry.bind("<Return>", lambda e: self.save_name())
        tk.Button(row, text="Save name", command=self.save_name).pack(side="left")
        tk.Button(row, text="Delete slot", command=self.delete_slot).pack(
            side="left", padx=(6, 0))

        # options
        opts = tk.Frame(self.root)
        opts.pack(fill="x", padx=10)
        tk.Label(opts, text="Repeat (0 = forever):").pack(side="left")
        self.loops_var = tk.StringVar(value="1")
        tk.Spinbox(opts, from_=0, to=9999, width=5, textvariable=self.loops_var).pack(
            side="left", padx=6)
        tk.Label(opts, text="Speed:").pack(side="left", padx=(10, 0))
        self.speed_var = tk.StringVar(value="1.0")
        tk.Spinbox(opts, from_=0.25, to=5, increment=0.25, width=5,
                   textvariable=self.speed_var).pack(side="left", padx=6)

        # compatibility option
        self.relative_var = tk.IntVar(value=1)   # on by default
        tk.Checkbutton(self.root, anchor="w",
                       text="Compatibility mode (recommended for games)",
                       variable=self.relative_var).pack(fill="x", padx=10, pady=(6, 0))

        # buttons
        btns = tk.Frame(self.root)
        btns.pack(fill="x", padx=10, pady=12)
        tk.Button(btns, text="● Record (F8)", height=2, command=self.ui_record).pack(
            side="left", expand=True, fill="x", padx=2)
        tk.Button(btns, text="▶ Play (F7)", height=2, command=self.ui_play).pack(
            side="left", expand=True, fill="x", padx=2)
        tk.Button(btns, text="■ Stop (F6)", height=2, command=self.core.stop_play).pack(
            side="left", expand=True, fill="x", padx=2)

        self.status_var = tk.StringVar(value="Ready.")
        tk.Label(self.root, textvariable=self.status_var, anchor="w", wraplength=450,
                 fg="#0a5").pack(fill="x", padx=10)

        tk.Label(self.root, justify="left", anchor="w", fg="gray", wraplength=450,
                 text=("The Record / Play buttons hide this window for 3 s, then start.\n"
                       "Stop recording with F8, stop playback with F6.\n"
                       "F4 / F5 change the slot even while the window is hidden.")).pack(
            fill="x", padx=10, pady=(8, 0))

        tk.Label(self.root, text=f"Created by {CREATOR}", fg="gray").pack(
            side="bottom", pady=(0, 6))

        # global listening for mouse and keyboard
        self.mouse_listener = mouse.Listener(on_move=self.core.on_move,
                                             on_click=self.core.on_click,
                                             on_scroll=self.core.on_scroll)
        self.kb_listener = keyboard.Listener(on_press=self.core.on_press,
                                             on_release=self.core.on_release)
        self.mouse_listener.start()
        self.kb_listener.start()

        self.refresh()
        self.root.after(100, self.poll)

    # --- slot list ---
    def refresh(self):
        self.listbox.delete(0, "end")
        for n in range(1, self.core.slot_count() + 1):
            mark = "*" if self.core.has_macro(n) else " "
            self.listbox.insert("end", f" {n:>3}{mark}  {self.core.names.get(str(n), '')}")
        self.listbox.selection_clear(0, "end")
        self.listbox.selection_set(self.core.slot - 1)
        self.listbox.see(self.core.slot - 1)
        self.name_var.set(self.core.names.get(str(self.core.slot), ""))

    def on_select(self, _event):
        if self.core.recording or self.core.playing:
            self.refresh()
            return
        sel = self.listbox.curselection()
        if sel:
            self.core.slot = sel[0] + 1
            self.name_var.set(self.core.names.get(str(self.core.slot), ""))

    def save_name(self):
        name = self.name_var.get().strip()
        key = str(self.core.slot)
        if name:
            self.core.names[key] = name
        else:
            self.core.names.pop(key, None)
        self.core.save_names()
        self.refresh()

    def delete_slot(self):
        n = self.core.slot
        if not self.core.has_macro(n) and str(n) not in self.core.names and n != self.core.slot_count():
            return
        if messagebox.askyesno("Delete slot",
                               f"Really delete the macro and name in slot {n}?"):
            self.core.clear_slot(n)
            self.refresh()

    # --- buttons ---
    def ui_record(self):
        if self.core.recording or self.core.playing:
            return
        self.status_var.set("Recording starts in 3 s, the window will hide. End = F8.")
        self.core.restore_when_done = True
        self.root.iconify()
        self.root.after(COUNTDOWN_MS, self.core.start_recording)

    def ui_play(self):
        if self.core.recording or self.core.playing:
            return
        self.status_var.set("Playback starts in 3 s, the window will hide. Stop = F6.")
        self.core.restore_when_done = True
        self.root.iconify()
        self.root.after(COUNTDOWN_MS, self.core.start_play)

    # --- messages from the worker threads ---
    def poll(self):
        while True:
            try:
                msg = self.q.get_nowait()
            except queue.Empty:
                break
            if msg[0] == "status":
                self.status_var.set(msg[1])
            elif msg[0] == "refresh":
                self.refresh()
            elif msg[0] == "restore":
                self.root.deiconify()
        # read repeat and speed settings
        try:
            self.core.loops = max(0, int(self.loops_var.get()))
        except ValueError:
            pass
        try:
            sp = float(self.speed_var.get().replace(",", "."))
            if sp > 0:
                self.core.speed = sp
        except ValueError:
            pass
        self.core.relative = bool(self.relative_var.get())
        self.root.after(100, self.poll)

    def on_close(self):
        self.core.playing = False
        self.mouse_listener.stop()
        self.kb_listener.stop()
        self.root.destroy()

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    App().run()
