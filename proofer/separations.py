"""Ink separations (C, M, Y, K plates) of a PDF page, without a CMYK renderer.

Every colour the page paints is rewritten to its ink amounts, in two temporary copies of the page: one where red,
green and blue carry the cyan, magenta and yellow plates (r = 1 - c, g = 1 - m, b = 1 - y) and one where grey
carries the black plate (1 - k). Rendering those copies with an ordinary RGB renderer gives the plates exactly:
compositing is per channel, so an object knocks out the inks beneath it on every plate, as on press (overprint is
not simulated). Colours are converted the way a prepress tool reads the file:

  DeviceCMYK, and CMYK ICC         the file's own ink values
  Separation / DeviceN             Cyan / Magenta / Yellow / Black colorants map to their plates; a spot ink goes
                                   through the file's tint transform to its alternate (normally CMYK) values
  DeviceGray                       black plate only
  DeviceRGB, RGB ICC, Lab          has no ink values of its own: K = 1 - max(r, g, b) and the rest on C, M, Y
                                   (a full grey-component replacement, the same on both files being compared)

Images are converted pixel by pixel, axial and radial shadings by resampling their colour function, and forms,
tiling patterns and Type 3 glyphs are rewritten recursively. Soft masks are left untouched: their colours only
define transparency.
"""
from __future__ import annotations

import io
import math
import re
import zlib

import numpy as np
import pikepdf
from pikepdf import Array, Dictionary, Name, Operator

PROCESS = {"/Cyan": 0, "/Magenta": 1, "/Yellow": 2, "/Black": 3}


# ── PDF functions (types 0, 2, 3, 4) ─────────────────────────────────────
def _nums(a) -> list[float]:
    return [float(x) for x in a]


