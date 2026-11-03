"""Everything the proofer reads from a PDF, in one place, built on permissively licensed libraries only:
PDFium (pypdfium2, Apache-2.0 / BSD-3) for rendering, text and page objects, and pikepdf (MPL-2.0) for the
PDF's own objects (colour spaces, layers, content streams).

Coordinates are PDF points with the origin at the top-left of the page as displayed (crop box, page rotation
applied), y pointing down - the frame every check and every report box uses.
"""
from __future__ import annotations

import ctypes
import io
import math
import re
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pikepdf
import pypdfium2 as pdfium
import pypdfium2.raw as raw

# ── fonts a file names but doesn't embed ──────────────────────────────────
# Text in Helvetica / Times / Courier (or Arial, Times New Roman, Courier New) that a PDF doesn't embed is drawn with
# a substitute. Left to PDFium, that is whatever the operating system has (Arial on Windows, PDFium's built-in faces
# on a bare Linux server), so one file would render differently on a laptop and on the hosted app. These bundled
# faces (TeX Gyre, GUST Font License - see fonts/README.txt) are used everywhere instead; anything else (CJK, ...)
# still comes from the system.
_FONT_DIR = Path(__file__).parent / "fonts"
_FAMILIES = {
    "heros": ("helvetica", "arial", "arialmt", "helveticaneue", "liberationsans", "nimbussans", "swiss"),
    "termes": ("times", "timesroman", "timesnewroman", "timesnewromanps", "timesnewromanpsmt", "liberationserif", "nimbusroman"),
    "cursor": ("courier", "couriernew", "couriernewpsmt", "liberationmono", "nimbusmono"),
}
_font_data: dict[int, bytes] = {}
_font_names: dict[int, bytes] = {}
_font_hooks: list = []  # keeps the callbacks alive for as long as PDFium may call them


def _bundled_font(face: str, weight: int, italic: bool) -> int | None:
    base = re.sub(r"^[A-Z]{6}\+", "", face)
    parts = re.split(r"[,\-]", base, maxsplit=1)
    fam_key = re.sub(r"[^a-z]", "", parts[0].lower())
    style = (parts[1] if len(parts) > 1 else "").lower()
    fam = next((f for f, names in _FAMILIES.items() if fam_key in names), None)
    if fam is None:
        return None
    bold = weight >= 600 or "bold" in style or "black" in style or "heavy" in style
    ital = bool(italic) or "italic" in style or "oblique" in style
    var = ("bold" if bold else "") + ("italic" if ital else "") or "regular"
    handle = 0x7F000000 + list(_FAMILIES).index(fam) * 8 + ["regular", "bold", "italic", "bolditalic"].index(var)
    if handle not in _font_data:
        path = _FONT_DIR / f"texgyre{fam}-{var}.otf"
        if not path.is_file():
            return None
        _font_data[handle] = path.read_bytes()
        _font_names[handle] = f"TeXGyre{fam.capitalize()}".encode()
    return handle


def _install_font_mapper() -> None:
    S = raw.FPDF_SYSFONTINFO
    fn = dict(S._fields_)
    default_ptr = raw.FPDF_GetDefaultSystemFontInfo()
    default = default_ptr.contents if default_ptr else None
    ref = ctypes.byref(default) if default is not None else None

    def map_font(_p, weight, italic, charset, pitch, face, exact):
        h = _bundled_font(ctypes.string_at(face).decode("latin-1"), weight, italic) if face else None
        if h is not None:
            return h
        return default.MapFont(ref, weight, italic, charset, pitch, face, exact) if default is not None else None

    def get_font(_p, face):
        h = _bundled_font(ctypes.string_at(face).decode("latin-1"), 400, False) if face else None
        if h is not None:
            return h
        return default.GetFont(ref, face) if default is not None else None

    def get_font_data(_p, h, table, buf, size):
        if h in _font_data:
            if table:
                return 0  # only whole font files are served for these faces
            data = _font_data[h]
            if buf and size >= len(data):
                ctypes.memmove(buf, data, len(data))
            return len(data)
        return default.GetFontData(ref, h, table, buf, size) if default is not None else 0

    def get_face_name(_p, h, buf, size):
        if h in _font_names:
            name = _font_names[h] + b"\0"
            if buf and size >= len(name):
                ctypes.memmove(buf, name, len(name))
            return len(name)
        return default.GetFaceName(ref, h, buf, size) if default is not None else 0

    def get_charset(_p, h):
        if h in _font_data:
            return 0  # ANSI
        return default.GetFontCharset(ref, h) if default is not None else 0

    def delete_font(_p, h):
        if h not in _font_data and default is not None:
            default.DeleteFont(ref, h)

    def enum_fonts(_p, mapper):
        if default is not None and default.EnumFonts:
            default.EnumFonts(ref, mapper)

    info = S()
    info.version = 1
    info.Release = fn["Release"](lambda _p: None)
    info.EnumFonts = fn["EnumFonts"](enum_fonts)
    info.MapFont = fn["MapFont"](map_font)
    info.GetFont = fn["GetFont"](get_font)
    info.GetFontData = fn["GetFontData"](get_font_data)
    info.GetFaceName = fn["GetFaceName"](get_face_name)
    info.GetFontCharset = fn["GetFontCharset"](get_charset)
    info.DeleteFont = fn["DeleteFont"](delete_font)
    raw.FPDF_SetSystemFontInfo(ctypes.byref(info))
    _font_hooks.extend([info, default_ptr])


