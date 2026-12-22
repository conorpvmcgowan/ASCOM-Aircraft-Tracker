"""ZWO camera window: live view, photo saving and visual correction of the mount."""
import json, math, os, re, threading, time
import tkinter as tk
from tkinter import ttk, filedialog

import numpy as np
from PIL import Image, ImageDraw, ImageTk

PIXEL_MM, SENSOR_H = 0.0029, 2180      # ASI585MC Pro


def find_target(frame):
    """Offset (dx, dy) in full-size pixels of a plane from the centre, or None."""
    g = frame[::4, ::4].mean(axis=2)
    diff = np.abs(g - np.median(g))
    thr = max(20.0, 6 * 1.48 * np.median(diff))
    mask = diff > thr
    n = mask.sum()
    if n < 6 or n > 0.15 * mask.size:      # nothing, or too much (cloud, ground)
        return None
    y, x = np.nonzero(mask)
    w = diff[mask]
    return (((x * w).sum() / w.sum() - g.shape[1] / 2) * 4,
            ((y * w).sum() / w.sum() - g.shape[0] / 2) * 4)


def shift_between(a, b):
    """How far the scene moved from frame a to frame b, in full-size pixels."""
    a, b = (f[::4, ::4].mean(axis=2) for f in (a, b))
    win = np.outer(np.hanning(a.shape[0]), np.hanning(a.shape[1]))
    fa, fb = (np.fft.rfft2((f - f.mean()) * win) for f in (a, b))
    r = fb * np.conj(fa)
    c = np.fft.irfft2(r / (np.abs(r) + 1e-9), s=a.shape)
    y, x = np.unravel_index(np.argmax(c), c.shape)
    if c[y, x] < 0.03:
        raise RuntimeError("Couldn't match the two pictures. Aim at something with sharp detail.")
    h, w = a.shape
    return (((x + w // 2) % w - w // 2) * 4, ((y + h // 2) % h - h // 2) * 4)


class CameraWindow(tk.Toplevel):
    GAIN = 0.4        # fraction of the seen error corrected each time

    def __init__(self, app, base_dir):
        super().__init__(app)
        self.app, self.base = app, base_dir
        self.title("Camera - ASI585MC Pro")
        self.file = os.path.join(base_dir, "camera_settings.json")
        try:
            with open(self.file) as f:
                cfg = json.load(f)
        except (OSError, ValueError):
            cfg = {}
        self.matrix = cfg.get("matrix")            # pixels per degree of mount movement
        defaults = {"folder": os.path.join(base_dir, "photos"), "exp": "2", "gain": "100",
                    "every": "1", "fl": "1000"}
        self.v = {k: tk.StringVar(value=cfg.get(k, d)) for k, d in defaults.items()}
        self.correct = tk.BooleanVar(value=False)
        self.autosave = tk.BooleanVar(value=False)
        self.msg = tk.StringVar(value="Press Start camera.")
        self.cam = self.frame = self.thread = None
        self.seq = self.used = 0
        self.t_corr = self.t_saved = 0.0
        self.running = False

        self.view = ttk.Label(self)
        self.view.pack(padx=6, pady=6)
        f = ttk.Frame(self)
        f.pack(padx=6, fill="x")
        for i, (label, key) in enumerate((("Exposure (ms)", "exp"), ("Gain", "gain"),
                                          ("Save every (s)", "every"),
                                          ("Focal length (mm)", "fl"), ("Save folder", "folder"))):
            ttk.Label(f, text=label).grid(row=i, column=0, sticky="w")
            ttk.Entry(f, textvariable=self.v[key], width=44).grid(row=i, column=1, sticky="we")
        ttk.Button(f, text="Browse...", command=self.browse).grid(row=4, column=2)
        for text, var in (("Correct the mount from the camera", self.correct),
                          ("Save photos while tracking", self.autosave)):
            ttk.Checkbutton(self, text=text, variable=var).pack(anchor="w", padx=6)
        b = ttk.Frame(self)
        b.pack(pady=4)
        for text, cmd in (("Start camera", self.start), ("Calibrate", self.calibrate),
                          ("Save photo now", self.save)):
            ttk.Button(b, text=text, command=cmd).pack(side="left", padx=3)
        ttk.Label(self, textvariable=self.msg, wraplength=640).pack(padx=6, pady=4)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.poll()

    def browse(self):
        d = filedialog.askdirectory(parent=self)
        if d:
            self.v["folder"].set(d)

    def num(self, key, default):
        try:
            return float(self.v[key].get())
        except ValueError:
            return default

    def start(self):
        if self.running:
            return
        try:
            import zwoasi
            if zwoasi.zwolib is None:
                zwoasi.init(os.path.join(self.base, "ASICamera2.dll"))
            if not zwoasi.list_cameras():
                raise RuntimeError("No ZWO camera found. Close ASIStudio or other camera apps.")
            cam = zwoasi.Camera(0)
            cam.set_control_value(zwoasi.ASI_BANDWIDTHOVERLOAD, 60)
            cam.set_image_type(zwoasi.ASI_IMG_RGB24)
            cam.start_video_capture()
        except Exception as exc:
            self.msg.set(f"Camera didn't start: {exc}")
            return
        self.cam, self.zw, self.running = cam, zwoasi, True
        self.settings = (2.0, 100)
        self.thread = threading.Thread(target=self.capture, daemon=True)
        self.thread.start()
        self.msg.set("Camera running.")

    def capture(self):
        last = None
        try:
            while self.running:
                exp, gain = self.settings
                if (exp, gain) != last:
                    self.cam.set_control_value(self.zw.ASI_EXPOSURE, max(32, int(exp * 1000)))
                    self.cam.set_control_value(self.zw.ASI_GAIN, int(gain))
                    last = (exp, gain)
                self.frame = self.cam.capture_video_frame(timeout=int(exp * 2 + 2000))
                self.seq += 1
        except Exception as exc:
            self.error = str(exc)
        finally:
            self.running = False
            try:
                self.cam.stop_video_capture()
                self.cam.close()
            except Exception:
                pass

    def save(self):
        frame = self.frame
        if frame is None:
            return
        rec = self.app.rec
        name = re.sub(r"\W", "", rec.call if rec else "") or "photo"
        stamp = time.strftime("%Y%m%d_%H%M%S") + f"_{int(time.time() * 1000) % 1000:03d}"
        path = os.path.join(self.v["folder"].get(), f"{name}_{stamp}.png")

        def write():
            try:
                os.makedirs(os.path.dirname(path), exist_ok=True)
                Image.fromarray(frame[:, :, ::-1].copy()).save(path, compress_level=1)
                self.saved = f"Saved {path}"
            except Exception as exc:
                self.saved = f"Couldn't save: {exc}"
        self.writer = threading.Thread(target=write)
        self.writer.start()

    def poll(self):
        self.settings = (max(0.032, self.num("exp", 2.0)), self.num("gain", 100))
        for attr in ("saved", "error"):
            if getattr(self, attr, None):
                self.msg.set(getattr(self, attr))
                setattr(self, attr, None)
        if self.seq != self.used and self.frame is not None:
            self.used = self.seq
            small = Image.fromarray(self.frame[::6, ::6, ::-1].copy())
            self.mark(small)
            self.photo = ImageTk.PhotoImage(small)
            self.view.configure(image=self.photo)
            now = time.time()
            if self.app.mode == "tracking":
                busy = getattr(self, "writer", None) and self.writer.is_alive()
                if self.autosave.get() and not busy and now - self.t_saved >= self.num("every", 1):
                    self.t_saved = now
                    self.save()
                if self.correct.get() and now - self.t_corr >= 1.0:
                    self.t_corr = now
                    self.apply_correction()
        self.after(100, self.poll)

    def mark(self, small):
        """Green cross at the centre, red box on what the app thinks is the plane."""
        d = ImageDraw.Draw(small)
        x, y = small.width // 2, small.height // 2
        d.line((x - 8, y, x + 8, y), fill=(0, 255, 0))
        d.line((x, y - 8, x, y + 8), fill=(0, 255, 0))
        p = find_target(self.frame)
        if p is not None:
            tx, ty = x + p[0] / 6, y + p[1] / 6
            d.rectangle((tx - 10, ty - 10, tx + 10, ty + 10), outline=(255, 0, 0), width=2)

    def apply_correction(self):
        if not self.matrix:
            self.msg.set("Calibrate the camera before turning correction on.")
            return
        p = find_target(self.frame)
        if p is None:
            self.msg.set("No plane seen in the picture, so no correction.")
            return
        cross, alt = -np.linalg.solve(np.array(self.matrix), p) * self.GAIN
        limit = 0.1 * math.degrees(PIXEL_MM * SENSOR_H / max(self.num("fl", 1000), 50))
        cross, alt = (float(np.clip(x, -limit, limit)) for x in (cross, alt))
        el = self.app.pointing()[0]
        self.app.alt_off += alt
        self.app.az_off += cross / max(0.1, math.cos(math.radians(el)))
        self.app.show_offsets()
        self.msg.set(f"Plane {p[0]:+.0f}, {p[1]:+.0f} px from centre; correcting.")

    def goto(self, alt, az):
        m = self.app.mount
        m.Tracking = False
        m.SlewToAltAzAsync(az % 360.0, alt)
        t = time.time()
        while m.Slewing:
            if time.time() - t > 30:
                m.AbortSlew()
                raise RuntimeError("The mount took too long to move.")
            time.sleep(0.1)
        time.sleep(1.5)                   # settle
        first = self.seq
        while self.seq < first + 3:       # wait for a fresh picture
            if not self.running or time.time() - t > 40:
                raise RuntimeError("No new pictures from the camera.")
            time.sleep(0.05)
        return self.frame.copy()

    def calibrate(self):
        if self.app.mount is None or self.app.mode != "idle" or not self.running:
            self.msg.set("Connect the mount, start the camera and stop tracking first.")
            return
        self.msg.set("Calibrating... the mount will move a little.")
        self.update()
        try:
            alt, az = self.app.pointing()
            if not 5 < alt < 70:
                raise RuntimeError("Aim at a distant landmark between 5 and 70 deg elevation.")
            step = 0.15 * math.degrees(PIXEL_MM * SENSOR_H / max(self.num("fl", 1000), 50))
            caz = step / math.cos(math.radians(alt))
            cols = []
            for dalt, daz in ((0, caz), (step, 0)):
                self.goto(alt - dalt, az - daz)      # approach from one side (backlash)
                a = self.goto(alt, az)
                b = self.goto(alt + dalt, az + daz)
                cols.append([s / step for s in shift_between(a, b)])
            self.goto(alt, az)
            m = np.array(cols).T
            if np.linalg.cond(m) > 3:
                raise RuntimeError("The result doesn't make sense. Try a sharper landmark.")
            self.matrix = m.tolist()
            self.keep()
            self.msg.set("Calibrated. Redo this if you rotate the camera or change optics.")
        except Exception as exc:
            self.msg.set(f"Calibration failed: {exc}")

    def keep(self):
        data = {k: v.get() for k, v in self.v.items()}
        data["matrix"] = self.matrix
        try:
            with open(self.file, "w") as f:
                json.dump(data, f)
        except OSError:
            pass

    def close(self):
        self.keep()
        self.correct.set(False)
        self.autosave.set(False)
        self.running = False
        if self.thread:
            self.thread.join(3)
        self.withdraw()
