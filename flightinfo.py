"""Side panel with details and a photo of the selected aircraft."""
import io, json, threading, time, urllib.parse, urllib.request, webbrowser
import tkinter as tk
from tkinter import ttk

from PIL import Image, ImageTk

# The photo site asks for a way to contact whoever runs the app: put your email here.
CONTACT = ""
AGENT = f"AircraftTracker/1.0 (personal ADS-B app{'; ' + CONTACT if CONTACT else ''})"


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": AGENT})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.read()


class InfoPanel(ttk.Frame):
    FIELDS = ("Altitude", "Vertical speed", "Ground speed", "Airspeed", "Heading",
              "Track", "Squawk", "Registration", "Type", "ICAO hex")

    def __init__(self, parent, app, map_frame):
        super().__init__(parent, padding=(8, 0, 0, 0), width=260)
        self.app, self.map_frame = app, map_frame
        self.hex = self.hidden = self.link = None
        self.cache = {}       # hex -> (time, image or None, credit, link)
        self.pending = set()
        top = ttk.Frame(self)
        top.pack(fill="x")
        self.title = ttk.Label(top, font=("Segoe UI", 14, "bold"))
        self.title.pack(side="left")
        ttk.Button(top, text="\u2715", width=3, command=self.close).pack(side="right")
        self.sub = ttk.Label(self, wraplength=245)
        self.sub.pack(anchor="w")
        self.pic = ttk.Label(self, cursor="hand2", anchor="center", wraplength=245)
        self.pic.pack(pady=4)
        self.pic.bind("<Button-1>", lambda _e: self.link and webbrowser.open(self.link))
        self.credit = ttk.Label(self, font=("Segoe UI", 8), wraplength=245)
        self.credit.pack(anchor="w")
        grid = ttk.Frame(self)
        grid.pack(fill="x", pady=4)
        self.values = {}
        for i, name in enumerate(self.FIELDS):
            cell = ttk.Frame(grid, padding=2)
            cell.grid(row=i // 2, column=i % 2, sticky="w")
            ttk.Label(cell, text=name.upper(), foreground="#777777",
                      font=("Segoe UI", 8), width=18).pack(anchor="w")
            self.values[name] = ttk.Label(cell, font=("Segoe UI", 10, "bold"))
            self.values[name].pack(anchor="w")
        ttk.Button(self, text="View on JetPhotos", command=self.jetphotos).pack(fill="x")
        self.reg = ""
        self.tick()

    def close(self):
        self.hidden = self.app.selected
        self.pack_forget()

    def jetphotos(self):
        if self.reg:
            webbrowser.open("https://www.jetphotos.com/registration/" + urllib.parse.quote(self.reg))

    def load(self, key, reg):
        try:
            found = json.loads(fetch("https://api.planespotters.net/pub/photos/hex/" + key))["photos"]
            if not found and reg:
                found = json.loads(fetch("https://api.planespotters.net/pub/photos/reg/"
                                         + urllib.parse.quote(reg)))["photos"]
            if found:
                p = found[0]
                img = Image.open(io.BytesIO(fetch(p["thumbnail_large"]["src"]))).convert("RGB")
                img.thumbnail((245, 165))
                self.cache[key] = (time.time(), img, f"\u00a9 {p['photographer']} / Planespotters.net", p["link"])
            else:
                self.cache[key] = (time.time(), None, "No photo found.", None)
        except Exception as exc:          # try again in a minute
            self.cache[key] = (time.time() - 86340, None, f"Photo not loaded: {exc}", None)
        finally:
            self.pending.discard(key)

    def tick(self):
        key = self.app.selected
        if key != self.hidden:
            self.hidden = None
        p = self.app.planes.get(key) if key else None
        if p and not self.hidden:
            if not self.winfo_ismapped():
                self.pack(side="right", fill="y", before=self.map_frame)
            self.update_panel(key, p.d)
        self.after(500, self.tick)

    def update_panel(self, key, d):
        def num(field, unit):
            v = d.get(field)
            return f"{v:,.0f} {unit}" if isinstance(v, (int, float)) else "N/A"

        self.reg = d.get("r") or ""
        self.title.configure(text=(d.get("flight") or self.reg or key.upper()).strip())
        self.sub.configure(text=" - ".join(x for x in (d.get("desc"), d.get("ownOp")) if x))
        air = num("ias", "kt IAS") if d.get("ias") is not None else num("tas", "kt TAS")
        head = "true_heading" if d.get("true_heading") is not None else "mag_heading"
        for name, text in zip(self.FIELDS, (
                num("alt_baro" if d.get("alt_baro") is not None else "alt_geom", "ft"),
                num("baro_rate" if d.get("baro_rate") is not None else "geom_rate", "ft/min"),
                num("gs", "kt"), air, num(head, "\u00b0"), num("track", "\u00b0"),
                d.get("squawk") or "N/A", self.reg or "N/A", d.get("t") or "N/A", key.upper())):
            self.values[name].configure(text=text)

        got = self.cache.get(key)
        if (not got or time.time() - got[0] > 86400) and key not in self.pending:
            self.pending.add(key)
            threading.Thread(target=self.load, args=(key, self.reg), daemon=True).start()
        if key != self.hex or (got and got[0] != getattr(self, "shown", None)):
            self.hex, self.shown = key, got[0] if got else None
            _, img, text, self.link = got or (0, None, "Loading photo...", None)
            self.photo = ImageTk.PhotoImage(img) if img else ""
            self.pic.configure(image=self.photo, text="" if img else "No image")
            self.credit.configure(text=text)