_install_font_mapper()

_PNG = b"\x89PNG\r\n\x1a\n"
_JPEG = b"\xff\xd8\xff"


def is_pdf(data: bytes) -> bool:
    return data.lstrip()[:5] == b"%PDF-"


def is_image(data: bytes) -> bool:
    return data.startswith(_PNG) or data.startswith(_JPEG)


def image_to_pdf(data: bytes) -> bytes:
    """A JPG/PNG's bytes as a real single-page PDF, so a bare image takes the same "image-only artwork" path a
    flattened PDF does. The page is the image's printed size (its own dpi, 96 when it doesn't say). A JPEG is
    embedded as it is (no second lossy compression); a PNG is stored losslessly, transparency over white paper."""
    import zlib

    from PIL import Image
    im = Image.open(io.BytesIO(data))
    dpi = im.info.get("dpi") or (96, 96)
    # PNG stores dots per metre, so 150 dpi comes back as 149.9994: whole dpi, as the file was saved
    xres, yres = (round(float(dpi[0])) or 96), (round(float(dpi[1])) or 96)
    w, h = im.size
    pdf = pikepdf.new()
    if data.startswith(_JPEG):
        cs = {"L": "/DeviceGray", "RGB": "/DeviceRGB", "CMYK": "/DeviceCMYK"}.get(im.mode)
        if cs is None:
            return image_to_pdf(_png_bytes(im.convert("RGB")))
        xo = pikepdf.Stream(pdf, data)
        xo.Filter = pikepdf.Name("/DCTDecode")
        if im.mode == "CMYK" and "adobe" in im.info:
            xo.Decode = pikepdf.Array([1, 0, 1, 0, 1, 0, 1, 0])  # Adobe stores CMYK JPEGs inverted
    else:
        im.load()
        if im.mode in ("RGBA", "LA", "P", "PA") or "transparency" in im.info:
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        elif im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        cs = "/DeviceRGB" if im.mode == "RGB" else "/DeviceGray"
        xo = pikepdf.Stream(pdf, zlib.compress(im.tobytes(), 6))
        xo.Filter = pikepdf.Name("/FlateDecode")
    xo.Type, xo.Subtype = pikepdf.Name("/XObject"), pikepdf.Name("/Image")
    xo.Width, xo.Height, xo.BitsPerComponent = w, h, 8
    xo.ColorSpace = pikepdf.Name(cs)
    pw, ph = w * 72 / xres, h * 72 / yres
    page = pdf.add_blank_page(page_size=(pw, ph))
    page.Resources = pikepdf.Dictionary(XObject=pikepdf.Dictionary(Im0=pdf.make_indirect(xo)))
    page.Contents = pdf.make_stream(f"q {pw:.4f} 0 0 {ph:.4f} 0 0 cm /Im0 Do Q".encode())
    out = io.BytesIO()
    pdf.save(out)
    return out.getvalue()


def _png_bytes(im) -> bytes:
    b = io.BytesIO()
    im.save(b, "PNG")
    return b.getvalue()


@dataclass(frozen=True)
class Rect:
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def is_empty(self) -> bool:
        return self.x1 <= self.x0 or self.y1 <= self.y0

    def __iter__(self):
        return iter((self.x0, self.y0, self.x1, self.y1))


def _rect(l, b, r, t) -> list:
    return [min(l, r), min(b, t), max(l, r), max(b, t)]


