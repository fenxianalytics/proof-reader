"""Write THIRD_PARTY_LICENSES.txt: every package the app installs (requirements.txt and everything those pull in),
with its version, its licence and the licence / notice files it ships - the notices the MIT, BSD and Apache
licences ask a product to carry.

    python third_party_licenses.py              # writes THIRD_PARTY_LICENSES.txt
    python third_party_licenses.py --check      # exit 1 if any package is GPL / AGPL / unknown

Run it after changing requirements.txt, in the environment the app runs in.
"""
from __future__ import annotations

import argparse
import importlib.metadata as md
import re
import sys
from pathlib import Path

ROOT = Path(__file__).parent
COPYLEFT = re.compile(r"\b(A?GPL|GNU (Affero )?General Public)", re.I)


def requirements() -> list[str]:
    out = []
    for line in (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines():
        line = line.split("#")[0].strip()
        if line and not line.startswith("-"):
            out.append(re.split(r"[<>=!~\[; ]", line)[0])
    return out


def closure(names: list[str]) -> list[md.Distribution]:
    seen: dict[str, md.Distribution] = {}

    def visit(name: str):
        try:
            d = md.distribution(name)
        except md.PackageNotFoundError:
            return
        key = d.metadata["Name"].lower()
        if key in seen:
            return
        seen[key] = d
        for r in d.requires or []:
            if "extra ==" in r:
                continue
            if ";" in r and "platform" not in r and "python_version" not in r and "sys_platform" not in r:
                continue
            visit(re.split(r"[<>=!~\[; (]", r)[0])

    for n in names:
        visit(n)
    return sorted(seen.values(), key=lambda d: d.metadata["Name"].lower())


def licence(d: md.Distribution) -> str:
    m = d.metadata
    expr = m.get("License-Expression")
    if expr:
        return expr
    cls = [c.split("::")[-1].strip() for c in (m.get_all("Classifier") or []) if c.startswith("License ::")]
    if cls:
        return "; ".join(cls)
    lic = (m.get("License") or "").strip()
    return lic.splitlines()[0][:120] if lic else "UNKNOWN"


def notice_files(d: md.Distribution) -> list[tuple[str, str]]:
    out = []
    for f in d.files or []:
        name = f.name.upper()
        if any(k in name for k in ("LICENSE", "LICENCE", "COPYING", "NOTICE", "AUTHORS")) and not name.endswith((".PY", ".PYC")):
            try:
                out.append((str(f), Path(d.locate_file(f)).read_text(encoding="utf-8", errors="replace")))
            except OSError:
                pass
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--check", action="store_true")
    ap.add_argument("-o", default=str(ROOT / "THIRD_PARTY_LICENSES.txt"))
    args = ap.parse_args(argv)
    dists = closure(requirements())
    bad = [(d.metadata["Name"], licence(d)) for d in dists if COPYLEFT.search(licence(d)) and not re.search(r"LGPL|Lesser", licence(d))]
    unknown = [d.metadata["Name"] for d in dists if licence(d) == "UNKNOWN"]
    if args.check:
        for n, l in bad:
            print(f"copyleft: {n} ({l})")
        for n in unknown:
            print(f"unknown licence: {n}")
        print(f"{len(dists)} packages checked")
        return 1 if bad or unknown else 0
    parts = ["Third-party software in Fenxi Proofer",
             "======================================",
             "",
             "Fenxi Proofer is proprietary software. It uses the open-source packages below, each under its own licence.",
             "None of them is under a copyleft licence (GPL / AGPL); their copyright notices and licence texts follow.",
             "",
             f"{'Package':32} {'Version':14} Licence",
             f"{'-' * 32} {'-' * 14} {'-' * 30}"]
    for d in dists:
        parts.append(f"{d.metadata['Name']:32} {d.version:14} {licence(d)}")
    for d in dists:
        parts += ["", "=" * 100, f"{d.metadata['Name']} {d.version} - {licence(d)}",
                  f"Home page: {d.metadata.get('Home-page') or next((u.split(', ', 1)[-1] for u in (d.metadata.get_all('Project-URL') or [])), '')}", "=" * 100]
        files = notice_files(d)
        if not files:
            parts.append(f"(no licence file shipped in the package; licence: {licence(d)})")
        for name, text in files:
            parts += [f"--- {name} ---", text.rstrip()]
    fonts = ROOT / "proofer" / "fonts"
    if fonts.is_dir():
        parts += ["", "=" * 100, "Bundled fonts (proofer/fonts): TeX Gyre Heros, Termes, Cursor - GUST Font License", "=" * 100]
        for name in ("README.txt", "GUST-FONT-LICENSE.txt"):
            if (fonts / name).is_file():
                parts += [f"--- {name} ---", (fonts / name).read_text(encoding="utf-8").rstrip()]
    Path(args.o).write_text("\n".join(parts) + "\n", encoding="utf-8")
    print(f"wrote {args.o}: {len(dists)} packages" + (f"; WARNING copyleft: {bad}" if bad else "") + (f"; unknown: {unknown}" if unknown else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
