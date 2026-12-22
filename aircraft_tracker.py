"""
Aircraft Tracker - follows aircraft with an ASCOM telescope mount
(e.g. Sky-Watcher AZ-EQ6 Pro). Alt-az mode only.

Aircraft positions come from ADS-B data: either a free online feed
(adsb.fi / adsb.lol) or your own receiver (dump1090 / tar1090).

Needs:  pip install pywin32        (nothing else - standard library only)
Run:    python aircraft_tracker.py
"""
import base64
import colorsys
import io
import json
import math
import os
import queue
import sys
import threading
import time
import urllib.error
import urllib.request
import tkinter as tk
from tkinter import ttk, messagebox

from camera import CameraWindow
from flightinfo import InfoPanel

BASE_DIR = os.path.dirname(sys.executable if getattr(sys, "frozen", False)
                           else os.path.abspath(__file__))
SETTINGS_FILE = os.path.join(BASE_DIR, "aircraft_settings.json")
MOUNT_FILE = os.path.join(BASE_DIR, "data", "mount.txt")
LOG_FILE = os.path.join(BASE_DIR, "data", "tracking_log.csv")

SOURCES = {
    "adsb.fi (online, free)": "https://opendata.adsb.fi/api/v2/lat/{lat}/lon/{lon}/dist/{nm}",
    "adsb.lol (500 requests/day)": "https://api.adsb.lol/v2/point/{lat}/{lon}/{nm}",
    "My own receiver (enter URL)": "",
}


# --------------------------------------------------------------------------
# Geometry
# --------------------------------------------------------------------------
WGS_A = 6378137.0
WGS_E2 = 0.0066943799901413165


def ecef(lat, lon, h):
    la, lo = math.radians(lat), math.radians(lon)
    n = WGS_A / math.sqrt(1.0 - WGS_E2 * math.sin(la) ** 2)
    return ((n + h) * math.cos(la) * math.cos(lo),
            (n + h) * math.cos(la) * math.sin(lo),
            (n * (1.0 - WGS_E2) + h) * math.sin(la))


def look_angles(obs, lat, lon, h):
    """obs=(lat, lon, height m) -> (elevation deg, azimuth deg, range m)."""
    ox, oy, oz = ecef(*obs)
    x, y, z = ecef(lat, lon, h)
    dx, dy, dz = x - ox, y - oy, z - oz
    la, lo = math.radians(obs[0]), math.radians(obs[1])
    e = -math.sin(lo) * dx + math.cos(lo) * dy
    n = (-math.sin(la) * math.cos(lo) * dx - math.sin(la) * math.sin(lo) * dy
         + math.cos(la) * dz)
    u = (math.cos(la) * math.cos(lo) * dx + math.cos(la) * math.sin(lo) * dy
         + math.sin(la) * dz)
    rng = math.sqrt(e * e + n * n + u * u)
    el = math.degrees(math.asin(u / rng)) if rng > 0 else 90.0
    return el, math.degrees(math.atan2(e, n)) % 360.0, rng


def sun_altaz(lat, lon, t=None):
    """Low-precision Sun position (good to ~0.01 deg) for the safety check."""
    t = time.time() if t is None else t
    n = t / 86400.0 + 2440587.5 - 2451545.0
    L = (280.460 + 0.9856474 * n) % 360.0
    g = math.radians((357.528 + 0.9856003 * n) % 360.0)
    lam = math.radians(L + 1.915 * math.sin(g) + 0.020 * math.sin(2 * g))
    eps = math.radians(23.439 - 0.0000004 * n)
    ra = math.atan2(math.cos(eps) * math.sin(lam), math.cos(lam))
    dec = math.asin(math.sin(eps) * math.sin(lam))
    gmst = (280.46061837 + 360.98564736629 * n) % 360.0
    ha = math.radians(gmst + lon) - ra
    la = math.radians(lat)
    alt = math.asin(math.sin(la) * math.sin(dec)
                    + math.cos(la) * math.cos(dec) * math.cos(ha))
    az = math.atan2(-math.cos(dec) * math.sin(ha),
                    math.sin(dec) * math.cos(la) - math.cos(dec) * math.cos(ha) * math.sin(la))
    return math.degrees(alt), math.degrees(az) % 360.0


def moon_altaz(obs, t=None):
    """Moon (alt, az) as seen from obs, without refraction (good to about 0.1 deg).
    Shortened series from Meeus, Astronomical Algorithms, chapter 47."""
    t = time.time() if t is None else t
    T = (t + 69.0) / 86400.0 / 36525.0 + (2440587.5 - 2451545.0) / 36525.0
    lp = 218.3164477 + 481267.88123421 * T
    args = [math.radians(c + r * T) for c, r in (
        (297.8501921, 445267.1114034), (357.5291092, 35999.0502909),
        (134.9633964, 477198.8675055), (93.2720950, 483202.0175233))]

    def series(terms, fn):
        return sum(c * fn(sum(k * a for k, a in zip(m, args))) for c, *m in terms)

    lon_dist = (  # longitude (1e-6 deg), distance (m), then multiples of D, M, M', F
        (6288774, -20905355, 0, 0, 1, 0), (1274027, -3699111, 2, 0, -1, 0),
        (658314, -2955968, 2, 0, 0, 0), (213618, -569925, 0, 0, 2, 0),
        (-185116, 48888, 0, 1, 0, 0), (-114332, -3149, 0, 0, 0, 2),
        (58793, 246158, 2, 0, -2, 0), (57066, -152138, 2, -1, -1, 0),
        (53322, -170733, 2, 0, 1, 0), (45758, -204586, 2, -1, 0, 0),
        (-40923, -129620, 0, 1, -1, 0), (-34720, 108743, 1, 0, 0, 0),
        (-30383, 104755, 0, 1, 1, 0))
    lats = (  # latitude (1e-6 deg), then multiples of D, M, M', F
        (5128122, 0, 0, 0, 1), (280602, 0, 0, 1, 1), (277693, 0, 0, 1, -1),
        (173237, 2, 0, 0, -1), (55413, 2, 0, -1, 1), (46271, 2, 0, -1, -1),
        (32573, 2, 0, 0, 1), (17198, 0, 0, 2, 1))
    lam = math.radians(lp + series([(v[0], *v[2:]) for v in lon_dist], math.sin) * 1e-6)
    r = 385000560.0 + series([(v[1], *v[2:]) for v in lon_dist], math.cos)
    beta = math.radians(series(lats, math.sin) * 1e-6)
    eps = math.radians(23.439291 - 0.0130042 * T)
    ra = math.atan2(math.sin(lam) * math.cos(eps) - math.tan(beta) * math.sin(eps), math.cos(lam))
    dec = math.asin(math.sin(beta) * math.cos(eps) + math.cos(beta) * math.sin(eps) * math.sin(lam))
    gmst = (280.46061837 + 360.98564736629 * (t / 86400.0 + 2440587.5 - 2451545.0)) % 360.0
    ge = ra - math.radians(gmst)                      # longitude the Moon is overhead at
    moon = (r * math.cos(dec) * math.cos(ge), r * math.cos(dec) * math.sin(ge), r * math.sin(dec))
    dx, dy, dz = (m - o for m, o in zip(moon, ecef(*obs)))    # allows for parallax (up to 1 deg)
    la, lo = math.radians(obs[0]), math.radians(obs[1])
    e = -math.sin(lo) * dx + math.cos(lo) * dy
    n = -math.sin(la) * (math.cos(lo) * dx + math.sin(lo) * dy) + math.cos(la) * dz
    u = math.cos(la) * (math.cos(lo) * dx + math.sin(lo) * dy) + math.sin(la) * dz
    return (math.degrees(math.atan2(u, math.hypot(e, n))),
            math.degrees(math.atan2(e, n)) % 360.0)


def swap_frame(a, b, lat):
    """(alt, az) -> (dec, hour angle), and the same formula goes back again."""
    a, b, la = math.radians(a), math.radians(b), math.radians(lat)
    z = math.sin(a) * math.sin(la) + math.cos(a) * math.cos(la) * math.cos(b)
    w = math.atan2(-math.sin(b) * math.cos(a),
                   math.sin(a) * math.cos(la) - math.cos(a) * math.sin(la) * math.cos(b))
    return math.degrees(math.asin(max(-1.0, min(1.0, z)))), math.degrees(w) % 360.0


def wrap180(x):
    return (x + 180.0) % 360.0 - 180.0


def ang_sep(alt1, az1, alt2, az2):
    a1, a2 = math.radians(alt1), math.radians(alt2)
    d = math.radians(az1 - az2)
    c = math.sin(a1) * math.sin(a2) + math.cos(a1) * math.cos(a2) * math.cos(d)
    return math.degrees(math.acos(max(-1.0, min(1.0, c))))


def fnum(var, default):
    try:
        return float(var.get())
    except ValueError:
        return default


# --------------------------------------------------------------------------
# Aircraft data
# --------------------------------------------------------------------------
class Plane:
    """One aircraft position report, with dead-reckoning between reports."""

    def __init__(self, d, t_fetch):
        if d.get("alt_baro") == "ground":
            raise ValueError("on the ground")
        self.hex = str(d["hex"]).lower()
        self.d = d
        self.lat, self.lon = float(d["lat"]), float(d["lon"])
        alt = d.get("alt_geom")
        if alt is None:
            alt = d.get("alt_baro")
        if alt is None:
            raise ValueError("no altitude")
        self.alt_ft = float(alt)
        self.alt_m = self.alt_ft * 0.3048
        gs, trk = d.get("gs"), d.get("track")
        self.has_motion = gs is not None and trk is not None
        self.gs = float(gs) * 0.514444 if self.has_motion else 0.0      # m/s
        self.track = float(trk) if self.has_motion else 0.0
        vr = d.get("geom_rate", d.get("baro_rate"))                      # ft/min
        self.vr = float(vr) * 0.00508 if vr is not None else 0.0         # m/s
        self.t_fix = t_fetch - float(d.get("seen_pos") or 0.0) - 0.3
        self.call = (d.get("flight") or d.get("r") or self.hex.upper()).strip() or self.hex.upper()
        self.type = d.get("t") or ""
        self.category = d.get("category") or ""

    def position(self, t, horizon=30.0):
        dt = max(0.0, min(t - self.t_fix, horizon))
        dist = self.gs * dt
        th = math.radians(self.track)
        lat = self.lat + dist * math.cos(th) / 111320.0
        lon = self.lon + dist * math.sin(th) / (111320.0 * max(0.05, math.cos(math.radians(self.lat))))
        return lat, lon, self.alt_m + self.vr * dt