class Document:
    """An open PDF. `Document.open(path)` also accepts a bare JPG/PNG (wrapped into a one-page PDF first)."""

    def __init__(self, data: bytes):
        self.data = data
        from .separations import prepare_for_render
        self._pdf = pdfium.PdfDocument(prepare_for_render(data))
        # form fields (signature boxes, filled-in fields) are drawn from their appearances, as a viewer shows them
        self._pdf.init_forms()
        self._pike = None
        self._plates = None
        self._pages: dict[int, Page] = {}

    @classmethod
    def open(cls, path) -> "Document":
        data = Path(path).read_bytes()
        if not is_pdf(data) and is_image(data):
            data = image_to_pdf(data)
        return cls(data)

    @property
    def pike(self) -> pikepdf.Pdf:
        if self._pike is None:
            self._pike = pikepdf.open(io.BytesIO(self.data))
        return self._pike

    def __len__(self) -> int:
        return len(self._pdf)

    def __getitem__(self, i: int) -> "Page":
        if i < 0:
            i += len(self)
        if not 0 <= i < len(self):
            raise IndexError(i)
        if i not in self._pages:
            self._pages[i] = Page(self, i)
        return self._pages[i]

    def __iter__(self):
        return (self[i] for i in range(len(self)))

    def plate_docs(self) -> tuple["Document", "Document"]:
        """The two plate copies of this document (C/M/Y carried in red/green/blue, K in grey), made on first use."""
        if self._plates is None:
            from .separations import plate_copies
            cmy, k = plate_copies(self.data)
            self._plates = (Document(cmy), Document(k))
        return self._plates

    def close(self) -> None:
        self._pages.clear()
        if self._plates is not None:
            for d in self._plates:
                d.close()
            self._plates = None
        self._pdf.close()
        if self._pike is not None:
            self._pike.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    def layers(self) -> list[dict]:
        """Optional content groups (layers) listed in the document's default configuration, with their default
        visibility: [{"name", "on"}]. Only layers a viewer would offer in its layer panel are listed."""
        try:
            props = self.pike.Root.get("/OCProperties")
        except Exception:
            return []
        if props is None:
            return []
        d = props.get("/D") or pikepdf.Dictionary()
        off = {o.objgen for o in (d.get("/OFF") or []) if isinstance(o, pikepdf.Dictionary)}
        on = d.get("/ON")
        on = {o.objgen for o in on if isinstance(o, pikepdf.Dictionary)} if on is not None else None
        base_off = str(d.get("/BaseState", "/ON")) == "/OFF"

        def listed(order, acc):
            for o in order:
                if isinstance(o, pikepdf.Array):
                    listed(o, acc)
                elif isinstance(o, pikepdf.Dictionary) and o.get("/Type") == "/OCG":
                    acc.append(o)
            return acc
        order = d.get("/Order")
        ocgs = listed(order, []) if order is not None else [o for o in (props.get("/OCGs") or []) if isinstance(o, pikepdf.Dictionary)]
        out, seen = [], set()
        for o in ocgs:
            if o.objgen in seen:
                continue
            seen.add(o.objgen)
            vis = not base_off
            if on is not None and o.objgen in on:
                vis = True
            if o.objgen in off:
                vis = False
            out.append(dict(name=_pdf_text(o.get("/Name", "")), on=vis))
        return out


def _pdf_text(s) -> str:
    try:
        return str(s)
    except Exception:
        return bytes(s).decode("latin-1", "replace")


