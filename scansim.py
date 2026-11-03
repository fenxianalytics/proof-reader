"""Print-and-scan simulator: turn an artwork PDF into what a scanner or phone sees when someone scans the PRINTED pack.

    python scansim.py samples/master_carton.pdf out.jpg                       # flatbed scan at 600 dpi
    python scansim.py samples/master_carton.pdf out.jpg --profile phone --seed 3
    python scansim.py samples/master.pdf out.jpg --profile panel --window 0 0 300 200   # part of the page (pt)

Developer tool for bench_scan.py, not part of the app. It models the physical chain, in this order:

  press    the page's own C, M, Y and K ink plates (proofer.pdf, the same separation the checks use), each plate
           shifted a little (misregistration), dot gain, then screened into halftone dots at the classic angles
           and printed as transparent inks on off-white board with fibre texture and ink mottle
  object   trimmed slightly inside its edge, not lying flat (a smooth warp), optionally a fold crease with a
           shadow, placed on the bed rotated / shifted / at a slightly wrong scale (or seen in perspective)
  capture  optics blur and sampling at the scanner's dpi, uneven light (strong for a phone, with glare),
           the device's colour response, sensor noise, optional auto-sharpening, JPEG

Simulated scans are still only a proxy: they show WHERE the proofer is fragile, real scans decide whether it is
good enough. Every number is seeded, so the same seed gives the same scan.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import cv2
import numpy as np
from PIL import Image
from scipy.ndimage import map_coordinates

from proofer.pdf import Document

MM = 25.4

# ink colours as linear-light transmittance of a solid (coated stock), and paper white
INKS = np.float32([[0.02, 0.34, 0.75],   # cyan
                   [0.76, 0.03, 0.20],   # magenta
                   [0.98, 0.85, 0.03],   # yellow
                   [0.025, 0.025, 0.028]])  # black
ANGLES = (15, 75, 0, 45)  # C, M, Y, K screen angles (degrees)
PAPER = np.float32([0.896, 0.896, 0.871])

PROFILES = {
    # a careful flatbed scan: 600 dpi, pack pressed flat, scanner software defaults
    "flatbed600": dict(scan_dpi=600, misreg_mm=0.04, dot_gain=0.12, rot=0.25, shift_mm=1.0, scale_err=0.001, warp_mm=0.10,
                       crease=False, trim_mm=0.3, optics=0.55, light=0.02, noise=1.5, sharpen=0.0, jpeg=92, margin_mm=3),
    # a quick office scan: 300 dpi, creased carton, more misregistration, auto-sharpen and harder JPEG
    "flatbed300": dict(scan_dpi=300, misreg_mm=0.07, dot_gain=0.16, rot=0.8, shift_mm=2.0, scale_err=0.003, warp_mm=0.30,
                       crease=True, trim_mm=0.5, optics=0.65, light=0.04, noise=2.5, sharpen=0.6, jpeg=82, margin_mm=3),
    # one panel of a pack too big for the scanner (the window is chosen by the caller)
    "panel": dict(scan_dpi=600, misreg_mm=0.05, dot_gain=0.14, rot=0.4, shift_mm=1.0, scale_err=0.001, warp_mm=0.15,
                  crease=False, trim_mm=0.3, optics=0.55, light=0.02, noise=1.5, sharpen=0.0, jpeg=90, margin_mm=0),
    # the pack lying in a corner of an A4 bed, the rest of the bed scanned too
    "a4bed": dict(scan_dpi=300, misreg_mm=0.05, dot_gain=0.14, rot=0.5, shift_mm=1.0, scale_err=0.002, warp_mm=0.20,
                  crease=False, trim_mm=0.3, optics=0.6, light=0.03, noise=2.0, sharpen=0.0, jpeg=88, bed_mm=(210, 297)),
    # a phone photo on a desk: perspective, uneven light, glare, softer optics, 72 dpi in the file like real phones
    "phone": dict(scan_dpi=250, misreg_mm=0.05, dot_gain=0.14, perspective=0.03, shift_mm=0, scale_err=0, warp_mm=0.40,
                  crease=False, trim_mm=0.3, optics=1.0, light=0.15, glare=0.45, noise=3.5, sharpen=0.8, jpeg=85,
                  margin_mm=12, file_dpi=72),
}


def _srgb(lin):
    return np.where(lin <= 0.0031308, 12.92 * lin, 1.055 * np.power(np.clip(lin, 0.0031308, None), 1 / 2.4) - 0.055)


def _screen_lut(n=4096):
    """Map the dot-shape function cos u + cos v (-2..2) to a uniform threshold, as a lookup table, so a plate at c %
    covers c % of every cell before dot gain."""
    a = np.linspace(0, 2 * np.pi, 400, endpoint=False, dtype=np.float32)
    s = np.sort((np.cos(a)[:, None] + np.cos(a)[None, :]).ravel())
    return (np.searchsorted(s, np.linspace(-2, 2, n)) / s.size).astype(np.float32)


def _smooth_noise(rng, h, w, sigma):
    n = rng.standard_normal((h, w)).astype(np.float32)
    n = cv2.GaussianBlur(n, (0, 0), sigma)
    return n / (n.std() + 1e-9)


def press(page, dpi, rng, misreg_mm, dot_gain, lpi=150):
    """The printed sheet as linear-light RGB reflectance, (h, w, 3) float32, at `dpi`."""
    plates = page.plates(dpi).astype(np.float32) / 255.0
    h, w = plates.shape[:2]
    lut = _screen_lut()
    f = 2 * np.pi * lpi / dpi
    out = np.empty((h, w, 3), np.float32)
    out[:] = PAPER
    tex = 1 + 0.012 * _smooth_noise(rng, h, w, 1.5) + 0.010 * _smooth_noise(rng, h, w, 25)  # fibres + mottle of the board
    out *= tex[:, :, None]
    xs = np.arange(w, dtype=np.float32)[None, :]
    for i in range(4):
        c = plates[:, :, i]
        if c.max() <= 0:
            continue
        dx, dy = rng.normal(0, misreg_mm, 2) * dpi / MM
        c = cv2.warpAffine(c, np.float32([[1, 0, dx], [0, 1, dy]]), (w, h), flags=cv2.INTER_LINEAR, borderValue=0)
        c = np.clip(c + dot_gain * 4 * c * (1 - c), 0, 1)
        th = math.radians(ANGLES[i])
        ph = rng.uniform(0, 2 * np.pi, 2)
        ink = np.empty((h, w), np.float32)
        for y0 in range(0, h, 1024):  # strips: the screen arrays are as large as the page
            ys = np.arange(y0, min(h, y0 + 1024), dtype=np.float32)[:, None]
            u = (xs * math.cos(th) + ys * math.sin(th)) * f + ph[0]
            v = (-xs * math.sin(th) + ys * math.cos(th)) * f + ph[1]
            t = lut[((np.cos(u) + np.cos(v) + 2) * ((lut.size - 1) / 4)).astype(np.int32)]
            ink[y0:y0 + len(ys)] = (c[y0:y0 + len(ys)] > t)
        ink = cv2.GaussianBlur(ink, (0, 0), 0.35)  # ink spreads a little past the dot edge
        ink *= np.clip(1 + 0.04 * _smooth_noise(rng, h, w, 6), 0.8, 1.2)  # uneven ink film in solids
        out *= 1 - np.clip(ink, 0, 1)[:, :, None] * (1 - INKS[i])
    return out


def _warp_field(rng, w_mm, h_mm, amp_mm):
    """A smooth displacement (dx, dy) in mm over the page, sampled every mm: the pack doesn't lie perfectly flat."""
    gh, gw = max(2, int(h_mm) + 1), max(2, int(w_mm) + 1)
    out = []
    for _ in range(2):
        g = cv2.resize(rng.standard_normal((4, 4)).astype(np.float32), (gw, gh), interpolation=cv2.INTER_CUBIC)
        g -= g.mean()
        out.append(g * (amp_mm / (np.abs(g).max() + 1e-9)))
    return out