def fetch_planes(url):
    req = urllib.request.Request(url, headers={"User-Agent": "AircraftTracker/1.0"})
    with urllib.request.urlopen(req, timeout=8) as r:
        data = json.loads(r.read().decode("utf-8", "replace"))
    t_fetch = time.time()
    planes = []
    for d in (data.get("ac") or data.get("aircraft") or []):
        try:
            planes.append(Plane(d, t_fetch))
        except (KeyError, TypeError, ValueError):
            continue
    return planes


TILE_URL = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
TILE_DIR = os.path.join(BASE_DIR, "data", "tiles")
# top-down aircraft outline, nose pointing north (x right, y down)
PLANE_SHAPE = ((0, -11), (2, -7), (2, -3), (11, 3), (11, 5), (2, 2), (1.5, 7), (4, 9), (4, 11),
               (0, 10), (-4, 11), (-4, 9), (-1.5, 7), (-2, 2), (-11, 5), (-11, 3), (-2, -3), (-2, -7))
PROP_SHAPE = ((0, -10), (2, -8), (2, -3), (12, -3), (12, 1), (2, 1), (1, 7), (5, 7), (5, 10),
              (-5, 10), (-5, 7), (-1, 7), (-2, 1), (-12, 1), (-12, -3), (-2, -3), (-2, -8))
HELI_SHAPE = ((0, -7), (3, -4), (3, 1), (1, 3), (1, 11), (4, 11), (4, 13), (-4, 13), (-4, 11),
              (-1, 11), (-1, 3), (-3, 1), (-3, -4))
OTHER_SHAPE = ((0, -10), (7, 8), (0, 4), (-7, 8))

def _mirror(*right):
    """Full outline from its right-hand half, listed nose to tail."""
    return right + tuple((-x, y) for x, y in reversed(right) if x)


WIDE_SHAPE = _mirror((0, -14), (3, -10), (3, -4), (15, 5), (15, 8), (3, 3), (2, 9), (7, 13), (7, 15), (0, 13))
HEAVY_SHAPE = _mirror((0, -14), (3, -10), (3, -5), (6, -3), (6, -6), (8, -6), (8, -1), (10, 1), (10, -2),
                      (12, -2), (12, 3), (16, 6), (16, 9), (3, 3), (2, 9), (7, 13), (7, 15), (0, 13))
BIZ_SHAPE = _mirror((0, -12), (1.5, -8), (1.5, -1), (10, 4), (10, 6), (1.5, 3), (1.5, 4), (4, 4), (4, 9),
                    (1.5, 9), (1, 10), (6, 11), (6, 13), (0, 12))
FAST_SHAPE = _mirror((0, -13), (2, -6), (2, -3), (10, 6), (10, 8), (3, 7), (3, 9), (6, 12), (2, 12), (0, 10))
TWIN_SHAPE = _mirror((0, -11), (2, -8), (2, -3), (4, -3), (4, -6), (6, -6), (6, -3), (13, -2), (13, 1),
                     (2, 2), (1.5, 8), (6, 9), (6, 11), (0, 11))
GLIDER_SHAPE = _mirror((0, -9), (1, -6), (1, -2), (17, -1), (17, 1), (1, 2), (0.7, 8), (5, 9), (5, 10), (0, 10))
BALLOON_SHAPE = _mirror((0, -12), (5, -10), (8, -5), (7, 0), (3, 5), (1.5, 6), (2.5, 7), (2.5, 11), (0, 11))
DRONE_SHAPE = ((-9, -11), (-5, -7), (-2, -4), (2, -4), (5, -7), (9, -11), (11, -9), (7, -5), (4, -2), (4, 2),
               (7, 5), (11, 9), (9, 11), (5, 7), (2, 4), (-2, 4), (-5, 7), (-9, 11), (-11, 9), (-7, 5),
               (-4, 2), (-4, -2), (-7, -5), (-11, -9))


def _types(text):
    return set(text.split())


# ICAO type codes; a code not listed here falls back to the ADS-B category, then to "jet"
PROP_TYPES = _types("""C150 C152 C170 C172 C72R C177 C182 C82R C206 C210 C208 PA18 P28A P28B P28R
P28T PA24 PA32 PA38 PA46 P46T SR20 SR22 S22T DA40 DV20 BE33 BE35 BE36 PC12 PC6T TBM7 TBM8 TBM9
RV6 RV7 RV8 GA8 M20P M20T AA5 TB20 G115""")
TWIN_TYPES = _types("""PA27 PA31 PA34 PA44 DA42 DA62 BE20 BE58 BE9L B350 AT43 AT45 AT46 AT72 AT75 AT76
DH8A DH8B DH8C DH8D SF34 SB20 D228 D328 JS31 JS32 JS41 E110 E120 F27 F50 BN2P BN2T DHC6 C130 C30J
A400 P3""")
HELI_TYPES = _types("""EC20 EC30 EC35 EC45 EC55 EC75 A109 A119 A139 A169 A189 AS50 AS55 AS65 B06 B407
B412 B429 R22 R44 R66 S61 S76 S92 H47 H60 H64 EH10 EXPL G2CA MI8""")
HEAVY_TYPES = _types("""A124 A225 A342 A343 A345 A346 A388 B741 B742 B743 B744 B748 B74S B74R BLCF
C5M C17 IL76 IL96 K35R E3CF E3TF""")
WIDE_TYPES = _types("""A306 A30B A310 A332 A333 A337 A338 A339 A359 A35K B762 B763 B764 B772 B773 B77L
B77W B778 B779 B788 B789 B78X MD11 DC10 A3ST""")
BIZ_TYPES = _types("""C25A C25B C25C C25M C500 C510 C525 C550 C560 C56X C650 C680 C68A C700 C750 CL30
CL35 CL60 GL5T GL7T GLEX GLF4 GLF5 GLF6 GA5C GA6C G150 G280 E50P E55P E545 E550 FA10 FA20 FA50 FA7X
FA8X F900 F2TH LJ35 LJ40 LJ45 LJ60 LJ75 H25B HA4T PC24 EA50 SF50 PRM1 BE40""")
FAST_TYPES = _types("""EUFI F15 F16 F18 F18H F18S F22 F35 TOR HAWK T38 RFAL GRIF SU27 MG29 A10 PC21 TEX2
TUCA""")
GLIDER_TYPES = _types("""GLID DISC DG40 DG80 AS21 AS25 AS29 LS4 LS8 VENT ARCP""")

KINDS = (("jet", "Airliner"), ("wide", "Wide-body"), ("heavy", "4-engine"), ("biz", "Business jet"),
         ("fast", "Fast jet"), ("twin", "Twin prop"), ("prop", "Light prop"), ("heli", "Helicopter"),
         ("glider", "Glider"), ("balloon", "Balloon"), ("drone", "Drone"), ("other", "Unknown"))


def aircraft_kind(type_code, category):
    """One of the KINDS keys, from the type code, else the ADS-B category."""
    if type_code == "BALL" or category == "B2":
        return "balloon"
    for kind, types in (("heli", HELI_TYPES), ("heavy", HEAVY_TYPES), ("wide", WIDE_TYPES),
                        ("biz", BIZ_TYPES), ("fast", FAST_TYPES), ("twin", TWIN_TYPES),
                        ("prop", PROP_TYPES), ("glider", GLIDER_TYPES)):
        if type_code in types:
            return kind
    special = {"A7": "heli", "B1": "glider", "B4": "glider", "B6": "drone"}.get(category)
    if special:
        return special
    if type_code:
        return "jet"
    return {"A1": "prop", "A2": "jet", "A3": "jet", "A4": "jet", "A5": "wide", "A6": "fast"}.get(category, "other")


SHAPES = {"jet": PLANE_SHAPE, "wide": WIDE_SHAPE, "heavy": HEAVY_SHAPE, "biz": BIZ_SHAPE,
          "fast": FAST_SHAPE, "twin": TWIN_SHAPE, "prop": PROP_SHAPE, "heli": HELI_SHAPE,
          "glider": GLIDER_SHAPE, "balloon": BALLOON_SHAPE, "drone": DRONE_SHAPE, "other": OTHER_SHAPE}


def world_px(lat, lon, z):
    """Web Mercator pixel position at zoom level z."""
    n = 256 * 2 ** z
    la = math.radians(max(-85.0, min(85.0, lat)))
    return (lon + 180.0) / 360.0 * n, (1.0 - math.asinh(math.tan(la)) / math.pi) / 2.0 * n


def _vec(az, el):
    a, e = math.radians(az), math.radians(el)
    return (math.sin(a) * math.cos(e), math.cos(a) * math.cos(e), math.sin(e))


def _unvec(v):
    return math.degrees(math.asin(max(-1.0, min(1.0, v[2])))), math.degrees(math.atan2(v[0], v[1])) % 360.0


def _rot(psi, a, b):
    """Rotation taking true-frame vectors (E, N, Up) into the mount's frame.
    psi = azimuth offset, a and b = tilt about the east and north axes, all in degrees."""
    pr, ar, br = math.radians(-psi), math.radians(a), math.radians(b)
    rz = ((math.cos(pr), -math.sin(pr), 0), (math.sin(pr), math.cos(pr), 0), (0, 0, 1))
    ry = ((math.cos(br), 0, math.sin(br)), (0, 1, 0), (-math.sin(br), 0, math.cos(br)))
    rx = ((1, 0, 0), (0, math.cos(ar), -math.sin(ar)), (0, math.sin(ar), math.cos(ar)))
    mul = lambda m, n: tuple(tuple(sum(m[i][k] * n[k][j] for k in range(3)) for j in range(3)) for i in range(3))
    return mul(rz, mul(ry, rx))