class Page:
    def __init__(self, doc: Document, number: int):
        self.doc = doc
        self.number = number
        self._page = doc._pdf[number]
        self._text = None
        self._chars = None
        self._lines = None
        self._objects = None

    # ── geometry ──────────────────────────────────────────────────────────
    @property
    def rotation(self) -> int:
        return self._page.get_rotation()

    def set_rotation(self, deg: int) -> None:
        self._page.set_rotation(deg)
        self._chars = self._lines = self._objects = None

    def _cropbox(self):
        cl, cb, cr, ct = self._page.get_cropbox()
        ml, mb, mr, mt = self._page.get_mediabox()
        # a crop box reaching outside the media box is clipped to it, as every viewer does
        return max(cl, ml), max(cb, mb), min(cr, mr), min(ct, mt)

    @property
    def rect(self) -> Rect:
        cl, cb, cr, ct = self._cropbox()
        w, h = cr - cl, ct - cb
        return Rect(0, 0, h, w) if self.rotation in (90, 270) else Rect(0, 0, w, h)

    def _to_page(self, x: float, y: float) -> tuple[float, float]:
        """PDF user space -> displayed page (top-left origin, y down, rotation applied)."""
        cl, cb, cr, ct = self._cropbox()
        u, v = x - cl, ct - y
        w, h = cr - cl, ct - cb
        r = self.rotation
        if r == 90:
            return h - v, u
        if r == 180:
            return w - u, h - v
        if r == 270:
            return v, w - u
        return u, v

    def to_user(self, x: float, y: float) -> tuple[float, float]:
        """Displayed page (top-left origin, y down, rotation applied) -> PDF user space: the inverse of _to_page."""
        cl, cb, cr, ct = self._cropbox()
        w, h = cr - cl, ct - cb
        r = self.rotation
        if r == 90:
            u, v = y, h - x
        elif r == 180:
            u, v = w - x, h - y
        elif r == 270:
            u, v = w - y, x
        else:
            u, v = x, y
        return u + cl, ct - v

    def _box(self, l, b, r, t) -> list:
        pts = [self._to_page(x, y) for x, y in ((l, b), (r, b), (r, t), (l, t))]
        xs, ys = [p[0] for p in pts], [p[1] for p in pts]
        return [min(xs), min(ys), max(xs), max(ys)]

    def _dir(self, a: float, b: float) -> tuple[float, float]:
        """A user-space direction vector (a, b) as a unit vector in the displayed page frame."""
        x0, y0 = self._to_page(0, 0)
        x1, y1 = self._to_page(a, b)
        n = math.hypot(x1 - x0, y1 - y0) or 1.0
        return (x1 - x0) / n, (y1 - y0) / n

    def _pdf_box(self, key):
        get = {"TrimBox": self._page.get_trimbox, "BleedBox": self._page.get_bleedbox}[key]
        return get()

    @property
    def trimbox(self) -> Rect:
        l, b, r, t = self._pdf_box("TrimBox")
        return Rect(0, 0, r - l, t - b)

    @property
    def bleedbox(self) -> Rect:
        l, b, r, t = self._pdf_box("BleedBox")
        return Rect(0, 0, r - l, t - b)

    # ── rendering ─────────────────────────────────────────────────────────
    def render(self, dpi: float, gray: bool = False) -> np.ndarray:
        """The page as displayed (annotations included), RGB (h, w, 3) or grey (h, w) uint8.

        Vector artwork is rendered at twice the resolution and averaged down: PDFium snaps the edges of plain
        rectangles to whole pixels, which puts a box up to half a pixel away from where other renderers (and the RIP
        that flattened a sample) draw it; averaging four sub-pixels cuts that to a quarter pixel. A page that is only
        a picture (a flattened sample) is drawn directly: there are no edges to snap, and resampling it twice would
        only soften it (enough to make a barcode misread)."""
        w, h = math.ceil(self.rect.width * dpi / 72 - 1e-6), math.ceil(self.rect.height * dpi / 72 - 1e-6)
        ss = 1 if self.picture_only() else _SS
        bm = self._page.render(scale=ss * dpi / 72, grayscale=gray, rev_byteorder=True, draw_annots=True, may_draw_forms=True)
        a = bm.to_numpy()
        a = a.reshape(a.shape[0], a.shape[1]) if gray else a[:, :, :3]
        return np.ascontiguousarray(_downsample(a, w, h, ss))

    def picture_only(self) -> bool:
        """No text and no vector shapes: the page is one or more placed images (flattened / scanned artwork)."""
        return not self.has_text() and not any(o["type"] == raw.FPDF_PAGEOBJ_PATH for o in self._walk())

    def render_matrix(self, m: tuple, width: int, height: int, gray: bool = False) -> np.ndarray:
        """Render with an affine matrix (a, b, c, d, e, f) mapping displayed-page points to pixels: x' = a x + c y + e,
        y' = b x + d y + f. The output is width x height pixels; everything outside the page is paper white."""
        # PDFium's matrix maps the page as displayed at 1 px per pt (y down) to the bitmap, so the page's own
        # rotation and crop box are applied by PDFium first, exactly like render()
        ss = 1 if self.picture_only() else _SS  # as in render()
        W, H = width * ss, height * ss
        bm = pdfium.PdfBitmap.new_native(W, H, raw.FPDFBitmap_Gray if gray else raw.FPDFBitmap_BGR, rev_byteorder=False)
        raw.FPDFBitmap_FillRect(bm, 0, 0, W, H, 0xFFFFFFFF)
        fm = raw.FS_MATRIX(*[float(v) * ss for v in m])
        clip = raw.FS_RECTF(0, 0, W, H)
        raw.FPDF_RenderPageBitmapWithMatrix(bm, self._page, fm, clip, raw.FPDF_ANNOT)
        a = bm.to_numpy()
        a = a.reshape(H, W) if gray else a[:, :, 2::-1][:, :, :3]
        return np.ascontiguousarray(_downsample(a, width, height, ss))

    def plates(self, dpi: float, matrix: tuple | None = None, size: tuple | None = None) -> np.ndarray:
        """The C, M, Y and K ink plates, (h, w, 4) uint8 with 255 = full ink, rendered like render() or, with matrix
        and size (width, height), like render_matrix(). See separations.py for how colours become inks."""
        cmy_doc, k_doc = self.doc.plate_docs()
        out = []
        for d in (cmy_doc, k_doc):
            p = d[self.number]
            if p.rotation != self.rotation:
                p.set_rotation(self.rotation)
            img = p.render_matrix(matrix, *size) if matrix is not None else p.render(dpi)
            out.append(img)
        cmy = 255 - out[0]
        k = 255 - out[1][:, :, :1]
        return np.ascontiguousarray(np.concatenate([cmy, k], axis=2))

    # ── page objects (shapes, images, text runs) ──────────────────────────
    def _walk(self) -> list[dict]:
        """Every painted object on the page, form XObjects opened up: [{"type", "obj", "bbox" (page frame), "layer"}].
        PDFium reports an object's bounds in the space of the form it sits in, so each form's matrix is applied on the
        way down."""
        if self._objects is not None:
            return self._objects
        out: list[dict] = []
        l, b, r, t = (ctypes.c_float() for _ in range(4))
        fm = raw.FS_MATRIX()

        def visit(handle, mats: list, layer: str):
            typ = raw.FPDFPageObj_GetType(handle)
            lay = _layer_of(handle) or layer
            if typ == raw.FPDF_PAGEOBJ_FORM:
                raw.FPDFPageObj_GetMatrix(handle, fm)
                inner = [(fm.a, fm.b, fm.c, fm.d, fm.e, fm.f)] + mats
                for i in range(raw.FPDFFormObj_CountObjects(handle)):
                    visit(raw.FPDFFormObj_GetObject(handle, i), inner, lay)
                return
            if typ == raw.FPDF_PAGEOBJ_PATH:
                # a shape's extent is its geometry (as PDF tools report it), not widened by the stroke
                raw.FPDFPageObj_GetMatrix(handle, fm)
                own = (fm.a, fm.b, fm.c, fm.d, fm.e, fm.f)
                pts = []
                for i in range(raw.FPDFPath_CountSegments(handle)):
                    if raw.FPDFPathSegment_GetPoint(raw.FPDFPath_GetPathSegment(handle, i), l, b):
                        pts.append((l.value, b.value))
                if not pts:
                    return
                pts = [(own[0] * x + own[2] * y + own[4], own[1] * x + own[3] * y + own[5]) for x, y in pts]
            else:
                if not raw.FPDFPageObj_GetBounds(handle, l, b, r, t):
                    return
                pts = [(l.value, b.value), (r.value, b.value), (r.value, t.value), (l.value, t.value)]
            for m in mats:
                pts = [(m[0] * x + m[2] * y + m[4], m[1] * x + m[3] * y + m[5]) for x, y in pts]
            xs, ys = [p[0] for p in pts], [p[1] for p in pts]
            out.append(dict(type=typ, obj=handle, bbox=self._box(min(xs), min(ys), max(xs), max(ys)), layer=lay))

        for i in range(raw.FPDFPage_CountObjects(self._page)):
            visit(raw.FPDFPage_GetObject(self._page, i), [], "")
        self._objects = out
        return out

    def drawings(self) -> list[dict]:
        """Vector shapes as painted: [{"rect", "fill", "stroke", "curves_only", "layer"}]. Colours are RGB 0..1 as
        the PDF's colour (device, ICC or spot via its alternate) renders on screen, or None when not filled / stroked."""
        out = []
        R, G, B, A = (ctypes.c_uint() for _ in range(4))
        mode, stroke = ctypes.c_int(), ctypes.c_int()
        for o in self._walk():
            if o["type"] != raw.FPDF_PAGEOBJ_PATH:
                continue
            h = o["obj"]
            raw.FPDFPath_GetDrawMode(h, mode, stroke)
            fill = col = None
            if mode.value and raw.FPDFPageObj_GetFillColor(h, R, G, B, A):
                fill = (R.value / 255, G.value / 255, B.value / 255)
            if stroke.value and raw.FPDFPageObj_GetStrokeColor(h, R, G, B, A):
                col = (R.value / 255, G.value / 255, B.value / 255)
            n = raw.FPDFPath_CountSegments(h)
            kinds = [raw.FPDFPathSegment_GetType(raw.FPDFPath_GetPathSegment(h, i)) for i in range(n)]
            drawn = [k for k in kinds if k != raw.FPDF_SEGMENT_MOVETO]
            out.append(dict(rect=Rect(*o["bbox"]), fill=fill, stroke=col, layer=o["layer"],
                            curves_only=bool(drawn) and all(k == raw.FPDF_SEGMENT_BEZIERTO for k in drawn)))
        return out

    def images(self) -> list[dict]:
        """Placed raster images: [{"bbox", "width", "height" (pixels), "filters"}]."""
        out = []
        w, h = ctypes.c_uint(), ctypes.c_uint()
        buf = ctypes.create_string_buffer(64)
        for o in self._walk():
            if o["type"] != raw.FPDF_PAGEOBJ_IMAGE:
                continue
            hd = o["obj"]
            raw.FPDFImageObj_GetImagePixelSize(hd, w, h)
            filters = []
            for i in range(raw.FPDFImageObj_GetImageFilterCount(hd)):
                n = raw.FPDFImageObj_GetImageFilter(hd, i, buf, 64)
                filters.append(buf.raw[:max(0, n - 1)].decode("ascii", "replace"))
            out.append(dict(bbox=o["bbox"], width=w.value, height=h.value, filters=filters))
        return out

    def unembedded_fonts(self) -> set[str]:
        """Names of fonts that text on this page is set in but that the file does not carry."""
        out = set()
        buf = ctypes.create_string_buffer(256)
        for o in self._walk():
            if o["type"] != raw.FPDF_PAGEOBJ_TEXT:
                continue
            font = raw.FPDFTextObj_GetFont(o["obj"])
            if font and not raw.FPDFFont_GetIsEmbedded(font):
                n = raw.FPDFFont_GetBaseFontName(font, buf, 256)
                out.add(buf.raw[:max(0, n - 1)].decode("utf-8", "replace"))
        return out

    def inks(self) -> tuple[set, dict]:
        """Spot colours (Separation / DeviceN colorant names) and overprint settings reachable from the page's
        resources, read from the PDF objects themselves - these never show up in an RGB render."""
        spots: set[str] = set()
        op = dict(on=0, off=0)
        seen: set = set()

        def name(n) -> str:
            return str(n)[1:] if str(n).startswith("/") else str(n)

        def colorspace(cs, depth=0):
            if depth > 8:
                return
            if isinstance(cs, pikepdf.Array) and len(cs):
                fam = str(cs[0])
                if fam == "/Separation" and len(cs) > 1:
                    spots.add(name(cs[1]))
                elif fam == "/DeviceN" and len(cs) > 1:
                    spots.update(name(n) for n in cs[1])
                for x in list(cs)[1:]:
                    if isinstance(x, (pikepdf.Array, pikepdf.Dictionary)):
                        colorspace(x, depth + 1)
            elif isinstance(cs, pikepdf.Dictionary):
                for v in cs.values():  # e.g. DeviceN attributes listing the colorants' own spaces
                    if isinstance(v, (pikepdf.Array, pikepdf.Dictionary)):
                        colorspace(v, depth + 1)

        def resources(res, depth=0):
            if not isinstance(res, pikepdf.Dictionary) or depth > 12:
                return
            key = res.objgen if res.is_indirect else None
            if key is not None:
                if key in seen:
                    return
                seen.add(key)
            for cs in (res.get("/ColorSpace") or {}).values():
                colorspace(cs)
            for gs in (res.get("/ExtGState") or {}).values():
                for k in ("/OP", "/op"):
                    if k in gs:
                        op["on" if bool(gs[k]) else "off"] += 1
                sm = gs.get("/SMask")
                if isinstance(sm, pikepdf.Dictionary) and "/G" in sm:
                    resources(sm.G.get("/Resources"), depth + 1)
            for sh in (res.get("/Shading") or {}).values():
                colorspace(sh.get("/ColorSpace"))
            for pat in (res.get("/Pattern") or {}).values():
                if "/Shading" in pat:
                    colorspace(pat.Shading.get("/ColorSpace"))
                resources(pat.get("/Resources"), depth + 1)
            for xo in (res.get("/XObject") or {}).values():
                if xo.get("/Subtype") == "/Image":
                    colorspace(xo.get("/ColorSpace"))
                    sm = xo.get("/SMask")
                    if sm is not None:
                        colorspace(sm.get("/ColorSpace"))
                else:
                    resources(xo.get("/Resources"), depth + 1)
            for font in (res.get("/Font") or {}).values():
                if font.get("/Subtype") == "/Type3":
                    resources(font.get("/Resources"), depth + 1)

        try:
            resources(self.doc.pike.pages[self.number].obj.get("/Resources"))
        except Exception:
            pass
        spots -= {"All", "None", "Cyan", "Magenta", "Yellow", "Black"}
        return spots, op

    # ── text ──────────────────────────────────────────────────────────────
    def _textpage(self):
        if self._text is None:
            self._text = self._page.get_textpage()
        return self._text

    def _read_chars(self) -> list[dict]:
        """Every character PDFium reads off the page, in content order, with its box in the page frame."""
        if self._chars is not None:
            return self._chars
        tp = self._textpage()
        n = raw.FPDFText_CountChars(tp)
        out = []
        l, r_, b, t = (ctypes.c_double() for _ in range(4))
        box = raw.FS_RECTF()
        mtx = raw.FS_MATRIX()
        buf = ctypes.create_string_buffer(256)
        flags = ctypes.c_int()
        fonts: dict[bytes, str] = {}
        for i in range(n):
            if raw.FPDFText_IsGenerated(tp, i) == 1:
                continue  # spaces and line breaks PDFium inferred; words and lines are worked out from geometry below
            u = raw.FPDFText_GetUnicode(tp, i)
            if raw.FPDFText_IsHyphen(tp, i) == 1:
                u = 0x2D  # a hyphen at a line end is reported as a soft hyphen (0x02); it is printed, so keep it
            ch = chr(u) if 0x20 <= u < 0x110000 else ""
            if not ch:
                continue
            raw.FPDFText_GetLooseCharBox(tp, i, box)
            bb = self._box(box.left, box.bottom, box.right, box.top)
            raw.FPDFText_GetMatrix(tp, i, mtx)
            d = self._dir(mtx.a, mtx.b)
            ln = raw.FPDFText_GetFontInfo(tp, i, buf, 256, flags)
            key = buf.raw[:max(0, ln - 1)]
            font = fonts.get(key)
            if font is None:
                name = re.sub(r"^[A-Z]{6}\+", "", key.decode("utf-8", "replace"))
                fh = raw.FPDFTextObj_GetFont(raw.FPDFText_GetTextObject(tp, i))
                std = _STD14_EXTENT.get(name) if (fh and not raw.FPDFFont_GetIsEmbedded(fh)) else None
                font = fonts[key] = (name, std)
            font, std = font
            ox, oy = ctypes.c_double(), ctypes.c_double()
            raw.FPDFText_GetCharOrigin(tp, i, ox, oy)
            origin = self._to_page(ox.value, oy.value)
            # the size as printed: the font size scaled by the text and graphics matrices (a page placed at 98.5 % prints its
            # 10 pt text at 9.85 pt)
            size = raw.FPDFText_GetFontSize(tp, i) * math.sqrt(abs(mtx.a * mtx.d - mtx.b * mtx.c))
            if std is not None:
                bb = _std_box(bb, origin, d, size, std)
            out.append(dict(c=ch, bbox=bb, dir=d, font=font, size=float(size), origin=origin))
        self._chars = out
        return out

    def _build_lines(self) -> list[dict]:
        """Lines -> words and spans, from geometry alone. A line is a run of characters, in content order, in one
        writing direction along one baseline; within it characters are put in visual order along that direction
        (so right-to-left scripts read the same way every time), and a word ends at a space or a gap."""
        if self._lines is not None:
            return self._lines
        lines: list[list[dict]] = []
        cur: list[dict] = []
        span = None  # (min, max) position along the current line's baseline
        for c in self._read_chars():
            if cur:
                at = _along_across(cur[0], c)
                h = max(cur[0]["size"], c["size"], 1.0)
                same_dir = abs(cur[0]["dir"][0] - c["dir"][0]) <= 0.02 and abs(cur[0]["dir"][1] - c["dir"][1]) <= 0.02
                if not (same_dir and abs(at[1]) <= 0.35 * h and span[0] - 3 * h <= at[0] <= span[1] + 3 * h):
                    lines.append(cur)
                    cur = []
            if not cur:
                span = (0.0, 0.0)
            else:
                span = (min(span[0], at[0]), max(span[1], at[0]))
            cur.append(c)
        if cur:
            lines.append(cur)
        out = []
        for chars in lines:
            pos = [_along_across(chars[0], c)[0] for c in chars]
            steps = [b - a for a, b in zip(pos, pos[1:])]
            if sum(s < 0 for s in steps) > sum(s > 0 for s in steps):
                # written right to left (Arabic, Hebrew): put it in visual order, the same way on every page. A
                # left-to-right line keeps its content order, so a mark drawn over a word stays a word of its own
                chars = [c for _, c in sorted(zip(pos, chars), key=lambda t: t[0])]
            real = [c for c in chars if not c["c"].isspace()]
            if not real:
                continue
            words, wcur = [], []
            for c in chars:
                if c["c"].isspace():
                    if wcur:
                        words.append(wcur)
                    wcur = []
                    continue
                if wcur and _gap_breaks(wcur[-1], c):
                    words.append(wcur)
                    wcur = []
                wcur.append(c)
            if wcur:
                words.append(wcur)
            spans, scur = [], []
            for c in real:
                if scur and (c["font"] != scur[-1]["font"] or abs(c["size"] - scur[-1]["size"]) > 0.01):
                    spans.append(scur)
                    scur = []
                scur.append(c)
            if scur:
                spans.append(scur)
            dx, dy = real[0]["dir"]
            out.append(dict(
                bbox=_union_boxes([c["bbox"] for c in real]), dir=(dx, dy),
                words=[dict(text="".join(c["c"] for c in w), bbox=_union_boxes([c["bbox"] for c in w])) for w in words],
                spans=[dict(text="".join(c["c"] for c in s), bbox=_union_boxes([c["bbox"] for c in s]), size=round(s[0]["size"], 3),
                            font=s[0]["font"], chars=s) for s in spans]))
        self._lines = out
        return out

    def words(self, clip=None) -> list[tuple]:
        """(x0, y0, x1, y1, text, block, line, word_no) per word. block/line/word_no identify neighbours: the word
        after (b, l, n) on the same line is (b, l, n + 1)."""
        out = []
        for li, ln in enumerate(self._build_lines()):
            n = 0
            for w in ln["words"]:
                if clip is not None and not _center_in(w["bbox"], clip):
                    continue
                out.append((*w["bbox"], w["text"], 0, li, n))
                n += 1
        return out

    def text_lines(self, clip=None) -> list[dict]:
        """Lines with their direction and their spans (runs of one font and size): [{"bbox", "dir", "spans": [{"bbox",
        "size", "font", "text"}]}]. With clip, only characters whose centre lies inside it."""
        out = []
        for ln in self._build_lines():
            spans = []
            for sp in ln["spans"]:
                cs = sp["chars"] if clip is None else [c for c in sp["chars"] if _center_in(c["bbox"], clip)]
                if not cs:
                    continue
                spans.append(dict(text="".join(c["c"] for c in cs), bbox=_union_boxes([c["bbox"] for c in cs]), size=sp["size"], font=sp["font"]))
            if spans:
                out.append(dict(bbox=_union_boxes([s["bbox"] for s in spans]), dir=ln["dir"], spans=spans))
        return out

    def text(self) -> str:
        return "\n".join(" ".join(w["text"] for w in ln["words"]) for ln in self._build_lines())

    def has_text(self) -> bool:
        return any(not c["c"].isspace() for c in self._read_chars())


