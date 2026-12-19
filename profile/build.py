#!/usr/bin/env python3
"""Render the profile README cards (light + dark SVG) and README.md.

Text is converted to outlines with HarfBuzz shaping, so the cards look the
same everywhere and need no web fonts. Every text call is checked against its
box: if copy in content.json gets too long, the build fails instead of
shipping overlapping text.

Usage:
  python profile/build.py            # use cached stats in profile/stats.json
  python profile/build.py --fetch    # refresh stats from the GitHub API first
"""
import datetime as dt
import io
import json
import os
import sys
import urllib.request
from pathlib import Path

import uharfbuzz as hb
from fontTools.pens.svgPathPen import SVGPathPen
from fontTools.pens.transformPen import TransformPen
from fontTools.ttLib import TTFont

ROOT = Path(__file__).resolve().parent
REPO = ROOT.parent
DIST = ROOT / "dist"
RAW = "./profile/dist"  # path used in README.md

W, M = 840, 40          # card width, outer margin
CX = 234                # content column x (left column holds the section index)
CR = W - M              # content right edge
CW = CR - CX            # content width

THEMES = {
    "light": dict(card="#F5F0E1", fg="#111111", muted="#75705F", blue="#1F4BFF",
                  inv_bg="#111111", inv_fg="#F5F0E1", inv_accent="#FFD21E"),
    "dark": dict(card="#16161A", fg="#F5F0E1", muted="#A8A291", blue="#7B93FF",
                 inv_bg="#F5F0E1", inv_fg="#111111", inv_accent="#725C00"),
}
YELLOW, INK, PAPER = "#FFD21E", "#111111", "#F5F0E1"


# ---------------------------------------------------------------- fonts ----
def _num(v):
    s = f"{v:.1f}"
    return s[:-2] if s.endswith(".0") else s


class Font:
    def __init__(self, path):
        tt = TTFont(path)
        tt.flavor = None
        buf = io.BytesIO()
        tt.save(buf)
        self.tt = TTFont(io.BytesIO(buf.getvalue()))
        self.hb = hb.Font(hb.Face(buf.getvalue()))
        self.upem = self.tt["head"].unitsPerEm
        self.glyphs = self.tt.getGlyphSet()
        self.order = self.tt.getGlyphOrder()

    def layout(self, text, size, track=0.0):
        b = hb.Buffer()
        b.add_str(text)
        b.guess_segment_properties()
        hb.shape(self.hb, b, {"kern": True, "liga": True})
        k, x, out = size / self.upem, 0.0, []
        for info, pos in zip(b.glyph_infos, b.glyph_positions):
            out.append((self.order[info.codepoint], x + pos.x_offset * k, pos.y_offset * k))
            x += pos.x_advance * k + track * size
        return out, (x - track * size) if out else 0.0

    def width(self, text, size, track=0.0):
        return self.layout(text, size, track)[1]

    def path(self, text, x, y, size, track=0.0):
        glyphs, _ = self.layout(text, size, track)
        k = size / self.upem
        pen = SVGPathPen(self.glyphs, ntos=_num)
        for name, gx, gy in glyphs:
            self.glyphs[name].draw(TransformPen(pen, (k, 0, 0, -k, x + gx, y - gy)))
        return pen.getCommands()


FONT_DIR = ROOT / "fonts"
F = {
    "sans500": Font(FONT_DIR / "plus-jakarta-sans-latin-500-normal.woff2"),
    "sans700": Font(FONT_DIR / "plus-jakarta-sans-latin-700-normal.woff2"),
    "sans800": Font(FONT_DIR / "plus-jakarta-sans-latin-800-normal.woff2"),
    "mono500": Font(FONT_DIR / "jetbrains-mono-latin-500-normal.woff2"),
    "mono700": Font(FONT_DIR / "jetbrains-mono-latin-700-normal.woff2"),
}
MONO_TRACK = 0.06