def simulate(src, dst, profile="flatbed600", seed=1, window=None, page_no=0, press_dpi=600, **override):
    """Write a simulated scan of page `page_no` of `src` to `dst` (JPEG). `window` (x0, y0, x1, y1 in pt) scans only
    that part of the page. Returns the parameters used, for the record."""
    prm = dict(PROFILES[profile], **override)
    rng = np.random.default_rng(seed)
    doc = Document.open(str(src))
    page = doc[page_no]
    sheet = press(page, press_dpi, rng, prm["misreg_mm"], prm["dot_gain"])
    doc.close()
    ph_px, pw_px = sheet.shape[:2]
    pw, ph = pw_px * MM / press_dpi, ph_px * MM / press_dpi  # page size, mm
    sd = prm["scan_dpi"]

    # capture optics + anti-aliasing for the drop to the scanner's resolution, applied on the sheet
    ratio = press_dpi / sd
    sig = math.hypot(prm["optics"] * ratio, 0.5 * ratio)
    sheet = cv2.GaussianBlur(sheet, (0, 0), sig)

    # what part of the bed / frame is captured, in page mm (before the object's placement)
    if window is not None:
        x0, y0, x1, y1 = (v * MM / 72 for v in window)
    elif "bed_mm" in prm:
        bw, bh = prm["bed_mm"] if pw <= prm["bed_mm"][0] else prm["bed_mm"][::-1]
        ox, oy = rng.uniform(4, 15, 2)
        x0, y0, x1, y1 = -ox, -oy, bw - ox, bh - oy
    else:
        m = prm["margin_mm"]
        x0, y0, x1, y1 = -m, -m, pw + m, ph + m
    W, H = int(round((x1 - x0) * sd / MM)), int(round((y1 - y0) * sd / MM))
    gy, gx = np.indices((H, W), dtype=np.float32)
    bx, by = x0 + (gx + 0.5) * MM / sd, y0 + (gy + 0.5) * MM / sd  # bed / frame coords, mm

    # where on the page each captured pixel lands (inverse of the object's placement)
    cx, cy = pw / 2, ph / 2
    if prm.get("perspective"):
        p = prm["perspective"]
        src_q = np.float32([[0, 0], [pw, 0], [pw, ph], [0, ph]])
        dst_q = src_q + rng.uniform(-p, p, (4, 2)).astype(np.float32) * np.float32([pw, ph])
        Hm = cv2.getPerspectiveTransform(dst_q, src_q)  # frame -> page
        q = cv2.perspectiveTransform(np.stack([bx, by], -1).reshape(-1, 1, 2), Hm).reshape(H, W, 2)
        px, py = q[..., 0], q[..., 1]
    else:
        a = math.radians(rng.uniform(-prm["rot"], prm["rot"]))
        s = 1 + rng.uniform(-prm["scale_err"], prm["scale_err"])
        tx, ty = rng.uniform(-prm["shift_mm"], prm["shift_mm"], 2)
        ux, uy = (bx - cx - tx) / s, (by - cy - ty) / s
        px = cx + ux * math.cos(a) + uy * math.sin(a)
        py = cy - ux * math.sin(a) + uy * math.cos(a)
    dxf, dyf = _warp_field(rng, pw, ph, prm["warp_mm"])
    at_ = [np.clip(py, 0, ph), np.clip(px, 0, pw)]
    px, py = px - map_coordinates(dxf, at_, order=1), py - map_coordinates(dyf, at_, order=1)
    shade = np.ones((H, W), np.float32)
    if prm["crease"]:  # a fold across the short side: a small step in position and a soft shadow along it
        vertical = pw >= ph
        at = rng.uniform(0.3, 0.7) * (pw if vertical else ph)
        d = (px if vertical else py) - at
        step = rng.uniform(0.08, 0.2)
        if vertical:
            px = px + np.where(d > 0, step, 0)
        else:
            py = py + np.where(d > 0, step, 0)
        shade -= 0.07 * np.exp(-(d / 0.6) ** 2)
    t = [rng.uniform(0, prm["trim_mm"]) for _ in range(4)]  # cut slightly inside the artwork's edge
    inside = (px >= t[0]) & (px <= pw - t[1]) & (py >= t[2]) & (py <= ph - t[3])

    mx, my = (px * press_dpi / MM - 0.5).astype(np.float32), (py * press_dpi / MM - 0.5).astype(np.float32)
    img = np.empty((H, W, 3), np.float32)
    for k in range(3):
        img[..., k] = cv2.remap(np.ascontiguousarray(sheet[..., k]), mx, my, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
    if prm.get("perspective"):  # a desk around the pack
        bg = np.float32([0.32, 0.27, 0.22]) * (1 + 0.06 * _smooth_noise(rng, H, W, 8))[:, :, None]
    else:  # scanner lid
        bg = np.float32([0.86, 0.86, 0.85]) * (1 + 0.004 * _smooth_noise(rng, H, W, 3))[:, :, None]
    soft = cv2.GaussianBlur(inside.astype(np.float32), (0, 0), max(0.6, prm["optics"]))[:, :, None]
    img = img * soft + bg * (1 - soft)
    img *= shade[:, :, None]

    # light: a slow gradient (and vignetting + glare for a phone)
    nx, ny = gx / W - 0.5, gy / H - 0.5
    ang = rng.uniform(0, 2 * np.pi)
    light = 1 - prm["light"] * (0.5 + nx * math.cos(ang) + ny * math.sin(ang))
    if prm.get("perspective"):
        light *= 1 - 0.25 * (nx ** 2 + ny ** 2)
    img *= light[:, :, None]
    if prm.get("glare"):
        gxc, gyc = rng.uniform(-0.3, 0.3, 2)
        g = prm["glare"] * np.exp(-(((nx - gxc) / 0.12) ** 2 + ((ny - gyc) / 0.08) ** 2))
        img = img * (1 - g[:, :, None]) + g[:, :, None]

    # the device's colour response: per-channel gain, a raised black, a little less saturation
    img = img * rng.uniform(0.97, 1.03, 3).astype(np.float32) + 0.004
    out = _srgb(np.clip(img, 0, 1)).astype(np.float32)
    lum = out @ np.float32([0.2126, 0.7152, 0.0722])
    out = lum[:, :, None] + (out - lum[:, :, None]) * 0.92
    out = out * 255
    if prm["sharpen"]:
        out = out + prm["sharpen"] * (out - cv2.GaussianBlur(out, (0, 0), 1.2))
    out += rng.normal(0, prm["noise"], out.shape).astype(np.float32)
    out += rng.normal(0, prm["noise"] * 0.3, (H, 1, 1)).astype(np.float32)  # line-sensor streaks
    fd = prm.get("file_dpi", sd)
    Image.fromarray(np.clip(out, 0, 255).astype(np.uint8)).save(dst, quality=prm["jpeg"], dpi=(fd, fd))
    return prm


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf")
    ap.add_argument("out")
    ap.add_argument("--profile", default="flatbed600", choices=sorted(PROFILES))
    ap.add_argument("--seed", type=int, default=1)
    ap.add_argument("--page", type=int, default=0)
    ap.add_argument("--window", type=float, nargs=4, metavar=("X0", "Y0", "X1", "Y1"), help="scan only this part (pt)")
    a = ap.parse_args()
    simulate(a.pdf, a.out, a.profile, a.seed, a.window, a.page)
    print(a.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