def _wstr(fn, *args) -> str | None:
    """A UTF-16 string out of a PDFium call of the form fn(*args, buffer, buflen, &outlen)."""
    buf = (ctypes.c_ushort * 256)()
    n = ctypes.c_ulong()
    if not fn(*args, buf, ctypes.sizeof(buf), ctypes.byref(n)):
        return None
    return bytes(buf)[:min(n.value, ctypes.sizeof(buf))].decode("utf-16-le", "replace").rstrip("\x00")


def _pdf_string(s: str) -> str:
    """A PDF text string PDFium handed over byte by byte: UTF-16BE (with its byte-order mark) is decoded properly."""
    if s.startswith("\xfe\xff") or (len(s) > 1 and "\x00" in s):
        b = bytes(ord(c) & 0xFF for c in s)
        return b.decode("utf-16-be", "replace").lstrip("\ufeff").rstrip("\x00")
    return s


def _layer_of(handle) -> str:
    """Name of the layer (optional content group) an object is tagged with, from its /OC marked content."""
    for k in range(raw.FPDFPageObj_CountMarks(handle)):
        m = raw.FPDFPageObj_GetMark(handle, k)
        if _wstr(raw.FPDFPageObjMark_GetName, m) == "OC":
            name = _wstr(raw.FPDFPageObjMark_GetParamStringValue, m, b"Name")
            if name:
                return _pdf_string(name)
    return ""