# Type styles: (font, size, tracking em, line height)
T = {
    "kicker": ("mono500", 16, MONO_TRACK, 24),
    "label": ("mono500", 16, MONO_TRACK, 22),
    "tag": ("mono700", 16, MONO_TRACK, 22),
    "year": ("mono700", 18, MONO_TRACK, 24),
    "numeral": ("sans800", 64, -0.03, 64),
    "body": ("sans500", 20, 0.0, 28),
    "desc": ("sans500", 18, 0.0, 26),
    "small": ("sans500", 16, 0.0, 22),
    "h2": ("sans800", 28, -0.02, 34),
    "h3": ("sans800", 22, -0.02, 27),
    "name": ("sans800", 24, -0.02, 30),
    "venture": ("sans800", 28, -0.02, 34),
    "stat": ("sans800", 52, -0.02, 52),
    "display": ("sans800", 150, -0.04, 150),
    "headline": ("sans700", 34, -0.01, 40),
    "quote": ("sans700", 30, -0.01, 38),
    "statement": ("sans800", 56, -0.03, 58),
    "closing": ("sans800", 64, -0.03, 64),
}


def fit(style, text, maxw, min_size=28):
    """Largest size of `style` (down to min_size) at which `text` fits in maxw."""
    font, size, track, lh = T[style]
    while size > min_size and F[font].width(text, size, track) > maxw:
        size -= 1
    return (font, size, track, lh)


def wrap(style, text, maxw):
    font, size, track, _ = T[style] if isinstance(style, str) else style
    words, lines, cur = text.split(), [], ""
    for w in words:
        cand = f"{cur} {w}".strip()
        if F[font].width(cand, size, track) <= maxw or not cur:
            cur = cand
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


class FitError(Exception):
    pass


# --------------------------------------------------------------- canvas ----
class Card:
    def __init__(self, name, theme, bg=None, h=None):
        self.name, self.t = name, THEMES[theme]
        self.bg = bg or self.t["card"]
        self.els, self.h, self.alt = [], h, ""

    def rect(self, x, y, w, h, fill=None, stroke=None, sw=2):
        attrs = f'fill="{fill or "none"}"'
        if stroke:
            attrs += f' stroke="{stroke}" stroke-width="{sw}"'
        self.els.append(f'<rect x="{_num(x)}" y="{_num(y)}" width="{_num(w)}" height="{_num(h)}" {attrs}/>')

    def line(self, x1, y1, x2, y2, color, sw=2):
        self.els.append(f'<path d="M{_num(x1)} {_num(y1)}H{_num(x2)}" stroke="{color}" stroke-width="{sw}"/>'
                        if y1 == y2 else
                        f'<path d="M{_num(x1)} {_num(y1)}V{_num(y2)}" stroke="{color}" stroke-width="{sw}"/>')

    def text(self, style, s, x, y, color, anchor="start", lo=None, hi=None):
        font, size, track, _ = T[style] if isinstance(style, str) else style
        w = F[font].width(s, size, track)
        if anchor == "end":
            x -= w
        elif anchor == "middle":
            x -= w / 2
        lo = 0 + M / 2 if lo is None else lo
        hi = W - M / 2 if hi is None else hi
        if x < lo - 0.5 or x + w > hi + 0.5:
            raise FitError(f"[{self.name}] '{s}' spans {x:.0f}..{x + w:.0f}, box {lo:.0f}..{hi:.0f}")
        self.els.append(f'<path fill="{color}" d="{F[font].path(s, x, y, size, track)}"/>')
        return w

    def para(self, style, s, x, y, maxw, color):
        """Wrapped paragraph; y is the first baseline. Returns y after last line."""
        lh = T[style][3]
        for i, ln in enumerate(wrap(style, s, maxw)):
            self.text(style, ln, x, y + i * lh, color, hi=x + maxw)
        return y + (len(wrap(style, s, maxw)) - 1) * lh

    def arrow(self, x, cy, color, size=14):
        h = size / 2
        self.els.append(
            f'<path d="M{_num(x)} {_num(cy)}H{_num(x + size)}M{_num(x + size - h)} {_num(cy - h)}'
            f'L{_num(x + size)} {_num(cy)}L{_num(x + size - h)} {_num(cy + h)}" fill="none" '
            f'stroke="{color}" stroke-width="2.2" stroke-linecap="square"/>')

    def square(self, x, y, color, hollow=False, s=10):
        if hollow:
            self.rect(x + 1, y + 1, s - 2, s - 2, stroke=color, sw=2)
        else:
            self.rect(x, y, s, s, fill=color)

    def crop(self, color, top=True, bottom=True):
        L, o = 10, 12
        d = []
        if top:
            d += [f"M{o} {o + L}V{o}H{o + L}", f"M{W - o - L} {o}H{W - o}V{o + L}"]
        if bottom:
            hb_ = self.h
            d += [f"M{o} {hb_ - o - L}V{hb_ - o}H{o + L}", f"M{W - o - L} {hb_ - o}H{W - o}V{hb_ - o - L}"]
        self.els.append(f'<path d="{"".join(d)}" fill="none" stroke="{color}" stroke-width="1.5"/>')

    def index(self, num, label, color_num=None, color_label=None, top=56):
        """Big section numeral + mono label in the left column."""
        self.text("numeral", num, M, top + 46, color_num or self.t["blue"], hi=CX - 16)
        for i, ln in enumerate(label):
            self.text("label", ln, M, top + 76 + i * 22, color_label or self.t["fg"], hi=CX - 16)
        self.index_bottom = top + 76 + (len(label) - 1) * 22 + 8

    def svg(self):
        width = W
        if getattr(self, "index_bottom", 0) > self.h:
            raise FitError(f"[{self.name}] section label needs {self.index_bottom:.0f}px, card is {self.h:.0f}px")
        body = "".join(self.els)
        return (f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{_num(self.h)}" '
                f'viewBox="0 0 {width} {_num(self.h)}" role="img" aria-label="{esc(self.alt)}">'
                f'<title>{esc(self.alt)}</title><rect width="100%" height="100%" fill="{self.bg}"/>'
                f'{body}</svg>')