def _apply(m, v, transpose=False):
    if transpose:
        return tuple(sum(m[k][i] * v[k] for k in range(3)) for i in range(3))
    return tuple(sum(m[i][k] * v[k] for k in range(3)) for i in range(3))


def model_to_mount(par, el, az):
    return _unvec(_apply(_rot(*par), _vec(az, el)))


def model_to_true(par, alt, az):
    return _unvec(_apply(_rot(*par), _vec(az, alt), True))


def _solve(m, v):
    n = len(v)
    a = [list(m[i]) + [v[i]] for i in range(n)]
    for c in range(n):
        piv = max(range(c, n), key=lambda r: abs(a[r][c]))
        if abs(a[piv][c]) < 1e-12:
            return None
        a[c], a[piv] = a[piv], a[c]
        for r in range(n):
            if r != c:
                f = a[r][c] / a[c][c]
                a[r] = [x - f * y for x, y in zip(a[r], a[c])]
    return [a[i][n] / a[i][i] for i in range(n)]


def fit_model(points):
    """points: (true az, true el or None, mount alt, mount az) per landmark.
    Finds azimuth offset (and tilt if there are enough measurements). Returns a dict."""
    def residuals(par):
        out = []
        for az_t, el_t, alt_m, az_m in points:
            # an unknown landmark height only affects the tilt term slightly, so
            # use where the mount actually points as its elevation
            e_alt, e_az = model_to_mount(par, alt_m if el_t is None else el_t, az_t)
            out.append(wrap180(e_az - az_m) * math.cos(math.radians(alt_m)))
            if el_t is not None:
                out.append(e_alt - alt_m)
        return out
    psi0 = sum(wrap180(az_m - az_t) for az_t, _, _, az_m in points) / len(points)
    free = (0, 1, 2) if len(residuals((0, 0, 0))) >= 4 else (0,)
    for attempt in (free, (0,)):
        par = [psi0, 0.0, 0.0]
        ok = True
        for _ in range(30):
            r = residuals(par)
            jac = []
            for i in attempt:
                hi, lo = list(par), list(par)
                hi[i] += 1e-4
                lo[i] -= 1e-4
                jac.append([(x - y) / 2e-4 for x, y in zip(residuals(hi), residuals(lo))])
            jtj = [[sum(p * q for p, q in zip(jac[i], jac[j])) for j in range(len(attempt))] for i in range(len(attempt))]
            step = _solve(jtj, [-sum(p * q for p, q in zip(jac[i], r)) for i in range(len(attempt))])
            if step is None:
                ok = False
                break
            for k, i in enumerate(attempt):
                par[i] += step[k]
            if max(abs(x) for x in step) < 1e-7:
                break
        if ok and len(attempt) == 3:        # can these landmarks really pin the tilt down?
            diag = [(_solve(jtj, [1.0 if i == j else 0.0 for i in range(3)]) or [1e9] * 3)[j] for j in (1, 2)]
            ok = all(d > 0 and math.sqrt(d) * 0.05 < 0.15 for d in diag)   # assumes 0.05 deg of noise
        if ok and all(abs(x) < 20 for x in par):
            break
    else:
        return None
    res = residuals(par)
    zen = _unvec(_apply(_rot(*par), (0, 0, 1), True))      # where the mount's "up" really points
    return {"par": tuple(par), "tilt_fitted": attempt == (0, 1, 2),
            "tilt": 90.0 - zen[0], "lean_az": zen[1],
            "resid": res, "worst": max(abs(x) for x in res)}