# A standard-14 font that a file names but doesn't embed has no metrics of its own: its text box height would be
# whatever substitute font the reader happens to use. These are the ascent and descent (in em) of the URW base-35
# fonts, the free substitutes most PDF tools use, so a word box is the same size whichever engine reads the file.
_STD14_EXTENT = {
    "Helvetica": (1.075, 0.299), "Helvetica-Bold": (1.07, 0.307), "Helvetica-Oblique": (1.07, 0.284),
    "Helvetica-BoldOblique": (1.07, 0.307), "Times-Roman": (1.053, 0.281), "Times-Bold": (1.044, 0.341),
    "Times-Italic": (0.951, 0.27), "Times-BoldItalic": (1.044, 0.341), "Courier": (0.932, 0.317),
    "Courier-Bold": (1.007, 0.393), "Courier-Oblique": (0.932, 0.317), "Courier-BoldOblique": (1.007, 0.393),
    "Symbol": (1.01, 0.293),
}


def _std_box(bb, origin, d, size, extent) -> list:
    """A character's box with its height across the line set by the font's ascent / descent (in em), its extent along
    the line kept as read."""
    dx, dy = d
    up = (dy, -dx)  # towards the ascender, in the y-down page frame
    corners = [(bb[0], bb[1]), (bb[2], bb[1]), (bb[2], bb[3]), (bb[0], bb[3])]
    along = [(x - origin[0]) * dx + (y - origin[1]) * dy for x, y in corners]
    a0, a1 = min(along), max(along)
    asc, dsc = extent[0] * size, -extent[1] * size
    pts = [(origin[0] + a * dx + u * up[0], origin[1] + a * dy + u * up[1]) for a in (a0, a1) for u in (dsc, asc)]
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    return [min(xs), min(ys), max(xs), max(ys)]