def esc(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def cap(style):
    """Distance from a text block's top edge to its first baseline."""
    return T[style][1] * 0.74


# ---------------------------------------------------------------- cards ----
def hero(c, theme):
    d = c["hero"]
    k = Card("hero", theme, bg=YELLOW)
    k.alt = f'{d["name"]}: {d["headline"]} {d["body"]}'
    y = 40 + cap("kicker")
    k.text("kicker", d["kicker"], M, y, INK)
    y += 28 + 150 * 0.72
    k.text("display", d["name"], M - 6, y, INK)
    y = k.para("headline", d["headline"], M, y + 44 + cap("headline"), 660, INK)
    y = k.para("body", d["body"], M, y + 28 + cap("body"), 620, INK)
    strip = y + 40
    k.h = strip + 56
    k.rect(0, strip, W, 56, fill=INK)
    k.text("kicker", d["strip"], M, strip + 34, PAPER)
    k.rect(0, 0, W, 4, fill=INK)
    k.crop(INK, bottom=False)
    return [k]


def thesis(c, theme):
    d, t = c["thesis"], THEMES[theme]
    k = Card("thesis", theme)
    k.alt = f'Thesis: {d["quote"]}'
    k.index("01", d["label"])
    y = k.para("quote", d["quote"], CX, 56 + cap("quote") + 4, CW, t["fg"])
    y = k.para("label", d["why_now"], CX, y + 36, CW, t["muted"])
    k.h = y + 48
    k.rect(0, 0, W, 4, fill=t["fg"])
    k.crop(t["fg"])
    return [k]


def ventures(c, theme):
    d, t = c["ventures"], THEMES[theme]
    cards, n = [], len(d["items"])
    sx, nx = CX + 16, CX + 168          # status x, name x
    nmax = CR - 16 - nx
    for i, v in enumerate(d["items"]):
        first, last = i == 0, i == n - 1
        k = Card(f"ventures-{i + 1}", theme)
        k.alt = f'{v["name"]} ({v["status"].lower()}): {v["desc"]}'
        top = 56 if first else 0
        on_y = v.get("highlight")
        fg = INK if on_y else t["fg"]
        muted = "#4A3D00" if on_y else t["muted"]
        accent = INK if on_y else t["blue"]
        y = top + 24 + cap("venture")
        name_y = y
        desc_lines = wrap("desc", v["desc"], nmax)
        y_desc = name_y + 32
        y_end = y_desc + (len(desc_lines) - 1) * T["desc"][3]
        if v["domain"]:
            y_end += 32
        row_h = (y_end - top) + 24
        k.h = top + row_h + (40 if last else 0)
        if on_y:
            k.rect(CX, top, CW, row_h, fill=YELLOW)
        status_color = t["muted"] if v["status"] == "COMING SOON" else accent
        k.square(sx, name_y - 15, status_color, hollow=v["status"] == "COMING SOON")
        k.text("label", v["status"], sx + 18, name_y - 6, status_color if v["status"] == "COMING SOON" else fg,
               hi=nx - 12)
        k.text("venture", v["name"], nx, name_y, fg, hi=CR - 16)
        for j, ln in enumerate(desc_lines):
            k.text("desc", ln, nx, y_desc + j * T["desc"][3], muted, hi=CR - 16)
        if v["domain"]:
            w = k.text("tag", v["domain"], nx, y_end, accent, hi=CR - 40)
            k.arrow(nx + w + 10, y_end - 6, accent)
        k.rect(CX, top + row_h - 2, CW, 2, fill=t["fg"])
        if first:
            k.index("02", d["label"])
            k.rect(0, 0, W, 4, fill=t["fg"])
            k.crop(t["fg"], bottom=False)
        if last:
            k.crop(t["fg"], top=False)
        cards.append(k)
    return cards


def principle(c, theme):
    d, t = c["principle"], THEMES[theme]
    k = Card("principle", theme, bg=t["inv_bg"])
    k.alt = f'{d["headline"]} {d["body"]}'
    k.index("03", d["label"], color_num=t["inv_accent"], color_label=t["inv_fg"])
    y = 56 + cap("kicker")
    k.text("kicker", d["kicker"], CX, y, t["inv_accent"])
    y = k.para("statement", d["headline"], CX, y + 24 + cap("statement"), CW, t["inv_fg"])
    y = k.para("body", d["body"], CX, y + 28 + cap("body"), CW, t["inv_fg"])
    k.h = y + 52
    k.crop(t["inv_fg"])
    return [k]


def inhouse(c, theme):
    d, t = c["inhouse"], THEMES[theme]
    k = Card("inhouse", theme)
    k.alt = d["heading"] + " " + " ".join(f'{i["title"]}: {i["proof"]}' for i in d["items"])
    k.index("04", d["label"])
    y = 56 + cap("h2")
    k.text("h2", d["heading"], CX, y, t["fg"])
    gy, cw, pad = y + 28, CW / 2, 18
    inner = cw - 2 * pad
    rows = [d["items"][i:i + 2] for i in range(0, len(d["items"]), 2)]
    for row in rows:
        hs = []
        for it in row:
            h = pad + cap("tag") + 12 + len(wrap("h3", it["title"], inner)) * T["h3"][3] \
                + 4 + len(wrap("small", it["proof"], inner)) * T["small"][3] + pad
            hs.append(h)
        rh = max(hs)
        for j, it in enumerate(row):
            x = CX + j * cw
            k.rect(x, gy, cw, rh, stroke=t["fg"])
            yy = gy + pad + cap("tag")
            k.text("tag", it["tag"], x + pad, yy, t["blue"], hi=x + cw - pad)
            yy = k.para("h3", it["title"], x + pad, yy + 12 + cap("h3"), inner, t["fg"])
            k.para("small", it["proof"], x + pad, yy + 8 + cap("small"), inner, t["muted"])
        gy += rh
    k.h = gy + 48
    k.rect(0, 0, W, 4, fill=t["fg"])
    k.crop(t["fg"])
    return [k]


def track(c, theme, stats):
    d, t = c["track"], THEMES[theme]
    k = Card("track", theme)
    year = stats["year"]
    k.alt = (f'Track record. {stats["repos"]} public repositories, primary language Go, '
             f'{stats["contributions"]:,} contributions in {year}.')
    k.index("05", d["label"])
    n = len(d["timeline"])
    colw = CW / n
    bottoms = []
    for i, ev in enumerate(d["timeline"]):
        x = CX + i * colw
        y = 56 + cap("year")
        k.square(x, y - 13, t["blue"])
        k.text("year", ev["year"], x + 16, y, t["fg"], hi=x + colw - 8)
        y = k.para("label", ev["label"], x, y + 30, colw - 12, t["fg"])
        y = k.para("small", ev["desc"], x, y + 26, colw - 12, t["muted"])
        bottoms.append(y)
    y = max(bottoms) + 24
    k.rect(CX, y, CW, 2, fill=t["fg"])
    sy, sh, sw = y + 26, 150, CW / 3
    cells = [
        (f'{stats["repos"]:,}', ["PUBLIC", "REPOSITORIES"], False),
        (d["primary_language"], ["PRIMARY", "LANGUAGE"], False),
        (f'{stats["contributions"]:,}', ["CONTRIBUTIONS", str(year)], True),
    ]
    for i, (num, label, live) in enumerate(cells):
        x = CX + i * sw
        k.rect(x, sy, sw, sh, stroke=t["fg"])
        if live:
            k.square(x + 20, sy + 20, t["blue"], s=9)
            k.text("tag", "LIVE", x + 36, sy + 30, t["blue"], hi=x + sw - 20)
        k.text(fit("stat", num, sw - 40), num, x + 20, sy + 30 + 52 * 0.74 + 14, t["fg"], hi=x + sw - 20)
        for j, ln in enumerate(label):
            k.text("label", ln, x + 20, sy + sh - 44 + j * 22, t["muted"], hi=x + sw - 20)
    k.h = sy + sh + 48
    k.rect(0, 0, W, 4, fill=t["fg"])
    k.crop(t["fg"])
    return [k]


def oss(c, theme):
    d, t = c["oss"], THEMES[theme]
    cards, n = [], len(d["items"])
    for i, it in enumerate(d["items"]):
        first, last = i == 0, i == n - 1
        k = Card(f"oss-{i + 1}", theme)
        k.alt = f'{it["name"]}: {it["desc"]}'
        top = 56 if first else 0
        y = top + 22 + cap("name")
        k.text("tag", f"{i + 1:02d}", CX, y - 2, t["blue"])
        k.text("name", it["name"], CX + 38, y, t["fg"], hi=CR - 120)
        k.arrow(CR - 16, y - 8, t["blue"])
        k.text("tag", f'[{it["tag"]}]', CR - 28, y - 2, t["fg"], anchor="end", hi=CR - 26)
        k.text("desc", it["desc"], CX + 38, y + 30, t["muted"], hi=CR)
        row_h = (y + 30 - top) + 22
        k.rect(CX, top + row_h - 2, CW, 2, fill=t["fg"])
        k.h = top + row_h + (40 if last else 0)
        if first:
            k.index("06", d["label"])
            k.rect(0, 0, W, 4, fill=t["fg"])
            k.crop(t["fg"], bottom=False)
        if last:
            k.crop(t["fg"], top=False)
        cards.append(k)
    return cards


def footer(c, theme):
    d = c["footer"]
    k = Card("footer", theme, bg=YELLOW)
    k.alt = f'{d["headline"]} {d["button"]}'
    y = 48 + cap("closing")
    k.text("closing", d["headline"], M, y, INK)
    by, bh = y + 36, 56
    tw = F["mono700"].width(d["button"], 16, MONO_TRACK)
    bw = 28 + tw + 12 + 14 + 28
    k.rect(M, by, bw, bh, fill=INK)
    k.text("tag", d["button"], M + 28, by + 34, YELLOW)
    k.arrow(M + 28 + tw + 12, by + 28, YELLOW)
    strip = by + bh + 40
    k.h = strip + 72
    k.rect(0, strip, W, 72, fill=INK)
    k.text("kicker", d["strip"], M, strip + 42, PAPER)
    k.rect(0, 0, W, 4, fill=INK)
    k.crop(INK, bottom=False)
    return [k]


# ---------------------------------------------------------------- stats ----
def fetch_stats(user):
    token = os.environ.get("GH_STATS_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        raise SystemExit("--fetch needs GITHUB_TOKEN or GH_STATS_TOKEN")
    year = dt.datetime.now(dt.timezone.utc).year
    q = """query($login:String!,$from:DateTime!,$to:DateTime!){user(login:$login){
      repositories(ownerAffiliations:OWNER, privacy:PUBLIC){totalCount}
      contributionsCollection(from:$from,to:$to){contributionCalendar{totalContributions}}}}"""
    body = json.dumps({"query": q, "variables": {
        "login": user, "from": f"{year}-01-01T00:00:00Z", "to": f"{year}-12-31T23:59:59Z"}}).encode()
    req = urllib.request.Request("https://api.github.com/graphql", body,
                                 {"Authorization": f"bearer {token}", "Content-Type": "application/json"})
    data = json.load(urllib.request.urlopen(req, timeout=30))
    if "errors" in data:
        raise SystemExit(f"GitHub API error: {data['errors']}")
    u = data["data"]["user"]
    return {"year": year, "repos": u["repositories"]["totalCount"],
            "contributions": u["contributionsCollection"]["contributionCalendar"]["totalContributions"]}


# --------------------------------------------------------------- readme ----
def picture(name, alt):
    return (f'<picture><source media="(prefers-color-scheme: dark)" srcset="{RAW}/dark/{name}.svg">'
            f'<img src="{RAW}/light/{name}.svg" width="100%" align="top" alt="{esc(alt)}"></picture>')


def linked(name, alt, link):
    pic = picture(name, alt)
    return f'<a href="{link}">{pic}</a>' if link else pic


def readme(c, cards):
    by = {k.name: k for k in cards}
    lines = ["<!-- Generated by profile/build.py from profile/content.json. Edit those, not this file. -->", ""]

    def block(names_links):
        lines.append("<p>" + "".join(linked(n, by[n].alt, l) for n, l in names_links) + "</p>")
        lines.append("")

    block([("hero", c["hero"]["link"])])
    block([("thesis", None)])
    block([(f"ventures-{i + 1}", v["link"]) for i, v in enumerate(c["ventures"]["items"])])
    block([("principle", c["principle"]["link"])])
    block([("inhouse", None)])
    block([("track", c["track"]["link"])])
    block([(f"oss-{i + 1}", f'https://github.com/{c["user"]}/{it["repo"]}')
           for i, it in enumerate(c["oss"]["items"])])
    block([("footer", c["footer"]["link"])])
    return "\n".join(lines)


# ----------------------------------------------------------------- main ----
def build(stats):
    c = json.loads((ROOT / "content.json").read_text())
    all_cards = {}
    for theme in THEMES:
        cards = (hero(c, theme) + thesis(c, theme) + ventures(c, theme) + principle(c, theme)
                 + inhouse(c, theme) + track(c, theme, stats) + oss(c, theme) + footer(c, theme))
        out = DIST / theme
        out.mkdir(parents=True, exist_ok=True)
        for old in out.glob("*.svg"):
            old.unlink()
        for k in cards:
            (out / f"{k.name}.svg").write_text(k.svg())
        all_cards[theme] = cards
    (REPO / "README.md").write_text(readme(c, all_cards["light"]))
    return all_cards


def main():
    stats_file = ROOT / "stats.json"
    if "--fetch" in sys.argv:
        stats = fetch_stats(json.loads((ROOT / "content.json").read_text())["user"])
        stats_file.write_text(json.dumps(stats, indent=2) + "\n")
    stats = json.loads(stats_file.read_text())
    try:
        cards = build(stats)
    except FitError as e:
        raise SystemExit(f"Layout error: {e}")
    n = sum(len(v) for v in cards.values())
    print(f"Built {n} SVG cards and README.md (stats: {stats})")


if __name__ == "__main__":
    main()