def alt_colour(ft):
    """Trail colour by height: orange when low, through green and blue to purple at 40,000 ft."""
    f = int(max(0.0, min(ft, 40000.0)) // 2000) * 2000 / 40000.0
    r, g, b = colorsys.hsv_to_rgb(0.08 + 0.72 * f, 0.9, 0.95)
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


def px_latlon(px, py, z):
    """Inverse of world_px."""
    n = 256 * 2 ** z
    return math.degrees(math.atan(math.sinh(math.pi * (1 - 2 * py / n)))), px / n * 360.0 - 180.0


SAT_URL = "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}"
SAT_CREDIT = "Tiles \u00a9 Esri \u2014 Source: Esri, Vantor, Earthstar Geographics, and the GIS User Community"


def load_tile(z, x, y, layer="street"):
    """PNG bytes of one map tile. Street tiles are kept on disk for 30 days; satellite
    imagery (Esri's terms don't allow saving it) is only ever held in memory."""
    headers = {"User-Agent": "AircraftTracker/1.0 (personal ADS-B app)"}
    if layer == "satellite":
        from PIL import Image                 # the imagery is JPEG, which Tk can't show
        req = urllib.request.Request(SAT_URL.format(z=z, x=x, y=y), headers=headers)
        with urllib.request.urlopen(req, timeout=8) as r:
            raw = r.read()
        out = io.BytesIO()
        Image.open(io.BytesIO(raw)).convert("RGB").save(out, "PNG")
        return out.getvalue()
    path = os.path.join(TILE_DIR, f"{z}_{x}_{y}.png")
    fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < 30 * 86400
    if not fresh:
        req = urllib.request.Request(TILE_URL.format(z=z, x=x, y=y), headers=headers)
        with urllib.request.urlopen(req, timeout=8) as r:
            png = r.read()
        os.makedirs(TILE_DIR, exist_ok=True)
        with open(path, "wb") as f:
            f.write(png)
    with open(path, "rb") as f:
        return f.read()


def load_settings():
    try:
        with open(SETTINGS_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


# --------------------------------------------------------------------------
# Application
# --------------------------------------------------------------------------
class App(tk.Tk):
    KP = 1.5             # 1/s   pointing-error correction strength
    PRED_DT = 0.5        # s     window for measuring the target's angular rate
    BLEND_TAU = 2.0      # s     smoothing of jumps when a new position report arrives
    SUN_KEEP_OUT = 10.0  # deg
    LOST_DEG = 30.0      # deg
    SETTLE_S = 2.0       # s     allowance for a GoTo to speed up and slow down
    CLOSE_DEG = 3.0      # deg   GoTo again if it arrives further behind than this
    MAX_SLEWS = 4
    POLL_S = 2.0         # s     between feed requests (be kind to the free servers)
    COLS = ("Callsign", "Type", "Alt (ft)", "Speed (kt)", "Range (km)", "Elev", "Az")

    def __init__(self):
        super().__init__()
        self.title("Aircraft Tracker - ASCOM mount")
        try:
            self._logo = tk.PhotoImage(data=ICON_PNG_B64)
            self.iconphoto(True, self._logo)
        except Exception:
            pass
        w = min(1200, self.winfo_screenwidth() - 60)
        h = min(820, self.winfo_screenheight() - 110)
        self.geometry(f"{w}x{h}+20+20")
        self.minsize(980, 640)

        cfg = load_settings()
        if cfg.get("source") not in SOURCES:      # old or removed feed name
            cfg.pop("source", None)
        self.v = {
            "lat": tk.StringVar(value=str(cfg.get("lat", "54.597"))),
            "lon": tk.StringVar(value=str(cfg.get("lon", "-5.930"))),
            "elev": tk.StringVar(value=str(cfg.get("elev", "20"))),
            "source": tk.StringVar(value=cfg.get("source", list(SOURCES)[0])),
            "url": tk.StringVar(value=cfg.get("url", "http://localhost:8080/data/aircraft.json")),
            "nm": tk.StringVar(value=str(cfg.get("nm", "50"))),
            "minalt": tk.StringVar(value=str(cfg.get("minalt", "5"))),
            "lead": tk.StringVar(value=str(cfg.get("lead", "0.3"))),
            "step": tk.StringVar(value="0.05"),
            "maxrate": tk.StringVar(value=str(cfg.get("maxrate", ""))),
            "solar": tk.BooleanVar(value=False),
        }
        keys = ("feed", "state", "target", "mount", "err", "rates", "offs")
        self.s = {k: tk.StringVar(value="-") for k in keys}

        self.obs = (54.597, -5.930, 20.0)
        self.fetch_url = ""
        self.planes = {}
        self.selected = None
        self.trails = {}                  # hex -> [(lat, lon, alt_ft, time)] of past positions
        self.last_ok = None
        self.feed_err = None
        self.lock = threading.Lock()
        self.inbox = None
        self.quit = threading.Event()
        self.last_draw = 0.0

        self.mount = None
        self.model, self.cal_pts = None, []
        self.signs = (1.0, 1.0)
        self.goto_mode = False
        self.max_rate = 2.0
        self.rate_known = True
        self.history, self.log_new = [], True
        self.sent = {}                # last rate sent to each axis, and when
        self.goto_speed = None        # measured GoTo speed, deg/s
        self.signs_known = False      # axis directions checked since connecting
        self.limited = False          # axis speed limit hit on the last update
        self.slews, self.slew_from = 0, (0.0, 0.0)
        self.slew_done, self.t_due = False, 0.0
        self.mode = "idle"            # idle | slewing | tracking
        self.tracked = None
        self.rec = None
        self.blend = (0.0, 0.0)
        self.t_blend = 0.0
        self.t_slew = 0.0
        self.min_alt = 5.0
        self.lead = 0.3
        self.alt_off = self.az_off = self.t_off = 0.0
        self.last_mount = None

        self.zoom = 9
        self.tiles, self.tile_wanted, self.map_pts = {}, {}, []
        self.layer = "street"
        self.tile_jobs, self.tile_done = queue.Queue(), queue.Queue()
        threading.Thread(target=self.tile_loop, daemon=True).start()

        self.landmark, self.picking, self.align_win = None, False, None
        self.map_origin = (0.0, 0.0)
        self.map_centre, self.drag, self.obs_xy = None, None, (0.0, 0.0)

        self.build()
        bar = tk.Menu(self)
        menu = tk.Menu(bar, tearoff=False)
        menu.add_command(label="Landmark align...", command=self.open_align)
        bar.add_cascade(label="Align", menu=menu)
        self.config(menu=bar)
        self.apply_settings()
        threading.Thread(target=self.poll_loop, daemon=True).start()
        self.pump()

        for key, kw in (("<Up>", dict(alt=1)), ("<Down>", dict(alt=-1)),
                        ("<Left>", dict(az=-1)), ("<Right>", dict(az=1)),
                        ("<comma>", dict(t=-1)), ("<period>", dict(t=1))):
            self.bind(key, lambda e, kw=kw: self.key_nudge(**kw))
        self.bind("<Escape>", lambda e: self.stop("STOPPED by user."))
        self.protocol("WM_DELETE_WINDOW", self.on_close)

    # ------------------------------------------------------------------ UI
    def build(self):
        self.columnconfigure(1, weight=1)
        self.rowconfigure(0, weight=1)
        side = ttk.Frame(self)
        side.grid(row=0, column=0, sticky="ns")
        buttons = ttk.Frame(side, padding=(8, 8, 8, 0))     # never scrolls, so STOP is always there
        buttons.pack(fill="x")
        left = self.scroll_column(side)
        right = ttk.Frame(self, padding=(0, 8, 8, 8))
        right.grid(row=0, column=1, sticky="nsew")

        box = ttk.LabelFrame(left, text="Status", padding=6)
        box.pack(fill="x", pady=(0, 8))
        labels = (("State", "state"), ("Target", "target"), ("Mount", "mount"),
                  ("Error", "err"), ("Rates", "rates"), ("Nudges", "offs"))
        for r, (text, key) in enumerate(labels):
            ttk.Label(box, text=text + ":").grid(row=r, column=0, sticky="nw")
            ttk.Label(box, textvariable=self.s[key], wraplength=190, justify="left").grid(
                row=r, column=1, sticky="w", padx=6)

        nud = ttk.LabelFrame(left, text="Nudge (arrows; , . for time)", padding=6)
        nud.pack(fill="x", pady=(0, 8))
        spec = (("Alt +", dict(alt=1), 0, 1), ("Alt -", dict(alt=-1), 2, 1),
                ("Az -", dict(az=-1), 1, 0), ("Az +", dict(az=1), 1, 2),
                ("Earlier", dict(t=-1), 3, 0), ("Later", dict(t=1), 3, 2))
        for text, kw, r, c in spec:
            ttk.Button(nud, text=text, width=8, command=lambda kw=kw: self.nudge(**kw)).grid(
                row=r, column=c, padx=2, pady=1)
        ttk.Button(nud, text="Reset", width=8, command=self.reset_nudges).grid(row=2, column=1)

        # location
        loc = ttk.LabelFrame(left, text="Your location", padding=8)
        loc.pack(fill="x")
        for r, (label, key) in enumerate((("Latitude", "lat"), ("Longitude (E+)", "lon"),
                                          ("Elevation (m)", "elev"))):
            ttk.Label(loc, text=label).grid(row=r, column=0, sticky="w", pady=1)
            e = ttk.Entry(loc, textvariable=self.v[key], width=12)
            e.grid(row=r, column=1, sticky="w", padx=6)
            e.bind("<Return>", lambda _e: self.apply_settings())
        ttk.Button(loc, text="Apply", command=self.apply_settings).grid(
            row=3, column=0, columnspan=2, sticky="we", pady=(6, 0))

        # data source
        src = ttk.LabelFrame(left, text="Aircraft data (ADS-B)", padding=8)
        src.pack(fill="x", pady=8)
        cb = ttk.Combobox(src, textvariable=self.v["source"], values=list(SOURCES),
                          state="readonly", width=30)
        cb.grid(row=0, column=0, columnspan=2, sticky="we")
        cb.bind("<<ComboboxSelected>>", lambda _e: self.apply_settings())
        ttk.Label(src, text="Receiver URL").grid(row=1, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(src, textvariable=self.v["url"], width=32).grid(
            row=2, column=0, columnspan=2, sticky="we")
        ttk.Label(src, text="Search radius (nm)").grid(row=3, column=0, sticky="w", pady=(6, 0))
        ttk.Entry(src, textvariable=self.v["nm"], width=6).grid(row=3, column=1, sticky="w", pady=(6, 0))
        ttk.Label(src, textvariable=self.s["feed"], wraplength=240, foreground="#444").grid(
            row=4, column=0, columnspan=2, sticky="w", pady=(6, 0))

        # mount settings
        op = ttk.LabelFrame(left, text="Mount settings", padding=8)
        op.pack(fill="x")
        for r, (label, key) in enumerate((("Min elevation (deg)", "minalt"),
                                          ("Lead time (s)", "lead"),
                                          ("Nudge step (deg)", "step"),
                                          ("Max speed (deg/s)\nblank = automatic", "maxrate"))):
            ttk.Label(op, text=label).grid(row=r, column=0, sticky="w", pady=1)
            ttk.Entry(op, textvariable=self.v[key], width=6).grid(row=r, column=1, sticky="w", padx=6)
        ttk.Checkbutton(op, text="Solar filter fitted\n(allow pointing near the Sun)",
                        variable=self.v["solar"]).grid(row=4, column=0, columnspan=2,
                                                       sticky="w", pady=(6, 0))
        ttk.Label(left, wraplength=270, justify="left", foreground="#444", text=(
            "Alt-az mode only. Level the tripod and align first. "
            "ADS-B positions are a second or two old, so expect to nudge. Keep a hand "
            "ready for STOP, and keep clear of the mount while it moves.")).pack(
            anchor="w", pady=(10, 0))

        # right: map + control panel
        top = ttk.Frame(right)
        top.pack(fill="both", expand=True)
        mf = ttk.Frame(top)
        self.map = tk.Canvas(mf, bg="#d9d9d9", highlightthickness=0, width=340, height=340)
        self.map.pack(fill="both", expand=True)
        self.map.bind("<Button-1>", self.map_press)
        self.map.bind("<B1-Motion>", self.map_drag)
        self.map.bind("<ButtonRelease-1>", self.map_release)
        self.map.bind("<Double-1>", lambda e: self.on_map_click(e) and self.track_selected())
        self.map.bind("<MouseWheel>", lambda e: self.set_zoom(1 if e.delta > 0 else -1))
        self.map.bind("<Configure>", lambda _e: self.draw_map(time.time()))
        for i, (text, d) in enumerate((("+", 1), ("\u2212", -1))):
            ttk.Button(mf, text=text, width=3, command=lambda d=d: self.set_zoom(d)).place(x=8, y=8 + 30 * i)
        ttk.Button(mf, text="\u25ce", width=3, command=self.recentre).place(x=8, y=68)
        self.layer_btn = ttk.Button(mf, text="Sat", width=4, command=self.toggle_layer)
        self.layer_btn.place(x=8, y=98)

        mf.pack(side="left", fill="both", expand=True)
        self.info = InfoPanel(top, self, mf)

        ttk.Button(buttons, text="1. Connect mount...", command=self.connect).pack(fill="x", ipady=2)
        ttk.Button(buttons, text="2. Track selected aircraft", command=self.track_selected).pack(
            fill="x", pady=4, ipady=2)
        tk.Button(buttons, text="STOP  (Esc)", bg="#d9534f", fg="white",
                  font=("Segoe UI", 12, "bold"),
                  command=lambda: self.stop("STOPPED by user.")).pack(fill="x", ipady=4)
        ttk.Button(buttons, text="Camera...", command=self.open_camera).pack(fill="x", pady=4)

        # aircraft list
        lf = ttk.Frame(right)
        lf.pack(fill="both", pady=(8, 0))
        self.tree = ttk.Treeview(lf, columns=self.COLS, show="headings", selectmode="browse", height=8)
        sb = ttk.Scrollbar(lf, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        for c, wd in zip(self.COLS, (110, 70, 85, 85, 90, 60, 60)):
            self.tree.heading(c, text=c)
            self.tree.column(c, width=wd, anchor="center")
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.on_select)
        self.tree.bind("<Double-1>", lambda _e: self.track_selected())

    def scroll_column(self, parent):
        """A vertically scrolling frame that fills the rest of parent."""
        holder = ttk.Frame(parent)
        holder.pack(fill="both", expand=True, pady=(8, 0))
        cv = tk.Canvas(holder, highlightthickness=0, width=280, height=100)
        bg = ttk.Style().lookup("TFrame", "background")
        if bg:
            cv.configure(bg=bg)
        sb = ttk.Scrollbar(holder, orient="vertical", command=cv.yview)
        cv.configure(yscrollcommand=sb.set)
        sb.pack(side="right", fill="y")
        cv.pack(side="left", fill="both", expand=True)
        inner = ttk.Frame(cv, padding=(8, 0, 8, 8))
        win = cv.create_window(0, 0, window=inner, anchor="nw")
        inner.bind("<Configure>", lambda _e: cv.configure(scrollregion=cv.bbox("all"),
                                                          width=inner.winfo_reqwidth()))
        cv.bind("<Configure>", lambda e: cv.itemconfigure(win, width=e.width))

        def wheel(e):
            if isinstance(e.widget, str) or isinstance(e.widget, ttk.Combobox):
                return          # leave drop-down lists alone
            if inner.winfo_height() > cv.winfo_height():
                cv.yview_scroll(-1 if e.delta > 0 else 1, "units")

        cv.configure(yscrollincrement=30)
        holder.bind("<Enter>", lambda _e: cv.bind_all("<MouseWheel>", wheel))
        holder.bind("<Leave>", lambda _e: cv.unbind_all("<MouseWheel>"))
        return inner

    # ------------------------------------------------------------ settings
    def apply_settings(self):
        try:
            lat, lon = float(self.v["lat"].get()), float(self.v["lon"].get())
            elev = float(self.v["elev"].get())
            nm = max(5, min(250, int(float(self.v["nm"].get()))))
            if not (-90 <= lat <= 90 and -180 <= lon <= 180):
                raise ValueError
        except ValueError:
            messagebox.showerror("Input error", "Check latitude, longitude, elevation and radius.")
            return
        self.obs = (lat, lon, elev)
        self.map_centre = None
        template = SOURCES.get(self.v["source"].get(), "")
        self.fetch_url = (template.format(lat=f"{lat:.4f}", lon=f"{lon:.4f}", nm=nm)
                          if template else self.v["url"].get().strip())
        self.s["feed"].set("Connecting to feed...")

    def save_settings(self):
        try:
            with open(SETTINGS_FILE, "w") as f:
                json.dump({k: self.v[k].get() for k in
                           ("lat", "lon", "elev", "source", "url", "nm", "minalt", "lead", "maxrate")}, f)
        except Exception:
            pass

    # ---------------------------------------------------------------- feed
    def poll_loop(self):
        backoff = self.POLL_S
        while not self.quit.is_set():
            url = self.fetch_url
            planes, msg, delay = None, None, self.POLL_S
            if url:
                try:
                    planes = fetch_planes(url)
                    backoff = self.POLL_S
                except urllib.error.HTTPError as exc:
                    msg = f"HTTPError: {exc}"
                    if exc.code == 429:           # too many requests: slow down
                        backoff = min(backoff * 2, 60.0)
                        try:
                            delay = max(backoff, float(exc.headers.get("Retry-After")))
                        except (TypeError, ValueError):
                            delay = backoff
                        msg = (f"Rate limited (429). Retrying at "
                               f"{time.strftime('%H:%M:%S', time.localtime(time.time() + delay))}")
                except Exception as exc:
                    msg = f"{type(exc).__name__}: {exc}"
            with self.lock:
                self.inbox = (time.time(), planes, msg)
            # wait in short steps so that changing the feed takes effect at once
            end = time.monotonic() + delay
            while time.monotonic() < end and self.fetch_url == url:
                if self.quit.wait(0.2):
                    return
            if self.fetch_url != url:
                backoff = self.POLL_S
                self.quit.wait(1.0)

    def pump(self):
        with self.lock:
            box, self.inbox = self.inbox, None
        if box:
            t, planes, msg = box
            if planes is not None:
                self.planes = {p.hex: p for p in planes}
                self.record_trails()
                self.last_ok, self.feed_err = t, None
            elif msg:
                self.feed_err = msg
        now = time.time()
        if now - self.last_draw >= 1.0:
            self.last_draw = now
            if self.feed_err:
                self.s["feed"].set(f"Feed problem: {self.feed_err}")
            elif self.last_ok:
                self.s["feed"].set(f"{len(self.planes)} aircraft with positions "
                                   f"(updated {now - self.last_ok:.0f} s ago)")
            self.refresh_table(now)
            self.draw_map(now)
        elif not self.tile_done.empty():      # show tiles as they arrive
            self.draw_map(now)
        self.after(250, self.pump)

    def record_trails(self):
        """Remember where each aircraft has been, for the trail shown when you select one."""
        for p in self.planes.values():
            tr = self.trails.setdefault(p.hex, [])
            if tr:
                la, lo, _, t0 = tr[-1]
                if p.t_fix <= t0 + 0.5:
                    continue
                if math.hypot((p.lat - la) * 111320, (p.lon - lo) * 111320 * math.cos(math.radians(la))) < 100:
                    continue
            tr.append((p.lat, p.lon, p.alt_ft, p.t_fix))
            if len(tr) > 2000:
                del tr[:200]
        old = time.time() - 3600
        for h in [h for h, tr in self.trails.items() if tr[-1][3] < old]:
            del self.trails[h]

    def draw_trail(self, cv, p, now, left, top, z):
        lat, lon, _ = p.position(now)
        pts = [(*world_px(la, lo, z), alt, t) for la, lo, alt, t in self.trails.get(p.hex, [])]
        pts.append((*world_px(lat, lon, z), p.alt_ft, now))
        runs, cur = [], None
        for a, b in zip(pts, pts[1:]):
            if b[3] - a[3] > 90:                 # the feed lost it for a while: don't join across the gap
                cur = None
                continue
            col = alt_colour((a[2] + b[2]) / 2)
            if cur is None or cur[0] != col:
                cur = [col, [(a[0] - left, a[1] - top)]]
                runs.append(cur)
            cur[1].append((b[0] - left, b[1] - top))
        for col, line in runs:
            flat = [v for xy in line for v in xy]
            if len(flat) >= 4:
                cv.create_line(flat, fill="black", width=5, capstyle="round", joinstyle="round")
                cv.create_line(flat, fill=col, width=3, capstyle="round", joinstyle="round")
        w = cv.winfo_width()                     # small height scale, top right
        for i in range(5):
            cv.create_rectangle(w - 190 + 36 * i, 6, w - 154 + 36 * i, 16, fill=alt_colour(i * 10000 + 1), outline="")
            self.halo(cv, w - 172 + 36 * i, 26, f"{i * 10}k", font=("Segoe UI", 7))

    def look(self, p, t):
        lat, lon, h = p.position(t)
        return look_angles(self.obs, lat, lon, h)

    def refresh_table(self, now):
        rows = []
        for p in self.planes.values():
            el, az, rng = self.look(p, now)
            if el >= 0.0:
                rows.append((rng, p, el, az))
        rows.sort(key=lambda r: r[0])
        existing = set(self.tree.get_children())
        wanted = set()
        for i, (rng, p, el, az) in enumerate(rows[:250]):
            vals = (p.call, p.type, f"{p.alt_ft:,.0f}", f"{p.gs / 0.514444:.0f}",
                    f"{rng / 1000:.1f}", f"{el:.1f}", f"{az:.0f}")
            if p.hex in existing:
                self.tree.item(p.hex, values=vals)
            else:
                self.tree.insert("", "end", iid=p.hex, values=vals)
            self.tree.move(p.hex, "", i)
            wanted.add(p.hex)
        for iid in existing - wanted:
            self.tree.delete(iid)
        if self.selected in wanted and not self.tree.selection():
            self.tree.selection_set(self.selected)

    # ------------------------------------------------------ landmark align
    def open_align(self):
        if self.align_win is not None and self.align_win.winfo_exists():
            self.align_win.lift()
            return
        self.stop("Stopped for alignment.")
        win = self.align_win = tk.Toplevel(self)
        win.title("Landmark align (alt-az)")
        win.resizable(False, False)
        win.transient(self)
        outer = ttk.Frame(win, padding=12)
        outer.pack()
        box = ttk.Frame(outer)
        box.grid(row=0, column=0, sticky="n", padx=(0, 16))
        side = ttk.Frame(outer)
        side.grid(row=0, column=1, sticky="n")
        self.fit_msg = tk.StringVar(value=self.model_text())
        self.align_msg = tk.StringVar(value="Connect the mount first. Level the tripod.")

        def step(text):
            ttk.Label(box, text=text, wraplength=300, justify="left").pack(anchor="w", pady=(8, 2))

        step("1. Level the telescope tube, then press:")
        ttk.Button(box, text="Tube is level", command=self.sync_level).pack(fill="x")
        step("2. Pick a distant landmark on the map (zoom in first).")
        ttk.Button(box, text="Pick on map", command=self.pick_landmark).pack(fill="x")
        step("3. Centre it in the eyepiece. Hold a button to move. Watch for the Sun: "
             "never look near it without a proper solar filter.")
        pad = ttk.Frame(box)
        pad.pack()
        fast = tk.BooleanVar(value=False)
        for text, axis, sign, r, c in (("Up", 1, 1, 0, 1), ("Left", 0, -1, 1, 0),
                                       ("Right", 0, 1, 1, 2), ("Down", 1, -1, 2, 1)):
            b = ttk.Button(pad, text=text, width=8)
            b.grid(row=r, column=c, padx=2, pady=2)
            b.bind("<ButtonPress-1>",
                   lambda _e, a=axis, d=sign: self.jog(a, d * (1.0 if fast.get() else 0.1)))
            b.bind("<ButtonRelease-1>", lambda _e, a=axis: self.jog(a, 0.0))
        ttk.Checkbutton(box, text="Fast", variable=fast).pack()
        step("4. With the landmark centred, press:")
        ttk.Button(box, text="Sync bearing", command=self.sync_bearing).pack(fill="x")
        step("Or use the Moon instead of steps 1 to 4: centre it in the eyepiece with "
             "the buttons above, then press:")
        ttk.Button(box, text="Sync on Moon", command=self.sync_moon).pack(fill="x")
        ttk.Label(box, textvariable=self.align_msg, wraplength=300, foreground="#6a1b9a").pack(pady=(10, 0))

        ttk.Label(side, text="Multi-landmark align (alt-az)", font=("Segoe UI", 10, "bold")).pack(anchor="w")
        ttk.Label(side, wraplength=300, justify="left", text=(
            "Records 2 or 3 landmarks to work out your north error and tripod tilt, then "
            "corrects for them while tracking. Choose landmarks spread around the horizon, "
            "at least 90 degrees apart. Level the tube first (step 1).")).pack(anchor="w", pady=4)
        self.n_marks = tk.IntVar(value=2)
        row = ttk.Frame(side)
        row.pack(anchor="w")
        for n in (2, 3):
            ttk.Radiobutton(row, text=f"{n} landmarks", variable=self.n_marks, value=n,
                            command=self.clear_points).pack(side="left", padx=(0, 8))
        ttk.Label(side, wraplength=300, text="Landmark height above you in metres (blank if unknown). "
                  "Heights let it measure tilt with fewer landmarks.").pack(anchor="w", pady=(8, 0))
        self.mark_h = tk.StringVar()
        ttk.Entry(side, textvariable=self.mark_h, width=8).pack(anchor="w")
        ttk.Button(side, text="Record this landmark", command=self.record_point).pack(fill="x", pady=(8, 2))
        ttk.Label(side, textvariable=self.fit_msg, wraplength=300, justify="left",
                  foreground="#6a1b9a").pack(anchor="w", pady=4)
        ttk.Button(side, text="Clear correction", command=self.clear_model).pack(fill="x")

        def close():
            self.picking = False
            self.jog(0, 0.0)
            self.jog(1, 0.0)
            win.destroy()

        win.protocol("WM_DELETE_WINDOW", close)

    def model_text(self):
        m = self.model
        if m is None:
            return "No correction active."
        t = (f"Tilt {m['tilt']:.2f} deg (leans towards bearing {m['lean_az']:.0f})."
             if m["tilt_fitted"] else "Tilt could not be measured.")
        return f"Correction ACTIVE: north error {m['par'][0]:+.2f} deg. {t}"

    def clear_points(self):
        self.cal_pts = []
        self.fit_msg.set("Pick the first landmark, centre it, then record it.")

    def clear_model(self):
        self.model, self.cal_pts = None, []
        self.fit_msg.set("Correction cleared.")

    def record_point(self):
        if self.mount is None:
            self.fit_msg.set("Connect the mount first.")
        elif not self.landmark:
            self.fit_msg.set("Pick a landmark on the map first (step 2).")
        else:
            try:
                txt = self.mark_h.get().strip()
                height = float(txt) if txt else None
                alt_m, az_m = float(self.mount.Altitude), float(self.mount.Azimuth)
            except Exception as exc:
                self.fit_msg.set(f"Couldn't record: {exc}")
                return
            el_t, az_t, _ = look_angles(self.obs, *self.landmark, self.obs[2] + (height or 0.0))
            self.cal_pts.append((az_t, None if height is None else el_t, alt_m, az_m))
            self.landmark = None
            self.mark_h.set("")
            n, total = len(self.cal_pts), self.n_marks.get()
            if n < total:
                self.fit_msg.set(f"Recorded {n} of {total}. Now pick, centre and record landmark {n + 1}.")
            else:
                self.solve_model()
            self.draw_map(time.time())

    def solve_model(self):
        pts, self.cal_pts = self.cal_pts, []
        fit = fit_model(pts)
        if fit is None:
            self.fit_msg.set("Couldn't solve this. Check each landmark was centred, then start again.")
            return
        spread = ", ".join(f"{abs(r):.2f}" for r in fit["resid"])
        if fit["worst"] > 1.0:
            self.fit_msg.set(f"NOT applied: the landmarks disagree by up to {fit['worst']:.1f} deg "
                             f"(misfit: {spread}). Re-level the tripod and check your location, then retry.")
            return
        self.model = fit
        note = ""
        if not fit["tilt_fitted"]:
            note = " Tilt wasn't measured: add landmark heights, use 3 landmarks, or spread them out more."
        elif fit["tilt"] > 0.5:
            note = " The tripod is noticeably tilted; re-levelling and redoing this will be more accurate."
        self.fit_msg.set(f"{self.model_text()} Leftover misfit (deg): {spread}.{note}")

    def pick_landmark(self):
        self.picking = True
        self.align_msg.set("Now click the landmark on the map.")

    def set_landmark(self, lat, lon):
        _, az, rng = look_angles(self.obs, lat, lon, self.obs[2])
        self.landmark = (lat, lon)
        warn = " Under 1 km: pick something farther for accuracy." if rng < 1000 else ""
        self.align_msg.set(f"Landmark bearing {az:.1f} deg, {rng / 1000:.1f} km away.{warn}")
        self.draw_map(time.time())

    def jog(self, axis, rate):
        if self.mount is None or self.mode != "idle":
            return
        try:
            self.mount.MoveAxis(axis, rate)
        except Exception as exc:
            self.align_msg.set(f"Couldn't move: {exc}")

    def sync_mount(self, alt, az):
        """Tell the mount it is pointing at this alt/az."""
        m = self.mount
        self.model = None
        try:
            direct = bool(m.CanSyncAltAz)
        except Exception:
            direct = False
        if direct:
            m.Tracking = False
            m.SyncToAltAz(az, alt)
        elif bool(m.CanSync):
            dec, ha = swap_frame(alt, az, self.obs[0])
            m.Tracking = True             # required for an RA/Dec sync
            try:
                m.SyncToCoordinates((float(m.SiderealTime) - ha / 15.0) % 24.0, dec)
            finally:
                m.Tracking = False
        else:
            raise RuntimeError("This driver doesn't support sync.")

    def sync_level(self):
        self._sync(lambda: (0.0, float(self.mount.Azimuth)))

    def sync_bearing(self):
        if not self.landmark:
            self.align_msg.set("Pick a landmark on the map first.")
            return
        self._sync(lambda: (float(self.mount.Altitude),
                            look_angles(self.obs, *self.landmark, self.obs[2])[1]))

    def sync_moon(self):
        alt, az = moon_altaz(self.obs)
        if alt < 5.0:
            self.align_msg.set(f"The Moon is too low or not up (elevation {alt:.1f} deg).")
        elif self.sun_conflict(alt, az, time.time()):
            self.align_msg.set("The Moon is too close to the Sun. Don't point there.")
        else:
            self._sync(lambda: (alt, az))

    def _sync(self, target):
        if self.mount is None:
            self.align_msg.set("Connect the mount first.")
            return
        try:
            alt, az = target()
            self.sync_mount(alt, az)
            self.align_msg.set(f"Synced: alt {alt:.2f}, az {az:.2f} deg. Check the mount "
                               f"reads alt {float(self.mount.Altitude):.2f}, az {float(self.mount.Azimuth):.2f}.")
        except Exception as exc:
            self.align_msg.set(f"Sync failed: {exc}")

    # ---------------------------------------------------------------- map
    def tile_loop(self):
        while not self.quit.is_set():
            key = self.tile_jobs.get()
            try:
                png = load_tile(*key) if key[0] == self.zoom and key[3] == self.layer else None
            except Exception:
                png = None
            self.tile_done.put((key, png))

    def set_zoom(self, d):
        self.zoom = max(5, min(19, self.zoom + d))
        self.draw_map(time.time())

    def draw_map(self, now):
        while not self.tile_done.empty():
            key, png = self.tile_done.get()
            if png:
                try:
                    self.tiles[key] = tk.PhotoImage(data=base64.b64encode(png))
                except Exception:
                    pass
        if len(self.tiles) > 500:      # don't grow forever
            self.tiles.clear()
            self.tile_wanted.clear()
        cv, z = self.map, self.zoom
        w, h = cv.winfo_width(), cv.winfo_height()
        cv.delete("all")
        cx, cy = world_px(*(self.map_centre or self.obs[:2]), z)
        left, top = cx - w / 2, cy - h / 2
        self.map_origin = (left, top)
        for tx in range(int(left // 256), int((left + w) // 256) + 1):
            for ty in range(int(top // 256), int((top + h) // 256) + 1):
                if not 0 <= ty < 2 ** z:
                    continue
                key = (z, tx % 2 ** z, ty, self.layer)
                if key in self.tiles:
                    cv.create_image(tx * 256 - left, ty * 256 - top, image=self.tiles[key], anchor="nw")
                elif now - self.tile_wanted.get(key, 0) > 60:   # ask once, retry later
                    self.tile_wanted[key] = now
                    self.tile_jobs.put(key)
        ox, oy = world_px(self.obs[0], self.obs[1], z)
        x, y = self.obs_xy = ox - left, oy - top
        cv.create_oval(x - 5, y - 5, x + 5, y + 5, fill="#1565c0", outline="white", width=2)
        s_alt, s_az = sun_altaz(self.obs[0], self.obs[1], now)
        rays = [(s_az, "#f9a825", "Sun")] if s_alt > -3 else []
        if self.last_mount:
            rays.append((self.last_mount[1], "#2e7d32", "Mount"))
        for az, colour, label in rays:
            dx, dy = math.sin(math.radians(az)), -math.cos(math.radians(az))
            cv.create_line(x, y, x + 140 * dx, y + 140 * dy, fill=colour, width=3, dash=(6, 4))
            self.halo(cv, x + 155 * dx, y + 155 * dy, label)
        if self.landmark:
            px, py = world_px(*self.landmark, z)
            mx, my = px - left, py - top
            cv.create_line(x, y, mx, my, fill="#6a1b9a", width=2)
            cv.create_oval(mx - 5, my - 5, mx + 5, my + 5, outline="#6a1b9a", width=3)
        sel_plane = self.planes.get(self.selected)
        if sel_plane is not None:
            self.draw_trail(cv, sel_plane, now, left, top, z)
        self.map_pts = []
        for p in self.planes.values():
            lat, lon, _ = p.position(now)
            px, py = world_px(lat, lon, z)
            x, y = px - left, py - top
            if not (0 <= x <= w and 0 <= y <= h):
                continue
            self.map_pts.append((x, y, p.hex))
            sel = p.hex == self.selected
            kind = aircraft_kind(p.type, p.category)
            a = math.radians(0 if kind == "balloon" else p.track)
            c, sn, k = math.cos(a), math.sin(a), 1.3 if sel else 1.0
            pts = [v for dx, dy in SHAPES[kind]
                   for v in (x + k * (dx * c - dy * sn), y + k * (dx * sn + dy * c))]
            cv.create_polygon(pts, fill="#e53935" if sel else "#ff9d2e", outline="black")
            if kind == "heli":      # rotor blades
                for r in (math.pi / 4, -math.pi / 4):
                    bx, by = 11 * k * math.sin(a + r), -11 * k * math.cos(a + r)
                    cv.create_line(x - bx, y - by, x + bx, y + by, fill="black", width=2)
            if sel or z >= 10:
                self.halo(cv, x + 14, y, p.call, anchor="w")
        cv.create_rectangle(4, h - 118, 194, h - 4, fill="white", outline="#888888")
        for i, (kind, label) in enumerate(KINDS):
            lx, ly = 18 + 98 * (i // 6), h - 108 + 19 * (i % 6)
            cv.create_polygon([v for dx, dy in SHAPES[kind] for v in (lx + 0.6 * dx, ly + 0.6 * dy)],
                              fill="#ff9d2e", outline="black")
            cv.create_text(lx + 14, ly, text=label, anchor="w", fill="black", font=("Segoe UI", 8))
        credit = SAT_CREDIT if self.layer == "satellite" else "\u00a9 OpenStreetMap contributors"
        self.halo(cv, w - 4, h - 4, credit, anchor="se", justify="right", width=max(120, w - 100),
                  font=("Segoe UI", 8))

    def toggle_layer(self):
        if self.layer == "street":
            try:
                import PIL.Image          # noqa: F401
            except ImportError:
                messagebox.showinfo("Satellite view", "Satellite view needs Pillow.\n"
                                    "Install it with:  py -m pip install pillow")
                return
            self.layer = "satellite"
        else:
            self.layer = "street"
        self.layer_btn.config(text="Map" if self.layer == "satellite" else "Sat")
        self.draw_map(time.time())

    def halo(self, cv, x, y, text, **kw):
        """Text with a dark outline so it reads on both maps and satellite imagery."""
        font = kw.pop("font", ("Segoe UI", 9, "bold"))
        for dx, dy in ((1, 1), (-1, 1), (1, -1), (-1, -1)):
            cv.create_text(x + dx, y + dy, text=text, fill="black", font=font, **kw)
        cv.create_text(x, y, text=text, fill="white", font=font, **kw)

    def recentre(self):
        self.map_centre = None
        self.draw_map(time.time())

    def map_press(self, event):
        self.drag = None
        picking = self.picking
        if self.on_map_click(event) or picking:
            return
        if self.map_centre is None:
            self.map_centre = self.obs[:2]      # from now on the map stays where it is
        if math.hypot(event.x - self.obs_xy[0], event.y - self.obs_xy[1]) <= 12:
            if self.mode != "idle":
                self.s["state"].set("Stop tracking before moving your location.")
                return
            self.drag = ("obs",)
        else:
            self.drag = ("pan", event.x, event.y, world_px(*self.map_centre, self.zoom))

    def map_drag(self, event):
        if not self.drag:
            return
        if self.drag[0] == "obs":
            lat, lon = px_latlon(self.map_origin[0] + event.x, self.map_origin[1] + event.y, self.zoom)
            self.obs = (max(-85.0, min(85.0, lat)), (lon + 180.0) % 360.0 - 180.0, self.obs[2])
        else:
            _, sx, sy, (cx, cy) = self.drag
            self.map_centre = px_latlon(cx - (event.x - sx), cy - (event.y - sy), self.zoom)
        self.draw_map(time.time())

    def map_release(self, _event):
        drag, self.drag = self.drag, None
        if drag and drag[0] == "obs":
            centre = self.map_centre
            self.v["lat"].set(f"{self.obs[0]:.5f}")
            self.v["lon"].set(f"{self.obs[1]:.5f}")
            self.apply_settings()          # re-aims the feed at the new spot
            self.map_centre = centre

    def on_map_click(self, event):
        if self.picking:
            self.picking = False
            self.set_landmark(*px_latlon(self.map_origin[0] + event.x,
                                         self.map_origin[1] + event.y, self.zoom))
            return False
        near = [(math.hypot(event.x - x, event.y - y), h) for x, y, h in self.map_pts]
        if not near or min(near)[0] > 15.0:
            return False
        self.selected = min(near)[1]
        if self.tree.exists(self.selected):
            self.tree.selection_set(self.selected)
            self.tree.see(self.selected)
        self.info.hidden = None
        self.draw_map(time.time())
        return True

    def on_select(self, _e=None):
        sel = self.tree.selection()
        if sel:
            self.selected = sel[0]

    # --------------------------------------------------------------- mount
    def connect(self):
        try:
            import win32com.client
        except ImportError:
            messagebox.showerror("pywin32 missing",
                                 "Open Command Prompt and run:\n\npy -m pip install pywin32\n\n"
                                 "then restart this app.")
            return
        last = ""
        if os.path.exists(MOUNT_FILE):
            with open(MOUNT_FILE) as f:
                last = f.read().strip()
        try:
            chooser = win32com.client.Dispatch("ASCOM.Utilities.Chooser")
            chooser.DeviceType = "Telescope"
            progid = chooser.Choose(last)
        except Exception as exc:
            messagebox.showerror("ASCOM error", f"Couldn't open the ASCOM chooser:\n{exc}")
            return
        if not progid:
            return
        try:
            m = win32com.client.Dispatch(progid)
            m.Connected = True
            os.makedirs(os.path.dirname(MOUNT_FILE), exist_ok=True)
            with open(MOUNT_FILE, "w") as f:
                f.write(progid)
            try:
                if m.AtPark and m.CanUnpark:
                    m.Unpark()
            except Exception:
                pass
            try:
                m.Tracking = False       # we command the axis rates ourselves
            except Exception:
                pass
            if int(m.AlignmentMode) != 0:
                raise RuntimeError("This app only works in alt-az mode, but the driver reports an "
                                   "equatorial mount. Set the driver to Alt-Az (e.g. GS Server), "
                                   "then reconnect.")
            self.model = None
            can_move = bool(m.CanMoveAxis(0)) and bool(m.CanMoveAxis(1))
            self.mount = m
            self.goto_mode = not can_move
            self.max_rate = self.read_max_rate()
            self.goto_speed, self.signs_known = None, False
        except Exception as exc:
            self.mount = None
            try:
                m.Connected = False
            except Exception:
                pass
            messagebox.showerror("Couldn't connect", str(exc))
            return
        if self.goto_mode:
            messagebox.showwarning(
                "Limited mode",
                "This driver does not support MoveAxis on both axes, so the "
                "app will fall back to repeated GoTo commands. That works for testing "
                "but will be jerky, not smooth tracking.\n\nFor real tracking use a "
                "driver that supports MoveAxis.")
            mode = "GoTo fallback"
        else:
            mode = f"smooth rate mode, max axis rate {self.max_rate:.1f} deg/s"
            if not self.rate_known:
                mode += " - ASSUMED, the driver didn't report it"
        self.s["state"].set(f"Connected: {progid} ({mode})")

    def read_max_rate(self):
        """Fastest MoveAxis rate the driver reports for both axes, or a cautious guess."""
        self.rate_known = True
        try:
            tops = []
            for axis in (0, 1):
                rates = self.mount.AxisRates(axis)
                tops.append(max(float(rates.Item(i).Maximum) for i in range(1, int(rates.Count) + 1)))
            return min(tops)
        except Exception:
            self.rate_known = False
            return 2.0

    def speed_limit(self):
        """The most the app will ask of either axis, deg/s."""
        own = fnum(self.v["maxrate"], 0.0)
        if own <= 0:
            return self.max_rate          # everything the driver allows
        return min(own, self.max_rate) if self.rate_known else own

    def set_rate(self, axis, rate, now):
        """Send MoveAxis only when the speed really changes, so the mount isn't
        interrupted ten times a second while it is still accelerating."""
        last, t_sent = self.sent.get(axis, (None, 0.0))
        if (last is None or now - t_sent >= 1.0 or last * rate <= 0
                or abs(rate - last) > max(0.01, 0.03 * abs(last))):
            self.mount.MoveAxis(axis, rate)
            self.sent[axis] = (rate, now)

    def measure_speed(self, now, alt, az):
        """How fast the mount is really moving (fastest axis), over about a second."""
        h = self.history
        h.append((now, alt, az))
        while len(h) > 2 and now - h[1][0] >= 1.0:
            h.pop(0)
        t0, alt0, az0 = h[0]
        if now - t0 < 0.5:
            return None
        return max(abs(wrap180(az - az0)), abs(alt - alt0)) / (now - t0)

    def log(self, row):
        try:
            os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
            new = self.log_new
            with open(LOG_FILE, "w" if new else "a") as f:
                if new:
                    f.write("time,limit,driver_max,asked_az,asked_alt,actual,err_az,err_alt\n")
                f.write(row + "\n")
            self.log_new = False
        except OSError:
            pass

    # ------------------------------------------------------------- tracking
    def base(self, t, horizon=30.0):
        """Raw predicted (el, az) of the tracked plane, with decaying blend."""
        lat, lon, h = self.rec.position(t + self.lead + self.t_off, horizon)
        el, az, _ = look_angles(self.obs, lat, lon, h)
        k = math.exp(-(t - self.t_blend) / self.BLEND_TAU)
        return el + self.blend[0] * k, az + self.blend[1] * k

    def to_mount(self, el, az):
        """Where the mount must read to point at a true (el, az); identity without a correction."""
        if self.model is None:
            return el, az
        return model_to_mount(self.model["par"], el, az)

    def to_true(self, alt, az):
        if self.model is None:
            return alt, az
        return model_to_true(self.model["par"], alt, az)

    def aim(self, t, horizon=30.0):
        el, az = self.base(t, horizon)
        return el + self.alt_off, (az + self.az_off) % 360.0

    def sun_conflict(self, el, az, t):
        if self.v["solar"].get():
            return False
        s_alt, s_az = sun_altaz(self.obs[0], self.obs[1], t)
        return s_alt > -3 and ang_sep(el, az, s_alt, s_az) < self.SUN_KEEP_OUT

    def track_selected(self):
        if self.mount is None:
            messagebox.showinfo("Connect first", "Press '1. Connect mount...' first.")
            return
        p = self.planes.get(self.selected) if self.selected else None
        if p is None:
            messagebox.showinfo("Pick an aircraft", "Click an aircraft on the map or in the list first.")
            return
        self.stop("Preparing...")
        self.min_alt = fnum(self.v["minalt"], 5.0)
        self.lead = fnum(self.v["lead"], 0.3)
        self.reset_nudges()
        now = time.time()
        self.tracked, self.rec = p.hex, p
        self.blend, self.t_blend = (0.0, 0.0), now
        el, az = self.aim(now)
        if el < self.min_alt:
            self.s["state"].set(f"That aircraft is below your minimum elevation ({el:.1f} deg).")
            return
        if self.sun_conflict(el, az, now):
            self.s["state"].set("Refused: aircraft is within 10 deg of the Sun. Tick the "
                                "solar filter box only if one is fitted.")
            return
        self.slews, self.limited = 0, False
        self.history, self.sent = [], {}
        try:
            if not self.slew_ahead(now):
                return
        except Exception as exc:
            messagebox.showerror("Slew failed", f"The mount wouldn't slew:\n{exc}")
            return
        self.map.focus_set()      # so the arrow keys nudge rather than scroll the list
        self.tick()

    def slew_ahead(self, now):
        """GoTo where the aircraft WILL be when the mount gets there, not where it is now."""
        m_alt, m_az = self.pointing()
        speed = self.goto_speed or 0.5 * self.max_rate     # cautious until measured
        wait = 0.0
        for _ in range(5):      # the arrival point and the slew time depend on each other
            el, az = self.aim(now + wait, 90.0)
            c_el, c_az = self.to_mount(el, az)
            far = max(abs(wrap180(c_az - m_az)), abs(c_el - m_alt))   # axes move together
            wait = min(far / speed + self.SETTLE_S, 75.0)
        if el < self.min_alt - 2.0:
            self.stop("The aircraft will be below the minimum elevation before the mount gets there.")
            return False
        if self.sun_conflict(el, az, now + wait):
            self.stop("Refused: the aircraft will be within 10 deg of the Sun when the mount arrives.")
            return False
        try:
            self.mount.Tracking = False     # some drivers turn it on after a GoTo
        except Exception:
            pass
        self.mount.SlewToAltAzAsync(c_az, max(c_el, 0.0))
        self.mode, self.t_slew = "slewing", now
        self.slew_from = (m_alt, m_az)
        self.slews += 1
        self.slew_done, self.t_due = False, now + wait
        return True

    def tick(self):
        if self.mode == "idle":
            return
        started = time.time()
        try:
            self.step(started)
        except Exception as exc:
            self.stop(f"Stopped - error: {exc}")
            return
        if self.mode != "idle":
            ms = int(100 - (time.time() - started) * 1000)
            self.after(max(10, ms), self.tick)

    def step(self, now):
        p = self.planes.get(self.tracked)
        if p is None or now - p.t_fix > 20.0:
            self.stop("Lost the aircraft (no position report for 20 s).")
            return
        if p is not self.rec:        # new report: blend so the target doesn't jump
            prev_el, prev_az = self.base(now)
            self.rec = p
            lat, lon, h = p.position(now + self.lead + self.t_off)
            new_el, new_az, _ = look_angles(self.obs, lat, lon, h)
            self.blend = (prev_el - new_el, wrap180(prev_az - new_az))
            self.t_blend = now

        tgt_el, tgt_az = self.aim(now)
        el2, az2 = self.aim(now + self.PRED_DT)
        rng = look_angles(self.obs, *self.rec.position(now))[2]
        self.s["target"].set(f"{self.rec.call}: elev {tgt_el:.2f}, az {tgt_az:.2f} deg, "
                             f"range {rng / 1000:.1f} km")
        if tgt_el < self.min_alt - 2.0:
            self.stop("Aircraft dropped below the minimum elevation.")
            return
        if self.sun_conflict(tgt_el, tgt_az, now):
            self.stop("STOPPED: within 10 deg of the Sun and no solar filter box ticked.")
            return

        if self.mode == "slewing":
            self.s["state"].set("Slewing to the aircraft...")
            if now - self.t_slew > 90:
                self.stop("Slew timed out.")
            elif not bool(self.mount.Slewing):
                m_alt, m_az = self.pointing()
                far = max(abs(wrap180(m_az - self.slew_from[1])), abs(m_alt - self.slew_from[0]))
                if far > 5.0 and not self.slew_done:    # learn how fast this mount does a GoTo
                    self.goto_speed = far / max(now - self.t_slew - self.SETTLE_S, 0.5)
                self.slew_done = True
                c_el, c_az = self.to_mount(tgt_el, tgt_az)
                if ang_sep(c_el, c_az, m_alt, m_az) > self.CLOSE_DEG:
                    if now < self.t_due:        # got there first: wait for the aircraft
                        self.s["state"].set("Waiting for the aircraft to arrive...")
                        return
                    if self.slews < self.MAX_SLEWS:
                        self.slew_ahead(now)
                        return
                self.mode = "tracking"
                if not self.goto_mode and not self.signs_known:  # find which way each axis turns
                    self.mount.Tracking = False
                    self.mode, self.t_slew = "testing0", now
                    self.cal = self.pointing()
                    self.mount.MoveAxis(0, 0.5)
            return

        if self.mode.startswith("testing"):
            self.s["state"].set("Checking axis directions...")
            if now - self.t_slew < 1.0:
                return
            i = int(self.mode[-1])                    # 0 = azimuth, 1 = altitude
            self.mount.MoveAxis(i, 0.0)
            here = self.pointing()                    # (alt, az)
            moved = wrap180(here[1 - i] - self.cal[1 - i])
            if abs(moved) < 0.05:
                self.stop("STOPPED: an axis didn't move during the direction check.")
                return
            signs = list(self.signs)
            signs[i] = math.copysign(1.0, moved)
            self.signs = tuple(signs)
            if i == 0:
                self.mode, self.t_slew, self.cal = "testing1", now, here
                self.mount.MoveAxis(1, 0.5)
            else:
                self.mode, self.signs_known = "tracking", True
            return

        if self.goto_mode:
            c_el, c_az = self.to_mount(tgt_el, tgt_az)
            self.mount.SlewToAltAzAsync(c_az, max(c_el, 0.0))
            self.s["state"].set("TRACKING (GoTo fallback)")
            return

        m_alt, m_az = self.pointing()
        t_alt, t_az = self.to_true(m_alt, m_az)
        self.last_mount = (t_alt, t_az)
        self.s["mount"].set(f"elev {m_alt:.2f}, az {m_az:.2f} deg")
        if not self.v["solar"].get():
            s_alt, s_az = sun_altaz(self.obs[0], self.obs[1], now)
            if s_alt > -3 and ang_sep(t_alt, t_az, s_alt, s_az) < self.SUN_KEEP_OUT:
                self.stop("STOPPED: mount is pointing within 10 deg of the Sun.")
                return
        if m_alt < -2.0:
            self.stop("STOPPED: mount altitude is below the horizon.")
            return
        c_el, c_az = self.to_mount(tgt_el, tgt_az)      # where the mount itself must point
        err_az, err_alt = wrap180(c_az - m_az), c_el - m_alt
        if ang_sep(c_el, c_az, m_alt, m_az) > self.LOST_DEG:
            self.stop(f"STOPPED: fell too far behind with the speed limit at {self.speed_limit():.2f} "
                      f"deg/s. Compare 'mount doing' with the limit in Rates."
                      if self.limited else
                      "STOPPED: mount is too far from the target. Check alignment, then retry.")
            return
        # axis 0 = azimuth, axis 1 = altitude
        names = ("az", "alt")
        errs = (err_az, err_alt)
        e2, a2 = self.to_mount(el2, az2)
        motion = (wrap180(a2 - c_az), e2 - c_el)
        cmd = [d / self.PRED_DT + self.KP * e for d, e in zip(motion, errs)]
        lim = self.speed_limit()
        limited = self.limited = max(map(abs, cmd)) > lim
        cmd = [max(-lim, min(lim, c)) for c in cmd]
        for i in (0, 1):
            self.set_rate(i, self.signs[i] * cmd[i], now)
        actual = self.measure_speed(now, m_alt, m_az)
        moving = "?" if actual is None else f"{actual:.2f}"
        self.log(f"{time.strftime('%H:%M:%S')},{lim:.2f},{self.max_rate:.2f},{cmd[0]:.2f},{cmd[1]:.2f},"
                 f"{moving},{errs[0]:.2f},{errs[1]:.2f}")
        note = ""
        if limited:
            note = "  (axis speed limit reached)"
        elif tgt_el > 80:
            note = "  (near the zenith - azimuth moves fast)"
        self.s["state"].set("TRACKING" + note)
        self.s["err"].set(f"{names[0]} {errs[0]:+.2f}, {names[1]} {errs[1]:+.2f} deg")
        self.s["rates"].set(f"asked {names[0]} {cmd[0]:+.2f}, {names[1]} {cmd[1]:+.2f}; "
                            f"mount doing {moving}; limit {lim:.2f} deg/s")

    def pointing(self):
        """Where the mount points now: (alt, az)."""
        return float(self.mount.Altitude), float(self.mount.Azimuth)

    # ------------------------------------------------------------- controls
    def stop(self, msg="Stopped."):
        self.mode = "idle"
        if self.mount is not None:
            for fn in (lambda: self.mount.MoveAxis(0, 0.0),
                       lambda: self.mount.MoveAxis(1, 0.0),
                       lambda: self.mount.AbortSlew(),
                       lambda: setattr(self.mount, "Tracking", False)):
                try:
                    fn()
                except Exception:
                    pass
        self.s["state"].set(msg)

    def nudge(self, alt=0, az=0, t=0):
        step = fnum(self.v["step"], 0.05)
        self.alt_off += alt * step
        self.az_off += az * step
        self.t_off += t * 0.1
        self.show_offsets()

    def key_nudge(self, **kw):
        if self.mode == "idle":
            return
        try:
            w = self.focus_get()
        except KeyError:
            return
        if isinstance(w, (tk.Entry, ttk.Entry, ttk.Combobox, ttk.Treeview)):
            return
        self.nudge(**kw)

    def open_camera(self):
        if getattr(self, "camera", None) is None:
            self.camera = CameraWindow(self, BASE_DIR)
        else:
            self.camera.deiconify()

    def reset_nudges(self):
        self.alt_off = self.az_off = self.t_off = 0.0
        self.show_offsets()

    def show_offsets(self):
        self.s["offs"].set(f"alt {self.alt_off:+.2f}, az {self.az_off:+.2f} deg, "
                           f"time {self.t_off:+.1f} s")

    def on_close(self):
        self.stop("Closed.")
        if getattr(self, "camera", None) is not None:
            self.camera.close()
        self.quit.set()
        self.save_settings()
        try:
            if self.mount is not None:
                self.mount.Connected = False
        except Exception:
            pass
        self.destroy()


ICON_PNG_B64 = (
    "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"
)


def set_windows_app_id():
    try:
        import ctypes
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("AircraftTracker.App")
    except Exception:
        pass


if __name__ == "__main__":
    set_windows_app_id()
    App().mainloop()