_SS = 2  # supersampling factor for renders


def _downsample(a: np.ndarray, w: int, h: int, ss: int = _SS) -> np.ndarray:
    """Average a render made at ss times the resolution down to w x h (cropping or padding with paper white the odd
    last pixel)."""
    import cv2
    H, W = h * ss, w * ss
    if a.shape[0] != H or a.shape[1] != W:
        pad = np.full((H, W) + a.shape[2:], 255, np.uint8)
        hh, ww = min(H, a.shape[0]), min(W, a.shape[1])
        pad[:hh, :ww] = a[:hh, :ww]
        a = pad
    return a if ss == 1 else cv2.resize(a, (w, h), interpolation=cv2.INTER_AREA)


def _union_boxes(bs):
    return [min(b[0] for b in bs), min(b[1] for b in bs), max(b[2] for b in bs), max(b[3] for b in bs)]


def _center_in(b, clip) -> bool:
    x0, y0, x1, y1 = clip
    cx, cy = (b[0] + b[2]) / 2, (b[1] + b[3]) / 2
    return x0 <= cx <= x1 and y0 <= cy <= y1


def _along_across(a: dict, b: dict) -> tuple[float, float]:
    """Where b's origin sits relative to a's: along a's writing direction, and across it (off the baseline)."""
    dx, dy = a["dir"]
    ox, oy = b["origin"][0] - a["origin"][0], b["origin"][1] - a["origin"][1]
    return dx * ox + dy * oy, -dy * ox + dx * oy


def _gap_breaks(a: dict, b: dict) -> bool:
    """A gap between two neighbouring characters (in visual order) wide enough to be a word space even though no
    space character is there."""
    dx, dy = a["dir"]
    if abs(dx) >= abs(dy):
        gap = max(b["bbox"][0] - a["bbox"][2], a["bbox"][0] - b["bbox"][2])
    else:
        gap = max(b["bbox"][1] - a["bbox"][3], a["bbox"][1] - b["bbox"][3])
    return gap > 0.25 * max(a["size"], b["size"], 1.0)