class _Fn:
    """A PDF function, evaluated in Python: f(inputs) -> outputs, clipped to Domain / Range."""

    def __init__(self, obj):
        self.obj = obj
        self.parts = None
        if isinstance(obj, Array):  # an array of 1-output functions, one per colour component
            self.parts = [_Fn(o) for o in obj]
            return
        self.type = int(obj.get("/FunctionType"))
        self.domain = _nums(obj.get("/Domain"))
        self.range = _nums(obj["/Range"]) if "/Range" in obj else None
        if self.type == 0:
            self.size = [int(x) for x in obj["/Size"]]
            self.bps = int(obj["/BitsPerSample"])
            m = len(self.size)
            self.encode = _nums(obj["/Encode"]) if "/Encode" in obj else [v for s in self.size for v in (0, s - 1)]
            self.decode = _nums(obj["/Decode"]) if "/Decode" in obj else list(self.range)
            n = len(self.range) // 2
            raw = obj.read_bytes()
            total = int(np.prod(self.size)) * n
            if self.bps == 8:
                s = np.frombuffer(raw, np.uint8)[:total].astype(np.float64)
            elif self.bps == 16:
                s = np.frombuffer(raw, ">u2")[:total].astype(np.float64)
            else:
                bits = np.unpackbits(np.frombuffer(raw, np.uint8))
                vals = []
                for i in range(total):
                    chunk = bits[i * self.bps:(i + 1) * self.bps]
                    vals.append(int("".join(map(str, chunk)) or "0", 2))
                s = np.array(vals, np.float64)
            self.samples = s.reshape(list(reversed(self.size)) + [n]) if m > 1 else s.reshape(self.size[0], n)
            self.maxv = 2 ** self.bps - 1
        elif self.type == 2:
            self.c0 = _nums(obj["/C0"]) if "/C0" in obj else [0.0]
            self.c1 = _nums(obj["/C1"]) if "/C1" in obj else [1.0]
            self.n = float(obj["/N"])
        elif self.type == 3:
            self.fns = [_Fn(f) for f in obj["/Functions"]]
            self.bounds = _nums(obj["/Bounds"])
            self.encode = _nums(obj["/Encode"])
        elif self.type == 4:
            self.prog = _ps_parse(obj.read_bytes().decode("latin-1"))
        else:
            raise ValueError(f"function type {self.type}")

    def __call__(self, x: list[float]) -> list[float]:
        if self.parts is not None:
            return [p(x)[0] for p in self.parts]
        d = self.domain
        x = [min(max(v, d[2 * i]), d[2 * i + 1]) for i, v in enumerate(x[:len(d) // 2])]
        if self.type == 0:
            out = self._sampled(x)
        elif self.type == 2:
            t = x[0]
            p = t ** self.n if t > 0 or self.n == int(self.n) else 0.0
            out = [a + p * (b - a) for a, b in zip(self.c0, self.c1)]
        elif self.type == 3:
            t, b = x[0], self.bounds
            k = 0
            while k < len(b) and t >= b[k]:
                k += 1
            lo = d[0] if k == 0 else b[k - 1]
            hi = d[1] if k == len(b) else b[k]
            e0, e1 = self.encode[2 * k], self.encode[2 * k + 1]
            tt = e0 + (t - lo) * (e1 - e0) / (hi - lo) if hi != lo else e0
            out = self.fns[k]([tt])
        else:
            out = _ps_run(self.prog, list(x))
        if self.range:
            r = self.range
            out = [min(max(v, r[2 * i]), r[2 * i + 1]) for i, v in enumerate(out[:len(r) // 2])]
        return out

    def _sampled(self, x):
        m = len(self.size)
        d, e = self.domain, self.encode
        pos = []
        for i in range(m):
            lo, hi = d[2 * i], d[2 * i + 1]
            v = e[2 * i] + (x[i] - lo) * (e[2 * i + 1] - e[2 * i]) / (hi - lo) if hi != lo else e[2 * i]
            pos.append(min(max(v, 0), self.size[i] - 1))
        # multilinear interpolation between the neighbouring samples
        acc = None
        for corner in range(2 ** m):
            w, idx = 1.0, []
            for i in range(m):
                f = math.floor(pos[i])
                hi_ = (corner >> i) & 1
                j = min(f + hi_, self.size[i] - 1)
                w *= (pos[i] - f) if hi_ else (1 - (pos[i] - f))
                idx.append(j)
            if w == 0:
                continue
            v = self.samples[tuple(reversed(idx))] if m > 1 else self.samples[idx[0]]
            acc = v * w if acc is None else acc + v * w
        acc = acc if acc is not None else self.samples[(0,) * m]
        dec = self.decode
        return [dec[2 * j] + float(acc[j]) * (dec[2 * j + 1] - dec[2 * j]) / self.maxv for j in range(len(acc))]


def _ps_parse(src: str):
    toks = re.findall(r"[{}]|[^\s{}]+", re.sub(r"%[^\n]*", "", src))

    def block(i):
        out = []
        while i < len(toks):
            t = toks[i]
            if t == "{":
                sub, i = block(i + 1)
                out.append(sub)
            elif t == "}":
                return out, i + 1
            else:
                try:
                    out.append(float(t) if re.search(r"[.eE]", t) else int(t))
                except ValueError:
                    out.append(t)
                i += 1
        return out, i
    prog, _ = block(0)
    return prog[0] if prog and isinstance(prog[0], list) else prog


def _ps_run(prog, stack):
    def run(p):
        for t in p:
            if isinstance(t, list):
                stack.append(t)
                continue
            if not isinstance(t, str):
                stack.append(t)
                continue
            if t == "if":
                body, c = stack.pop(), stack.pop()
                if c:
                    run(body)
            elif t == "ifelse":
                b2, b1, c = stack.pop(), stack.pop(), stack.pop()
                run(b1 if c else b2)
            elif t in _PS1:
                stack.append(_PS1[t](stack.pop()))
            elif t in _PS2:
                b, a = stack.pop(), stack.pop()
                stack.append(_PS2[t](a, b))
            elif t == "true":
                stack.append(True)
            elif t == "false":
                stack.append(False)
            elif t == "dup":
                stack.append(stack[-1])
            elif t == "pop":
                stack.pop()
            elif t == "exch":
                stack[-1], stack[-2] = stack[-2], stack[-1]
            elif t == "copy":
                n = int(stack.pop())
                stack.extend(stack[-n:] if n else [])
            elif t == "index":
                n = int(stack.pop())
                stack.append(stack[-1 - n])
            elif t == "roll":
                j, n = int(stack.pop()), int(stack.pop())
                if n:
                    seg = stack[-n:]
                    j %= n
                    stack[-n:] = seg[-j:] + seg[:-j] if j else seg
            else:
                raise ValueError(f"PostScript operator {t}")
    run(prog)
    return [float(v) for v in stack]


_PS1 = {
    "abs": abs, "neg": lambda a: -a, "ceiling": math.ceil, "floor": math.floor, "round": lambda a: math.floor(a + 0.5),
    "truncate": math.trunc, "sqrt": lambda a: math.sqrt(max(a, 0)), "sin": lambda a: math.sin(math.radians(a)),
    "cos": lambda a: math.cos(math.radians(a)), "ln": lambda a: math.log(a) if a > 0 else -1e9,
    "log": lambda a: math.log10(a) if a > 0 else -1e9, "cvi": lambda a: int(a), "cvr": float,
    "not": lambda a: (not a) if isinstance(a, bool) else ~int(a),
}
_PS2 = {
    "add": lambda a, b: a + b, "sub": lambda a, b: a - b, "mul": lambda a, b: a * b,
    "div": lambda a, b: a / b if b else 0.0, "idiv": lambda a, b: int(a / b) if b else 0,
    "mod": lambda a, b: int(math.fmod(a, b)) if b else 0, "exp": lambda a, b: a ** b if a >= 0 or b == int(b) else 0.0,
    "atan": lambda a, b: math.degrees(math.atan2(a, b)) % 360, "eq": lambda a, b: a == b, "ne": lambda a, b: a != b,
    "gt": lambda a, b: a > b, "ge": lambda a, b: a >= b, "lt": lambda a, b: a < b, "le": lambda a, b: a <= b,
    "and": lambda a, b: (a and b) if isinstance(a, bool) else int(a) & int(b),
    "or": lambda a, b: (a or b) if isinstance(a, bool) else int(a) | int(b),
    "xor": lambda a, b: (a != b) if isinstance(a, bool) else int(a) ^ int(b),
    "bitshift": lambda a, b: int(a) << int(b) if b >= 0 else int(a) >> -int(b),
}


# ── colour spaces ─────────────────────────────────────────────────────────
def rgb_to_cmyk(r: float, g: float, b: float) -> tuple:
    k = 1 - max(r, g, b)
    if k >= 1:
        return 0.0, 0.0, 0.0, 1.0
    return (1 - r - k) / (1 - k), (1 - g - k) / (1 - k), (1 - b - k) / (1 - k), k


_D50 = np.array([0.9642, 1.0, 0.8249])
_BRADFORD = np.array([[0.8951, 0.2664, -0.1614], [-0.7502, 1.7135, 0.0367], [0.0389, -0.0685, 1.0296]])
# XYZ (D50-adapted, as in an ICC profile connection space) -> linear sRGB
_XYZ50_TO_SRGB = np.array([[3.1338561, -1.6168667, -0.4906146], [-0.9787684, 1.9161415, 0.0334540], [0.0719453, -0.2289914, 1.4052427]])


def lab_to_rgb(L, a, b, wp=(0.9642, 1.0, 0.8249)) -> tuple:
    """CIE Lab (relative to white point wp) -> sRGB 0..1, the way a colour-managed viewer shows it: Lab -> XYZ,
    Bradford-adapted to D50, through the sRGB profile. Pantone libraries define spot inks this way."""
    fy = (L + 16) / 116
    fx, fz = fy + a / 500, fy - b / 200
    f = lambda t: t ** 3 if t > 6 / 29 else 3 * (6 / 29) ** 2 * (t - 4 / 29)
    w = np.array([float(x) for x in wp])
    xyz = np.array([w[0] * f(fx), w[1] * f(fy), w[2] * f(fz)])
    if np.abs(w - _D50).max() > 1e-4:
        xyz = np.linalg.inv(_BRADFORD) @ np.diag((_BRADFORD @ _D50) / (_BRADFORD @ w)) @ _BRADFORD @ xyz
    gam = lambda c: 12.92 * c if c <= 0.0031308 else 1.055 * c ** (1 / 2.4) - 0.055
    return tuple(min(max(gam(c), 0.0), 1.0) for c in _XYZ50_TO_SRGB @ xyz)


_lab_to_rgb = lab_to_rgb


class ColorSpace:
    """kind: gray | rgb | cmyk | lab | indexed | sep | pattern. to_cmyk(components) -> (c, m, y, k), each 0..1."""

    def __init__(self, kind, n, **kw):
        self.kind, self.n = kind, n
        self.__dict__.update(kw)

    def initial(self) -> list[float]:
        if self.kind == "cmyk":
            return [0.0, 0.0, 0.0, 1.0]
        if self.kind == "sep":
            return [1.0] * self.n
        if self.kind == "lab":
            return [0.0, 0.0, 0.0]
        return [0.0] * self.n

    def to_cmyk(self, v) -> tuple:
        v = [float(x) for x in v][:self.n] + [0.0] * max(0, self.n - len(v))
        if self.kind == "gray":
            return 0.0, 0.0, 0.0, 1 - v[0]
        if self.kind == "rgb":
            return rgb_to_cmyk(*v)
        if self.kind == "cmyk":
            return tuple(v)
        if self.kind == "lab":
            return rgb_to_cmyk(*lab_to_rgb(*v, wp=self.wp))
        if self.kind == "indexed":
            i = int(min(max(round(v[0]), 0), self.hival))
            comps = self.table[i * self.base.n:(i + 1) * self.base.n]
            if self.base.kind == "lab":
                rng = self.base.range
                comps = [0 + c / 255 * 100 if j == 0 else rng[2 * (j - 1)] + c / 255 * (rng[2 * j - 1] - rng[2 * (j - 1)]) for j, c in enumerate(comps)]
            else:
                comps = [c / 255 for c in comps]
            return self.base.to_cmyk(comps)
        if self.kind == "sep":
            if self.process is not None:  # colorants that are process inks go straight to their plates
                out = [0.0, 0.0, 0.0, 0.0]
                for t, plate in zip(v, self.process):
                    if plate == "all":
                        out = [max(o, t) for o in out]
                    elif plate is not None:
                        out[plate] = max(out[plate], t)
                return tuple(out)
            try:
                return self.alt.to_cmyk(self.fn(v))
            except Exception:
                return 0.0, 0.0, 0.0, max(v) if v else 0.0
        return 0.0, 0.0, 0.0, 0.0


GRAY, RGB, CMYK = ColorSpace("gray", 1), ColorSpace("rgb", 3), ColorSpace("cmyk", 4)


def resolve(cs, res) -> ColorSpace:
    """A colour space operand (name or array) as a ColorSpace, looking names up in the resources."""
    if isinstance(cs, Name):
        key = str(cs)
        if key in ("/DeviceGray", "/G", "/CalGray"):
            return GRAY
        if key in ("/DeviceRGB", "/RGB", "/CalRGB"):
            return RGB
        if key in ("/DeviceCMYK", "/CMYK"):
            return CMYK
        if key == "/Pattern":
            return ColorSpace("pattern", 1, base=None)
        named = (res or {}).get("/ColorSpace", {}).get(key) if res is not None else None
        if named is None:
            return RGB
        return resolve(named, res)
    if isinstance(cs, Array) and len(cs):
        fam = str(cs[0])
        if fam == "/ICCBased":
            n = int(cs[1].get("/N", 3))
            return {1: GRAY, 3: RGB, 4: CMYK}.get(n, RGB)
        if fam in ("/CalRGB",):
            return RGB
        if fam in ("/CalGray",):
            return GRAY
        if fam == "/Lab":
            rng = _nums(cs[1].get("/Range", [-100, 100, -100, 100]))
            return ColorSpace("lab", 3, range=rng, wp=_nums(cs[1].get("/WhitePoint", [0.9642, 1.0, 0.8249])))
        if fam in ("/Indexed", "/I"):
            base = resolve(cs[1], res)
            look = cs[3]
            table = bytes(look.read_bytes()) if isinstance(look, pikepdf.Stream) else bytes(look)
            return ColorSpace("indexed", 1, base=base, hival=int(cs[2]), table=table)
        if fam == "/Pattern":
            return ColorSpace("pattern", 1, base=resolve(cs[1], res) if len(cs) > 1 else None)
        if fam in ("/Separation", "/DeviceN"):
            names = [str(cs[1])] if fam == "/Separation" else [str(x) for x in cs[1]]
            process = None
            if all(nm in PROCESS or nm in ("/All", "/None") for nm in names):
                process = [PROCESS.get(nm, "all" if nm == "/All" else None) for nm in names]
            alt = resolve(cs[2], res)
            try:
                fn = _Fn(cs[3])
            except Exception:
                fn = None
            return ColorSpace("sep", len(names), process=process, alt=alt, fn=fn if fn else (lambda v: [0.0] * alt.n))
        if fam in ("/DeviceGray", "/DeviceRGB", "/DeviceCMYK"):
            return resolve(cs[0], res)
    return RGB


# ── rewriting a page into its plate copies ───────────────────────────────
def _plate_value(cmyk, which: str) -> list[float]:
    c, m, y, k = (min(max(v, 0.0), 1.0) for v in cmyk)
    return [1 - c, 1 - m, 1 - y] if which == "cmy" else [1 - k] * 3


def _num(v: float):
    return round(float(v), 5)


class _Rewriter:
    """Builds the plate copy ('cmy' or 'k') of one PDF: every content stream and every image the pages use is
    replaced by a converted copy. Shared objects (a form used on several pages) are converted once."""

    def __init__(self, pdf: pikepdf.Pdf, which: str):
        self.pdf, self.which = pdf, which
        self.done: dict = {}

    def color_ops(self, cs: ColorSpace, comps, stroke: bool) -> list:
        v = _plate_value(cs.to_cmyk(comps), self.which)
        return [([*map(_num, v)], Operator("RG" if stroke else "rg"))]

    def content(self, instructions, res, initial: bool = False) -> bytes:
        """Rewrite one content stream. initial: it starts from the default graphics state (a page or a pattern
        cell), whose fill and stroke colour is DeviceGray black - that black has to become plate values too."""
        out = []
        if initial:
            out += self.color_ops(GRAY, [0], False) + self.color_ops(GRAY, [0], True)
        fill_cs = stroke_cs = GRAY
        new_res = {"/XObject": {}, "/Shading": {}, "/Pattern": {}, "/ColorSpace": {}}
        for ins in instructions:
            if isinstance(ins, pikepdf.ContentStreamInlineImage):
                name = self.inline_image(ins, new_res)
                out.append(([Name(name)], Operator("Do")) if name else (ins.operands, ins.operator))
                continue
            op, ops = str(ins.operator), list(ins.operands)
            if op in ("g", "G"):
                out += self.color_ops(GRAY, ops, op == "G")
                (fill_cs, stroke_cs) = (GRAY, stroke_cs) if op == "g" else (fill_cs, GRAY)
            elif op in ("rg", "RG"):
                out += self.color_ops(RGB, ops, op == "RG")
                (fill_cs, stroke_cs) = (RGB, stroke_cs) if op == "rg" else (fill_cs, RGB)
            elif op in ("k", "K"):
                out += self.color_ops(CMYK, ops, op == "K")
                (fill_cs, stroke_cs) = (CMYK, stroke_cs) if op == "k" else (fill_cs, CMYK)
            elif op in ("cs", "CS"):
                cs = resolve(ops[0], res)
                if op == "cs":
                    fill_cs = cs
                else:
                    stroke_cs = cs
                if cs.kind == "pattern" and cs.base is None:
                    out.append(([Name("/Pattern")], Operator(op)))
                elif cs.kind == "pattern":  # uncoloured tiling pattern: its colour comes with each scn
                    out.append(([Name("/PlatePat")], Operator(op)))
                    new_res["/ColorSpace"]["/PlatePat"] = Array([Name("/Pattern"), Name("/DeviceRGB")])
                else:
                    out += self.color_ops(cs, cs.initial(), op == "CS")
            elif op in ("sc", "scn", "SC", "SCN"):
                cs = fill_cs if op in ("sc", "scn") else stroke_cs
                if cs.kind == "pattern":
                    pname = ops[-1] if ops and isinstance(ops[-1], Name) else None
                    comps = [x for x in ops if not isinstance(x, Name)]
                    if pname is None:
                        continue
                    newp = self.pattern(res, pname)
                    new_res["/Pattern"][newp] = self.done[("pat", str(pname), id(res))]
                    tint = [*map(_num, _plate_value(cs.base.to_cmyk(comps), self.which))] if cs.base is not None else []
                    out.append(([*tint, Name(newp)], Operator(op)))
                else:
                    out += self.color_ops(cs, ops, op in ("SC", "SCN"))
            elif op == "sh":
                sh = (res.get("/Shading") or {}).get(str(ops[0])) if res is not None else None
                if sh is not None:
                    new = self.shading(sh, res)
                    nm = "/PlateSh" + str(len(new_res["/Shading"]))
                    new_res["/Shading"][nm] = new
                    out.append(([Name(nm)], Operator("sh")))
            elif op == "Do":
                xo = (res.get("/XObject") or {}).get(str(ops[0])) if res is not None else None
                if xo is None:
                    continue
                nm = "/PlateX" + str(len(new_res["/XObject"]))
                new_res["/XObject"][nm] = self.xobject(xo, res)
                out.append(([Name(nm)], Operator("Do")))
            else:
                out.append((ops, ins.operator))
        self._new_res = new_res
        return pikepdf.unparse_content_stream(out)

    def resources(self, res, new_res) -> Dictionary:
        """The converted object's resources: the original ones (fonts, graphics states) plus the converted
        XObjects, shadings, patterns and colour spaces under fresh names."""
        d = Dictionary()
        if res is not None:
            for k, v in res.items():
                d[k] = v
        for cat, items in new_res.items():
            if not items:
                continue
            sub = Dictionary()
            if res is not None and cat in res and cat != "/XObject":
                for k, v in res[cat].items():
                    sub[k] = v
            for k, v in items.items():
                sub[k] = v
            d[cat] = sub
        return d

    def xobject(self, xo, parent_res):
        key = ("xo", xo.objgen if xo.is_indirect else id(xo))
        if key in self.done:
            return self.done[key]
        sub = str(xo.get("/Subtype"))
        if sub == "/Image":
            new = self.image(xo)
        elif sub == "/Form":
            res = xo.get("/Resources", parent_res)
            data = self.content(pikepdf.parse_content_stream(xo), res)
            nr = self._new_res
            new = pikepdf.Stream(self.pdf, data)
            for k, v in xo.items():
                if k not in ("/Length", "/Filter", "/DecodeParms", "/Resources", "/Group"):
                    new[k] = v
            new.Resources = self.resources(res, nr)
            if "/Group" in xo:
                g = Dictionary(xo.Group)
                if "/CS" in g:
                    g.CS = Name("/DeviceRGB")
                new.Group = g
            new = self.pdf.make_indirect(new)
        else:
            new = xo
        self.done[key] = new
        return new

    def image(self, im):
        if im.get("/ImageMask"):
            return im  # a stencil: painted in the current fill colour, which is already converted
        try:
            px = _image_cmyk(im)
        except Exception:
            return im
        if px is None:
            return im
        v = 255 - px[..., :3] if self.which == "cmy" else 255 - px[..., 3]
        v = np.ascontiguousarray(v.astype(np.uint8))
        new = pikepdf.Stream(self.pdf, zlib.compress(v.tobytes(), 6))
        new.Type, new.Subtype = Name("/XObject"), Name("/Image")
        new.Width, new.Height = v.shape[1], v.shape[0]
        new.BitsPerComponent = 8
        new.ColorSpace = Name("/DeviceRGB") if v.ndim == 3 else Name("/DeviceGray")
        new.Filter = Name("/FlateDecode")
        for k in ("/SMask", "/Interpolate", "/Intent"):
            if k in im:
                new[k] = im[k]
        return self.pdf.make_indirect(new)

    def inline_image(self, ins, new_res):
        try:
            pim = ins.operands[0]
            if pim.image_mask:
                return None
            px = _pil_to_cmyk(pim.as_pil_image(), pim)
        except Exception:
            return None
        if px is None:
            return None
        v = 255 - px[..., :3] if self.which == "cmy" else 255 - px[..., 3]
        v = np.ascontiguousarray(v.astype(np.uint8))
        new = pikepdf.Stream(self.pdf, zlib.compress(v.tobytes(), 6))
        new.Type, new.Subtype = Name("/XObject"), Name("/Image")
        new.Width, new.Height = v.shape[1], v.shape[0]
        new.BitsPerComponent = 8
        new.ColorSpace = Name("/DeviceRGB") if v.ndim == 3 else Name("/DeviceGray")
        new.Filter = Name("/FlateDecode")
        nm = "/PlateX" + str(len(new_res["/XObject"]))
        new_res["/XObject"][nm] = self.pdf.make_indirect(new)
        return nm

    def shading(self, sh, res):
        key = ("sh", sh.objgen if sh.is_indirect else id(sh))
        if key in self.done:
            return self.done[key]
        new = sh
        try:
            new = self._shading(sh, res)
        except Exception:
            pass
        self.done[key] = new
        return new

    def _shading(self, sh, res):
        typ = int(sh.get("/ShadingType"))
        cs = resolve(sh.ColorSpace, res)
        d = Dictionary()
        for k, v in sh.items():
            if k not in ("/ColorSpace", "/Function", "/Background", "/Length", "/Filter", "/DecodeParms"):
                d[k] = v
        d.ColorSpace = Name("/DeviceRGB")
        if "/Background" in sh:
            d.Background = Array([_num(x) for x in _plate_value(cs.to_cmyk(sh.Background), self.which)])
        if typ in (2, 3) or ("/Function" in sh and typ in (4, 5, 6, 7) and False):
            fn = _Fn(sh.Function) if cs.kind != "indexed" else None
            dom = _nums(sh.get("/Domain", [0, 1]))
            n = 256
            vals = []
            for i in range(n):
                t = dom[0] + (dom[1] - dom[0]) * i / (n - 1)
                comps = fn([t]) if fn else [t]
                vals += _plate_value(cs.to_cmyk(comps), self.which)
            samp = pikepdf.Stream(self.pdf, bytes(int(round(min(max(v, 0), 1) * 255)) for v in vals))
            samp.FunctionType, samp.Domain = 0, Array(dom)
            samp.Range = Array([0, 1, 0, 1, 0, 1])
            samp.Size, samp.BitsPerSample = Array([n]), 8
            d.Function = self.pdf.make_indirect(samp)
            return self.pdf.make_indirect(d)
        if typ == 1:
            fn = _Fn(sh.Function)
            dom = _nums(sh.get("/Domain", [0, 1, 0, 1]))
            n = 33
            vals = []
            for j in range(n):
                for i in range(n):
                    x = dom[0] + (dom[1] - dom[0]) * i / (n - 1)
                    y = dom[2] + (dom[3] - dom[2]) * j / (n - 1)
                    vals += _plate_value(cs.to_cmyk(fn([x, y])), self.which)
            samp = pikepdf.Stream(self.pdf, bytes(int(round(min(max(v, 0), 1) * 255)) for v in vals))
            samp.FunctionType, samp.Domain = 0, Array(dom)
            samp.Range = Array([0, 1, 0, 1, 0, 1])
            samp.Size, samp.BitsPerSample = Array([n, n]), 8
            d.Function = self.pdf.make_indirect(samp)
            return self.pdf.make_indirect(d)
        if typ in (4, 5, 6, 7):
            return self._mesh(sh, cs, d)
        return sh

    def _mesh(self, sh, cs, d):
        """Free-form and lattice triangle meshes and patch meshes: the colour of every vertex is converted in the
        binary stream itself (or the parametric function, when the mesh carries one value t per vertex)."""
        typ = int(sh.ShadingType)
        bpc, bpcomp = int(sh.BitsPerCoordinate), int(sh.BitsPerComponent)
        bpf = int(sh.get("/BitsPerFlag", 0)) if typ in (4, 6, 7) else 0
        dec = _nums(sh.Decode)
        has_fn = "/Function" in sh
        ncomp = 1 if has_fn else cs.n
        fn = _Fn(sh.Function) if has_fn else None
        data = sh.read_bytes()
        bits = _BitReader(data)
        out = _BitWriter()
        new_dec = dec[:4] + [0, 1, 0, 1, 0, 1]
        vpr = int(sh.get("/VerticesPerRow", 0)) if typ == 5 else 0

        def vertex_colour():
            comps = [dec[4 + 2 * j] + bits.read(bpcomp) * (dec[5 + 2 * j] - dec[4 + 2 * j]) / (2 ** bpcomp - 1) for j in range(ncomp)]
            if fn is not None:
                comps = fn(comps)
            for v in _plate_value(cs.to_cmyk(comps), self.which):
                out.write(int(round(min(max(v, 0), 1) * (2 ** 16 - 1))), 16)

        def coord():
            out.write(bits.read(bpc), bpc)
            out.write(bits.read(bpc), bpc)

        if typ in (4, 5):
            while bits.left() >= (bpf + 2 * bpc + ncomp * bpcomp):
                if typ == 4:
                    out.write(bits.read(bpf), bpf)
                coord()
                vertex_colour()
                if typ == 4:
                    bits.align()
                    out.align()
        else:
            npts = 12 if typ == 6 else 16
            while bits.left() >= bpf + 8 * bpc:
                flag = bits.read(bpf)
                out.write(flag, bpf)
                k_pts, k_col = (npts, 4) if flag == 0 else (npts - 4, 2)
                if bits.left() < k_pts * 2 * bpc + k_col * ncomp * bpcomp:
                    break
                for _ in range(k_pts):
                    coord()
                for _ in range(k_col):
                    vertex_colour()
                bits.align()
                out.align()
        new = pikepdf.Stream(self.pdf, out.bytes())
        for k, v in d.items():
            new[k] = v
        new.BitsPerComponent = 16
        new.Decode = Array(new_dec)
        if typ == 5:
            new.VerticesPerRow = vpr
        if "/Function" in new:
            del new["/Function"]
        return self.pdf.make_indirect(new)

    def pattern(self, res, pname) -> str:
        key = ("pat", str(pname), id(res))
        if key not in self.done:
            pat = (res.get("/Pattern") or {}).get(str(pname))
            new = pat
            if pat is not None:
                if int(pat.get("/PatternType", 1)) == 2:
                    new = Dictionary(pat)
                    new.Shading = self.shading(pat.Shading, res)
                    new = self.pdf.make_indirect(new)
                elif int(pat.get("/PaintType", 1)) == 1:  # coloured tiling pattern: its cell has its own colours
                    pres = pat.get("/Resources", res)
                    data = self.content(pikepdf.parse_content_stream(pat), pres, initial=True)
                    nr = self._new_res
                    new = pikepdf.Stream(self.pdf, data)
                    for k, v in pat.items():
                        if k not in ("/Length", "/Filter", "/DecodeParms", "/Resources"):
                            new[k] = v
                    new.Resources = self.resources(pres, nr)
                    new = self.pdf.make_indirect(new)
            self.done[key] = new
        return "/PlateP" + str(abs(hash(key)) % 10 ** 8)

    def page(self, page: pikepdf.Page) -> None:
        res = page.obj.get("/Resources")
        data = self.content(pikepdf.parse_content_stream(page), res, initial=True)
        page.obj.Contents = self.pdf.make_stream(data)
        page.obj.Resources = self.resources(res, self._new_res)
        if "/Group" in page.obj and "/CS" in page.obj.Group:
            page.obj.Group.CS = Name("/DeviceRGB")
        if "/Annots" in page.obj:
            del page.obj["/Annots"]
        # Type 3 fonts carry their own glyph drawings; a coloured (d0) glyph sets its own colours
        fonts = (res or {}).get("/Font", {}) if res is not None else {}
        for _nm, font in fonts.items():
            if str(font.get("/Subtype")) == "/Type3" and font.is_indirect and ("t3", font.objgen) not in self.done:
                self.done[("t3", font.objgen)] = True
                fres = font.get("/Resources", res)
                for gname, proc in list(font.CharProcs.items()):
                    try:
                        instr = pikepdf.parse_content_stream(proc)
                        if instr and str(instr[0].operator) == "d0":
                            proc.write(self.content(instr, fres))
                    except Exception:
                        pass


class _BitReader:
    def __init__(self, data: bytes):
        self.bits = np.unpackbits(np.frombuffer(data, np.uint8)) if data else np.zeros(0, np.uint8)
        self.pos = 0

    def left(self) -> int:
        return len(self.bits) - self.pos

    def read(self, n: int) -> int:
        if n == 0:
            return 0
        chunk = self.bits[self.pos:self.pos + n]
        self.pos += n
        v = 0
        for b in chunk:
            v = (v << 1) | int(b)
        return v

    def align(self):
        self.pos = (self.pos + 7) // 8 * 8


class _BitWriter:
    def __init__(self):
        self.bits: list[int] = []

    def write(self, v: int, n: int):
        for i in range(n - 1, -1, -1):
            self.bits.append((v >> i) & 1)

    def align(self):
        while len(self.bits) % 8:
            self.bits.append(0)

    def bytes(self) -> bytes:
        self.align()
        return np.packbits(np.array(self.bits, np.uint8)).tobytes() if self.bits else b""


# ── images ───────────────────────────────────────────────────────────────
def _image_cmyk(im) -> np.ndarray | None:
    """An image XObject as (h, w, 4) uint8 ink amounts (255 = full ink)."""
    cs_obj = im.get("/ColorSpace")
    cs = resolve(cs_obj, None) if cs_obj is not None else None
    if cs is not None and cs.kind == "sep":
        # a spot-colour image: decode the tint samples, then send every tint value through the tint transform
        w, h, bpc = int(im.Width), int(im.Height), int(im.get("/BitsPerComponent", 8))
        raw = im.read_bytes()
        n = cs.n
        if bpc != 8:
            return None
        a = np.frombuffer(raw, np.uint8)[:w * h * n].reshape(h, w, n).astype(np.float32) / 255
        dec = im.get("/Decode")
        if dec is not None:
            d = _nums(dec)
            a = np.stack([d[2 * j] + a[..., j] * (d[2 * j + 1] - d[2 * j]) for j in range(n)], -1)
        if n == 1:
            lut = np.array([cs.to_cmyk([t / 255]) for t in range(256)], np.float32)
            return (lut[np.clip(np.round(a[..., 0] * 255), 0, 255).astype(int)] * 255).round().astype(np.uint8)
        flat = a.reshape(-1, n)
        uniq, inv = np.unique(np.round(flat * 255).astype(np.uint8), axis=0, return_inverse=True)
        conv = np.array([cs.to_cmyk(list(u / 255)) for u in uniq], np.float32)
        return (conv[inv.ravel()].reshape(h, w, 4) * 255).round().astype(np.uint8)
    pim = pikepdf.PdfImage(im)
    return _pil_to_cmyk(pim.as_pil_image(), pim, cs)


def _pil_to_cmyk(img, pim=None, cs=None) -> np.ndarray | None:
    mode = img.mode
    if mode == "CMYK":
        a = np.asarray(img, np.uint8)
        return a.copy()
    if mode in ("1", "L", "I;16", "I"):
        a = np.asarray(img.convert("L"), np.uint8)
        out = np.zeros(a.shape + (4,), np.uint8)
        out[..., 3] = 255 - a
        return out
    if mode == "LAB":
        img = img.convert("RGB")
    a = np.asarray(img.convert("RGB"), np.float32) / 255
    k = 1 - a.max(axis=2)
    den = np.where(k < 1, 1 - k, 1)
    cmy = np.where((k < 1)[..., None], (1 - a - k[..., None]) / den[..., None], 0)
    return (np.concatenate([cmy, k[..., None]], axis=2) * 255).round().clip(0, 255).astype(np.uint8)


# ── the public entry point ───────────────────────────────────────────────
def plate_copies(data: bytes, page_numbers: list[int] | None = None) -> tuple[bytes, bytes]:
    """(cmy_pdf, k_pdf): two copies of the PDF whose pages render, in plain RGB, to the C/M/Y plates (as 255 - r/g/b)
    and to the K plate (as 255 - grey). Only the listed pages are converted (all pages when None)."""
    outs = []
    for which in ("cmy", "k"):
        pdf = pikepdf.open(io.BytesIO(data))
        rw = _Rewriter(pdf, which)
        for i, page in enumerate(pdf.pages):
            if page_numbers is None or i in page_numbers:
                rw.page(page)
        buf = io.BytesIO()
        pdf.save(buf)
        outs.append(buf.getvalue())
    return outs[0], outs[1]


# ── what PDFium is given to draw ──────────────────────────────────────────
def prepare_for_render(data: bytes) -> bytes:
    """The PDF as PDFium should draw it, so it looks the way colour-managed viewers and RIPs show it:

      - every spot colour (Separation / DeviceN) and indexed palette defined in Lab is re-expressed in sRGB,
        converted the colour-managed way (lab_to_rgb). PDFium's own Lab conversion skips the white-point
        adaptation, which shifts a Pantone blue by up to ~ΔE 10.
      - every image is marked /Interpolate: PDFium otherwise enlarges a low-resolution picture with hard pixel
        blocks, which a viewer smooths - and which OCR misreads (a soft "6" read as "9").

    Returns the input unchanged when there is nothing to adjust."""
    pdf = pikepdf.open(io.BytesIO(data))
    changed = 0

    def lab_space(cs):
        return isinstance(cs, Array) and len(cs) == 2 and str(cs[0]) == "/Lab" and isinstance(cs[1], Dictionary)

    def convert(cs) -> bool:
        """cs is a Separation / DeviceN / Indexed array; rewrite it in place when it ends in Lab."""
        nonlocal changed
        fam = str(cs[0]) if len(cs) else ""
        if fam in ("/Separation", "/DeviceN") and len(cs) >= 4 and lab_space(cs[2]):
            lab = resolve(cs[2], None)
            n = 1 if fam == "/Separation" else len(cs[1])
            if n > 4:
                return False
            fn = _Fn(cs[3])
            size = {1: 256, 2: 33, 3: 17, 4: 9}[n]
            vals = bytearray()
            for idx in np.ndindex(*([size] * n)):
                tint = [i / (size - 1) for i in reversed(idx)]  # first input varies fastest, as a sampled function stores it
                for v in lab_to_rgb(*fn(tint), wp=lab.wp):
                    vals.append(int(round(v * 255)))
            samp = pikepdf.Stream(pdf, bytes(vals))
            samp.FunctionType = 0
            samp.Domain = Array([0, 1] * n)
            samp.Range = Array([0, 1, 0, 1, 0, 1])
            samp.Size = Array([size] * n)
            samp.BitsPerSample = 8
            cs[2] = Name("/DeviceRGB")
            cs[3] = pdf.make_indirect(samp)
            changed += 1
            return True
        if fam in ("/Indexed", "/I") and len(cs) == 4 and lab_space(cs[1]):
            lab = resolve(cs[1], None)
            look = cs[3]
            table = bytes(look.read_bytes()) if isinstance(look, pikepdf.Stream) else bytes(look)
            rng = lab.range
            out = bytearray()
            for i in range(len(table) // 3):
                L, a, b = table[3 * i:3 * i + 3]
                lab_v = (L / 255 * 100, rng[0] + a / 255 * (rng[1] - rng[0]), rng[2] + b / 255 * (rng[3] - rng[2]))
                out += bytes(int(round(v * 255)) for v in lab_to_rgb(*lab_v, wp=lab.wp))
            cs[1] = Name("/DeviceRGB")
            cs[3] = pikepdf.String(bytes(out))
            changed += 1
            return True
        return False

    seen: set = set()

    def walk(o, depth=0):
        if depth > 40:
            return
        if isinstance(o, (Dictionary, pikepdf.Stream)):
            key = o.objgen if o.is_indirect else None
            if key is not None:
                if key in seen:
                    return
                seen.add(key)
            if isinstance(o, pikepdf.Stream) and o.get("/Subtype") == "/Image" and not o.get("/ImageMask") and not o.get("/Interpolate"):
                nonlocal changed
                o.Interpolate = True
                changed += 1
            for k in list(o.keys()):
                if k in ("/Parent", "/P", "/Prev", "/Next", "/First", "/Last"):
                    continue
                if k in ("/SMask", "/Mask") and isinstance(o, pikepdf.Stream):
                    continue  # an image's transparency mask: smoothing it would soften the shape it cuts out
                walk(o[k], depth + 1)
        elif isinstance(o, Array):
            key = o.objgen if o.is_indirect else None
            if key is not None:
                if key in seen:
                    return
                seen.add(key)
            if len(o) and isinstance(o[0], Name) and str(o[0]) in ("/Separation", "/DeviceN", "/Indexed", "/I"):
                try:
                    if convert(o):
                        return
                except Exception:
                    pass
            for x in o:
                walk(x, depth + 1)

    for page in pdf.pages:
        walk(page.obj)
    if not changed:
        return data
    buf = io.BytesIO()
    pdf.save(buf)
    return buf.getvalue()
