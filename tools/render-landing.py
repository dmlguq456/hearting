#!/usr/bin/env python3
"""Render the public GitHub Pages surface.

- index[.ko].html: the landing page and quick start.
- how[.ko].html: the purpose, structure, request flow, mechanisms, and history.
- fleet.html: a page about Fleet, centred on the pictures under docs/fleet/.
- map.html: the capability catalog.

Sources: manifest.json (tracks, loops) and harness-manifest.json (capability
census, summaries, taxonomy), plus loops/drill/mechanisms.tsv. There is no
build dependency besides Python. The pages are self-contained (no CDN, no
network), share one design system, and are dark-first with a light override.
The Fleet pictures are synthetic demo captures (tools/fleet/tests/readme_captures.py).

Usage:
  python3 tools/render-landing.py          # write the six pages under docs/
  python3 tools/render-landing.py --check  # verify every generated page is current
"""
from __future__ import annotations

import csv
import html
import json
import sys
from collections import Counter, defaultdict
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
REPO_URL = "https://github.com/dmlguq456/hearting"
SITE_URL = "https://dmlguq456.github.io/hearting/"
SOURCE_URL = REPO_URL + "/blob/main"
INSTALL_CMD = (
    "curl -fsSL https://github.com/dmlguq456/hearting/"
    "releases/latest/download/install.sh | sh"
)

def translate(en, ko, *, lang):
    return ko if lang == "ko" else en


def load_data() -> dict:
    manifest = json.loads((ROOT / "manifest.json").read_text(encoding="utf-8"))
    harness = json.loads((ROOT / "harness-manifest.json").read_text(encoding="utf-8"))
    # A compiler-internal capability is not a product surface: the pages never count or list it.
    caps = {name: spec for name, spec in harness["capabilities"].items()
            if spec["invocation"]["class"] != "compiler-internal"}
    units = harness["units"]
    entries = sorted(
        name for name, spec in caps.items()
        if spec["invocation"]["class"] == "entry-router"
    )
    roles = sorted({spec["role"] for spec in units.values()})
    runtimes = set(harness["product"]["runtimes"])
    mechanisms = defaultdict(Counter)
    mechanism_titles = {}
    limited = 0
    with (ROOT / "loops/drill/mechanisms.tsv").open(encoding="utf-8") as source:
        for row in csv.DictReader((line for line in source if not line.startswith("#")), delimiter="\t"):
            group, title = row["group"].split(". ", 1)
            mechanism_titles.setdefault(group, title)
            mechanisms[group][row["who"]] += 1
            limited += set(row["harnesses"].split(",")) != runtimes
    return {
        "caps": caps,
        "units": units,
        "roles": roles,
        "entries": entries,
        "tracks": manifest["tracks"],
        "loops": manifest["loops"],
        "cap_total": len(caps),
        "entry_total": len(entries),
        "unit_total": len(units),
        "role_total": len(roles),
        "loop_total": len(manifest["loops"]),
        "runtime_total": len(runtimes),
        "mechanisms": dict(mechanisms),
        "mechanism_titles": mechanism_titles,
        "mechanism_total": sum(sum(counts.values()) for counts in mechanisms.values()),
        "limited_mechanisms": limited,
    }


# ---------------------------------------------------------------- design system

CSS = r"""
  :root {
    color-scheme: dark light;
    --font-ui: "Pretendard Variable", Pretendard, -apple-system, BlinkMacSystemFont,
               "SF Pro Text", "Segoe UI", "Apple SD Gothic Neo", "Noto Sans KR", system-ui, sans-serif;
    --font-mono: "JetBrains Mono", ui-monospace, "SF Mono", SFMono-Regular, Menlo, monospace;

    --bg: #1D1917;
    --bg-2: #241E1A;
    --panel: rgba(233,215,199,.030);
    --panel-2: rgba(233,215,199,.058);
    --solid: #29221E;
    --border: #56483E;
    --border-2: #786453;
    --text: #F1EAE3;
    --text-2: #C6B9AC;
    --text-3: #B7A695;

    /* P2: earth and paper. Brand roles stay separate from status colors. */
    --primary: #DEB393; --secondary: #C5BBA9;
    --button-text: #291C14; --stone: #E9D7C7; --chip: #DEB393;
    --accent: #C9AE8F;
    --accent-soft: rgba(201,174,143,.10);
    --ok: #34D399; --warn: #FBBF24; --danger: #FB7185; --info: #60A5FA;

    --term-bg: #0B0E17;
    --wire: rgba(201,174,143,.65);
    --shadow: 0 1px 2px rgba(0,0,0,.5), 0 12px 34px rgba(0,0,0,.42);
    --shot-shadow: 0 2px 4px rgba(0,0,0,.5), 0 24px 70px rgba(0,0,0,.55), 0 0 0 1px rgba(255,255,255,.04);
    --r-lg: 18px; --r-md: 12px; --r-sm: 8px;
  }
  @media (prefers-color-scheme: light) {
    :root {
      --bg: #FAF3EB;
      --bg-2: #F1E7DC;
      --panel: rgba(84,62,48,.028);
      --panel-2: rgba(84,62,48,.045);
      --solid: #FFFFFF;
      --border: rgba(84,62,48,.10);
      --border-2: rgba(84,62,48,.18);
      --text: #342A23;
      --text-2: #746052;
      --text-3: #746052;
      --primary: #855234; --secondary: #716252;
      --button-text: #FFFFFF; --stone: #543E30; --chip: #855234;
      --accent: #765339;
      --accent-soft: rgba(118,83,57,.06);
      --wire: rgba(118,83,57,.65);
      --shadow: 0 1px 2px rgba(84,62,48,.05), 0 10px 28px rgba(84,62,48,.07);
      --shot-shadow: 0 2px 4px rgba(84,62,48,.10), 0 22px 60px rgba(84,62,48,.22), 0 0 0 1px rgba(84,62,48,.10);
    }
  }

  * { box-sizing: border-box; margin: 0; }
  html { scroll-behavior: smooth; scroll-padding-top: 76px; }
  @media (prefers-reduced-motion: reduce) { html { scroll-behavior: auto; } }
  body {
    font-family: var(--font-ui); background: var(--bg); color: var(--text);
    line-height: 1.62; -webkit-font-smoothing: antialiased; text-rendering: optimizeLegibility;
    font-size: 16px;
  }
  a { color: inherit; text-decoration: none; }
  code, .mono { font-family: var(--font-mono); font-variant-ligatures: none; }
  img { max-width: 100%; height: auto; }
  ::selection { background: var(--primary); color: var(--button-text); }
  .wrap { max-width: 1180px; margin: 0 auto; padding: 0 28px; }
  .grad {
    color: var(--accent);
  }

  /* ── top bar ─────────────────────────────────────────── */
  .top {
    position: sticky; top: 0; z-index: 40; border-bottom: 1px solid var(--border);
    background: var(--bg);
  }
  .top .in { display: flex; align-items: center; gap: 18px; height: 60px; }
  .brand { display: flex; align-items: center; gap: 9px; font-weight: 600; letter-spacing: -.025em; font-size: 18px; }
  .brand svg { display: block; }
  .top nav { display: flex; align-items: center; gap: 2px; margin-left: auto; }
  .top nav a {
    padding: 7px 13px; border-radius: 999px; font-size: 14.5px; color: var(--text-2);
    transition: background .15s, color .15s; white-space: nowrap;
  }
  .top nav a:hover { background: var(--panel-2); color: var(--text); }
  .top nav a.on { color: var(--text); background: var(--panel); }
  .top nav a.cta {
    margin-left: 6px; color: var(--button-text); font-weight: 600;
    background: var(--primary);
  }
  .top nav a.cta:hover { filter: brightness(1.1); }
  .top .lang {
    display: flex; align-items: center; gap: 6px; margin-left: 6px; padding: 3px 9px;
    border: 1px solid var(--border-2); border-radius: 999px; font-size: 13px; color: var(--text-3);
    white-space: nowrap;
  }
  .top .lang [aria-current] { color: var(--text); font-weight: 650; }
  .top .lang a { padding: 3px 2px; text-decoration: underline; text-underline-offset: 3px; }

  /* ── hero ────────────────────────────────────────────── */
  .hero { position: relative; padding: 56px 0 0; text-align: center; }

  .eyebrow {
    display: inline-flex; align-items: center; gap: 8px; font-size: 13.5px; font-weight: 600; color: var(--text-2);
    border: 1px solid var(--border-2); background: var(--panel); border-radius: 999px; padding: 5px 14px;
  }
  .eyebrow i { width: 6px; height: 6px; border-radius: 50%; background: var(--primary); }
  .hero h1 {
    margin: 22px auto 0; max-width: 960px;
    font-size: clamp(34px, 5.6vw, 60px); line-height: 1.07; letter-spacing: -.04em; font-weight: 790;
    text-wrap: balance;
  }
  .hero .lede { text-wrap: pretty; max-width: 760px; margin: 20px auto 0; font-size: clamp(16.5px, 1.7vw, 19px); color: var(--text-2); }
  .hero .lede b { color: var(--text); font-weight: 620; }
  .install {
    max-width: 760px; margin: 28px auto 0; display: flex; align-items: stretch; overflow: hidden; text-align: left;
    border: 1px solid var(--border-2); border-radius: var(--r-md);
    background: var(--solid); box-shadow: var(--shadow);
  }
  .install .p { display: flex; align-items: center; padding-left: 14px; color: var(--secondary); font-family: var(--font-mono); font-size: 13.5px; }
  .install code {
    flex: 1; min-width: 0; font-size: 13.5px; padding: 14px 12px; color: var(--text);
    overflow-x: auto; white-space: nowrap; scrollbar-width: none;
  }
  .install code::-webkit-scrollbar { display: none; }
  .install button {
    border: 0; border-left: 1px solid var(--border); background: var(--panel);
    color: var(--text-2); font-family: var(--font-ui); font-size: 13.5px; font-weight: 600;
    padding: 0 18px; cursor: pointer; white-space: nowrap; transition: color .15s, background .15s;
  }
  .install button:hover { color: var(--text); background: var(--panel-2); }
  .fine { margin-top: 12px; font-size: 13.5px; color: var(--text-3); }
  .fine a { color: var(--text-2); text-decoration: underline; text-underline-offset: 3px; }
  .btns { display: flex; flex-wrap: wrap; gap: 10px; justify-content: center; margin-top: 22px; }
  .btn {
    display: inline-flex; align-items: center; gap: 8px; font-size: 15px; font-weight: 620;
    border: 1px solid var(--border-2); border-radius: 999px; padding: 10px 20px; background: var(--panel);
    transition: all .15s;
  }
  .btn:hover { background: var(--panel-2); border-color: var(--accent); }
  .btn.primary { color: var(--button-text); border-color: transparent; background: var(--primary); }
  .btn.primary:hover { filter: brightness(1.1); }

  /* screen pictures: real Fleet captures drawn from synthetic demo data */
  .shot {
    display: block; border-radius: 14px; overflow: hidden; background: var(--term-bg);
    box-shadow: var(--shot-shadow); line-height: 0;
  }
  .shot img { display: block; width: 100%; height: auto; }
  a.shot { transition: transform .2s ease, box-shadow .2s ease; }
  a.shot:hover { transform: translateY(-3px); }
  .hero-shot { margin-top: 44px; }
  .hero-shot .shot { max-width: 1180px; margin: 0 auto; }
  figcaption, .cap-note { font-size: 13.5px; color: var(--text-3); line-height: 1.5; }
  .hero-shot figcaption { margin-top: 14px; text-align: center; }
  .hero-shot figcaption a { color: var(--text-2); text-decoration: underline; text-underline-offset: 3px; }

  /* ── sections ────────────────────────────────────────── */
  .sec { padding: 92px 0 0; }
  .kick {
    font-size: 12.5px; font-weight: 700; letter-spacing: .12em; text-transform: uppercase; color: var(--accent);
    margin-bottom: 14px; display: flex; align-items: center; gap: 10px;
  }
  .kick::after { content: ""; width: 54px; height: 1px; background: var(--border-2); }
  .sec h2 { font-size: clamp(27px, 3.6vw, 40px); line-height: 1.12; letter-spacing: -.035em; font-weight: 770; max-width: 860px; text-wrap: balance; }
  .sec .lead { margin-top: 16px; max-width: 760px; font-size: 17.5px; color: var(--text-2); }
  .sec .lead b { color: var(--text); font-weight: 620; }
  .sec .lead code, .card code, .qs code, .note code, .split p code, .split .t code {
    font-size: .88em; background: var(--panel); border: 1px solid var(--border);
    border-radius: 6px; padding: 1px 6px; color: var(--text);
  }
  .sec > .wrap > .grid, .sec > .wrap > .pipe, .sec > .wrap > .split { margin-top: 38px; }

  .card {
    border: 1px solid var(--border); border-radius: var(--r-lg); padding: 24px 26px;
    background: var(--panel);
  }
  .kinds-wrap { overflow-x: auto; margin-top: 16px; }
  .kinds { border-collapse: collapse; width: 100%; font-size: 14.5px; color: var(--text-2); }
  .kinds th, .kinds td { border: 1px solid var(--border); padding: 10px 12px; text-align: left; vertical-align: top; }
  .kinds thead th { color: var(--text-3); font-weight: 600; }
  .kinds tbody th { font-family: var(--font-mono); font-size: 12.5px; letter-spacing: .04em; color: var(--accent); white-space: nowrap; }
  .card h3 { font-size: 18px; letter-spacing: -.02em; font-weight: 700; }
  .card p { margin-top: 9px; font-size: 15.5px; color: var(--text-2); }
  .card .num { font-family: var(--font-mono); font-size: 12.5px; font-weight: 700; color: var(--accent); margin-bottom: 12px; display: block; letter-spacing: .06em; }
  .card.hot { border: 1px solid var(--accent); background: var(--bg); position: relative; }
  .card.hot::before { content: ""; position: absolute; inset: 0; border-radius: inherit; background: var(--accent-soft); pointer-events: none; }
  .card.hot > * { position: relative; }
  .grid3 { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }

  /* how a request runs */
  .pipe { display: grid; grid-template-columns: repeat(5, 1fr); gap: 0; }
  .pipe .st { position: relative; padding: 4px 24px 4px 0; }
  .pipe .st:not(:last-child)::after {
    content: ""; position: absolute; right: 8px; top: 15px; width: 8px; height: 8px;
    border-top: 2px solid var(--text-3); border-right: 2px solid var(--text-3); transform: rotate(45deg);
  }
  .pipe .dot {
    width: 30px; height: 30px; border-radius: 50%; display: grid; place-items: center; margin-bottom: 14px;
    font-family: var(--font-mono); font-size: 13px; font-weight: 700; color: var(--button-text);
    background: var(--primary);
  }
  .pipe h3 { font-size: 16.5px; letter-spacing: -.015em; }
  .pipe p { margin-top: 6px; font-size: 14.5px; color: var(--text-2); }
  .example-label { margin-inline-start: .5em; font-size: 11px; font-weight: 600; color: var(--text-3); }
  .fleetband {
    margin-top: 26px; display: flex; align-items: center; gap: 14px; flex-wrap: wrap;
    border: 1px dashed var(--border-2); border-radius: var(--r-md); padding: 13px 18px; background: var(--panel);
    font-size: 15px; color: var(--text-2);
  }
  .fleetband b { color: var(--text); }
  .fleetband a { margin-left: auto; color: var(--accent); font-weight: 620; white-space: nowrap; }
  .split { display: grid; grid-template-columns: 1fr 1fr; gap: 22px; align-items: start; }
  .split h3 { font-size: 17px; letter-spacing: -.015em; margin-bottom: 10px; }
  .split p.t { font-size: 15.5px; color: var(--text-2); margin-top: 10px; }
  .split p.t b { color: var(--text); font-weight: 620; }
  .ladder2 { display: flex; flex-wrap: wrap; gap: 5px; margin-top: 12px; }
  .ladder2 span {
    font-family: var(--font-mono); font-size: 12.5px; padding: 5px 10px; border-radius: 6px;
    border: 1px solid var(--border-2); color: var(--text); background: var(--panel-2);
  }
  .ladder2 span.first { border-color: var(--ok); color: var(--ok); background: transparent; }
  .ladder2 span.top { color: var(--danger); border-color: rgba(251,113,133,.4); background: rgba(251,113,133,.08); }

  /* the intent card the user actually approves */
  .rcard {
    border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--solid);
    padding: 15px 17px; box-shadow: var(--shadow);
  }
  .rcard .rh {
    font-size: 12px; font-weight: 700; letter-spacing: .09em; text-transform: uppercase;
    color: var(--text-3); margin-bottom: 10px; display: flex; align-items: center; gap: 8px;
  }
  .rcard .rh::after { content: ""; flex: 1; height: 1px; background: var(--border); }
  .rrow { display: flex; gap: 12px; font-size: 14px; line-height: 1.62; padding: 3px 0; }
  .rrow .rk {
    font-family: var(--font-mono); font-size: 11.5px; letter-spacing: .07em; text-transform: uppercase;
    color: var(--text-3); width: 70px; flex: none; padding-top: 3px;
  }
  .rrow .rv { color: var(--text-2); min-width: 0; }
  .rrow .rv b { color: var(--text); font-weight: 620; }
  .rrow .rv code {
    font-size: 13px; background: var(--panel); border: 1px solid var(--border);
    border-radius: 5px; padding: 1px 6px; color: var(--accent);
  }
  .rops {
    display: flex; gap: 6px; align-items: center; flex-wrap: wrap; margin-top: 11px; padding-top: 10px;
    border-top: 1px dashed var(--border);
  }
  .rop {
    font-size: 12.5px; font-weight: 600; border: 1px solid var(--border); border-radius: 999px;
    padding: 4px 13px; color: var(--text-3);
  }
  .rop.on { color: var(--button-text); border-color: transparent; background: var(--primary); }
  .rops .rnote { font-size: 12.5px; color: var(--text-3); margin-left: auto; }

  /* Fleet showcase */
  .tiles { display: grid; grid-template-columns: repeat(3, 1fr); gap: 16px; }
  .card p a { color: var(--accent); white-space: nowrap; }
  .tile figcaption { margin-top: 12px; font-size: 14.5px; color: var(--text-2); }
  .card p a { color: var(--accent); white-space: nowrap; }
  .tile figcaption b { color: var(--text); display: block; font-size: 15.5px; margin-bottom: 2px; }
  .pill-row { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 26px; }
  .pill-row span {
    display: inline-flex; align-items: center; gap: 8px; font-size: 14px; color: var(--text-2);
    border: 1px solid var(--border); border-radius: 999px; padding: 6px 14px; background: var(--panel);
  }
  .pill-row code { font-size: .9em; }
  .pill-row span::before { content: "✓"; color: var(--ok); font-size: 12px; }
  .cmdrow { display: flex; flex-wrap: wrap; gap: 12px; align-items: center; margin-top: 28px; }
  .cmd {
    display: inline-flex; align-items: center; gap: 10px; font-family: var(--font-mono); font-size: 15px;
    border: 1px solid var(--border-2); border-radius: var(--r-md); padding: 10px 16px; background: var(--solid); box-shadow: var(--shadow);
  }
  .cmd i { font-style: normal; color: var(--secondary); }

  /* quick start */
  .qs { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 14px; counter-reset: q; }
  .qs .card { counter-increment: q; min-width: 0; }
  .qs .card:first-child { grid-column: 1 / -1; }
  .qs .card::before {
    content: counter(q); display: grid; place-items: center; width: 28px; height: 28px; border-radius: 50%;
    margin-bottom: 14px; background: var(--panel-2); border: 1px solid var(--border-2);
    font-size: 13px; font-weight: 700; color: var(--text);
  }
  .qs .card p { font-size: 14.5px; }
  .qs pre, pre.code {
    margin-top: 12px; font-family: var(--font-mono); font-size: 12.5px; line-height: 1.7; color: var(--text);
    background: var(--solid); border: 1px solid var(--border); border-radius: var(--r-sm); padding: 10px 12px;
    overflow-x: auto; white-space: pre; scrollbar-width: thin;
  }
  .note {
    margin-top: 18px; border: 1px solid var(--border); border-left: 3px solid var(--warn); border-radius: var(--r-sm);
    padding: 13px 17px; background: var(--panel); font-size: 15px; color: var(--text-2);
  }
  .note b { color: var(--text); }
  .note a { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
  .links { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
  .links a {
    border: 1px solid var(--border); border-radius: var(--r-md); padding: 16px 18px; background: var(--panel);
    transition: all .15s; display: block;
  }
  .links a:hover { border-color: var(--border-2); background: var(--panel-2); }
  .links b { display: block; font-size: 16px; letter-spacing: -.01em; }
  .links span { font-size: 14px; color: var(--text-3); }
  .foot { margin-top: 96px; padding: 34px 0 56px; border-top: 1px solid var(--border); font-size: 14px; color: var(--text-3); }
  .foot .def { max-width: 640px; }
  .foot .def b { color: var(--text-2); }
  .foot .row { margin-top: 18px; display: flex; flex-wrap: wrap; gap: 8px 22px; }
  .foot .row a { color: var(--text-2); }
  .foot .row a:hover { color: var(--text); }

  /* ── fleet page ──────────────────────────────────────── */
  .scr { padding: 46px 0 52px; }
  .scr + .scr { border-top: 1px solid var(--border); }
  .scr-head { display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1.5fr); gap: 44px; align-items: start; margin-bottom: 26px; }
  .scr .tag { font-family: var(--font-mono); font-size: 12px; font-weight: 700; letter-spacing: .08em; color: var(--accent); }
  .scr h3 { margin-top: 8px; font-size: clamp(24px, 3vw, 30px); letter-spacing: -.03em; line-height: 1.15; }
  .scr p { font-size: 16.5px; color: var(--text-2); }
  .scr code { font-size: .88em; background: var(--panel); border: 1px solid var(--border); border-radius: 6px; padding: 1px 6px; color: var(--text); }
  .scr ul { margin: 12px 0 0; padding: 0; list-style: none; display: flex; flex-direction: column; gap: 7px; }
  .scr li { position: relative; padding-left: 18px; font-size: 15px; color: var(--text-2); }
  .scr li::before { content: ""; position: absolute; left: 3px; top: 10px; width: 5px; height: 5px; border-radius: 50%; background: var(--accent); }
  .scr li b { color: var(--text); font-weight: 620; }
  .views { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
  .views .card { padding: 18px 20px; }
  .views h3 { font-family: var(--font-mono); font-size: 14px; letter-spacing: .04em; color: var(--accent); }
  .views p { font-size: 14.5px; margin-top: 7px; }
  .narrow { display: grid; grid-template-columns: 1fr 1.25fr; gap: 36px; align-items: center; margin-top: 40px; }
  .narrow h3 { font-size: 22px; letter-spacing: -.02em; }
  .narrow p { margin-top: 10px; color: var(--text-2); }
  .keys { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 18px; }
  .keys span { font-size: 13.5px; color: var(--text-2); }
  .keys kbd {
    font-family: var(--font-mono); font-size: 12px; color: var(--text); border: 1px solid var(--border-2);
    border-bottom-width: 2px; border-radius: 6px; padding: 1px 7px; background: var(--panel-2); margin-right: 5px;
  }
  .limits { display: grid; grid-template-columns: repeat(3, 1fr); gap: 14px; }
  .limits .big { font-size: 34px; font-weight: 780; letter-spacing: -.04em; line-height: 1.1; }
  .limits .big small { font-size: 15px; font-weight: 500; color: var(--text-3); letter-spacing: 0; margin-left: 4px; }
  .limits .card p { font-size: 14.5px; }
  .cta-band {
    margin-top: 96px; text-align: center; border: 1px solid var(--border-2); border-radius: 22px; padding: 54px 28px;
    background: var(--panel);
  }
  .cta-band h2 { margin: 0 auto; max-width: 640px; font-size: clamp(26px, 3.4vw, 36px); letter-spacing: -.035em; line-height: 1.15; }
  .cta-band p { margin: 14px auto 0; max-width: 560px; color: var(--text-2); font-size: 16.5px; }

  /* ── layer map ───────────────────────────────────────── */
  .mapsec { margin-top: 38px; }
  .foldhint {
    display: flex; align-items: center; gap: 9px; margin: 0 0 20px; width: max-content; max-width: 100%;
    font-size: 13px; color: var(--text-3);
    border: 1px solid var(--border); border-radius: 999px; padding: 7px 16px; background: var(--panel);
  }
  .foldhint b { color: var(--text-2); font-weight: 650; white-space: nowrap; }
  .diagram {
    position: relative; padding: 30px; border: 1px solid var(--border); border-radius: 24px;
    background: var(--bg-2);
  }
  #wires { position: absolute; inset: 0; width: 100%; height: 100%; pointer-events: none; z-index: 0; overflow: visible; }
  .rows { position: relative; z-index: 1; display: grid; grid-template-columns: 236px minmax(0,1fr) 236px; gap: 22px; align-items: start; }
  .col:not(.main) .rail { position: sticky; top: 80px; }
  .col { display: flex; flex-direction: column; gap: 26px; }
  .col.main { gap: 30px; }

  .node {
    border: 1px solid var(--border); border-radius: var(--r-lg); background: var(--solid);
    padding: 20px 22px; box-shadow: var(--shadow); position: relative;
  }
  .node.solid { background: var(--solid); }
  .node > .head { display: flex; align-items: center; gap: 10px; margin-bottom: 0; flex-wrap: wrap; }
  .node > .head .lv {
    font-family: var(--font-mono); font-size: 12px; font-weight: 700; letter-spacing: .06em;
    color: var(--accent); border: 1px solid var(--accent); border-radius: 5px; padding: 2px 7px;
  }
  .node > .head h3 { font-size: 18.5px; letter-spacing: -.015em; font-weight: 700; }

  .utter { display: flex; align-items: center; gap: 14px; }
  .utter .av {
    width: 34px; height: 34px; border-radius: 50%; flex: none; display: grid; place-items: center;
    border: 1px solid var(--border-2); background: var(--panel-2); font-size: 11px; color: var(--accent);
  }
  .utter .say { font-size: 17px; }
  .utter .say em { font-style: normal; color: var(--text-3); }
  .utter .tail { margin-left: auto; flex: none; white-space: nowrap; font-size: 12px; color: var(--text-3); font-family: var(--font-mono); text-align: right; line-height: 1.5; }

  .chips { display: flex; flex-wrap: wrap; gap: 6px; }
  .chip {
    font-family: var(--font-mono); font-size: 13px; color: var(--text-2);
    border: 1px solid var(--border); border-radius: 6px; padding: 5px 10px; background: var(--panel);
    white-space: nowrap; transition: all .14s;
  }
  button.chip { cursor: pointer; font-family: var(--font-mono); }
  button.chip:hover { color: var(--text); border-color: var(--border-2); background: var(--panel-2); transform: translateY(-1px); }
  .chip.entry { color: var(--text); border-color: var(--border-2); background: var(--panel-2); font-weight: 600; }
  .chip.gate { color: var(--warn); border-color: rgba(251,191,36,.34); background: rgba(251,191,36,.07); }

  .contract { display: grid; grid-template-columns: 1fr 1fr; gap: 14px; margin-top: 14px; }
  .sub { border: 1px solid var(--border); border-radius: var(--r-md); padding: 14px 15px; background: var(--panel); }
  .sub .t {
    font-size: 12px; font-weight: 700; letter-spacing: .09em; text-transform: uppercase;
    color: var(--text-3); margin-bottom: 11px;
  }
  .sub p { font-size: 13.5px; color: var(--text-2); margin-top: 10px; }
  .ladder { display: flex; align-items: center; gap: 3px; flex-wrap: wrap; }
  .ladder .st {
    font-family: var(--font-mono); font-size: 12.5px; padding: 4px 9px; border-radius: 5px; cursor: pointer;
    border: 1px solid var(--border); color: var(--text-3); background: var(--panel);
  }
  .ladder .st.on { color: var(--text); border-color: var(--border-2); background: var(--panel-2); }
  .ladder .st.top { color: var(--danger); border-color: rgba(251,113,133,.36); background: rgba(251,113,133,.08); }

  /* progressive disclosure: every layer is a block you open */
  .fold-sum { font-size: 14.5px; color: var(--text-2); line-height: 1.55; margin-top: 7px; }
  .rail .fold-sum { font-size: 13.5px; margin-top: 6px; }
  .foldable > .head, .foldable > .rh { cursor: pointer; user-select: none; }
  .chev {
    margin-left: auto; flex: none; width: 27px; height: 27px; border-radius: 50%;
    border: 1px solid var(--border-2); background: var(--panel); cursor: pointer;
    display: grid; place-items: center; color: var(--text-2); font: inherit; font-size: 12px;
    transition: transform .24s ease, background .15s, color .15s;
  }
  .foldable > .head:hover .chev, .foldable > .rh:hover .chev { background: var(--panel-2); color: var(--text); }
  .foldable.is-open .chev { transform: rotate(180deg); }
  .loops-head .chev { order: 9; margin-left: 0; }
  .loops .fold-sum { margin-top: 9px; }
  .fold-body {
    display: grid; grid-template-rows: 0fr; opacity: 0; margin-top: 0;
    transition: grid-template-rows .3s ease, opacity .22s ease, margin-top .3s ease;
  }
  .fold-body > .fold-inner { overflow: hidden; min-height: 0; }
  .foldable.is-open > .fold-body { grid-template-rows: 1fr; opacity: 1; margin-top: 17px; }
  @media (prefers-reduced-motion: reduce) {
    .fold-body, .chev, a.shot { transition: none; }
    html { scroll-behavior: auto; }
  }

  .tracks { display: flex; flex-direction: column; gap: 8px; }
  .track {
    display: flex; align-items: stretch; border-radius: 9px; overflow: hidden;
    border: 1px solid color-mix(in srgb, var(--tc) 26%, transparent);
    background: color-mix(in srgb, var(--tc) 7%, transparent);
  }
  .track .lab {
    width: 132px; flex: none; display: flex; align-items: center; padding: 11px 13px;
    font-size: 13.5px; font-weight: 650; color: var(--text); letter-spacing: -.01em;
    border-right: 1px solid color-mix(in srgb, var(--tc) 22%, transparent);
  }
  .track .flow { flex: 1; min-width: 0; display: flex; align-items: center; gap: 6px; flex-wrap: wrap; padding: 11px 13px; }
  .track .arw { color: var(--text-3); font-size: 12.5px; }

  /* dispatch */
  .fabric { display: grid; grid-template-columns: 1.15fr 1fr; gap: 16px; }
  .tree { display: flex; flex-direction: column; gap: 9px; }
  .tier { display: flex; align-items: center; gap: 10px; }
  .tier .d {
    font-family: var(--font-mono); font-size: 11.5px; font-weight: 700; color: var(--text-3);
    border: 1px solid var(--border); border-radius: 5px; padding: 3px 7px; flex: none; letter-spacing: .04em;
  }
  .tier .box {
    flex: 1; min-width: 0; border: 1px solid var(--border); border-radius: 9px; padding: 10px 13px;
    background: var(--panel); font-size: 14px; display: flex; align-items: center; gap: 8px; flex-wrap: wrap;
    cursor: pointer; text-align: left; color: inherit; font-family: inherit; transition: all .14s;
  }
  .tier .box:hover { border-color: var(--border-2); background: var(--panel-2); }
  .tier .box b { font-weight: 650; }
  .tier .box .m { font-family: var(--font-mono); font-size: 12px; color: var(--text-3); margin-left: auto; }
  .tier.w2 .box { border-color: var(--border-2); background: var(--panel-2); }
  .nway { padding-left: 34px; }
  .nway .nh { font-size: 12px; color: var(--text-3); font-family: var(--font-mono); margin-bottom: 6px; letter-spacing: .04em; }
  .legs { display: flex; gap: 7px; }
  .leg {
    flex: 1; border: 1px dashed var(--border-2); border-radius: 8px; padding: 9px 9px;
    font-family: var(--font-mono); font-size: 12px; color: var(--text-2); background: var(--panel);
    text-align: center; cursor: pointer; transition: all .14s;
  }
  .leg:hover { border-style: solid; background: var(--panel-2); color: var(--text); }
  .fall { display: flex; flex-direction: column; gap: 6px; }
  .fall .hop {
    display: flex; align-items: center; gap: 8px; font-family: var(--font-mono); font-size: 12.5px;
    color: var(--text-2); border: 1px solid var(--border); border-radius: 7px; padding: 8px 11px;
    background: var(--panel); cursor: pointer; width: 100%; text-align: left; transition: all .14s;
  }
  .fall .hop:hover { border-color: var(--border-2); background: var(--panel-2); }
  .fall .hop .i { width: 5px; height: 5px; border-radius: 50%; background: var(--ok); flex: none; }
  .fall .hop.last .i { background: var(--text-3); }
  .fall .hop .x { margin-left: auto; color: var(--text-3); font-size: 11.5px; }

  /* model budgets */
  .tiers { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
  .prof-row { display: flex; flex-direction: column; gap: 7px; }
  .pcard {
    display: block; border: 1px solid var(--border); border-radius: 9px;
    padding: 11px 13px; background: var(--panel); cursor: pointer; text-align: left; color: inherit;
    font-family: inherit; transition: all .14s; width: 100%;
  }
  .pcard:hover { border-color: var(--border-2); background: var(--panel-2); }
  .pcard .pn { font-family: var(--font-mono); font-size: 13.5px; font-weight: 650; }
  .pcard .pd { display: block; font-size: 12.5px; color: var(--text-3); margin-top: 2px; line-height: 1.45; }
  .pcard.deep .pn { color: var(--secondary); }
  .pcard.bal .pn { color: var(--accent); }
  .pcard.light .pn { color: var(--accent); }
  .pcard.mini .pn { color: var(--text-3); }

  /* artifacts */
  .flowline { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-bottom: 13px; }
  .flowline .fx {
    font-family: var(--font-mono); font-size: 13px; border: 1px solid var(--border-2); border-radius: 7px;
    padding: 6px 12px; background: var(--panel-2); color: var(--text); cursor: pointer;
  }
  .flowline .fx:hover { border-color: var(--accent); }
  .flowline .fa { color: var(--text-3); font-size: 13.5px; }
  .flowline .fn { font-size: 12.5px; color: var(--text-3); margin-left: 6px; }
  .buckets { display: grid; grid-template-columns: repeat(5, 1fr); gap: 8px; }
  .bucket { border: 1px solid var(--border); border-radius: 9px; padding: 12px 10px; background: var(--panel); text-align: center; }
  .bucket b { display: block; font-family: var(--font-mono); font-size: 12.5px; color: var(--text); }
  .bucket span { font-size: 12px; color: var(--text-3); }
  .bucket .ow { display: block; font-size: 11px; color: var(--accent); font-family: var(--font-mono); margin-top: 3px; }
  .bucket.hi { border-color: var(--border-2); background: var(--panel-2); }
  .rules { display: flex; gap: 7px; flex-wrap: wrap; margin-top: 12px; }
  .rule {
    font-size: 12.5px; color: var(--text-2); border: 1px solid var(--border); border-radius: 7px;
    padding: 6px 11px; background: var(--panel); display: flex; align-items: center; gap: 6px;
  }
  .rule::before { content: "✓"; color: var(--ok); font-size: 11.5px; }

  /* side rails */
  .rail { border: 1px solid var(--border); border-radius: var(--r-lg); background: var(--solid); padding: 17px 18px; box-shadow: var(--shadow); }
  .rail .rh { display: flex; align-items: center; gap: 9px; margin-bottom: 0; }
  .rail .rh h4 { font-size: 15px; font-weight: 700; letter-spacing: -.01em; }
  .rail .rh .tag { font-family: var(--font-mono); font-size: 11px; color: var(--text-3); letter-spacing: .05em; }
  .rail .rd { font-size: 13px; color: var(--text-3); margin-bottom: 14px; line-height: 1.5; }
  .rail .thumb { margin-top: 14px; }
  .rail .thumb .shot { border-radius: 9px; }
  .rail .rlink { display: inline-block; margin-top: 12px; font-size: 13.5px; font-weight: 620; color: var(--accent); }
  .spine { display: flex; flex-direction: column; }
  .step { position: relative; padding-left: 23px; padding-bottom: 15px; }
  .step:last-child { padding-bottom: 0; }
  .step::before {
    content: ""; position: absolute; left: 4px; top: 5px; width: 8px; height: 8px; border-radius: 50%;
    background: var(--bg-2); border: 1.5px solid var(--accent);
  }
  .step:not(:last-child)::after {
    content: ""; position: absolute; left: 7.5px; top: 15px; bottom: 2px; width: 1px;
    background: var(--wire);
  }
  .step .sn { font-size: 13.5px; font-weight: 650; color: var(--text); }
  .step .sb { font-size: 12px; color: var(--text-3); line-height: 1.5; margin-top: 2px; }
  .step .sb code { font-size: 11.5px; color: var(--text-2); }

  /* loops strip */
  .loops { position: relative; z-index: 1; margin-top: 28px; }
  .loops-head { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; }
  .loops-head .ln {
    font-family: var(--font-mono); font-size: 12px; font-weight: 700; letter-spacing: .06em;
    color: var(--accent); border: 1px solid var(--accent); border-radius: 5px; padding: 2px 7px;
  }
  .loops-head h3 { font-size: 17px; font-weight: 700; }
  .loops-head::after { content: ""; flex: 1; height: 1px; background: var(--border); }
  .loop-grid { display: grid; grid-template-columns: repeat(5, 1fr); gap: 9px; }
  .loop {
    border: 1px dashed var(--border-2); border-radius: var(--r-md); padding: 13px 14px; background: var(--panel);
    transition: all .14s; cursor: pointer; text-align: left; color: inherit; font-family: inherit; width: 100%;
  }
  .loop:hover { border-style: solid; background: var(--panel-2); }
  .loop .n { font-size: 14px; font-weight: 650; display: flex; align-items: center; gap: 6px; }
  .loop .n .k { font-family: var(--font-mono); font-size: 11px; color: var(--text-3); margin-left: auto; }
  .loop .b { font-size: 12.5px; color: var(--text-3); margin-top: 4px; line-height: 1.45;
    display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }

  /* inspector */
  .inspector {
    position: fixed; right: 22px; bottom: 20px; width: 384px; z-index: 50;
    border: 1px solid var(--border-2); border-radius: var(--r-lg); background: var(--solid);
    box-shadow: 0 8px 40px rgba(0,0,0,.45); padding: 17px 19px;
    opacity: 0; transform: translateY(8px); pointer-events: none; transition: opacity .18s, transform .18s;
  }
  .inspector.on { opacity: 1; transform: none; pointer-events: auto; }
  .inspector .ih { display: flex; align-items: center; gap: 8px; }
  .inspector .ih .k {
    font-size: 11px; font-weight: 700; letter-spacing: .07em; text-transform: uppercase;
    color: var(--accent); border: 1px solid var(--accent); border-radius: 4px; padding: 2px 6px; white-space: nowrap;
  }
  .inspector .ih .t { font-family: var(--font-mono); font-size: 14.5px; font-weight: 650; }
  .inspector .ih button {
    margin-left: auto; border: 0; background: transparent; color: var(--text-3);
    font-size: 15px; cursor: pointer; line-height: 1; padding: 0 2px;
  }
  .inspector .ib { font-size: 14px; color: var(--text-2); margin-top: 9px; line-height: 1.55; }
  .inspector .im { font-family: var(--font-mono); font-size: 12px; color: var(--text-3); margin-top: 9px; }

  /* ── capability catalog page ─────────────────────────── */
  .maphead { padding: 52px 0 6px; }
  .maphead h1 { font-size: clamp(28px, 4.2vw, 44px); letter-spacing: -.035em; line-height: 1.1; }
  .maphead p { margin-top: 14px; color: var(--text-2); max-width: 660px; font-size: 17px; }
  .stats { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 22px; }
  .stat { border: 1px solid var(--border); border-radius: var(--r-md); background: var(--panel); padding: 10px 16px; min-width: 100px; }
  .stat b { display: block; font-size: 23px; letter-spacing: -.02em; }
  .stat span { font-size: 13px; color: var(--text-3); }
  .cap-group { margin-top: 34px; }
  .cap-group h3 { font-size: 17px; letter-spacing: -.015em; }
  .cap-group .desc { font-size: 13.5px; color: var(--text-3); margin: 3px 0 13px; }
  .cap-grid { display: grid; gap: 9px; grid-template-columns: repeat(auto-fill, minmax(min(272px, 100%), 1fr)); }
  .cap { border: 1px solid var(--border); border-radius: var(--r-md); background: var(--panel); padding: 13px 15px; transition: all .15s; }
  .cap:hover { border-color: var(--border-2); background: var(--panel-2); }
  .cap .name { display: flex; align-items: center; gap: 8px; justify-content: space-between; }
  .cap .name .mono { font-size: 14px; font-weight: 650; color: var(--text); }
  .cap .pill {
    flex: none; font-size: 11px; font-weight: 700; letter-spacing: .05em; text-transform: uppercase;
    border-radius: 999px; padding: 3px 8px; color: var(--button-text); background: var(--primary);
    white-space: nowrap;
  }
  .cap .pill.stage { color: var(--text-3); background: var(--panel-2); border: 1px solid var(--border); }
  .cap p { font-size: 13.5px; color: var(--text-2); margin-top: 6px;
    display: -webkit-box; -webkit-line-clamp: 3; -webkit-box-orient: vertical; overflow: hidden; }

  /* ── responsive ──────────────────────────────────────── */
  @media (max-width: 1100px) {
    .rows { grid-template-columns: minmax(0,1fr); }
    .col.main { order: -1; }
    .col:not(.main) .rail { position: static; }
    .fabric, .contract, .tiers { grid-template-columns: 1fr; }
    .buckets { grid-template-columns: repeat(3, 1fr); }
    .loop-grid { grid-template-columns: repeat(3, 1fr); }
    .qs { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .views { grid-template-columns: repeat(2, 1fr); }
  }
  @media (max-width: 900px) {
    html { scroll-padding-top: 105px; }
    .top .in {
      display: grid; grid-template-columns: minmax(0, 1fr) auto;
      gap: 4px 8px; height: auto; padding-top: 8px; padding-bottom: 6px;
    }
    .top nav { grid-column: 1 / -1; grid-row: 2; flex-wrap: wrap; margin-left: 0; }
    .top .lang { grid-column: 2; grid-row: 1; margin: 0; }
    .scr-head { grid-template-columns: minmax(0, 1fr); gap: 12px; }
    .scr { padding: 32px 0 36px; }
    .narrow { grid-template-columns: 1fr; }
    .pipe { grid-template-columns: 1fr; gap: 22px; }
    .pipe .st { padding: 0 0 0 46px; }
    .pipe .st:not(:last-child)::after { display: none; }
    .pipe .dot { position: absolute; left: 0; top: 0; margin: 0; }
    .split { grid-template-columns: 1fr; }
    .tiles { grid-template-columns: 1fr; }
    .limits, .grid3, .links { grid-template-columns: 1fr; }
  }
  @media (max-width: 640px) {
    .wrap { padding: 0 18px; }
    .top nav a { padding: 6px 9px; font-size: 13.5px; }
    .top nav a.hide-sm { display: none; }
    .top nav a.cta { margin-left: 2px; }
    .hero { padding-top: 36px; }
    .hero-shot { margin-top: 30px; }
    .sec { padding-top: 64px; }
    .qs, .views { grid-template-columns: minmax(0, 1fr); }
    .buckets { grid-template-columns: repeat(2, 1fr); }
    .loop-grid { grid-template-columns: 1fr; }
    .diagram { padding: 14px; border-radius: 16px; }
    .node { padding: 16px 16px; }
    .utter .tail { display: none; }
    .track { flex-direction: column; }
    .track .lab { width: auto; border-right: 0; border-bottom: 1px solid var(--border); }
    .inspector { left: 14px; right: 14px; bottom: 14px; width: auto; }
    .install .p { display: none; }
    .install code { font-size: 12px; }
    .install button { padding: 0 13px; }
    .cta-band { padding: 38px 20px; margin-top: 70px; }
    .fleetband a { margin-left: 0; }
    .rrow .rk { width: 58px; }
  }
  @media (prefers-color-scheme: light) {
    /* Status hues remain on boundaries; labels keep body-text contrast. */
    .ladder2 span.first, .ladder2 span.top, .ladder .st.top,
    .chip.gate { color: var(--text); }
  }

"""

# R2: staggered courses and one small packing stone. The same geometry works at 16px.
LOGO = (
    '<svg width="23" height="23" viewBox="0 0 32 32" aria-hidden="true">'
    '<rect x="2" y="2" width="16" height="8" rx=".45" fill="var(--stone)"/>'
    '<rect x="20" y="2" width="10" height="8" rx=".45" fill="var(--stone)"/>'
    '<rect x="10" y="12" width="20" height="8" rx=".45" fill="var(--stone)"/>'
    '<rect x="2" y="22" width="28" height="8" rx=".45" fill="var(--stone)"/>'
    '<rect x="2" y="12" width="6" height="8" rx=".45" fill="var(--chip)"/></svg>'
)


def copy_js(target_id: str, lang: str) -> str:
    ready, copied = ("복사", "복사됨") if lang == "ko" else ("Copy", "Copied")
    return (
        f"navigator.clipboard.writeText(document.getElementById('{target_id}').textContent)"
        f".then(()=>{{this.textContent='{copied}';setTimeout(()=>this.textContent='{ready}',1400)}})"
    )


TRACK_COLOR = {
    "--cat-1": "#A47AE0", "--cat-2": "#6B96F0", "--cat-3": "#5FC684",
    "--cat-4": "#C07FE0", "--cat-5": "#D9A93C", "--cat-6": "#85AEFF",
    "--cat-7": "#F87171", "--cat-8": "#D1D5DB",
}

# ----------------------------------------------------------------- Fleet pictures
# docs/fleet/*.png and walkthrough.gif are drawn from synthetic demo rows by
# tools/fleet/tests/readme_captures.py. Sizes are the drawn sizes (the test checks them).

SHOTS = {
    # The README's pictures: one moment of one demo world (readme_captures.py).
    "seat": (1128, 1154, "A Claude Code session in project web-api, session [4f]. On the left an illustrative "
             "conversation: a request for a rate limit, the intent card, Proceed, the route line, and a partial report "
             "from session [b2]. On the right the Hearting panel: project and Git state with the STATUS button, model "
             "Opus 5.5 xhigh and context 46%, the title Rate limiting and what it is doing now; the route box with the "
             "Rate limiting route (code(standard) in blue, its time at the right end of the first line) at 2/4 execute: its owner with a context gauge row and what it is doing now, and the execute worker in a box under the stage text, with its own context row and what it is doing now, under the dispatch rule, and, under the request rule, the peer request Test run to [b2] "
             "at a partial answer; MESSAGES with a reply from [b2] and a note to [9c]; MEM with a project decision, a "
             "global lesson, and a correction; RESOURCES with the two hosts' CPU and memory and the busy GPU of each with the session that holds it; USAGE with Claude, Codex, and OpenCode; and on the window's last line "
             "the working folder and the hearting version."),
    "overview": (1440, 810, "Fleet's OVERVIEW at the same moment: eight sessions in four projects across Claude Code, "
                 "Codex, and OpenCode. Session [4f] runs Rate limiting at 46%, the Codex session [b2] owes [4f] the "
                 "rest of a half-answered request, [d1] supervises [e8] right under it, and [9c] waits for an answer; "
                 "below, the two open routes with their stage lines, staged 2/4 execute and staged 2/4 eval-asr."),
    "peers": (1440, 810, "Fleet's PEERS: one card per session, grouped by project, with each owner's route and stage "
              "marks; below, the five links with their kind and time: a reply from [e8] to [d1], a steer from [4f] to [9c], "
              "a steer from [d1] to [e8], the PEER REQUEST from [4f] to [b2], and a reply from [b2] to [4f]."),
    "routes": (1440, 900, "Fleet's ROUTES with the web-api route opened in place: Rate limiting, staged 2/4 with "
               "execute running, the owner Opus 5.5 xhigh and the execute worker Sonnet 5.5; its stage boxes plan done, "
               "execute running, test and report pending, each with who runs it, when, its gate, and its output; under "
               "it the ml-train route at eval-asr."),
    "questions": (1440, 720, "QUESTIONS: one decision a Claude Code session has been waiting on for seven minutes, with since when and "
                  "how to answer it; one older approval wait from a Codex session listed under it; and three questions answered today."),
    "session": (1440, 720, "A session page: one Claude Code session's state, context gauge, and current activity, its route, "
                "the message it sent the OpenCode session [e8], and the GPU it holds."),
    "resources": (1440, 720, "RESOURCES: two hosts with per-GPU utilisation and memory, the session and command behind each GPU "
                  "process, and CPU and memory use."),
    "output": (1440, 810, "A request's page: the stage graph with setup done, eval-asr running, eval-sep and report pending, and "
               "below it the owner's raw output listing an edit, a shell command, and their results."),
    "narrow": (900, 720, "Fleet's OVERVIEW in a 100-column terminal: the same sessions, projects, and request lines in a narrower layout."),
    # The session panel of the same demo world (readme_panel.py), each in a plain window frame.
    "panel": (1128, 830, "Session [4f]'s window in project web-api with the STATUS button on its REPO row pressed: "
              "the project status document in a popup in the middle of the window, with the one line, the decisions "
              "needed, what is next, and what closed recently; behind it the conversation and the panel in gray, and "
              "on the popup's bottom line STATUS, ROUTE, and MESSAGES. On the window's last line the working folder "
              "and the hearting version."),
    "panel-question": (930, 542, "The bottom layout in a 100-column window: the panel under the native area, with the "
                       "session's head, the 2 QUESTIONS box with a rose border, the first question, its three choices "
                       "as text, the first recommended, and answer, Ctrl+] at the right; then messages and the usage "
                       "of the three agents."),
    "requests": (764, 830, "Two panels side by side. Left, the session [4f] that asked: in its route box, under the request rule, an arrow to "
                 "[b2] with its harness, model, and effort, Test run, partial answer, and a finished review; under it MESSAGES with a reply from [b2] and "
                 "a note to [9c]. Right, the session [b2] that was asked: in its route box, under the request rule, an arrow from [4f] with its harness, model, and effort, Test "
                 "run, partial answer; under it its reply to [4f]."),
}
GIF_ALT = ("Fleet walk-through in five steps: the OVERVIEW of all sessions, the ROUTES list with one route opened in "
           "place, one session's page, that session's own window with its Hearting panel, and one request's stage "
           "graph with the owner's raw output.")


def shot(name: str, *, eager: bool = False, alt: str | None = None) -> str:
    w, h, description = SHOTS[name]
    lazy = "" if eager else ' loading="lazy"'
    return (f'<a class="shot" href="fleet/{name}.png" target="_blank" rel="noopener">'
            f'<img src="fleet/{name}.png" width="{w}" height="{h}" '
            f'alt="{html.escape(description if alt is None else alt, quote=True)}"{lazy} /></a>')


def gif(href: str = "") -> str:
    if href:
        return (f'<a class="shot" href="{href}"><img src="fleet/walkthrough.gif" width="1440" height="900" '
                f'alt="{html.escape(GIF_ALT, quote=True)}" /></a>')
    return (f'<div class="shot"><img src="fleet/walkthrough.gif" width="1440" height="900" '
            f'alt="{html.escape(GIF_ALT, quote=True)}" /></div>')


KINDS = (
    ("QUESTIONS", "A question waiting for your answer or approval", "An agent that needs you",
     "When you answer it (from the panel or Fleet), or the work ends; a wait answered elsewhere says where",
     "Panel: the rose-bordered box &middot; Fleet: QUESTIONS"),
    ("ROUTE", "The work this session started: its stages, who runs each, and how each is checked (what the session does itself stands in the box&rsquo;s <code>direct</code> zone, what it started in <code>dispatch</code>)",
     "This session, once a request needs a route (the route then starts its owner)",
     "When its work finishes; a passed result stays for one hour and failures stay until you close them",
     "Panel: the route box &middot; Fleet: ROUTES"),
    ("PEER REQUEST", "Work handed to another session, with a number, revisions, and reports", "The session that asks",
     "By the other session&rsquo;s final report or rejection, or the asker&rsquo;s cancel; a partial report keeps it open",
     "Panel: rows in the route box&rsquo;s <code>request</code> zone, each with the other session and its runtime (<code>&rarr;</code> handed out, <code>&larr;</code> handed to you, "
     "<code>&#10003;</code> finished, <code>&#10005;</code> rejected or cancelled), whole in the MESSAGES popup &middot; Fleet: the session page&rsquo;s <code>request</code> rows and a PEERS link"),
    ("MESSAGES", "A short note, read and done", "Any session", "Nothing to close",
     "Panel: MESSAGES &middot; Fleet: the session page and PEERS"),
    ("PEERS", "The sessions linked by messages, requests, supervision, or a handover", "Those links themselves",
     "&mdash;", "Fleet: PEERS"),
)


def kinds_table() -> str:
    head = "".join(f'<th scope="col">{h}</th>' for h in ("Kind", "What it is", "Who opens it", "When it closes", "Where it shows"))
    rows = "".join("<tr><th scope=\"row\">" + name + "</th>" + "".join(f"<td>{cell}</td>" for cell in cells) + "</tr>"
                   for name, *cells in KINDS)
    return (f'<div class="kinds-wrap" tabindex="0" role="region" aria-labelledby="record-kinds">'
            f'<table class="kinds"><thead><tr>{head}</tr></thead>'
            f'<tbody>{rows}</tbody></table></div>'
            '<p class="cap-note" style="margin-top:12px">The REPO row&rsquo;s <b>STATUS &rsaquo;</b> button opens '
            'the campaign&rsquo;s status document whole in a popup; Fleet shows its one line at the top of the '
            'project.</p>')


# ------------------------------------------------------------------ page chrome

BILINGUAL_PAGES = ("index", "how", "tour")


def page_path(stem: str, lang: str) -> str:
    return f'{stem}{".ko" if lang == "ko" else ""}.html'


def topbar(stem: str, lang: str) -> str:
    tr = partial(translate, lang=lang)
    home, how = page_path("index", lang), page_path("how", lang)
    ko_page = page_path(stem if stem in BILINGUAL_PAGES else "index", "ko")
    ko_label = ' title="한국어 홈"' if stem in ("fleet", "map") else ""
    languages = tr(
        f'<span lang="en" aria-current="true">English</span><span aria-hidden="true">·</span>'
        f'<a href="{ko_page}" lang="ko" hreflang="ko"{ko_label}>한국어</a>',
        f'<a href="{page_path(stem, "en")}" lang="en" hreflang="en">English</a>'
        '<span aria-hidden="true">·</span><span lang="ko" aria-current="true">한국어</span>',
    )

    def nav_link(page: str, href: str, label: str, hide: bool = False) -> str:
        classes = " ".join(part for part in ("on" if page == stem else "", "hide-sm" if hide else "") if part)
        style = f' class="{classes}"' if classes else ""
        current = ' aria-current="page"' if page == stem else ""
        return f'<a href="{href}"{style}{current}>{label}</a>'

    return f"""<header class="top"><div class="wrap in">
    <a class="brand" href="{home}">{LOGO}<span>Hearting</span></a>
    <nav aria-label="{tr("Main", "주 메뉴")}">
      {nav_link("tour", page_path("tour", lang), tr("Tour", "둘러보기"))}
      {nav_link("how", how, tr("How it works", "어떻게 도나"))}
      {nav_link("fleet", "#fleet" if stem == "index" else "fleet.html", "Fleet")}
      {nav_link("start", home + "#quickstart", tr("Quick start", "빠른 시작"), hide=True)}
      {nav_link("map", "map.html", tr("Capabilities", "능력 목록"), hide=True)}
      <a class="cta" href="{REPO_URL}">GitHub &#8599;</a>
    </nav>
    <div class="lang" role="group" aria-label="{tr("Language", "언어")}">{languages}</div>
  </div></header>"""


def footer(stem: str, lang: str) -> str:
    tr = partial(translate, lang=lang)
    purpose = f'<a href="{SOURCE_URL}/AGENTS.md">Purpose</a>' if stem in ("fleet", "map") else ""
    definition = tr(
        "(n.)</i> &mdash; the small stones packed by hand between the two faces of a dry stone wall. "
        "Unseen from either side, and the reason the wall stands.",
        "(이름씨)</i> &mdash; 돌담의 두 겉면 사이에 손으로 채워 넣는 잔돌. "
        "어느 쪽에서도 보이지 않지만, 담이 서 있는 까닭.",
    )
    return f"""<footer class="foot"><div class="wrap">
    <div class="def"><b>hearting</b> &nbsp;<i>{definition}</div>
    <div class="row">
      <a href="{page_path("index", lang)}">{tr("Home", "홈")}</a>
      <a href="{page_path("tour", lang)}">{tr("Tour", "둘러보기")}</a>
      <a href="{page_path("how", lang)}">{tr("How it works", "어떻게 도나")}</a>
      <a href="fleet.html">Fleet</a><a href="map.html">{tr("Capabilities", "능력 목록")}</a>
      <a href="{REPO_URL}">GitHub</a><a href="{REPO_URL}/releases">{tr("Releases", "릴리스")}</a>
      {purpose}<span>{tr("MIT licensed", "MIT 라이선스")}</span>
    </div>
  </div></footer>"""


def page(title: str, description: str, body: str, stem: str, *, lang: str = "en",
         style: str = "", scripts: str = "") -> str:
    alternates = {"en": page_path(stem, "en")}
    if stem in BILINGUAL_PAGES:
        alternates.update({"ko": page_path(stem, "ko"), "x-default": alternates["en"]})
    links = "\n".join(f'<link rel="alternate" hreflang="{code}" href="{SITE_URL}{path}" />'
                      for code, path in alternates.items())
    return f"""<!doctype html>
<html lang="{lang}">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>{html.escape(title)}</title>
<meta name="description" content="{html.escape(description, quote=True)}" />
<meta property="og:title" content="{html.escape(title, quote=True)}" />
<meta property="og:description" content="{html.escape(description, quote=True)}" />
<meta property="og:image" content="{SITE_URL}fleet/seat.png" />
{links}
<!-- GENERATED by tools/render-landing.py — DO NOT EDIT BY HAND. -->
<style>{CSS}{style}</style>
</head>
<body>
{topbar(stem, lang)}
{body}
{footer(stem, lang)}
{scripts}
</body>
</html>
"""


# ------------------------------------------------------------------- layer map

ARTIFACT_BUCKETS = [
    ("plans/", "plan, logs, evidence, final report", "autopilot-code", True),
    ("research/", "surveys and external evidence", "autopilot-research", False),
    ("analysis_project/", "analysis of existing code", "analyze-project", False),
    ("spec/", "the blueprint, one current revision", "autopilot-spec", True),
    ("documents/", "drafted documents", "draft / refine", False),
]

ARTIFACT_RULES = [
    "one root per project, shared by every runtime and git worktree",
    "each request is one cycle under campaigns/&lt;campaign&gt;/&lt;cycle&gt;/artifacts/",
    "the owning capability writes each artifact",
    "a spec revision keeps the previous one",
]

MEMORY_STEPS = [
    ("One local store", "SQLite with full-text search, including CJK, shared by every session, project, "
     "and runtime on the machine."),
    ("Headlines first", "Where the runtime supports it, each prompt brings a few short candidate headlines. "
     "The agent reads a record in full before using it."),
    ("History is kept", "A changed decision supersedes the old one instead of deleting it. A hand-off stays "
     "pending until a later session takes it."),
    ("Idle sessions tidy themselves", "Once per stretch of work, an idle session saves a short session card, "
     "then compacts with the runtime's own compaction."),
    ("Local unless you opt in", "Sharing memory between machines is optional."),
]

MODEL_PROFILES = [
    ("deep", "deep", "hard judgment"),
    ("balanced-deep", "bal", "important judgment"),
    ("balanced", "bal", "planned execution, long multi-step work"),
    ("light", "light", "planned execution, checking, broad exploration"),
    ("mini", "mini", "small helper calls; refused for substantive stages"),
]


def build_info(d: dict) -> dict:
    """Inspector payload keyed by node id: capability summaries, loops, concepts."""
    info: dict[str, dict] = {}
    for name, spec in d["caps"].items():
        entry = spec["invocation"]["class"] == "entry-router"
        info[f"cap:{name}"] = {
            "kind": "entry point" if entry else "stage",
            "title": name,
            "body": str(spec.get("summary", "")).strip(),
            "meta": f"group: {spec['group']} · family: {spec['family']}",
        }
    for loop in d["loops"]:
        info[f"loop:{loop['mono']}"] = {
            "kind": "loop",
            "title": loop["mono"],
            "body": loop["blurb"],
            "meta": "runs on a schedule" if loop["type"] == "time" else "runs on demand",
        }
    concepts = [
        ("fx:main", "main session", "dispatch depth 0",
         "The session you talk to. It shows the intent card, starts the work, and brings the result back to you.",
         "does not run separable stages inline"),
        ("fx:owner", "owner", "dispatch depth 1",
         "One session keeps your request and its finish line to the end. It passes context between stages "
         "through files and reads each stage's short verdict rather than its whole output.",
         "bound to one route"),
        ("fx:stage", "stage workers", "dispatch depth 2",
         "Plan, plan check, execute, test, review, report. Each runs in its own session with its own model "
         "budget and write scope. Only execute edits source.",
         "dispatch depth 3 is forbidden"),
        ("fx:nway", "parallel legs", "dispatch",
         "Independent reviews can run as sibling legs started together. They write separate "
         "artifacts and join before work continues. The checker runs on another runtime when one is available.",
         "the number depends on the route"),
        ("fx:fallback", "checked fallback", "dispatch",
         "Hearting can choose another runtime when the route permits it. A route can also allow work "
         "to continue inline. An independent review must still run independently.",
         "the route defines which alternatives are available"),
        ("fx:registry", "attempt registry", "dispatch",
         "Every dispatched worker gets a row in one registry shared by all three runtimes. Fleet reads it, "
         "so a worker that stalled shows up as a stalled worker.",
         "one registry for every runtime"),
        ("fx:liveness", "liveness", "dispatch",
         "A worker is classified ALIVE, SUSPECT, DEAD, or EXITED from its recorded process id and start time.",
         "no waiting on a notification that may not arrive"),
        ("rt:card", "intent card", "contract",
         "When there is a decision at the start, the agent shows one short card: your words, what it understood, "
         "the scope, what it will not do, and when it is done. You answer Proceed, Edit, or Stop.",
         "those lines travel to the owner and every worker"),
        ("rt:seal", "fixed route", "contract",
         "When you proceed, the route is compiled and fixed for that request: capability, intensity, stages, "
         "write scopes, and model budgets. A worker cannot renegotiate it.",
         "also called a sealed route"),
        ("rt:intensity", "intensity", "contract",
         "A tiny reversible fix is done in place and recorded automatically. Above that: quick, standard, "
         "strong, thorough, adversarial. The selected route and intensity determine how much planning, "
         "independent review, and testing are needed.",
         "chosen by the frame"),
        ("md:role", "model roles", "model budgets",
         f"Shared contracts name behavior, never a vendor model. {d['unit_total']} stage units each bind "
         f"one of {d['role_total']} roles.",
         f"{d['role_total']} roles · {d['unit_total']} units"),
        ("md:profile", "model budgets", "model budgets",
         "deep for hard judgment, balanced-deep for important judgment, balanced or light for planned "
         "execution, mini for small helper calls. You decide which real model each budget uses.",
         "hearting model set <runtime> <budget> <model>"),
        ("ev:root", "artifact root", "artifacts",
         "Every request writes to one artifact root per project, shared by every runtime and by every git "
         "worktree of the project.",
         ".agent_reports/"),
        ("ev:order", "artifact order", "artifacts",
         "Research and analysis come first, then the spec, then plans. A request is one cycle under "
         "campaigns/<campaign>/<cycle>/artifacts/. A revision of the spec keeps the previous one.",
         "core/WORKFLOW.md"),
        ("lp:self", "maintainer loops", "self-improvement",
         "Drill replays behavior fixtures after instruction changes and drafts a diagnosis on failure. "
         "On-call and runtime-watch report incidents and runtime changes. None of them edits Hearting's "
         "own instructions; they propose.",
         f"{d['loop_total']} loops"),
    ]
    for key, title, kind, body, meta in concepts:
        info[key] = {"kind": kind, "title": title, "body": body, "meta": meta}
    return info


FOLD_SUMMARY = {
    "n-route": "Confirm the direction if needed. The route then holds the request’s scope and stages.",
    "n-tracks": "Example pipelines from {entry_total} entry points and {cap_total} capabilities.",
    "n-fabric": "The owner conducts, workers never route, and every worker shows up in Fleet.",
    "n-tiers": "deep &middot; balanced-deep &middot; balanced &middot; light &middot; mini &mdash; "
               "chosen per stage, never a vendor name.",
    "n-art": ".agent_reports/ &mdash; one root per project, one owning capability per artifact.",
    "n-mem": "SQLite + full-text search across every session, project, and runtime.",
    "n-fleetrail": "Sessions, requests, workers, questions, and GPUs on one screen.",
    "n-loops": "{loop_total} maintainer loops that test, corroborate, and propose &mdash; none "
               "edits Hearting's own instructions.",
}

CHEV = '<button class="chev" type="button" aria-label="Toggle this block">&#8964;</button>'


def fold_sum(node: str, d: dict) -> str:
    return f'<div class="fold-sum">{FOLD_SUMMARY[node].format(**d)}</div>'


def build_map(d: dict) -> str:
    caps = d["caps"]

    def cap_chip(name: str) -> str:
        spec = caps.get(name)
        if spec is None:
            return ""
        entry = spec["invocation"]["class"] == "entry-router"
        cls = "chip" + (" entry" if entry else "")
        return f'<button class="{cls}" data-info="cap:{name}">{html.escape(name)}</button>'

    tracks_html = []
    for track in d["tracks"]:
        color = TRACK_COLOR.get(track["color_token"], "#C9AE8F")
        flow = []
        for i, slug in enumerate(track["steps"]):
            if i:
                flow.append('<span class="arw">&rarr;</span>')
            flow.append(cap_chip(slug.split("__", 1)[-1] if "__" in slug else slug))
        for gate in track.get("gates", []):
            flow.append(f'<span class="chip gate">&#9679; {html.escape(gate)}</span>')
        tracks_html.append(
            f'<div class="track" style="--tc:{color}">'
            f'<div class="lab">{html.escape(track["label"])}</div>'
            f'<div class="flow">{"".join(flow)}</div></div>'
        )

    memory = "".join(
        f'<div class="step"><div class="sn">{title}</div><div class="sb">{body}</div></div>'
        for title, body in MEMORY_STEPS
    )
    buckets = "".join(
        f'<div class="bucket{" hi" if hi else ""}"><b>{name}</b><span>{desc}</span>'
        f'<span class="ow">{owner}</span></div>'
        for name, desc, owner, hi in ARTIFACT_BUCKETS
    )
    rules = "".join(f'<span class="rule">{r}</span>' for r in ARTIFACT_RULES)
    loops = "".join(
        f'<button class="loop" data-info="loop:{l["mono"]}">'
        f'<div class="n">{html.escape(l["name"])}<span class="k">{l["type"]}</span></div>'
        f'<div class="b">{html.escape(l["blurb"])}</div></button>'
        for l in d["loops"]
    )
    stage_chips = "".join(
        f'<span class="chip">{s}</span>' for s in
        ("code-plan", "plan-check", "code-execute", "impl-review", "code-test", "code-report")
    )
    profile_cards = "".join(
        f'<button class="pcard {css}" data-info="md:profile">'
        f'<span class="pn">{name}</span><span class="pd">{desc}</span></button>'
        for name, css, desc in MODEL_PROFILES
    )
    role_chips = "".join(
        f'<button class="chip" data-info="md:role">{html.escape(r)}</button>' for r in d["roles"]
    )
    overview_thumb = (
        f'<div class="thumb"><a class="shot" href="fleet.html">'
        f'<img src="fleet/overview.png" width="1440" height="810" loading="lazy" '
        f'alt="Fleet OVERVIEW: every session grouped by project" /></a></div>'
    )

    return f"""
    <div class="foldhint"><b>7 layers.</b> Click a layer to open it, and any chip to read what it is.</div>

    <div class="diagram" id="diagram">
      <svg id="wires" aria-hidden="true">
        <defs>
          <marker id="arrow" viewBox="0 0 8 8" refX="6.4" refY="4"
                  markerWidth="6" markerHeight="6" orient="auto-start-reverse">
            <path d="M0 1 L7 4 L0 7 z" fill="var(--accent)"/>
          </marker>
        </defs>
      </svg>

      <div class="rows">
        <div class="col">
          <div class="rail foldable" id="n-mem">
            <div class="rh"><h4>Memory</h4><span class="tag">SQLITE &middot; FTS</span>{CHEV}</div>
            {fold_sum("n-mem", d)}
            <div class="fold-body"><div class="fold-inner">
              <div class="rd">Runs alongside every layer: the agent decides what matters, the code owns the mechanics.</div>
              <div class="spine">{memory}</div>
            </div></div>
          </div>
        </div>

        <div class="col main">
          <div class="node solid" id="n-utter">
            <div class="utter">
              <div class="av">&#9679;</div>
              <div class="say">&ldquo;Implement and test the login API, <em>then leave a change report.&rdquo;</em></div>
              <div class="tail">L0<br />one sentence in</div>
            </div>
          </div>

          <div class="node foldable is-open" id="n-route">
            <div class="head"><span class="lv">L1</span><h3>Intent card and route</h3>{CHEV}</div>
            {fold_sum("n-route", d)}
            <div class="fold-body"><div class="fold-inner">

            <div class="rcard">
              <div class="rh">Intent card &mdash; the whole handshake <small class="example-label">Example</small></div>
              <div class="rrow"><span class="rk">your words</span><span class="rv">&ldquo;The login API in the spec still isn&rsquo;t built &mdash; build it with tests&rdquo;</span></div>
              <div class="rrow"><span class="rk">intent</span><span class="rv">Implement and test the login API, then leave a change report</span></div>
              <div class="rrow"><span class="rk">scope</span><span class="rv">src/auth/**, tests/auth/**</span></div>
              <div class="rrow"><span class="rk">not doing</span><span class="rv">No schema or migration change</span></div>
              <div class="rrow"><span class="rk">done</span><span class="rv">Tests green, change report written</span></div>
              <div class="rrow"><span class="rk">route</span><span class="rv"><b>autopilot-code</b> &middot; <code>standard</code> &mdash; multi-file, needs independent verification</span></div>
              <div class="rops">
                <span class="rop on">Proceed</span><span class="rop">Edit</span><span class="rop">Stop</span>
                <span class="rnote">When there is nothing to choose, work starts with a one-line notice instead.</span>
              </div>
            </div>

            <div class="contract">
              <div class="sub"><div class="t">Fixed when you proceed</div>
                <div class="chips">
                  <button class="chip entry" data-info="rt:card">intent card</button>
                  <button class="chip entry" data-info="rt:seal">fixed route</button>
                </div>
                <p>Capability, intensity, stages, write scopes, and model budgets are fixed for the request.</p>
              </div>
              <div class="sub"><div class="t">How much runs</div>
                <div class="ladder">
                  <button class="st on" data-info="rt:intensity">tiny fix</button>
                  <button class="st on" data-info="rt:intensity">quick</button>
                  <button class="st on" data-info="rt:intensity">standard</button>
                  <button class="st on" data-info="rt:intensity">strong</button>
                  <button class="st on" data-info="rt:intensity">thorough</button>
                  <button class="st top" data-info="rt:intensity">adversarial</button>
                </div>
                <p>Bigger or riskier work adds a plan, independent reviews, and adversarial checks.</p>
              </div>
            </div>

            </div></div>
          </div>

          <div class="node foldable" id="n-tracks">
            <div class="head"><span class="lv">L2</span><h3>Pipelines</h3>{CHEV}</div>
            {fold_sum("n-tracks", d)}
            <div class="fold-body"><div class="fold-inner">
              <div class="tracks">{"".join(tracks_html)}</div>
            </div></div>
          </div>

          <div class="node solid foldable" id="n-fabric">
            <div class="head"><span class="lv">L3</span><h3>Dispatch</h3>{CHEV}</div>
            {fold_sum("n-fabric", d)}
            <div class="fold-body"><div class="fold-inner">
            <div class="fabric">
              <div class="tree">
                <div class="tier"><span class="d">d0</span>
                  <button class="box" data-info="fx:main"><b>main session</b> the one you talk to
                    <span class="m">frame</span></button></div>
                <div class="tier w2"><span class="d">d1</span>
                  <button class="box" data-info="fx:owner"><b>owner</b> keeps your request to the end
                    <span class="m">one session</span></button></div>
                <div class="tier"><span class="d">d2</span>
                  <button class="box" data-info="fx:stage"><b>stage workers</b> only execute edits source
                    <span class="m">lower-cost</span></button></div>
                <div class="chips" style="padding-left:34px">{stage_chips}</div>
                <div class="nway">
                  <div class="nh">Example: three review legs start together</div>
                  <div class="legs">
                    <button class="leg" data-info="fx:nway">leg 1</button>
                    <button class="leg" data-info="fx:nway">leg 2</button>
                    <button class="leg" data-info="fx:nway">leg 3</button>
                  </div>
                </div>
              </div>
              <div>
                <div class="sub" style="margin-bottom:12px"><div class="t">Checked fallback</div>
                  <div class="fall">
                    <button class="hop" data-info="fx:fallback"><i class="i"></i>another runtime if available</button>
                    <button class="hop last" data-info="fx:fallback"><i class="i"></i>inline only if the route allows it</button>
                  </div>
                </div>
                <div class="sub"><div class="t">What Fleet reads</div>
                  <div class="chips">
                    <button class="chip" data-info="fx:registry">attempt registry</button>
                    <button class="chip" data-info="fx:liveness">liveness</button>
                  </div>
                </div>
              </div>
            </div>

            </div></div>
          </div>

          <div class="node foldable" id="n-tiers">
            <div class="head"><span class="lv">L4</span><h3>Model budget per stage</h3>{CHEV}</div>
            {fold_sum("n-tiers", d)}
            <div class="fold-body"><div class="fold-inner">
            <div class="tiers">
              <div class="sub"><div class="t">Model budgets</div>
                <div class="prof-row">{profile_cards}</div>
              </div>
              <div class="sub"><div class="t">Roles in the unit catalog &mdash; {d['role_total']}</div>
                <div class="chips">{role_chips}</div>
                <p>Shared contracts name roles and budgets, never a vendor model. You decide which real
                model each budget uses.</p>
              </div>
            </div>
            </div></div>
          </div>

          <div class="node foldable" id="n-art">
            <div class="head"><span class="lv">L5</span><h3>Artifacts</h3>{CHEV}</div>
            {fold_sum("n-art", d)}
            <div class="fold-body"><div class="fold-inner">
            <div class="flowline">
              <button class="fx" data-info="ev:order">research</button><span class="fa">&rarr;</span>
              <button class="fx" data-info="ev:order">spec</button><span class="fa">&rarr;</span>
              <button class="fx" data-info="ev:order">plans</button>
              <span class="fn">work leaves files you can read, not only a chat log</span>
            </div>
            <div class="buckets">{buckets}</div>
            <div class="rules">{rules}</div>

            </div></div>
          </div>
        </div>

        <div class="col">
          <div class="rail foldable" id="n-fleetrail">
            <div class="rh"><h4>Fleet</h4><span class="tag">LIVE VIEW</span>{CHEV}</div>
            {fold_sum("n-fleetrail", d)}
            <div class="fold-body"><div class="fold-inner">
              <div class="rd">Watches every layer to the left, read-only.</div>
              {overview_thumb}
              <a class="rlink" href="fleet.html">Tour Fleet &rarr;</a>
            </div></div>
          </div>
        </div>
      </div>

      <div class="loops foldable" id="n-loops">
        <div class="head loops-head"><span class="ln">L6</span><h3>Maintainer loops</h3>{CHEV}</div>
        {fold_sum("n-loops", d)}
        <div class="fold-body"><div class="fold-inner">
          <div class="loop-grid">{loops}</div>
        </div></div>
      </div>
    </div>"""


MAP_JS = r"""
(function () {
  "use strict";
  var INFO = JSON.parse(document.getElementById("info-data").textContent);

  /* wires: measured from real element boxes, so any reflow stays correct */
  var EDGES = [
    ["n-utter", "n-route"],
    ["n-route", "n-tracks"],
    ["n-tracks", "n-fabric"],
    ["n-fabric", "n-tiers"],
    ["n-tiers", "n-art"]
  ];

  function draw() {
    var svg = document.getElementById("wires");
    var host = document.getElementById("diagram");
    if (!svg || !host) return;
    while (svg.lastChild && svg.lastChild.nodeName !== "defs") svg.removeChild(svg.lastChild);
    var base = host.getBoundingClientRect();
    var ns = "http://www.w3.org/2000/svg";

    function box(id) {
      var el = document.getElementById(id);
      if (!el) return null;
      var r = el.getBoundingClientRect();
      return { l: r.left - base.left, t: r.top - base.top, w: r.width, h: r.height };
    }
    function path(dAttr) {
      // Soft halo behind the wire. An SVG filter can't do this here: a zero-width
      // vertical path gives an objectBoundingBox filter a zero-sized region.
      var halo = document.createElementNS(ns, "path");
      halo.setAttribute("d", dAttr);
      halo.setAttribute("fill", "none");
      halo.setAttribute("stroke", "var(--wire)");
      halo.setAttribute("stroke-width", "7");
      halo.setAttribute("stroke-linecap", "round");
      halo.setAttribute("opacity", ".16");
      svg.appendChild(halo);
      var p = document.createElementNS(ns, "path");
      p.setAttribute("d", dAttr);
      p.setAttribute("fill", "none");
      p.setAttribute("stroke", "var(--accent)");
      p.setAttribute("stroke-width", "2");
      p.setAttribute("stroke-linecap", "round");
      p.setAttribute("marker-end", "url(#arrow)");
      svg.appendChild(p);
    }
    function dot(x, y) {
      var c = document.createElementNS(ns, "circle");
      c.setAttribute("cx", x); c.setAttribute("cy", y); c.setAttribute("r", "3");
      c.setAttribute("fill", "var(--wire)");
      svg.appendChild(c);
    }
    EDGES.forEach(function (e) {
      var a = box(e[0]), b = box(e[1]);
      if (!a || !b) return;
      var x = a.l + a.w / 2, y1 = a.t + a.h + 3, y2 = b.t - 3;
      if (y2 - y1 < 6) return;
      var mid = (y1 + y2) / 2;
      path("M" + x + " " + y1 + " C " + x + " " + mid + ", " + x + " " + mid + ", " + x + " " + y2);
      dot(x, y1);
    });
  }

  /* inspector */
  var panel = document.getElementById("inspector");
  function show(key) {
    var item = INFO[key];
    if (!item || !panel) return;
    panel.querySelector(".k").textContent = item.kind;
    panel.querySelector(".t").textContent = item.title;
    panel.querySelector(".ib").textContent = item.body;
    panel.querySelector(".im").textContent = item.meta || "";
    panel.classList.add("on");
  }
  document.addEventListener("click", function (ev) {
    var host = ev.target.closest ? ev.target.closest("[data-info]") : null;
    if (host) { show(host.getAttribute("data-info")); return; }
    if (panel && !(ev.target.closest && ev.target.closest(".inspector"))) panel.classList.remove("on");
  });
  var close = document.getElementById("insp-close");
  if (close) close.addEventListener("click", function () { panel.classList.remove("on"); });

  /* progressive disclosure */
  function setOpen(block, open) {
    block.classList.toggle("is-open", open);
    var chev = block.querySelector(":scope > .head > .chev, :scope > .rh > .chev");
    if (chev) chev.setAttribute("aria-expanded", open ? "true" : "false");
    setTimeout(draw, 320);
  }
  Array.prototype.forEach.call(document.querySelectorAll(".foldable"), function (block) {
    var head = block.querySelector(":scope > .head, :scope > .rh");
    if (!head) return;
    var chev = head.querySelector(".chev");
    if (chev) chev.setAttribute("aria-expanded", block.classList.contains("is-open") ? "true" : "false");
    head.addEventListener("click", function (ev) {
      if (ev.target.closest("a")) return;
      setOpen(block, !block.classList.contains("is-open"));
    });
  });

  draw();
  window.addEventListener("resize", draw);
  if (window.ResizeObserver) {
    var hostEl = document.getElementById("diagram");
    if (hostEl) new ResizeObserver(function () { draw(); }).observe(hostEl);
  }
  if (document.fonts && document.fonts.ready) document.fonts.ready.then(draw);
})();
"""


# ------------------------------------------------------------------ landing page

HOME_CSS = """
  :lang(ko) { word-break: keep-all; overflow-wrap: anywhere; }
  .grid4 { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; }
  .more { margin-top: 22px; font-size: 15.5px; }
  .more a { color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }
  .cta-row { margin-top: 30px; display: flex; flex-wrap: wrap; gap: 14px 22px; align-items: center; }
  .cta-row .aside-text { color: var(--text-2); font-size: 15px; }
  .seeit {
    display: grid; grid-template-columns: minmax(0, 1.25fr) minmax(0, 1fr);
    gap: 34px; align-items: center; margin-top: 38px;
  }
  .seeit ul { list-style: none; padding: 0; display: grid; gap: 14px; }
  .seeit li b { display: block; font-size: 16.5px; letter-spacing: -.015em; }
  .seeit li span { color: var(--text-2); font-size: 15px; }
  @media (max-width: 980px) {
    .grid4 { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .seeit { grid-template-columns: minmax(0, 1fr); }
  }
  @media (max-width: 640px) {
    .grid4 { grid-template-columns: minmax(0, 1fr); }
    .install code, .qs pre { white-space: pre-wrap; overflow-wrap: anywhere; }
  }
"""


def read_links(links) -> str:
    cards = "\n".join(f'  <a href="{href}"><b>{label}</b><span>{description}</span></a>'
                      for href, label, description in links)
    return f'<div class="grid links">\n{cards}\n</div>'


def render_index(d: dict, lang: str) -> str:
    tr = partial(translate, lang=lang)
    how = page_path("how", lang)
    manual = SITE_URL + page_path("MANUAL", lang)
    faq = SITE_URL + page_path("FAQ", lang)
    permissions = faq + tr("#what-permissions-do-background-workers-have",
                           "#백그라운드-작업자는-어떤-권한을-갖나요")
    headline, emphasis = tr(
        ("Different agents.", "A consistent way of working."),
        ("에이전트가 달라도,", "일하는 방식은 일관되게."),
    )
    lede = tr(
        "Hearting is a layer on top of your agent CLI. It confirms what you mean, hands out the work, "
        "and shows where it stands until it’s done.",
        "하팅은 쓰던 에이전트 CLI 위에 얹어 쓰는 층입니다. 일을 시작하기 전에 뜻을 확인하고, "
        "작업을 나눠 맡기고, 끝날 때까지 어디에 있는지 보여 줍니다.",
    )
    reasons = (
        tr(("Your way", "Confirm the intent before work starts. Corrections and decisions carry across sessions and agents."),
           ("내 방식대로", "일을 시작하기 전에 뜻을 확인합니다. 고쳐 준 것과 정한 것은 기억해 다음 세션과 다른 에이전트에도 이어 줍니다.")),
        tr(("The same everywhere", "All three share the same requests, stages, and checks. "
            "Cheaper models follow your intent in small steps."),
           ("어디서든 같게", "세 에이전트 어디서든 같은 요청, 단계, 검증으로 일합니다. 싼 모델도 작은 걸음으로 뜻을 따라갑니다.")),
        tr(("Across sessions, in view", "Sessions hand off work and launch workers across runtimes. "
            "Follow and steer the work in the panel or Fleet."),
           ("넘나들며, 보이게", "세션끼리 일을 맡기고 어느 쪽으로든 작업자를 띄웁니다. 그 과정이 패널과 Fleet에 보여 언제든 바로잡습니다.")),
        tr(("Sound fundamentals, your own way", "Hearting keeps each field’s fundamentals and leaves the rest to you."),
           ("기본은 단단히, 방식은 자유롭게", "분야마다 꼭 지킬 기본은 지키고, 일을 풀어 가는 방식은 묶어 두지 않습니다.")),
    )
    why_cards = "\n".join(
        f'    <div class="card"><span class="num" aria-hidden="true">{number:02}</span>'
        f'<h3>{title}</h3><p>{description}</p></div>'
        for number, (title, description) in enumerate(reasons, 1)
    )
    steps = (
        (f'{tr("Your words", "말씀")} <small class="example-label">{tr("Example", "예시")}</small>',
         tr("“Implement and test the login API, then leave a change report.”",
            "「로그인 API를 만들고 시험한 뒤 변경 보고를 남겨 줘.」")),
        tr(("Look at what exists", "Start with the code, earlier artifacts, memory, and Git."),
           ("이미 있는 것 살피기", "코드, 앞선 산출물, 기억, Git 기록에 이미 정해진 것을 먼저 찾습니다.")),
        tr(("Set the direction", "A capable model proposes a path and asks when there’s a real choice."),
           ("방향 정하기", "강한 모델이 길을 제안합니다. 정말 고를 것이 있을 때만 묻습니다.")),
        tr(("Owner and workers", "One session keeps the request. Lower-cost workers plan, build, test, and review in small steps."),
           ("주인과 작업자", "한 세션이 요청을 쥐고, 싼 작업자가 계획 · 실행 · 시험 · 검토를 작은 걸음으로 합니다.")),
        tr(("Report", "What changed, what was checked, what remains, and what it cost."),
           ("보고", "무엇이 바뀌었고, 무엇을 확인했고, 무엇이 남았고, 얼마가 들었는지.")),
    )
    pipe = "\n".join(
        f'    <div class="st"><div class="dot" aria-hidden="true">{number}</div>'
        f'<h3>{title}</h3><p>{description}</p></div>'
        for number, (title, description) in enumerate(steps, 1)
    )
    questions = (
        tr(("Is it running?", "See each project’s sessions, current work, and request stages."),
           ("돌고 있나", "프로젝트별 모든 세션과 지금 하는 일, 요청의 단계가 한 줄씩 보입니다.")),
        tr(("Is it stuck?", "Stalled workers stay visible if their parent goes quiet."),
           ("멈췄나", "멈춘 작업자는 멈춘 작업자로 보입니다. 조용해진 부모 세션으로 뭉개지지 않습니다.")),
        tr(("Is it waiting for me?", "See who’s waiting, since when, and for which request. Answer in the panel or Fleet."),
           ("나를 기다리나", "누가, 무엇을, 어느 요청 때문에, 언제부터 기다리는지. 패널이나 Fleet에서 바로 답합니다.")),
    )
    fleet_items = "\n".join(f"        <li><b>{question}</b><span>{answer}</span></li>"
                            for question, answer in questions)
    doctor = "~/.local/bin/hearting runtime doctor \\\n  --runtime all --strict"
    quickstart = (
        (tr("Install", "설치"),
         tr("One line installs Hearting. For Claude Code alone, end it with <code>sh -s -- --runtime claude</code>.",
            "한 줄이면 됩니다. Claude Code만 쓸 때는 끝에 <code>sh -s -- --runtime claude</code>를 붙입니다."),
         INSTALL_CMD),
        (tr("Check", "확인"),
         tr("See which runtimes are enabled and which optional pieces are missing.",
            "무엇이 켜졌는지, 빠진 선택 부품이 무엇인지 알려 줍니다."),
         doctor),
        (tr("Ask", "맡기기"),
         tr("Open an agent CLI in a Git project. Ask for a small change, like fixing a typo and running an existing test.",
            "Git 프로젝트 안에서 에이전트 CLI를 열고 작은 일을 맡겨 봅니다. 오타 하나 고치고 있는 시험 돌리기 같은 것."),
         ""),
        (tr("Watch", "지켜보기"),
         tr("Follow the work in the panel. Press <code>Ctrl+]</code>, then <code>f</code>, to open Fleet in the same window.",
            "세션 옆 패널이 일을 따라갑니다. <code>Ctrl+]</code> 다음 <code>f</code>로 같은 창에서 Fleet을 엽니다."),
         "fleet"),
    )
    quickstart_cards = "\n".join(
        f'    <div class="card"><h3>{title}</h3><p>{description}</p>'
        + (f'<pre>{html.escape(command)}</pre>' if command else "") + "</div>"
        for title, description, command in quickstart
    )
    links = read_links((
        (how, tr("How Hearting works", "하팅은 어떻게 도나"),
         tr("Why it exists, how it’s built, and what we learned.", "왜 있나, 구조, 장치, 지나온 길.")),
        ("fleet.html", tr("Fleet tour", "Fleet 둘러보기"),
         tr("Every screen, and why you can trust it.", "화면 하나하나와, 그것을 믿어도 되는 까닭.")),
        ("map.html", tr("Capability catalog", "능력 목록"),
         tr("Every entry point and stage, with its summary.", "입구와 단계마다 한 줄 요약.")),
        (manual, tr("Manual", "사용 설명서"),
         tr("Install, hand out work, answer, and supervise.", "설치부터 맡기기, 답하기, 감독까지. 웹 페이지로 열립니다.")),
        (faq, tr("FAQ", "자주 묻는 질문"),
         tr("Permissions, cost, usage, and troubleshooting.", "권한, 비용, 사용량, 문제 풀이.")),
        (REPO_URL + "/releases", tr("Releases", "릴리스"),
         tr("Versions, notes, and the installer.", "판, 변경 노트, 설치기.")),
    ))
    runtime_count = d["runtime_total"]
    counts = tr(
        f"{d['cap_total']} capabilities, {d['entry_total']} entry points, "
        f"{'three' if runtime_count == 3 else runtime_count} runtimes.",
        f"능력 {d['cap_total']}종, 입구 {d['entry_total']}개, 런타임 {'셋' if runtime_count == 3 else runtime_count}.",
    )
    seat_alt = tr(
        "A Claude Code conversation and intent card beside the Hearting panel showing the current stage and worker.",
        "패널을 곁에 두고 일하는 Claude Code 세션. 왼쪽은 요청 제한을 맡기는 대화와 의도 카드, 오른쪽은 하팅 패널.",
    )
    overview_alt = tr(
        "Fleet’s overview with every session on the machine, its workers, and questions awaiting an answer.",
        "Fleet 개요 화면: 기계의 모든 세션과 띄운 작업자, 답을 기다리는 질문.",
    )
    copy = html.escape(copy_js("cmd", lang), quote=True)
    body = f"""
<main>
<section class="hero"><div class="wrap">
  <span class="eyebrow"><i></i>{tr("A workflow for Claude Code, Codex, and OpenCode", "Claude Code · Codex · OpenCode 위에 얹는 작업 흐름")}</span>
  <h1>{headline} <span class="grad">{emphasis}</span></h1>
  <p class="lede">{lede}</p>

  <div class="install" id="install">
    <span class="p">$</span>
    <code id="cmd">{INSTALL_CMD}</code>
    <button type="button" onclick="{copy}">{tr("Copy", "복사")}</button>
  </div>
  <p class="fine">Linux {tr("and", "·")} macOS &middot; {tr("checksummed release", "체크섬으로 확인하는 릴리스")} &middot;
    <a href="{REPO_URL}/releases">{tr("release notes", "릴리스 노트")}</a> &middot;
    <a href="#quickstart">{tr("what you need first", "먼저 필요한 것")}</a></p>

  <figure class="hero-shot">
    {shot("seat", eager=True, alt=seat_alt)}
    <figcaption>{tr(
        "The request on the left appears as stages and workers in the panel on the right. Demo data and an illustrative conversation.",
        "패널을 곁에 두고 일하는 세션. 왼쪽에서 일을 맡기면 오른쪽 패널에 단계와 작업자가 보입니다. 데모 데이터이며 대화는 예시입니다."
    )}</figcaption>
  </figure>
</div></section>

<section class="sec" id="why"><div class="wrap">
  <div class="kick">{tr("Why Hearting", "왜 하팅인가")}</div>
  <h2>{tr("The agent can change. Your intent carries through.", "에이전트는 바뀌어도, 맡긴 뜻은 그대로.")}</h2>
  <div class="grid grid4">
{why_cards}
  </div>
  <p class="more"><a href="{how}#why">{tr("Five reasons Hearting exists", "하팅이 있는 까닭 다섯")} &rarr;</a></p>
</div></section>

<section class="sec" id="how"><div class="wrap">
  <div class="kick">{tr("How a request runs", "요청이 지나가는 길")}</div>
  <h2>{tr("Say what you want. Hearting picks the route.", "하고 싶은 것을 말하면, 길은 하팅이 잡습니다.")}</h2>
  <p class="lead">{tr("Describe the outcome in your own words. There are no commands to learn.",
                     "결과를 평소 말로 설명하면 됩니다. 외울 명령 이름이 없습니다.")}</p>
  <div class="pipe">
{pipe}
  </div>
  <div class="fleetband"><span>{tr("<b>The panel and Fleet</b> show each step while it’s running.",
                                   "<b>패널과 Fleet</b>이 위의 모든 걸음을 도는 동안 보여 줍니다.")}</span>
    <a href="#fleet">{tr("See it", "보기")} &rarr;</a></div>
  <div class="cta-row">
    <a class="btn primary" href="{how}">{tr("How Hearting works", "하팅은 어떻게 도나")} &rarr;</a>
    <span class="aside-text">{tr("Small, reversible fixes happen in place and are recorded automatically.",
                                "작고 되돌릴 수 있는 수정은 그 자리에서 고치고, 하팅이 저절로 기록합니다. 구조, 장치, 지나온 길은 한 장에 따로 모았습니다.")}</span>
  </div>
</div></section>

<section class="sec" id="fleet"><div class="wrap">
  <div class="kick">Fleet</div>
  <h2>{tr("When agents work in the background, you shouldn’t have to guess.", "에이전트가 뒤에서 일할 때, 짐작하지 않아도 되게.")}</h2>
  <div class="seeit">
    <figure>{shot("overview", alt=overview_alt)}</figure>
    <div>
      <ul>
{fleet_items}
      </ul>
      <div class="cta-row"><a class="btn" href="fleet.html">{tr("Tour Fleet", "Fleet 둘러보기")} &rarr;</a><span class="cmd"><i>$</i>fleet</span></div>
    </div>
  </div>
</div></section>

<section class="sec" id="quickstart"><div class="wrap">
  <div class="kick">{tr("Quick start", "빠른 시작")}</div>
  <h2>{tr("Four steps from install to a watched task.", "설치에서 지켜보는 첫 일까지 네 걸음.")}</h2>
  <p class="lead">{tr(
      "You need Linux or macOS, Python 3.11+ with PyYAML, Git, <code>curl</code> or <code>wget</code>, "
      "and one signed-in agent CLI. Claude Code alone is enough.",
      "Linux나 macOS, Python 3.11 이상과 PyYAML, Git, <code>curl</code>이나 <code>wget</code>, "
      "그리고 로그인한 에이전트 CLI 하나가 필요합니다. Claude Code 하나만 있어도 됩니다."
  )}</p>
  <div class="grid qs">
{quickstart_cards}
  </div>
  <div class="note"><b>{tr("Read the permissions note first.", "권한 안내를 먼저 읽어 주세요.")}</b>
    {tr("Background Claude Code workers skip permission prompts by default. Sessions you start keep your settings.",
        "백그라운드 Claude Code 작업자는 기본으로 권한 물음 없이 돕니다. 물음에 답할 사람이 없기 때문입니다. 직접 여는 세션은 쓰던 설정 그대로입니다.")}
    <a href="{permissions}">{tr("Permissions in the FAQ", "자주 묻는 질문의 권한 절")} &rarr;</a></div>
</div></section>

<section class="sec" id="deeper"><div class="wrap">
  <div class="kick">{tr("Read more", "더 읽기")}</div>
  <h2>{counts}</h2>
  {links}
</div></section>
</main>
"""
    return page(f"Hearting — {headline} {emphasis}", lede, body, "index", lang=lang, style=HOME_CSS)


# ------------------------------------------------------------------ how it works

HOW_CSS = """
  html[lang="ko"] { word-break: keep-all; overflow-wrap: anywhere; }
  .dochead { padding: 62px 0 0; }
  .dochead h1 { font-size: clamp(32px, 4.6vw, 50px); line-height: 1.1; letter-spacing: -.04em; font-weight: 780; }
  .dochead .lead { margin-top: 18px; max-width: 760px; font-size: 18px; color: var(--text-2); }
  .dochead .meta { margin-top: 14px; font-size: 13.5px; color: var(--text-3); }
  .doc {
    display: grid; grid-template-columns: 216px minmax(0, 1fr);
    gap: 56px; margin-top: 46px; align-items: start;
  }
  .toc {
    position: sticky; top: 84px; padding: 2px 0 2px 16px;
    border-left: 1px solid var(--border-2); font-size: 14.5px;
  }
  .toc b { display: block; font-size: 12.5px; color: var(--text-3); margin-bottom: 8px; }
  .toc ol { margin: 0; padding-left: 22px; color: var(--text-2); }
  .toc li::marker { font-family: var(--font-mono); font-size: 12px; color: var(--accent); }
  .toc a { display: block; padding: 5px 0; }
  .toc a:hover, .src a:hover { text-decoration: underline; text-underline-offset: 3px; }

  .dsec { margin-top: 64px; }
  .dsec:first-child { margin-top: 0; }
  .dsec > h2 { font-size: clamp(24px, 3vw, 32px); line-height: 1.18; letter-spacing: -.03em; font-weight: 760; }
  .dsec > h2 .n { font: 14px var(--font-mono); color: var(--accent); margin-right: 12px; vertical-align: 5px; }
  .dsec > h3 { margin-top: 34px; font-size: 19px; letter-spacing: -.02em; }
  .dsec p { margin-top: 10px; color: var(--text-2); max-width: 780px; }
  .dsec > p.lead { margin-top: 12px; font-size: 17px; }
  .dsec p b, .dsec li b { color: var(--text); font-weight: 650; }
  .dsec code {
    font-size: .88em; background: var(--panel-2); border: 1px solid var(--border);
    border-radius: 5px; padding: 1px 5px; overflow-wrap: anywhere;
  }
  .dsec .src { margin-top: 16px; font-size: 13.5px; color: var(--text-3); }
  .src a { color: var(--accent); }
  .dsec .links, .dsec .split { margin-top: 22px; }

  .cmp { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin-top: 24px; }
  .pane {
    border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--solid);
    padding: 18px 18px 20px; box-shadow: var(--shadow);
  }
  .pane.with { border-color: var(--accent); }
  .pane .ttl { font-size: 13px; font-weight: 700; letter-spacing: .04em; color: var(--text-3); }
  .pane.with .ttl { color: var(--accent); }
  .chain { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 4px; }
  .chain-step { display: inline-flex; align-items: center; gap: 4px; max-width: 100%; }
  .bx {
    border: 1px solid var(--border-2); border-radius: var(--r-sm); padding: 6px 9px;
    font-size: 13.5px; font-weight: 600; background: var(--bg);
  }
  .bx.me { background: var(--primary); color: var(--button-text); border-color: var(--primary); }
  .bx.soft { background: var(--accent-soft); border-color: var(--accent); }
  .bx.ghost { border-style: dashed; color: var(--text-3); }
  .chain .ar { color: var(--text-3); font-size: 13px; }
  .pane .chain { margin-top: 14px; }
  .tags { margin-top: 12px; display: flex; flex-wrap: wrap; gap: 6px; }
  .tags span {
    font-size: 12.5px; padding: 3px 9px; border-radius: 999px;
    background: var(--panel-2); color: var(--text-2);
  }
  .pane ul { margin: 16px 0 0; padding-left: 18px; font-size: 14.5px; color: var(--text-2); }
  .pane li { margin: 5px 0; }

  .claims, .steps { list-style: none; padding: 0; margin: 22px 0 0; display: grid; }
  .claims { counter-reset: claim; gap: 10px; }
  .claims li {
    counter-increment: claim; position: relative; padding: 14px 18px 14px 58px;
    border: 1px solid var(--border); border-radius: var(--r-md); background: var(--panel);
  }
  .claims li::before {
    content: counter(claim, decimal-leading-zero); position: absolute; left: 18px; top: 15px;
    font: 700 13px var(--font-mono); color: var(--accent);
  }
  .claims li b { display: block; font-size: 17px; letter-spacing: -.015em; }
  .claims li span { display: block; margin-top: 3px; color: var(--text-2); font-size: 15px; }
  .steps { counter-reset: step; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px 22px; }
  .steps li { counter-increment: step; position: relative; padding-left: 38px; font-size: 15px; color: var(--text-2); }
  .steps li::before {
    content: counter(step); position: absolute; left: 0; top: 1px;
    width: 26px; height: 26px; border-radius: 50%; border: 1px solid var(--border-2); display: grid; place-items: center;
    font: 700 12.5px var(--font-mono); color: var(--accent); background: var(--solid);
  }
  .steps li b { display: block; font-size: 15.5px; }

  .layers { margin-top: 24px; display: grid; grid-template-columns: minmax(0, 1fr) 168px; gap: 14px; }
  .stack, .layer-asides { display: grid; gap: 8px; }
  .stack .example {
    text-align: center; color: var(--text); padding: 10px;
    border: 1px dashed var(--border-2); border-radius: var(--r-md);
  }
  .layer {
    display: grid; grid-template-columns: 30px minmax(0, 180px) minmax(0, 1fr); gap: 10px; align-items: center;
    border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--solid); padding: 13px 16px;
  }
  .layer .no { font-family: var(--font-mono); font-weight: 700; color: var(--accent); }
  .layer .nm b { display: block; }
  .layer .nm span { display: block; font: 11px var(--font-mono); color: var(--text-3); overflow-wrap: anywhere; }
  .layer .wh { font-size: 14.5px; color: var(--text-2); }
  .layer .three { display: flex; gap: 6px; flex-wrap: wrap; }
  .layer.l4 { background: var(--panel); border-style: dashed; }
  .down { text-align: center; color: var(--text-3); font-size: 13px; line-height: 1; }
  .layer-asides div {
    display: flex; flex-direction: column; justify-content: center; padding: 14px;
    border: 1px solid var(--accent); background: var(--accent-soft); border-radius: var(--r-md);
    font-size: 14px; color: var(--text-2);
  }
  .layer-asides b { color: var(--text); font-size: 15.5px; }
  .dsec #map { margin-top: 28px; }
  .dsec .diagram .rows { grid-template-columns: minmax(0, 1fr); gap: 14px; }
  .dsec .diagram .col.main { order: -1; }
  .dsec .diagram .rail { position: static; }
  .inspector { max-height: 45vh; overflow: auto; overflow-wrap: anywhere; }

  .lanes { margin-top: 24px; display: grid; gap: 10px; }
  .lane {
    display: grid; grid-template-columns: 116px minmax(0, 1fr); gap: 14px; align-items: center;
    border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--solid); padding: 14px 16px;
  }
  .lane .when { font-weight: 700; font-size: 15.5px; }
  .lane .when span { display: block; font-weight: 500; font-size: 12.5px; color: var(--text-3); }
  .tblw {
    margin-top: 16px; overflow-x: auto; border: 1px solid var(--border-2);
    border-radius: var(--r-md); background: var(--solid);
  }
  .tbl { width: 100%; min-width: 520px; border-collapse: collapse; font-size: 14.5px; }
  .tbl th, .tbl td { text-align: left; vertical-align: top; padding: 10px 14px; border-bottom: 1px solid var(--border); }
  .tbl tr:last-child > * { border-bottom: 0; }
  .tbl thead th { font-size: 12.5px; color: var(--text-3); background: var(--panel); }
  .tbl tbody th { font-weight: 650; }
  .tbl td { color: var(--text-2); }

  .legend3 { margin-top: 16px; display: flex; flex-wrap: wrap; gap: 6px 18px; font-size: 13.5px; color: var(--text-2); }
  .legend3 i { display: inline-block; width: 10px; height: 10px; border-radius: 2px; margin-right: 6px; }
  .total { margin-top: 18px; }
  .bar3 { display: flex; height: 10px; border-radius: 999px; overflow: hidden; background: var(--panel-2); }
  .bar3 .runtime, .legend3 .runtime { background: color-mix(in srgb, var(--ok) 55%, var(--text-2)); }
  .bar3 .mixed, .legend3 .mixed { background: var(--secondary); }
  .bar3 .agent, .legend3 .agent { background: color-mix(in srgb, var(--warn) 55%, var(--text-2)); }
  .devs { margin-top: 20px; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  .dev {
    border: 1px solid var(--border-2); border-radius: var(--r-md); background: var(--solid);
    padding: 15px 16px 16px; display: flex; flex-direction: column; gap: 9px;
  }
  .dev .hd { display: flex; align-items: baseline; gap: 8px; }
  .dev .lt { font: 700 13px var(--font-mono); color: var(--accent); }
  .dev h4 { font-size: 15.5px; letter-spacing: -.015em; flex: 1; }
  .dev .ct, .dev .who { font-size: 12px; color: var(--text-3); font-family: var(--font-mono); }
  .dev p { margin: 0; font-size: 13.5px; }

  .tl { margin: 22px 0 0 6px; padding: 0; border-left: 2px solid var(--border-2); list-style: none; }
  .tl li {
    position: relative; padding: 8px 0 12px 22px; display: grid;
    grid-template-columns: 96px minmax(0, 1fr); gap: 12px; font-size: 14.5px; color: var(--text-2);
  }
  .tl li::before {
    content: ""; position: absolute; left: -6px; top: 15px; width: 10px; height: 10px;
    border-radius: 50%; background: var(--bg); border: 2px solid var(--accent);
  }
  .tl b { color: var(--text); font-size: 15px; }
  .tl small { display: block; font: 500 11.5px var(--font-mono); color: var(--text-3); }
  .took { margin-top: 20px; display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 12px; }
  .took div {
    border: 1px solid var(--border); border-radius: var(--r-md); background: var(--panel);
    padding: 14px 15px; font-size: 13.5px; color: var(--text-2);
  }
  .took h4 { font-size: 14.5px; color: var(--text); margin-bottom: 6px; }
  .took p { margin: 0; }

  @media (max-width: 1100px) {
    .doc { grid-template-columns: minmax(0, 1fr); gap: 24px; }
    .toc { position: static; }
  }
  @media (max-width: 980px) {
    .devs, .took { grid-template-columns: repeat(2, minmax(0, 1fr)); }
    .cmp, .steps, .layers { grid-template-columns: minmax(0, 1fr); }
    .layer { grid-template-columns: 30px minmax(0, 1fr); }
    .layer .wh { grid-column: 2; }
  }
  @media (max-width: 640px) {
    .dochead { padding-top: 36px; }
    .devs, .took, .lane { grid-template-columns: minmax(0, 1fr); }
    .dsec .diagram .tier .m { display: none; }
  }
"""


def item_list(css: str, items) -> str:
    rows = "\n".join(f"  <li><b>{title}</b><span>{description}</span></li>" for title, description in items)
    return f'<ol class="{css}" role="list">\n{rows}\n</ol>'


def chain(first: str, *steps, first_style: str = "", first_arrow: str = "&rarr;") -> str:
    boxes = [f'<span class="bx {first_style}">{first}</span>']
    for index, (label, style) in enumerate(steps):
        arrow = first_arrow if index == 0 else "&rarr;"
        boxes.append(f'<span class="chain-step"><span class="ar" aria-hidden="true">{arrow}</span>'
                     f'<span class="bx {style}">{label}</span></span>')
    return f'<div class="chain">{"".join(boxes)}</div>'


def reading_table(heading: str, headings, rows) -> str:
    headers = "".join(f'<th scope="col">{title}</th>' for title in headings)
    entries = "\n".join(
        f'<tr><th scope="row">{key}</th>' + "".join(f"<td>{value}</td>" for value in cells) + "</tr>"
        for key, *cells in rows
    )
    return (f'<div class="tblw" tabindex="0" role="region" aria-labelledby="{heading}">'
            f'<table class="tbl"><thead><tr>{headers}</tr></thead><tbody>\n{entries}\n</tbody></table></div>')


def how_why(lang: str) -> str:
    tr = partial(translate, lang=lang)
    without = chain(tr("You", "나"),
                    (tr("One agent window", "에이전트 창 하나"), ""),
                    (tr("Background work?", "뒤에서 도는 일 ?"), "ghost"),
                    first_style="me", first_arrow="&harr;")
    together = chain(tr("You", "나"),
                     (tr("Confirm", "확인"), "soft"), (tr("Owner", "주인"), ""),
                     (tr("Worker", "작업자"), ""), (tr("Review", "검토"), ""),
                     (tr("Result", "결과"), "soft"), first_style="me")
    reasons = item_list("claims", (
        tr(("Consistent work regardless of agent quality.",
            "Agents vary. Hearting stops work from drifting away from your intent or breaking the flow, so you stay in charge."),
           ("에이전트의 품질과 무관하게 일이 한결같다.",
            "에이전트는 들쭉날쭉합니다. 그래도 뜻에서 벗어나거나 흐름을 깨는 행동은 멈추게 해서, 사용자가 주인으로 남습니다.")),
        tr(("One way of working in any environment.",
            "The agents and resources you have depend on where you work. Cross-runtime support and monitoring give you one way to work."),
           ("어느 환경에서도 한 가지 방식으로 일한다.",
            "일터마다 쓸 수 있는 에이전트와 자원이 다릅니다. 세 하네스를 가리지 않는 것과 지켜보는 도구가 이것을 위해 있습니다.")),
        tr(("A crutch for low-cost agents.",
            "Hearting cannot make a weak model smarter. A capable model settles the intent and plan, then cheaper workers carry it out in small, checked steps. These are frame and dispatch."),
           ("싼 에이전트의 목발이다.",
            "약한 모델을 똑똑하게 만들 수는 없습니다. 대신 강한 모델이 뜻과 계획을 정하고(방향 정하기), 싼 작업자가 확인받으며 작은 걸음으로 합니다(분사). 이 둘이 하팅의 핵심입니다.")),
        tr(("Light on the agent.", "No step should depend on an agent remembering a long procedure or document."),
           ("에이전트가 외울 것을 최소로 한다.", "에이전트가 긴 절차나 문서를 외워야만 도는 것은 만들지 않습니다.")),
        tr(("Existing work first.",
            "Start with what the code, memory, and earlier artifacts already say. The cheaper the agent, the less you can rely on what it happens to know."),
           ("에이전트의 지식보다 이미 있는 것을 먼저 쓴다.",
            "코드, 기억, 앞선 산출물에 이미 정해진 것을 먼저 찾습니다. 싼 에이전트일수록 제 지식이 가장 약합니다.")),
    ))
    return f"""
  <p class="lead">{tr(
      "The agents you can use depend on your workplace, vendor, and model. Working without agents is no longer an option. Hearting gives you one way to work across them.",
      "에이전트는 회사마다, 모델마다, 일터가 주는 것마다 다릅니다. 그래도 에이전트 없이 일하는 것은 이제 선택지가 아닙니다. 하팅은 그 사이에서 일하는 방식을 하나로 지킵니다."
  )}</p>
  <div class="cmp">
    <div class="pane">
      <h3 class="ttl">{tr("Without Hearting", "하팅 없이")}</h3>
      {without}
      <div class="tags"><span>{tr("Memory: per window", "기억: 창마다 따로")}</span>
        <span>{tr("View: that window", "보이는 곳: 그 창뿐")}</span>
        <span>{tr("Completion: check it yourself", "끝났는지: 직접 들여다봄")}</span></div>
      <ul>
        <li>{tr("Intent and decisions live in the conversation. Closing or compacting it can blur them.",
                "뜻과 결정이 그 대화 안에만 있습니다. 창을 닫거나 압축하면 흐려집니다.")}</li>
        <li>{tr("Each agent works differently.", "에이전트마다 일하는 방식이 다릅니다.")}</li>
        <li>{tr("It’s hard to tell if background work is running, stuck, or waiting for you.",
                "뒤에서 도는 일이 살아 있는지, 멈췄는지, 나를 기다리는지 알기 어렵습니다.")}</li>
      </ul>
    </div>
    <div class="pane with">
      <h3 class="ttl">{tr("With Hearting", "하팅과 함께")}</h3>
      {together}
      <div class="tags"><span>{tr("Memory: carries into the next session", "기억: 한 번 한 말이 다음 세션에")}</span>
        <span>{tr("View: panel and Fleet", "보이는 곳: 패널과 Fleet")}</span>
        <span>{tr("Completion: the session gets notified", "끝났는지: 창에 알림")}</span></div>
      <ul>
        <li>{tr("The work follows the same path on any agent.", "어느 에이전트가 앉든 같은 길로 갑니다.")}</li>
        <li>{tr("A capable model settles the intent and plan. Lower-cost workers take the small steps.",
                "강한 모델이 뜻과 계획을 정하고, 싼 작업자가 작은 걸음으로 합니다.")}</li>
        <li>{tr("The results and records stay where you can find them after the conversation is gone.",
                "대화가 사라져도 결과와 기록은 정해진 자리에 남습니다.")}</li>
      </ul>
    </div>
  </div>
  <h3>{tr("Five reasons Hearting exists", "하팅이 있는 까닭 다섯")}</h3>
  {reasons}
  <p class="src">{tr("Written on November 2, 2026", "2026-11-02에 정함")} &middot;
    <a href="{SOURCE_URL}/AGENTS.md"><code>AGENTS.md</code></a></p>
"""


def how_structure(d: dict, lang: str) -> str:
    tr = partial(translate, lang=lang)
    layers = (
        (tr("Shared rules", "공통 뜻"), "core · capabilities · roles",
         tr("The kinds of work, stages, and worker roles are written once for every harness.",
            "모든 하네스가 같이 읽는 규칙. 일의 종류, 단계, 작업자의 역할이 여기 한 번만 적힙니다.")),
        (tr("Adapters", "어댑터"), "adapters/",
         '<span class="three"><span class="bx">Claude Code</span><span class="bx">Codex</span>'
         '<span class="bx">OpenCode</span></span>'),
        (tr("Runtime", "런타임"), "utilities · hooks · tools · loops",
         tr("The code registers work, sends notices, handles memory, draws the views, and installs Hearting. "
            "These parts run without the agent needing to know about them.",
            "등록, 알림, 기억, 화면, 설치를 실제로 하는 코드. 에이전트가 몰라도 도는 부분입니다.")),
        (tr("Local state", "로컬 상태"), tr("On each machine", "기계마다 남는 것"),
         tr("The installed release, user settings, worker registry, memory store, and project artifacts live on the machine.",
            "설치판, 사용자 설정, 작업 등록부, 기억 저장소, 프로젝트의 산출물. 저장소에는 들어가지 않습니다.")),
    )
    stack = "\n".join(
        f'<div class="layer{" l4" if number == "④" else ""}"><span class="no">{number}</span>'
        f'<span class="nm"><b>{name}</b><span>{where}</span></span><span class="wh">{purpose}</span></div>'
        for number, (name, where, purpose) in zip("①②③④", layers)
    )
    notes = item_list("steps", (
        tr(("One place for meaning, one adapter per harness.", "Change the shared rules first, then update the adapters."),
           ("뜻은 한 곳에, 실행은 하네스마다.", "공통 뜻을 먼저 고치고 어댑터가 따라갑니다. 거꾸로 하면 세 하네스가 어긋납니다.")),
        tr(("Adapters translate the rules.", "They turn the shared rules into hooks, settings, and skills for each harness. Most are generated."),
           ("어댑터는 옮기기만 합니다.", "공통 뜻을 각 하네스의 훅, 설정, 스킬로 옮깁니다. 대부분 생성물입니다.")),
        tr(("The runtime keeps the work standing.", "The worker registry, completion notices, memory store, and Fleet live here."),
           ("런타임이 버팀목입니다.", "오래 살아남은 장치(등록부, 끝 알림, 기억 저장소, Fleet)는 모두 여기 있습니다.")),
        tr(("Use the tools that own local state.", "The installer changes the installed release, the runtime changes its records, and <code>mem</code> changes memory."),
           ("로컬 상태는 손으로 고치지 않습니다.", "설치판은 설치기만, 런타임 상태는 런타임만, 기억은 <code>mem</code> 명령으로만 바꿉니다.")),
    ))
    map_title = tr("The seven-layer map", "일곱 층 지도 (영어)")
    partial_support = tr(
        f"The inventory marks {d['limited_mechanisms']} of {d['mechanism_total']} mechanisms as specific to some harnesses.",
        f"목록에서 장치 {d['mechanism_total']}개 가운데 {d['limited_mechanisms']}개는 일부 하네스에만 해당합니다.",
    )
    return f"""
  <p class="lead">{tr(
      "Hearting sits on top of your agent CLI and follows a piece of work from the start through handover. These four layers make it work.",
      "하팅은 에이전트 프로그램을 대신하지 않습니다. 그 위에 얹혀 일의 시작, 진행, 끝, 인계를 붙듭니다. 층은 넷입니다."
  )}</p>
  <div class="layers">
    <div class="stack">
      <div class="example">{tr("“Implement and test the login API, then leave a change report.”", "「로그인 API를 만들고 시험한 뒤 변경 보고를 남겨 줘.」")}
        <small class="example-label">{tr("Example", "예시")}</small></div>
      <div class="down" aria-hidden="true">&darr;</div>
      {stack}
    </div>
    <div class="layer-asides">
      <div><b>{tr("Memory", "기억")}</b>{tr("It runs alongside the layers. All three harnesses read the same store.",
                                             "모든 층 곁에서 돕니다. 저장소 하나를 세 하네스가 같이 읽습니다.")}</div>
      <div><b>{tr("Panel and Fleet", "패널 · Fleet")}</b>{tr("Both draw their view from the records left by the work.",
                                                              "모든 층을 지켜봅니다. 일이 남긴 같은 기록을 읽어 화면에 보입니다.")}</div>
    </div>
  </div>
  {notes}
  <h3 id="map">{map_title}</h3>
  <div lang="en">{build_map(d)}</div>
  <h3>{tr("What the harnesses share, and where they differ", "세 하네스에서 같은 것과 다른 것")}</h3>
  <p>{tr(
      "The same panel, request records, and Fleet views span all three. Codex can use its own queue. "
      "Outside the panel, Claude Code picks up a waiting message on its next turn and OpenCode on its next idle or tool callback. "
      "Hearting tracks when a message was sent and when it arrived.",
      "패널, 요청, Fleet은 셋이 같습니다. Codex는 자체 대기열로 글을 받습니다. "
      "패널이 없으면 Claude Code는 다음 차례에, OpenCode는 다음 유휴 또는 도구 이벤트에 받습니다. "
      "「보냈다」와 「받았다」는 다른 사실이라 따로 확인합니다."
  )} {partial_support}</p>
  <p class="src">{tr("Sources", "정본")} <a href="{SOURCE_URL}/core/LOOP_ENGINEERING.md"><code>core/LOOP_ENGINEERING.md</code></a> &middot;
    <a href="{SITE_URL}INSTALL_LAYOUT.html"><code>docs/INSTALL_LAYOUT.md</code></a></p>
"""


def how_request(lang: str) -> str:
    tr = partial(translate, lang=lang)
    small = chain(tr("Fix it in place", "그 자리에서 고침"),
                  (tr("Check it", "스스로 확인"), ""),
                  (tr("Runtime records it", "런타임이 저절로 기록"), "soft"))
    tracked = chain(tr("Confirm the start", "시작 확인"),
                    (tr("Owner", "주인"), ""), (tr("Worker", "작업자"), ""), (tr("Review", "검토"), ""),
                    (tr("Result saved", "결과가 남음"), "soft"), (tr("Notice", "끝 알림"), ""),
                    (tr("Report", "보고"), ""), first_style="soft")
    shapes = reading_table("shapes", tr(("Form", "When", "What it opens"), ("모양", "언제", "무엇이 생기나")), (
        tr(("<code>direct</code> In place", "One small, reversible change in the current worktree.",
            "The runtime records the changed files and commands at the end of the turn."),
           ("<code>direct</code> 그 자리에서", "지금 작업 폴더에서 되돌릴 수 있는 작은 결과 하나",
            "절차 없음. 차례가 끝나면 런타임이 바뀐 파일과 돌린 명령을 일지에 적습니다")),
        tr(("<code>unit</code> One job", "One bounded task, such as a lookup, review, or check.", "One worker. A read-only unit leaves source alone."),
           ("<code>unit</code> 단위 작업", "읽기 조사, 검토, 확인 하나.", "작업자 하나. 읽기 전용 단위 작업은 소스를 고치지 않습니다.")),
        tr(("<code>solo</code> One owner", "Work one session can make and check.", "One owner. The intensity determines which reviews join."),
           ("<code>solo</code> 주인 하나", "한 세션이 만들고 확인할 수 있는 일", "주인 세션 하나. 강도에 따라 검토가 붙습니다")),
        tr(("<code>team</code> Staged work", "Work that calls for separate stages.",
            "The owner calls workers for the plan, plan review, implementation, implementation review and tests, and report."),
           ("<code>team</code> 단계별", "한 세션에 안 들어가는 일",
            "주인이 단계 그림대로 작업자를 부릅니다(계획 → 계획 검토 → 실행 → 구현 검토 · 시험 → 보고)")),
    ))
    steps = item_list("steps", (
        tr(("Your words come in.", "The session gets a memory summary when it opens. A new prompt can bring up to two relevant memory candidates. A session taking over can also receive a work card."),
           ("말씀이 들어온다", "새 창에는 기억 요약이 들어옵니다. 말씀마다 관련 기억 후보가 둘까지 들어오고, 이어받은 창이면 작업 카드도 받습니다.")),
        tr(("Choose the form and intensity.", "When the direction needs settling, capable models propose a path. Two separate proposals are the default when the route calls for a pair."),
           ("모양과 강도를 고른다", "방향부터 정해야 하면 강한 모델이 길을 제안합니다. 두 갈래로 여는 경우에는 안을 따로 냅니다.")),
        tr(("Confirm the start.", "When the work calls for a decision, the card shows the intent, scope, exclusions, and finish line. You can proceed, edit, or stop."),
           ("시작을 확인한다", "시작 전에 고를 것이 있으면 의도, 범위, 안 할 것, 끝나는 조건을 카드로 보이고 진행 · 수정 · 중단을 받습니다.")),
        tr(("Choose who does it.", "Shared rules name a model budget. Your settings choose the actual model."),
           ("누가 할지 고른다", "규칙에는 모델 이름이 아니라 예산 이름만 씁니다. 실제 모델은 사용자 파일이 정합니다.")),
        tr(("It runs in the background.", "Dispatched code work uses a separate worktree. The worker leaves its result in a file and returns a three-line summary."),
           ("뒤에서 돈다", "소스를 고치는 일은 따로 낸 작업 폴더에서. 작업자는 결과를 파일로 남기고 세 줄로 답합니다.")),
        tr(("An independent worker reviews when called for.", "Hearting looks for a different model. The same owner gathers and fixes any blocking findings."),
           ("따로 뜬 실행이 검토한다", "독립 검토가 필요한 경우 만든 쪽과 다른 모델을 찾습니다. 막는 지적은 같은 주인이 모아 고칩니다.")),
        tr(("The result stays.", "Code goes in the repository, the record in <code>.agent_reports/</code>. A later session can find it after the conversation is gone."),
           ("결과가 남는다", "코드는 저장소에, 기록은 <code>.agent_reports/</code>에. 대화가 사라져도 다음 세션이 찾습니다.")),
        tr(("The completion notice arrives.", "A supported delivery path can wake an idle session. If the agent is busy, the notice waits for its next delivery point."),
           ("끝 알림이 닿는다", "깨울 수 있는 쉬는 창은 알림을 바로 받습니다. 일하는 중이면 다음 전달 지점에 받습니다.")),
        tr(("Interrupted work can continue.", "Rate limits can pause work. The runtime keeps records so it can replace a failed worker or recover work after a reboot."),
           ("길에서 생긴 일도 받는다", "한도에 걸리면 기다렸다 이을 수 있습니다. 작업자가 멈추거나 기계가 다시 켜져도 런타임은 남은 기록을 보고 이을 수 있습니다.")),
        tr(("A growing session tidies up.", "It saves a work card, compacts, and picks up the thread. Ask for a handover to continue in a new window."),
           ("창이 커지면 정리한다", "작업 카드를 쓰고 압축한 뒤 스스로 이어 갑니다. 「인계」 한마디면 새 창이 이어받습니다.")),
    ))
    card_fields = (
        tr(("Your words", "“The login API in the spec isn’t built yet. Build it with tests.”"),
           ("말씀", "「명세에 있는 로그인 API가 아직 없어. 시험까지 만들어 줘」")),
        tr(("Intent", "Implement and test the login API, then leave a change report."),
           ("의도", "로그인 API를 만들고 시험한 뒤 변경 보고를 남긴다")),
        (tr("Scope", "범위"), "src/auth/**, tests/auth/**"),
        tr(("Excludes", "Schema and migration changes."), ("안 할 것", "스키마 · 마이그레이션 변경 없음")),
        tr(("Done", "Tests pass and the change report is written."), ("끝", "시험 통과, 변경 보고 작성")),
    )
    card = "\n".join(f'<div class="rrow"><span class="rk">{key}</span><span class="rv">{value}</span></div>'
                     for key, value in card_fields)
    return f"""
  <p class="lead">{tr("When a request comes in, the session sorts out its size and intent. Then it takes one of two paths.",
                     "말씀이 들어오면 창이 크기와 뜻을 가릅니다. 길은 둘입니다.")}</p>
  <div class="lanes">
    <div class="lane"><div class="when">{tr("Small fix", "작으면")}<span>{tr("One reversible change", "되돌릴 수 있는 한 가지")}</span></div>
      {small}</div>
    <div class="lane"><div class="when">{tr("Tracked work", "일이면")}<span>{tr("Opens a route", "route를 엽니다")}</span></div>
      {tracked}</div>
  </div>

  <h3 id="shapes">{tr("The size of the work sets its form", "일의 크기가 모양을 정합니다")}</h3>
  {shapes}
  <h3>{tr("Risk sets the depth of review", "위험이 검토의 두께를 정합니다")}</h3>
  <div class="ladder2"><span class="first">{tr("Small fix", "작은 수정")}</span><span>quick</span><span>standard</span>
    <span>strong</span><span>thorough</span><span class="top">adversarial</span></div>
  <p>{tr(
      "At <code>quick</code>, the team that did the work checks it. In a code route, independent review starts at <code>standard</code>. "
      "Higher intensities can add reviews and independent tests. Irreversible or external changes get closer scrutiny.",
      "<code>quick</code>은 만든 쪽이 스스로 확인합니다. 코드 작업은 <code>standard</code>부터 독립 검토가 붙고, "
      "위로 갈수록 검토와 독립 시험이 늘어납니다. 되돌릴 수 없거나 밖으로 나가는 일은 더 엄하게 봅니다."
  )}</p>

  <h3>{tr("Step by step", "차례대로")}</h3>
  {steps}
  <div class="split">
    <div class="rcard">
      <div class="rh">{tr("One card to answer", "답하는 카드는 이것 하나")}</div>
      {card}
      <div class="rops">
        <span class="rop on">{tr("Proceed", "진행")}</span><span class="rop">{tr("Edit", "수정")}</span>
        <span class="rop">{tr("Stop", "중단")}</span><span class="rnote">{tr("Example card", "예시 카드")}</span>
      </div>
    </div>
    <div>
      <h3>{tr("When there’s no card", "카드가 없는 것")}</h3>
      <p class="t">{tr("Reading, status checks, explanations, and tiny fixes in place. When you’ve already approved the route and scope, Hearting carries that decision forward.",
                        "읽기, 현황, 설명, 그 자리에서 하는 작은 수정. 같은 길과 범위를 이미 승인했으면 다시 묻지 않습니다.")}</p>
      <p class="t">{tr("Irreversible work, changes to outside state, and deployments require approval.",
                        "되돌릴 수 없는 일, 밖의 상태를 바꾸는 일, 배포는 언제나 승인을 받습니다.")}</p>
    </div>
  </div>
  <p class="src">{tr("Sources", "정본")} <a href="{SOURCE_URL}/core/WORKFLOW.md"><code>core/WORKFLOW.md</code></a> §0.2–0.6 &middot;
    <a href="{SOURCE_URL}/core/CONVENTIONS.md"><code>core/CONVENTIONS.md</code></a> §1–2</p>
"""


# The inventory's "기억" column measures what the agent has to remember to do.
MECHANISM_TYPES = (
    ("런타임", "runtime", "Runtime"),
    ("섞임", "mixed", "Shared"),
    ("기억", "agent", "Agent"),
)


def mechanism_bar(counts: Counter) -> str:
    segments = "".join(
        f'<i class="{css}" style="flex-grow:{counts[key]}"></i>'
        for key, css, _ in MECHANISM_TYPES if counts[key]
    )
    return f'<div class="bar3" aria-hidden="true">{segments}</div>'


def how_mechanisms(d: dict, lang: str) -> str:
    tr = partial(translate, lang=lang)
    group_copy = {
        "A": tr(("Starting work", "Small fixes in place, one owner for clear work, and a frame and start card when a choice is needed."),
                ("말씀을 받아 일을 시작하기", "작은 일은 그 자리에서, 분명한 일은 주인 하나로, 뜻이 여럿이면 방향 정하기, 시작 카드.")),
        "B": tr(("Protecting the repository", "Protect the installed release from edits, show where to make a change, and use separate worktrees."),
                ("저장소를 지키기", "설치판 편집을 막고 고칠 곳을 알려 줌, 따로 낸 작업 폴더에서 만들기.")),
        "C": tr(("Running work and notices", "Completion notices, continuing after limits or a reboot, and independent model review."),
                ("도는 작업과 알림", "끝 알림, 한도 뒤 이어가기, 다른 모델의 검토, 재부팅 뒤 이어가기.")),
        "D": tr(("Asking and answering", "Register a question and answer it in the panel. Approval requires an answer."),
                ("사용자에게 묻고 답 받기", "하팅 질문으로 등록, 패널에서 고른 답이 창에 닿음, 답이 없으면 승인이 아님.")),
        "E": tr(("Replies and handover", "Use the person’s language, answer first, verify before calling it done, and hand over readable pages."),
                ("답하는 말과 결과 건네기", "사용자의 말로, 답 먼저 짧게, 확인 뒤에 「끝났다」, 페이지 건네기.")),
        "F": tr(("Memory", "A summary for a new session, up to two candidates per prompt, saved corrections, and optional sync across machines."),
                ("기억", "새 창에 기억 요약, 말씀마다 후보 둘까지, 고쳐 준 말 남기기, 기기 사이에 합치기.")),
        "G": tr(("Tidying and continuing", "A notice when context grows, a work card after compaction, handover, and recovery on another host."),
                ("창 정리와 이어가기", "창이 커지면 알림, 카드 쓰고 압축 뒤 이어가기, 「인계」, 다른 서버에서 다시 열기.")),
        "H": tr(("Working across sessions", "Deliver messages, track requests and replies, and check in on sessions under supervision."),
                ("세션끼리 주고받기", "세션 사이에 글 보내기, 번호 붙은 요청과 답, 감독의 정기 점검.")),
        "I": tr(("Seeing the work", "Current work in Fleet, workers, questions and usage in the panel, and the goal in the header."),
                ("화면으로 보기", "Fleet에 창마다 지금 하는 일, 패널에 도는 작업 · 질문 · 사용량, 목표가 머리글로.")),
        "J": tr(("Records, artifacts, and experiments", "Automatic records of small fixes, artifacts filed by topic, and one backlog."),
                ("기록 · 산출물 · 실험", "작은 고침의 자동 기록, 산출물이 주제 폴더로, 백로그 한 곳.")),
        "K": tr(("Installing and scheduled work", "One release across enabled harnesses, with overnight reports ready in the morning."),
                ("설치와 정기 일", "켜 둔 하네스에 같은 판이 깔림, 밤 점검 보고가 아침에.")),
    }
    totals = Counter()
    cards = []
    runtime_groups = []
    agent_groups = []
    for group, counts in sorted(d["mechanisms"].items()):
        totals.update(counts)
        total = sum(counts.values())
        if counts["런타임"] * 2 > total:
            runtime_groups.append(html.escape(group))
        if counts["기억"] * 2 > total:
            agent_groups.append(html.escape(group))
        title, examples = group_copy.get(group, (html.escape(d["mechanism_titles"][group]), ""))
        detail = f"<p>{examples}</p>" if examples else ""
        labels = " · ".join(f"{tr(en, ko)} {counts[ko]}" for ko, _, en in MECHANISM_TYPES if counts[ko])
        cards.append(f'<div class="dev"><div class="hd"><span class="lt">{html.escape(group)}</span><h4>{title}</h4>'
                     f'<span class="ct">{total}</span></div>{mechanism_bar(counts)}'
                     f'{detail}<span class="who">{labels}</span></div>')
    reading = []
    if runtime_groups:
        reading.append(tr(
            f"The runtime handles most of the work in {', '.join(runtime_groups)}.",
            f"초록이 많은 묶음({' · '.join(runtime_groups)})은 런타임이 하는 일이 많습니다.",
        ))
    if agent_groups:
        reading.append(tr(
            f"Groups {', '.join(agent_groups)} rely more on the agent following the rules.",
            f"주황이 많은 묶음({' · '.join(agent_groups)})은 에이전트가 규칙을 따르는 데 더 많이 기대고 있습니다.",
        ))
    guide_title = tr("Reading the bars.", "읽는 법.")
    guide = f'<p><b>{guide_title}</b> {" ".join(reading)}</p>' if reading else ""
    legend = "\n".join(
        f'<span><i class="{css}" aria-hidden="true"></i>{label} {totals[key]} — {description}</span>'
        for (key, css, _), (label, description) in zip(MECHANISM_TYPES, (
            tr(("Runtime", "the code does it"), ("런타임", "코드가 합니다")),
            tr(("Shared", "the code and agent work together"), ("섞임", "둘이 함께")),
            tr(("Agent", "the agent has to follow the rule"), ("에이전트 몫(기억)", "에이전트가 규칙을 읽고 따라야 합니다")),
        ))
    )
    pieces = reading_table("building-blocks", tr(("Piece", "What it does", "Where to find it"), ("물건", "하는 일", "사람이 쓰는 입구")), (
        tr(("Routes and worker registry", "Each request has a route. The registry records the status of each attempt.", "Fleet’s <b>ROUTES</b>"),
           ("route와 작업 등록부", "일마다 번호가 붙고, 실행 시도마다 상태가 한 줄씩 남습니다", "Fleet의 <b>ROUTES</b>")),
        tr(("Questions and panel", "Decisions collect in one place. Your answer reaches the session that asked.", "Press <b>Ctrl+]</b> in a session"),
           ("질문과 패널", "사람이 정할 것이 한 곳에 모이고, 답이 물은 창에 닿습니다", "세션에서 <b>Ctrl+]</b>")),
        tr(("Memory", "Saves your words and decisions and brings them back when a session opens or work begins.", "<code>mem recall</code> or <b>MEM</b> in the panel"),
           ("기억", "말씀과 결정을 적어 두고, 세션을 열 때와 일에 들어갈 때 꺼내 줍니다", "<code>mem recall</code>, 패널의 <b>MEM</b>")),
        tr(("Work card and handover", "Carries the original intent and remaining work through compaction or to another host.", "Ask for a handover"),
           ("작업 카드와 이어받기", "창이 압축되거나 서버가 바뀌어도 원래 목표와 남은 일을 넘깁니다", "「인계」라고 말합니다")),
        tr(("Peer messages and supervision", "Notices, numbered requests and reports, supervision, and discussion.", "Tell the agent which session should take the work"),
           ("세션 간 글과 감독", "알림, 번호 붙은 요청과 보고, 감독 관계, 토론", "에이전트에게 어느 세션에 맡길지 말합니다")),
        tr(("Fleet and the panel", "Shows where your work stands.", "<code>fleet</code> or the panel beside the session"),
           ("Fleet과 패널", "맡긴 일이 지금 어디에 있는지 봅니다", "<code>fleet</code>, 세션 옆 패널")),
    ))
    lead = tr(
        f"The inventory has {d['mechanism_total']} rows in {len(cards)} groups. Each row says who does the work.",
        f"하팅이 하려는 일을 한 줄씩 적으면 {d['mechanism_total']}줄, "
        f"{'열한' if len(cards) == 11 else str(len(cards))} 묶음입니다. 줄마다 누가 하는지가 적혀 있습니다.",
    )
    cards_html = "\n".join(cards)
    return f"""
  <p class="lead">{lead}</p>
  <div class="total">
    {mechanism_bar(totals)}
    <div class="legend3">{legend}</div>
  </div>
  <div class="devs">
    {cards_html}
  </div>
  {guide}
  <h3 id="building-blocks">{tr("Six pieces the work rests on", "뼈대가 되는 물건 여섯")}</h3>
  {pieces}
  <p class="src">{tr("Inventory", "목록의 정본")} <a href="{SOURCE_URL}/loops/drill/mechanisms.tsv"><code>loops/drill/mechanisms.tsv</code></a></p>
"""


def how_history(d: dict, lang: str) -> str:
    tr = partial(translate, lang=lang)
    milestones = (
        (tr("Mar", "3월"), "2026-03-19",
         tr("First commit. Skills, agents, and settings for Claude Code.", "첫 커밋. Claude Code용 스킬, 에이전트, 설정 모음.")),
        (tr("Jun", "6월"), "",
         tr("Separate worktrees, background dispatch, and a worker registry. One memory store. Codex and OpenCode adapters.",
            "따로 낸 작업 폴더, 백그라운드 분사, 작업 등록부. 기억을 저장소 하나로. Codex · OpenCode 어댑터.")),
        (tr("Jul", "7월"), "v1.0 · v2.0",
         tr("Fleet, staged dispatch, the installer and releases, and automatic completion notices.",
            "Fleet 화면, 단계별 분사, 설치기와 릴리스, 끝 알림 자동화.")),
        (tr("Sep", "9월"), "",
         tr("Messages and supervision across windows, approval of the direction, and the development principles. <b>Most blocking hooks were removed.</b>",
            "창 사이 글과 감독, 방향을 사람이 승인, 개발 철학 문서. <b>차단 훅 대부분을 걷어 냄.</b>")),
        (tr("Oct", "10월"), "v3.0",
         tr("Session tidying, routes centered on framing, one entry point through <code>hearting run</code>, and three standing goals.",
            "창 정리, 방향 정하기 중심의 route, <code>hearting run</code> 한 입구, 늘 겨누는 목표 셋.")),
        (tr("Nov", "11월"), "v4.0",
         tr("<b>Five reasons Hearting exists.</b> Intent carried to the worker, automatic records of small fixes, the panel, and unit work.",
            "<b>하팅이 있는 까닭 다섯.</b> 의도를 작업자까지 싣기, 작은 고침의 자동 기록, 패널과 질문판, 단위 작업.")),
        (tr("Dec", "12월"), "",
         tr("Interviews and discussion, handing over pages, recovering work on another host, "
            f"goal documents, and a behavior testbed with a {d['mechanism_total']}-row inventory.",
            "면담과 토론, 페이지 건네기, 서버가 죽어도 다른 서버에서 복구, "
            f"목표 글, 행동 시험장과 장치 목록 {d['mechanism_total']}줄.")),
    )
    timeline = "\n".join(
        f"<li><b>{month}" + (f"<small>{version}</small>" if version else "") + f"</b><span>{event}</span></li>"
        for month, version, event in milestones
    )

    # Representative changes, each tied to an actual removal in the history.
    removals = (
        ("8a41aa06b", tr("Blocking gates", "막는 장치"),
         tr("The write hooks often stopped ordinary work. Two safeguards from that change protect the installed release and the shared checkout.",
            "쓰기 차단 훅은 정상 일을 자주 막았습니다. 그때 설치판 편집과 공유 작업 폴더 편집을 막는 둘을 남겼습니다.")),
        ("92752dc47", tr("Rules repeated in text", "글로 시킨 규칙"),
         tr("The line about which language to answer in was dropped from each prompt. It added text without a measured benefit.",
            "입력마다 붙이던 「답하는 언어」 줄을 걷었습니다. 효과를 확인하지 못했고 글만 늘었습니다.")),
        ("c30650db5", tr("Guessing intent", "뜻을 대신 짐작한 것"),
         tr("Matching words in a worker’s reply misfiled why work had stopped. The classifier was removed.",
            "작업자 답의 낱말로 일을 막은 까닭을 짐작하니 잘못 분류됐습니다. 그 분류를 걷었습니다.")),
        ("80d477c40", tr("Duplicated structure", "겹친 구조"),
         tr("Copies in adapters could drift apart. Fleet now uses a projection from the shared source.",
            "어댑터 안의 사본은 서로 다르게 바뀌어 어긋났습니다. Fleet은 공통 원본에서 옮겨 싣습니다.")),
    )
    retired = "\n".join(
        f'<div><h4>{title}</h4><p>{description}</p><p class="src">'
        f'<a href="{REPO_URL}/commit/{commit}">{tr("Change", "변경 기록")}</a></p></div>'
        for commit, title, description in removals
    )
    lessons = item_list("claims", (
        tr(("Let ordinary work through.", "The runtime can record and notify in the background. Count false stops and missed problems in real records before adding a blocking rule."),
           ("정상 일은 통과시킨다.", "통과시키고, 런타임이 뒤에서 기록하고 알립니다. 막는 장치는 헛되이 멈추는 수와 놓치는 수를 실제 기록에 대어 센 뒤에 정합니다.")),
        tr(("Measure whether a rule gets used.", "If it doesn’t, remove it."), ("글을 더하기 전에 쓰이는지 잰다.", "안 쓰이면 걷습니다.")),
        tr(("The model judges intent. The runtime records, delivers, and protects.", "Word lists and thresholds did a poor job of guessing intent."),
           ("뜻은 모델이 판단하고, 런타임은 기록 · 전달 · 보호를 맡는다.", "낱말이나 문턱으로 뜻을 짐작하는 자동 판단은 틀렸습니다.")),
        tr(("Keep the meaning in one place.", "Copies drift."), ("뜻은 한 곳에 둔다.", "사본은 어긋납니다.")),
        tr(("The parts that last work without the agent thinking about them.", "The registry, completion notices, shared memory, worktrees, and Fleet."),
           ("오래 살아남은 것은 에이전트가 몰라도 되는 것이다.", "등록부, 끝 알림, 기억 저장소, 작업 폴더 나누기, Fleet.")),
    ))
    # Counted on the v4.184.17 main snapshot. No git history is required to render the pages.
    return f"""
  <p class="lead">{tr(
      "14,197 commits and 2,020 version tags as of December 28, 2026. We keep this history to avoid rebuilding what we’ve already tried.",
      "커밋 14,197개, 판 번호 태그 2,020개(2026-12-28 기준). 같은 것을 다시 만들지 않으려고 적습니다."
  )}</p>
  <ol class="tl" role="list">
    {timeline}
  </ol>
  <h3>{tr("What we added and then removed", "넣었다가 거둔 것")}</h3>
  <div class="took">
    {retired}
  </div>
  <h3>{tr("What came out of it", "거기서 나온 것")}</h3>
  {lessons}
"""


def render_how(d: dict, lang: str) -> str:
    tr = partial(translate, lang=lang)
    name = tr("How Hearting works", "하팅은 어떻게 도나")
    lede = tr(
        "Why Hearting exists, how it’s built, how a request runs, and what we’ve learned along the way. "
        "Each section points to the source for the details.",
        "하팅이 있는 까닭, 구조, 요청이 지나가는 길, 장치, 지나온 길을 한 장에 모았습니다. "
        "규칙의 정본은 각 절 끝에 적은 문서이고, 이 장은 길만 잡습니다.",
    )
    further_reading = read_links((
        (SITE_URL + page_path("MANUAL", lang), tr("Manual", "사용 설명서"),
         tr("Install, hand out work, answer, and supervise.", "설치부터 맡기기, 답하기, 감독까지.")),
        ("map.html", tr("Capability catalog", "능력 목록"),
         tr("Every entry point and stage, with its summary.", "입구와 단계마다 한 줄 요약.")),
        (SOURCE_URL + "/AGENTS.md#the-standard-before-detailed-procedure", tr("Changing Hearting", "하팅을 고칠 때"),
         tr("The standard to apply before changing the harness.", "손대기 전에 볼 기준과 차례.")),
        (SOURCE_URL + "/AGENTS.md#why-hearting-exists", tr("Purpose and maintenance principles", "목적과 유지 원칙"),
         tr("The reasons Hearting exists and how it is maintained.", "<code>AGENTS.md</code> — 까닭 다섯과 고칠 때의 기준.")),
        (SOURCE_URL + "/core/LOOP_ENGINEERING.md", tr("Development principles", "개발 철학"),
         "<code>core/LOOP_ENGINEERING.md</code>"),
        (SOURCE_URL + "/core/WORKFLOW.md", tr("Workflow reference", "작업 흐름의 정본"),
         "<code>core/WORKFLOW.md</code>"),
    ))
    groups = len(d["mechanisms"])
    sections = (
        ("why", tr("Why it exists", "왜 있나"), how_why(lang)),
        ("build", tr("Structure", "구조"), how_structure(d, lang)),
        ("path", tr("How a request runs", "요청 하나가 지나가는 길"), how_request(lang)),
        ("devices", tr(f"{'Eleven' if groups == 11 else groups} groups of mechanisms",
                       f"장치 묶음 {'열하나' if groups == 11 else groups}"), how_mechanisms(d, lang)),
        ("history", tr("How we got here", "지나온 길"), how_history(d, lang)),
        ("more", tr("Read more", "더 읽기"), further_reading),
    )
    toc = "\n".join(f'  <li><a href="#{key}">{title}</a></li>' for key, title, _ in sections)
    content = "\n".join(
        f'<section class="dsec" id="{key}">\n'
        f'  <h2><span class="n" aria-hidden="true">{number}</span>{title}</h2>\n{section}\n</section>'
        for number, (key, title, section) in enumerate(sections, 1)
    )
    body = f"""
<main><div class="wrap">
  <div class="dochead">
    <div class="kick">{name}</div>
    <h1>{tr("Why it exists and how it works.", "왜 있고, 어떻게 도는가.")}</h1>
    <p class="lead">{lede}</p>
    <p class="meta">{tr("Based on v4.184.17 · For people using or changing Hearting", "기준 판 v4.184.17 · 하팅을 쓰는 사람과 고치는 세션이 함께 읽습니다")}</p>
  </div>
  <div class="doc">
    <nav class="toc" aria-labelledby="toc-title">
      <b id="toc-title">{tr("On this page", "이 장에서")}</b>
      <ol>
        {toc}
      </ol>
    </nav>
    <div>
      {content}
    </div>
  </div>
</div></main>

<div class="inspector" id="inspector" lang="en" role="dialog" aria-label="Layer details" aria-live="polite">
  <div class="ih"><span class="k"></span><span class="t"></span>
    <button id="insp-close" type="button" aria-label="Close">&times;</button></div>
  <div class="ib"></div>
  <div class="im"></div>
</div>
"""
    info = json.dumps(build_info(d), ensure_ascii=False).replace("</", "<\\/")
    scripts = f'<script type="application/json" id="info-data">{info}</script>\n<script>{MAP_JS}</script>'
    return page(f"{name} — Hearting", lede, body, "how", lang=lang, style=HOW_CSS, scripts=scripts)


# ------------------------------------------------------------------- guided tour

TOUR_CSS = """
  .tv-hero { padding-top: 56px; }
  .tv-hero h1 {
    max-width: 860px; font-size: clamp(32px, 4.6vw, 52px); line-height: 1.1;
    letter-spacing: -.04em; font-weight: 780; text-wrap: balance;
  }
  .tv-lede { margin-top: 16px; max-width: 720px; font-size: 18px; line-height: 1.65; color: var(--text-2); }
  .tv-rail { margin-top: 26px; display: flex; flex-wrap: wrap; gap: 8px; }
  .tv-rail a {
    display: inline-flex; align-items: center; gap: 8px; font-size: 14px; font-weight: 600;
    color: var(--text-2); border: 1px solid var(--border); border-radius: 999px;
    padding: 6px 13px 6px 7px; background: var(--panel);
  }
  .tv-rail a:hover, .tv-end a:hover { color: var(--text); border-color: var(--border-2); }
  .tv-no {
    display: inline-grid; place-items: center; width: 34px; height: 34px; border-radius: 50%;
    background: var(--primary); color: var(--button-text); font-weight: 780; font-size: 15px;
  }
  .tv-rail .tv-no { width: 22px; height: 22px; font-size: 12px; }

  .tv-steps { margin-top: 38px; }
  .tv-step {
    display: grid; grid-template-columns: minmax(0, 330px) minmax(0, 1fr); gap: 40px;
    align-items: start; padding: 46px 0; border-top: 1px solid var(--border);
  }
  .tv-copy { position: sticky; top: 84px; }
  .tv-copy h2 {
    margin-top: 14px; font-size: 26px; line-height: 1.2; letter-spacing: -.03em;
    font-weight: 760; text-wrap: balance;
  }
  .tv-copy p { margin-top: 12px; line-height: 1.7; color: var(--text-2); }
  .tv-action, .tv-three li {
    border: 1px solid var(--border); border-radius: var(--r-md); background: var(--panel); padding: 12px 14px;
  }
  .tv-action { margin-top: 16px; display: grid; gap: 4px; font-size: 15px; }
  .tv-action dt { font-size: 12px; font-weight: 700; letter-spacing: .08em; color: var(--accent); }
  .tv-action dd { font-weight: 680; }

  /* Keep the terminal palette constant in both page themes. */
  .tv-screen {
    --tv-ink: #C4CCDD; --tv-dim: #929EB7; --tv-accent: #DEB393; --tv-rule: rgba(255,255,255,.10);
    background: var(--term-bg); color: var(--tv-ink); border-radius: 14px;
    box-shadow: var(--shot-shadow); font: 13px/1.7 var(--font-mono); overflow: hidden; overflow-wrap: anywhere;
  }
  .tv-bar {
    display: flex; align-items: center; gap: 8px; padding: 9px 14px;
    border-bottom: 1px solid var(--tv-rule); color: var(--tv-dim); font-size: 12px;
  }
  .tv-dots {
    flex: 0 0 9px; height: 9px; margin-right: 32px; border-radius: 50%;
    background: #2A3042; box-shadow: 15px 0 #2A3042, 30px 0 #2A3042;
  }
  .tv-columns { display: grid; grid-template-columns: minmax(0, 1fr) min(37%, 262px); }
  .tv-main { min-width: 0; padding: 16px 18px 20px; }
  .tv-side { padding: 14px 14px 18px; border-left: 1px solid var(--tv-rule); font-size: 12px; line-height: 1.65; }
  .tv-block + .tv-block { margin-top: 10px; }
  .tv-me { color: #F2F5FB; font-weight: 650; }
  .tv-dim { color: var(--tv-dim); }
  .tv-ok { color: var(--ok); }
  .tv-warn { color: var(--warn); }
  .tv-highlight { color: var(--tv-accent); }
  .tv-side-title { color: var(--tv-dim); letter-spacing: .08em; font-size: 11px; margin-bottom: 4px; }
  .tv-box {
    margin-top: 10px; border: 1px solid rgba(222,179,147,.45); border-radius: var(--r-sm); padding: 10px 12px;
  }
  .tv-box-title { color: var(--tv-accent); font-weight: 650; margin-bottom: 4px; }
  .tv-fields { display: grid; grid-template-columns: 7em minmax(0, 1fr); gap: 4px 12px; }
  .tv-fields dt { color: var(--tv-dim); }
  .tv-picks { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
  .tv-picks b { font-weight: 650; border: 1px solid var(--tv-rule); border-radius: 999px; padding: 2px 12px; }
  .tv-picks .tv-selected { background: var(--tv-accent); color: #291C14; border-color: transparent; }
  .tv-caption { margin-top: 10px; }

  .tv-three {
    margin-top: 16px; display: grid; grid-template-columns: repeat(3, minmax(0, 1fr));
    gap: 12px; padding: 0; list-style: none; color: var(--text-2); font-size: 14.5px;
  }
  .tv-three b { display: block; color: var(--text); font-size: 15.5px; margin-bottom: 2px; }
  .tv-end { margin-top: 8px; padding-top: 40px; border-top: 1px solid var(--border); }
  .tv-end h2 { font-size: 30px; letter-spacing: -.035em; font-weight: 770; }
  .tv-next { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 16px; margin-top: 20px; }
  .tv-next a {
    display: block; border: 1px solid var(--border); border-radius: var(--r-lg);
    padding: 20px 22px; background: var(--panel);
  }
  .tv-next b { display: block; font-size: 18px; letter-spacing: -.02em; }
  .tv-next a > span { display: block; margin-top: 4px; color: var(--text-2); font-size: 15px; }
  :lang(ko) :is(.tv-hero, .tv-copy, .tv-three, .tv-end) { word-break: keep-all; overflow-wrap: anywhere; }

  @media (max-width: 860px) {
    .tv-step { grid-template-columns: minmax(0, 1fr); gap: 20px; padding: 34px 0; }
    .tv-copy { position: static; }
    .tv-columns, .tv-three, .tv-next { grid-template-columns: minmax(0, 1fr); }
    .tv-side { border-left: 0; border-top: 1px solid var(--tv-rule); }
  }
  @media (max-width: 640px) {
    .tv-hero { padding-top: 36px; }
    .tv-fields { grid-template-columns: 6.5em minmax(0, 1fr); }
  }
"""


def tour_terminal(title: str, content: str, *, panel: str = "") -> str:
    columns = ' class="tv-columns"' if panel else ""
    side = f'<div class="tv-side">{panel}</div>' if panel else ""
    return f"""<div class="tv-screen">
  <div class="tv-bar"><span class="tv-dots" aria-hidden="true"></span>{title}</div>
  <div{columns}>
    <div class="tv-main">{content}</div>{side}
  </div>
</div>"""


def tour_fields(*entries: tuple[str, str]) -> str:
    fields = "\n".join(f"<dt>{key}</dt><dd>{value}</dd>" for key, value in entries)
    return f'<dl class="tv-fields">\n{fields}\n</dl>'


def render_tour(lang: str) -> str:
    tr = partial(translate, lang=lang)
    name = tr("Tour", "둘러보기")
    lede = tr(
        '“Add rate limiting to the login API.” Follow that request through confirmation, work, review, and the report to see what appears and when you need to act.',
        '「로그인 API에 요청 제한을 달아 줘.」 이 한마디가 확인, 작업, 검토, 보고를 거치는 동안 화면에 무엇이 보이고 내가 할 일은 무엇인지 차례로 봅니다.',
    )
    request = tr("Add rate limiting to the login API. Test it and leave a change report.",
                 "로그인 API에 요청 제한을 달아 줘. 시험하고 변경 보고도 남겨 줘.")
    work = tr("Add rate limiting", "요청 제한 달기")
    window = "web-api · claude [4f]"
    panel_window = window + tr(" · Hearting panel on the right", " · 오른쪽은 하팅 패널")
    action_label = tr("What I do", "내가 하는 것")
    proceed = tr("Proceed", "진행")
    stage_flow = tr("Plan ✓ › Plan review ✓ › Implement", "계획 ✓ › 계획 검토 ✓ › 실행")
    fields = tour_fields(
        (tr("Your words", "말씀"), request),
        (tr("Intent", "의도"), tr("Limit login attempts per API key. Test it and leave a change report.",
                                "API 키마다 로그인 시도 횟수를 제한하고, 시험과 변경 보고를 남긴다")),
        (tr("Scope", "범위"), "<code>src/auth/</code> · <code>tests/auth/</code>"),
        (tr("Excludes", "안 할 것"), tr("Other endpoints and database schema changes", "다른 엔드포인트, DB 스키마 변경")),
        (tr("Done", "끝"), tr("The rate-limit tests pass and the report is saved.", "제한 시험이 통과하고 변경 보고가 있다")),
    )
    overview = shot("overview", alt=tr(
        "Fleet overview. Projects, sessions, and the stage of each running request are listed together.",
        "Fleet 화면. 프로젝트별 세션과 지금 하는 일, 요청의 단계가 한 줄씩 보인다.",
    ))
    fleet_notes = (
        tr(("Is it running?", "Each session shows its current work and stage."),
           ("돌고 있나", "세션마다 지금 하는 일과 단계가 보입니다.")),
        tr(("Has it stopped?", "Fleet shows when a worker has stopped."),
           ("멈췄나", "멈춘 작업자는 멈춘 작업자로 보입니다.")),
        tr(("Is it waiting for me?", "You can see who is waiting, for what, and since when."),
           ("나를 기다리나", "누가 무엇을 언제부터 기다리는지 보입니다.")),
    )
    fleet_cards = "\n".join(f"<li><b>{title}</b>{text}</li>" for title, text in fleet_notes)
    steps = (
        (
            tr("Say it", "말한다"),
            tr("Say what you want in your own words", "하고 싶은 것을 평소 말로 말한다"),
            (tr("You can ask in plain language. Hearting starts by looking at the code, earlier results, and decisions you saved.",
                "외울 명령이 없습니다. 하팅은 일을 시작하기 전에 이미 있는 것부터 찾습니다. 코드, 앞서 만든 결과, 적어 둔 결정입니다."),),
            tr("Say what I want", "한마디 말하기"),
            tour_terminal(window, f"""
      <p class="tv-block tv-me">› {request}</p>
      <div class="tv-block">
        <p class="tv-dim">{tr("Checking what’s already there", "이미 있는 것을 먼저 봅니다")}</p>
        <p><span class="tv-highlight">{tr("Memory", "기억")}</span> · {tr('“Keep the limit in the config file”', '「한도 값은 설정 파일에 둔다」')}</p>
        <p><span class="tv-highlight">{tr("Code", "코드")}</span> · src/auth/login.py · tests/auth/</p>
        <p><span class="tv-highlight">{tr("Earlier result", "앞선 결과")}</span> · {tr("Last week’s login API change report", "지난주 로그인 API 변경 보고")}</p>
      </div>"""),
            tr("The conversations and names are fictional examples.", "대화와 이름은 꾸민 예시입니다."),
        ),
        (
            tr("Confirm", "뜻을 확인한다"),
            tr("Confirm what the request means", "시작하기 전에 뜻을 확인한다"),
            (
                tr("The start card shows the intent, scope, exclusions, and finish line. You can correct it here.",
                   "무엇을, 어디까지, 무엇은 안 하는지, 어떻게 되면 끝인지를 한 장으로 보여 줍니다. 틀렸으면 여기서 고칩니다."),
                tr("If a dispatched task has nothing for you to decide, it can start with a one-line notice.",
                   "작업자에게 맡기는 일도 내가 고를 것이 없으면 카드 없이 한 줄 알림으로 시작할 수 있습니다."),
            ),
            tr("Proceed, edit, or stop", "진행 · 수정 · 중단 가운데 하나"),
            tour_terminal(window, f"""
      <p class="tv-dim">{tr("Confirm the start", "시작하기 전에, 이렇게 이해했습니다")}</p>
      <div class="tv-block tv-box">
        {fields}
        <div class="tv-picks"><b class="tv-selected">{proceed}</b><b>{tr("Edit", "수정")}</b><b>{tr("Stop", "중단")}</b></div>
      </div>
      <p class="tv-block tv-me">› {proceed}</p>
      <div class="tv-block">
        <p class="tv-dim">{tr("When there’s nothing to decide", "고를 것이 없을 때")}</p>
        <p>{tr('Started without asking first — update the login error tests. Say “stop” if you don’t want it.',
                '확인 없이 바로 시작했습니다 — 로그인 오류 시험 고치기. 원치 않으시면 「멈춰」라고 해 주세요.')}</p>
      </div>"""),
            "",
        ),
        (
            tr("Worker starts", "작업자가 맡는다"),
            tr("The route is set and a worker takes over", "길이 잡히고, 작업자가 맡는다"),
            (tr("Your window starts a separate owner session in the background. "
                "The owner calls workers for each stage and the code changes go in a separate worktree.",
                "요청을 받은 창이 뒤에서 일할 주인 세션을 따로 띄웁니다. "
                "그 주인이 단계마다 작업자를 부르고, 소스는 따로 낸 작업 폴더에서 고칩니다."),),
            tr("Nothing. I can do other things.", "없음. 다른 일을 해도 됩니다"),
            tour_terminal(panel_window, f"""
      <div class="tv-block">
        <p><span class="tv-highlight">{tr("[Route]", "[경로]")}</span> {tr("Staged code work · standard · 6 stages", "단계별 코드 작업 · 보통 강도(standard) · 단계 여섯")}</p>
        <p>{stage_flow} <span class="tv-warn">{tr("(running)", "(진행 중)")}</span> › {tr("Review › Test › Report", "구현 검토 › 시험 › 보고")}</p>
      </div>
      <div class="tv-block">
        <p>{tr("A worker is editing src/auth/ on a separate branch.", "작업자가 별도 가지에서 src/auth/를 고칩니다.")}</p>
        <p class="tv-dim">{tr("The completion notice comes back here.", "끝나면 이 창으로 알림이 옵니다.")}</p>
      </div>""", panel=f"""
      <div class="tv-block"><p class="tv-side-title">NOW</p><p>{work}</p></div>
      <div class="tv-block"><p class="tv-side-title">ROUTE 1</p><p>code(team·standard) · 3/6: execute</p></div>
      <div class="tv-block"><p class="tv-side-title">MEM</p><p class="tv-dim">{tr("Keep the limit in the config file", "한도 값은 설정 파일에")}</p></div>"""),
            "",
        ),
        (
            tr("See progress", "어디 있는지 보인다"),
            tr("See where the work is at any time", "어디에 있는지 언제든 보인다"),
            (tr("You can see several windows in one place. Run <code>fleet</code> in the terminal to see sessions and their background work.",
                "창이 여럿이어도 한 화면에서 봅니다. 터미널에서 <code>fleet</code>을 치면 모든 세션과 뒤에서 도는 작업이 한 줄씩 나옵니다."),),
            tr("Look when I want to know", "궁금할 때 한 번 보기"),
            f"""{overview}
<p class="tv-caption cap-note">{tr("Fleet example — a four-stage demo.", "Fleet 화면 예시 — 네 단계로 꾸민 데모.")}</p>
<ul class="tv-three" role="list">{fleet_cards}</ul>""",
            "",
        ),
        (
            tr("Answer in one place", "물음은 한곳에"),
            tr("Questions come together in one place", "물을 것이 생기면 한곳에 모인다"),
            (tr("Questions for you appear in the Hearting panel and in Fleet. Pick an answer there and it goes back to the window that asked.",
                "정말 내가 정해야 하는 것만 묻습니다. 질문은 패널과 Fleet에 모이고, 거기서 고른 답은 그 일을 하던 창에 닿습니다. 창을 찾아다니지 않아도 됩니다."),),
            tr("Pick an answer", "답 하나 고르기"),
            tour_terminal(tr("Hearting panel · Questions", "하팅 패널 · 질문"), f"""
      <p class="tv-warn">{tr("1 question waiting for me", "나를 기다리는 질문 1")}</p>
      <div class="tv-block tv-box">
        <p class="tv-box-title">[4f] {tr("What should happen to requests over the limit?", "요청 제한 · 한도를 넘은 요청을 어떻게 할까요?")}</p>
        <p class="tv-block">{tr("The other APIs reject them straight away. Matching them lets clients keep the same behavior.", "지금 다른 API는 넘으면 바로 거절합니다. 같게 하면 클라이언트가 고칠 것이 없습니다.")}</p>
        <div class="tv-block">
          <p><span class="tv-ok">1</span> {tr("Reject and tell the client when to retry", "바로 거절하고 다시 시도할 때를 알려 준다")} <span class="tv-highlight">{tr("(recommended)", "(권장)")}</span></p>
          <p><span class="tv-dim">2</span> {tr("Wait briefly, then process the request", "잠시 늦춰서 처리한다")}</p>
        </div>
      </div>
      <div class="tv-block"><p class="tv-me">› 1</p><p class="tv-dim">{tr("The answer reached [4f]. Work continues.", "답이 [4f] 창에 닿았습니다. 작업이 이어집니다.")}</p></div>"""),
            "",
        ),
        (
            tr("Independent review", "다른 모델이 검토한다"),
            tr("A different model reviews the work", "만든 쪽과 다른 모델이 검토한다"),
            (tr("Independent review starts at standard intensity for code work. Hearting looks for a different model, and the same owner gathers any blocking findings and gets them fixed.",
                "코드 작업은 보통 강도(standard)부터 독립 검토가 붙습니다. 하팅은 만든 쪽과 다른 모델을 찾고, 막는 지적은 같은 주인이 모아서 고치게 합니다."),),
            tr("Nothing", "없음"),
            tour_terminal(panel_window, f"""
      <p class="tv-block">{stage_flow} ✓ › <span class="tv-warn">{tr("Review (running)", "구현 검토 (진행 중)")}</span> › {tr("Test › Report", "시험 › 보고")}</p>
      <div class="tv-block">
        <p class="tv-highlight">{tr("Independent review · 2 findings", "검토 (다른 모델) · 지적 2건")}</p>
        <p>1. {tr("Requests without a key miss the limit", "키가 없는 요청이 제한을 지나친다")} <span class="tv-dim">· {tr("blocking", "막는 것")}</span></p>
        <p>2. {tr("Tests use the wall clock", "시험이 시각을 실제 시계로 잰다")} <span class="tv-dim">· {tr("non-blocking", "막지 않는 것")}</span></p>
      </div>
      <div class="tv-block">
        <p>{tr("The owner sends the first finding back for a fix and an extra test.", "주인이 1번을 고치고 시험을 더하도록 맡겼습니다.")}</p>
        <p class="tv-ok">{tr("✓ Rechecked. No blocking findings. Next: tests.", "✓ 다시 확인. 막는 것 0. 다음은 시험.")}</p>
      </div>""", panel=f"""
      <div class="tv-block"><p class="tv-side-title">ROUTE 1</p><p>code(team·standard) · 4/6: impl-review</p>
        <p>{tr("Reviewer", "검토자")} <span class="tv-highlight">codex</span></p></div>
      <div class="tv-block"><p class="tv-side-title">MESSAGES</p><p class="tv-dim">← {tr("2 findings", "지적 2건")} 11:41</p></div>"""),
            "",
        ),
        (
            tr("Notice and report", "끝 알림과 보고"),
            tr("A notice arrives and the report stays", "끝나면 알림이 오고, 보고가 남는다"),
            (tr("The completion notice goes back to the window that started the work. The report gives you four things to read and judge: what changed, what was checked, what remains, and what it cost.",
                "끝 알림은 일을 맡긴 창으로 옵니다. 보고는 네 가지를 말합니다. 바뀐 것, 확인한 것, 남은 것, 든 것입니다. 내가 읽고 판단할 내용입니다."),),
            tr("Read the result", "결과 읽기"),
            tour_terminal(window, f"""
      <p class="tv-block tv-ok">{tr("[Done]", "[완료]")} {work}</p>
      <div class="tv-block">{tour_fields(
          tr(("Changed", "A limit per API key for the login API. The limit is read from the config file."),
             ("바뀐 것", "로그인 API에 키별 제한. 한도 값은 설정 파일에서 읽음")),
          tr(("Checks", "9 rate-limit tests and 40 existing suites passed. Independent review passed."),
             ("확인한 것", "제한 시험 9개 통과, 기존 시험 40묶음 통과, 다른 모델 검토 통과")),
          tr(("Remaining", "The tests use the wall clock. Revisit if they get slow."),
             ("남은 것", "시험이 실제 시계를 씀 · 느려지면 바꿀 것")),
          tr(("Cost", "27 minutes elapsed · token use unknown"), ("든 것", "걸린 시간 27분 · 토큰 사용량 미확인")),
      )}</div>
      <p class="tv-block tv-dim">{tr("Report", "기록")} · <span class="tv-highlight">.agent_reports/…/rate-limit/report.md</span></p>
      <p class="tv-block tv-dim">{tr("The changes are on the feat/rate-limit branch.", "변경은 가지 feat/rate-limit에 남겼습니다.")}</p>"""),
            "",
        ),
        (
            tr("Pick it up tomorrow", "다음 날 이어서"),
            tr("Pick it up in a new window the next day", "다음 날, 다른 창에서 이어서"),
            (tr("Results and decisions stay after the conversation closes. A new window, even with a different agent, can look them up and carry on.",
                "대화가 닫혀도 결과와 결정은 정해진 자리에 남습니다. 새 창을 열어도, 다른 에이전트로 열어도 어제 정한 것을 꺼내 이어 갑니다."),),
            tr("Ask to pick up where I left off", "이어서 말하기"),
            tour_terminal("web-api · codex [b2]" + tr(" · new window, different agent", " · 새 창, 다른 에이전트"), f"""
      <p class="tv-block tv-me">› {tr("Lower yesterday’s login limit to 20 per minute.", "어제 단 요청 제한, 한도를 분당 20으로 낮춰 줘.")}</p>
      <div class="tv-block">
        <p class="tv-dim">{tr("Checking what’s already there", "이미 있는 것을 먼저 봅니다")}</p>
        <p><span class="tv-highlight">{tr("Memory", "기억")}</span> · {tr('“Reject and tell the client when to retry” · yesterday’s answer', '「넘으면 바로 거절하고 다시 시도할 때를 알려 준다」 · 어제 고른 답')}</p>
        <p><span class="tv-highlight">{tr("Earlier result", "앞선 결과")}</span> · {tr("Yesterday’s rate-limit report", "요청 제한 변경 보고 · 어제")}</p>
      </div>
      <div class="tv-block">
        <p>{tr("This changes one value in the config file. I’ll fix it in place and run the tests.", "설정 파일의 값 하나를 고치는 일입니다. 그 자리에서 고치고 시험을 돌립니다.")}</p>
        <p><span class="tv-ok">✓ {tr("Changed · 9 rate-limit tests passed", "고침 · 제한 시험 9개 통과")}</span> <span class="tv-dim">· {tr("recorded automatically", "기록은 저절로 남습니다")}</span></p>
      </div>"""),
            tr("A small, reversible fix can happen in place without a card or a worker. The runtime records the change at the end of the turn.",
               "작고 되돌릴 수 있는 일은 카드도 작업자도 없이 그 자리에서 끝납니다."),
        ),
    )
    links, sections = [], []
    for number, (label, heading, paragraphs, action, screen, caption) in enumerate(steps, 1):
        badge = f'<span class="tv-no" aria-hidden="true">{number}</span>'
        links.append(f'<a href="#s{number}">{badge}{label}</a>')
        summary = "\n      ".join(f"<p>{paragraph}</p>" for paragraph in paragraphs)
        note = f'\n      <figcaption class="tv-caption">{caption}</figcaption>' if caption else ""
        sections.append(f"""<section class="tv-step" id="s{number}" aria-labelledby="tv-title-{number}">
    <div class="tv-copy">
      {badge}
      <h2 id="tv-title-{number}">{heading}</h2>
      {summary}
      <dl class="tv-action"><dt>{action_label}</dt><dd>{action}</dd></dl>
    </div>
    <figure>{screen}{note}</figure>
  </section>""")
    rail = "\n      ".join(links)
    walkthrough = "\n  ".join(sections)
    body = f"""<main><div class="wrap">
  <header class="tv-hero">
    <p class="kick">{name}</p>
    <h1>{tr("Follow one request", "요청 하나를")} <span class="grad">{tr("from start to finish.", "끝까지 따라가 봅니다.")}</span></h1>
    <p class="tv-lede">{lede} {tr("A three-minute read.", "3분이면 읽습니다.")}</p>
    <nav class="tv-rail" aria-label="{tr("Tour steps", "걸음")}">
      {rail}
    </nav>
  </header>
  <div class="tv-steps">
  {walkthrough}
  </div>
  <section class="tv-end">
    <h2>{tr("That’s the full path.", "여기까지가 한 바퀴입니다.")}</h2>
    <div class="tv-next">
      <a href="{page_path("index", lang)}#quickstart"><b>{tr("Try it yourself", "직접 해 보기")} <span aria-hidden="true">&rarr;</span></b>
        <span>{tr("Quick start: four steps from installing to watching your first task.", "빠른 시작: 설치에서 지켜보는 첫 일까지 네 걸음.")}</span></a>
      <a href="{page_path("how", lang)}"><b>{tr("Why it works this way", "왜 이렇게 도는지")} <span aria-hidden="true">&rarr;</span></b>
        <span>{tr("How Hearting works: the reasons, the structure, the mechanisms, and their history.", "하팅은 어떻게 도나: 까닭, 구조, 장치, 지나온 길.")}</span></a>
    </div>
  </section>
</div></main>"""
    return page(f"{name} — Hearting", lede, body, "tour", lang=lang, style=TOUR_CSS)


# ------------------------------------------------------------------- Fleet page

SCREENS = [
    ("overview", "OVERVIEW", "Every session, grouped by project.",
     "Each project's line says where it stands, and each session shows what it is doing right now.",
     ["<b>Per project:</b> open requests, questions waiting for you, what is left to decide, and when it last changed.",
      "<b>Per session:</b> runtime, model and effort, a short title, context left, what it is doing now, and for how long.",
      "<b>Relations:</b> a supervised session stands under its supervisor, and LINK names the most pressing open request.",
      "<b>Marks:</b> working, idle, and waiting-for-you each look different.",
      "<b>Top row:</b> each runtime's usage-window gauges, and how many sessions are working, idle, or waiting."]),
    ("peers", "PEERS", "Who works with whom.",
     "One card per session, and the newest link of each kind between them: a request, a message, a watch, "
     "and when.",
     ["The same exchanges each session&rsquo;s panel lists, at the same minutes."]),
    ("routes", "ROUTES", "Each request, stage by stage.",
     "A stage line such as <code>plan › execute › test › report</code>, with the workers running under it. "
     "Press a route to open its stages in place.",
     ["See which stage a request is in and which worker, on which model, is running it."]),
    ("questions", "QUESTIONS", "Everything waiting for your answer.",
     "Every agent waiting for an answer or an approval: which session asks, what kind of question, for which "
     "request, and since when.",
     ["Older waits stay listed until you answer or the work ends. Nothing drops off for its age.",
      "Answer from Fleet when the runtime offers a reply path. Otherwise Fleet points you to the session."]),
    ("session", "SESSION PAGE", "One session, in full.",
     "State, context left, what it is doing now, its routes and requests, the messages it sent and received, who supervises whom (its PEERS row) and the sessions it is linked with, and the GPU it holds, in the session panel's words.",
     ["Select any session in the tree to open its page."]),
    ("resources", "RESOURCES", "What is using the machine.",
     "CPU, memory, and per-GPU use on this machine and on any hosts you configured, with the session that owns "
     "each GPU process.",
     ["Even without configured hosts, Fleet shows this machine's CPU and GPU use."]),
    ("output", "REQUEST PAGE", "A request's stage graph and raw output.",
     "Select a request to see its stages, and under them the owner's raw output: tool calls and results in "
     "order, without opening the runtime itself.",
     ["Setup done, one stage running, the rest pending, and what the owner just did."]),
]

OTHER_VIEWS = [
    ("HISTORY", "Earlier sessions of each terminal seat, so work that continued in a new session stays traceable."),
    ("MEMORY", "Per project: the newest decisions, open work by stage, and the latest records saved to shared memory."),
    ("MODELS · SYSTEM", "On the last row of the left column, with MEMORY: which real model each budget maps to, and the installed Hearting release."),
]


def render_fleet(d: dict) -> str:
    rows = []
    for name, tag, title, lead, bullets in SCREENS:
        lis = "".join(f"<li>{b}</li>" for b in bullets)
        rows.append(
            f'<div class="scr" id="s-{name}"><div class="scr-head"><div><span class="tag">{tag}</span>'
            f'<h3>{title}</h3></div><div><p>{lead}</p><ul>{lis}</ul></div></div>'
            f'{shot(name)}</div>'
        )
    views = "".join(f'<div class="card"><h3>{n}</h3><p>{t}</p></div>' for n, t in OTHER_VIEWS)

    body = f"""
<main>
<section class="hero"><div class="wrap">
  <span class="eyebrow"><i></i>Fleet &middot; part of Hearting</span>
  <h1>Every agent, <span class="grad">on one screen.</span></h1>
  <p class="lede">Background agents leave you guessing. Is it still running? Is it stuck? Is it waiting for
  you? Did it finish? Fleet answers in one terminal view, for <b>every Claude Code, Codex, and OpenCode
  session on your machine</b> and every worker Hearting dispatched from them.</p>
  <div class="btns">
    <span class="cmd"><i>$</i><span id="fcmd">fleet</span></span>
    <a class="btn primary" href="index.html#quickstart">Install Hearting</a>
    <a class="btn" href="#screens">See the screens</a>
  </div>
  <figure class="hero-shot">
    {gif()}
    <figcaption>OVERVIEW &rarr; ROUTES with a route opened &rarr; a session page &rarr; that session&rsquo;s own panel
    &rarr; a request's raw output. Every picture on this page is drawn by Hearting&rsquo;s own renderers from synthetic demo data,
    never from a real machine; a conversation beside a panel is illustrative.</figcaption>
  </figure>
</div></section>

<section class="sec" id="problem"><div class="wrap">
  <div class="kick">The problem</div>
  <h2>A background agent is a black box until you open its terminal.</h2>
  <p class="lead">With several sessions across three runtimes, and workers dispatched under them, you end up
  opening windows one by one to learn the same three things.</p>
  <div class="grid grid3">
    <div class="card"><span class="num">ALIVE?</span><h3>What is running</h3>
      <p>Working, idle, and waiting-for-you have different marks. Each session shows what it is doing now and for
      how long.</p></div>
    <div class="card"><span class="num">STUCK?</span><h3>What went quiet</h3>
      <p>A stalled worker shows up as a stalled worker, not as a parent session that went quiet. Rows whose
      parent is gone are shown, not dropped.</p></div>
    <div class="card hot"><span class="num">WAITING?</span><h3>What needs you</h3>
      <p>QUESTIONS lists every agent waiting for your answer or approval, since when, and for which request.</p></div>
  </div>
</div></section>

<section class="sec" id="screens"><div class="wrap">
  <div class="kick">The screens</div>
  <h2>One screen per question.</h2>
  <p class="lead">Press <code>Tab</code> to move between views. Select a session or a request to open its
  page.</p>
  <div style="margin-top:22px">{"".join(rows)}</div>

  <div class="grid views" style="margin-top:26px">{views}</div>

  <div class="narrow">
    <div><h3>It fits a narrow terminal</h3>
    <p>The same OVERVIEW, laid out for a 100-column window. Click any picture on this page for the full-size
    image.</p>
    <div class="keys">
      <span><kbd>Tab</kbd>view</span><span><kbd>/</kbd>filter</span><span><kbd>Enter</kbd>open</span>
      <span><kbd>u</kbd>usage</span><span><kbd>q</kbd>quit</span>
    </div></div>
    {shot("narrow")}
  </div>
</div></section>

<section class="sec" id="panel"><div class="wrap">
  <div class="kick">Beside each session</div>
  <h2>The same values, in the panel beside each session.</h2>
  <p class="lead">Every new Claude Code, Codex, and OpenCode terminal opens with a Hearting panel. It reads the
  same records Fleet reads, so the panel&rsquo;s head and the session&rsquo;s Fleet row agree. After <code>Ctrl+]</code>,
  <code>f</code> opens Fleet in that window; on a session page in Fleet, <code>Ctrl+]</code> opens that exact
  session&rsquo;s panel.</p>
  <div style="margin-top:30px">{shot("panel")}</div>
  <div class="split" style="margin-top:26px">
    <div>
      <h3>What it shows</h3>
      <p class="t">Project and Git (with a PEERS row when the session supervises or is supervised), model and context, the title and what the session is doing now; then a few
      rows each of the questions waiting for you, this session&rsquo;s routes and requests in one box of three zones (direct, dispatch, request), messages, and
      saved memory with its scope and kind; then the usage windows of the three agents. The <b>STATUS &rsaquo;</b>
      button opens the project&rsquo;s status document. Press the questions, the route box, or MESSAGES and its whole table opens in a popup in the
      middle of the window, the rest gray behind it; MEM and USAGE open nothing.</p>
    </div>
    <div>
      <p class="t"><b>A question you can answer here</b> stands in a rose-bordered box under <code>QUESTIONS</code>. Press
      <code>Ctrl+]</code> and it opens in the popup: answer with <code>Tab</code>, <code>1&ndash;9</code>, and
      <code>Enter</code>, and the popup closes. In a narrow window the panel folds into a strip under the agent&rsquo;s
      screen; opened there by hand, it sits below. The conversation in these pictures is illustrative.</p>
      <p class="t"><code>hearting session shell disable</code> turns it off for new terminals.
      <a href="{REPO_URL}/blob/main/docs/session-panel.md">Keys, settings, and per-runtime details &rarr;</a></p>
    </div>
  </div>
  <div style="margin-top:26px">{shot("panel-question")}</div>
  <div class="split" style="margin-top:34px">
    <div>
      <h3>Sessions hand each other work</h3>
      <p class="t">A session can hand another session work as a <b>request</b>: it gets a number, the other session
      opens the body itself, partial reports keep it open, and a final report closes it and wakes the session
      that asked. Both panels list it in the route box&rsquo;s <code>request</code> zone until it closes &mdash; <code>&rarr;</code> handed
      out, <code>&larr;</code> handed to you, <code>&#10003;</code> finished.</p>
      <p class="t">Messages and watching work the same way, and none of it needs herdr or tmux. Fleet lists a
      session&rsquo;s requests on its session page and shows the newest as a PEERS link; it has no list of every
      request across sessions, and you cannot send one from Fleet yet.</p>
    </div>
    {shot("requests")}
  </div>
  <h3 id="record-kinds" style="margin-top:38px">Who opens it, and when it closes</h3>
  <p class="lead">Hearting keeps five kinds of things apart, so a glance tells you what is waiting on whom.</p>
  {kinds_table()}
</div></section>

<section class="sec" id="trust"><div class="wrap">
  <div class="kick">Why you can trust it</div>
  <h2>It shows what the work recorded, and nothing it made up.</h2>
  <div class="grid grid3">
    <div class="card"><span class="num">01</span><h3>Built from the work&rsquo;s own records</h3>
      <p>Fleet reads the attempt registry the dispatcher writes and each runtime&rsquo;s own session state. It does
      not guess from what a terminal printed.</p></div>
    <div class="card"><span class="num">02</span><h3>Unknown stays unknown</h3>
      <p>A value Fleet could not read is shown as <code>?</code>. Never as zero, never as success.</p></div>
    <div class="card"><span class="num">03</span><h3>Watching changes nothing</h3>
      <p>Observation never completes, retries, or cleans up work. Fleet acts only on what you select, such as
      answering a waiting question.</p></div>
  </div>
</div></section>

<section class="sec" id="run"><div class="wrap">
  <div class="kick">Run it</div>
  <h2>Installed with Hearting. One word to start.</h2>
  <p class="lead">Press <code>Ctrl+]</code> then <code>f</code> in any session&rsquo;s window, or run
  <code>fleet</code> in any terminal.</p>
  <div class="split" style="margin-top:30px">
    <pre class="code">fleet              # the Explorer, full screen (needs curses)
fleet --once       # one plain snapshot
fleet --json       # the same state as JSON, for scripts
fleet-monitor      # the earlier group/process view</pre>
    <div>
      <p class="t" style="margin-top:0">Titles and Fleet&rsquo;s own words follow your language. Set
      <code>title_language</code> in <code>${{XDG_CONFIG_HOME:-~/.config}}/hearting/fleet.json</code> to override it.</p>
      <p class="t"><code>--once</code> and <code>--json</code> need no <code>curses</code>, so they also work on
      Windows under Git Bash (experimental).</p>
    </div>
  </div>
</div></section>

<section class="sec" id="limits"><div class="wrap">
  <div class="kick">Known limits</div>
  <h2>Fleet is not light yet.</h2>
  <p class="lead">On a busy machine with a long work history and many live sessions, one Explorer
  window:</p>
  <div class="grid limits">
    <div class="card"><div class="big">&asymp; 1/3<small>of one CPU core</small></div>
      <p>Measured use. Lowering its CPU use continues in v4.x.</p></div>
    <div class="card"><div class="big">&asymp; 0.8<small>GB of memory</small></div>
      <p>Measured use of one Explorer window, on that machine.</p></div>
    <div class="card"><div class="big">early<small>first screen</small></div>
      <p>A new window draws its first screen as soon as the session list is read, and marks the cells still
      loading <code>details wait</code>.</p></div>
  </div>
  <div class="note">Answering a question from Fleet works only where the runtime offers a reply path. Where it
  does not, Fleet points you to the session instead.</div>
</div></section>

<section class="wrap"><div class="cta-band">
  <h2>See every agent without opening a single terminal.</h2>
  <p>Fleet comes with Hearting. Install once, then run <code>fleet</code>.</p>
  <div class="btns">
    <a class="btn primary" href="index.html#quickstart">Quick start</a>
    <a class="btn" href="{REPO_URL}#fleet-every-session-at-once">Fleet in the README</a>
    <a class="btn" href="index.html">Back to home</a>
  </div>
</div></section>
</main>
"""
    return page(
        "Fleet — every agent on one screen · Hearting",
        "Fleet is Hearting's live terminal view of every Claude Code, Codex, and OpenCode session and every "
        "dispatched worker: running, stuck, or waiting for you, on one screen.",
        body, "fleet")


# ------------------------------------------------------------------- map page

MAP_GROUP_ORDER = [
    ("research", "Research first", "Ground new intent in evidence before building.",
     ["autopilot-research", "analyze-project"]),
    ("code", "Code &amp; experiments", "Spec-governed implementation and rapid experiment loops.",
     ["autopilot-spec", "autopilot-code", "autopilot-lab", "autopilot-ship",
      "code-plan", "code-execute", "code-refine", "code-test", "code-report"]),
    ("docs", "Documents", "Papers, reports, proposals — drafted, refined, applied.",
     ["autopilot-draft", "autopilot-refine", "autopilot-apply",
      "draft-strategy", "draft-refine"]),
    ("design", "Design", "Reference-grounded visual design with token contracts.",
     ["autopilot-design", "design-init", "design-refs", "design-tokens",
      "design-components", "design-review", "design-handoff"]),
    ("ops", "Cross-project &amp; operations", "Continuity, inspection, and the user profile.",
     ["analyze-user", "audit", "session-tidy"]),
]


def render_map(d: dict) -> str:
    caps = d["caps"]
    listed: set[str] = set()
    groups_html = []
    for _key, title, desc, names in MAP_GROUP_ORDER:
        cards = []
        for name in names:
            spec = caps.get(name)
            if spec is None:
                continue
            listed.add(name)
            entry = spec["invocation"]["class"] == "entry-router"
            pill = "entry" if entry else "stage"
            pill_class = "" if entry else " stage"
            summary = html.escape(str(spec.get("summary", "")).strip())
            cards.append(
                f'<div class="cap">'
                f'<div class="name"><span class="mono">{name}</span>'
                f'<span class="pill{pill_class}">{pill}</span></div>'
                f"<p>{summary}</p></div>"
            )
        groups_html.append(
            f'<div class="cap-group"><h3>{title}</h3>'
            f'<div class="desc">{desc}</div>'
            f'<div class="cap-grid">{"".join(cards)}</div></div>'
        )
    orphans = sorted(set(caps) - listed)
    if orphans:
        cards = "".join(
            f'<div class="cap">'
            f'<div class="name"><span class="mono">{n}</span></div>'
            f'<p>{html.escape(str(caps[n].get("summary", "")).strip())}</p></div>'
            for n in orphans
        )
        groups_html.append(
            f'<div class="cap-group"><h3>Other</h3><div class="cap-grid">{cards}</div></div>'
        )

    body = f"""
<main><div class="wrap" style="padding-bottom:20px">
  <div class="maphead">
    <h1>Every capability, <span class="grad">one catalog.</span></h1>
    <p>One portable catalog projected into three runtimes. Entry points own whole pipelines; stages are the
    workers they dispatch. You never type these names: describe the outcome and the harness picks.</p>
    <div class="stats">
      <div class="stat"><b>{d['cap_total']}</b><span>capabilities</span></div>
      <div class="stat"><b>{d['entry_total']}</b><span>entry points</span></div>
      <div class="stat"><b>{d['unit_total']}</b><span>stage units</span></div>
      <div class="stat"><b>{d['role_total']}</b><span>model roles</span></div>
      <div class="stat"><b>{d['runtime_total']}</b><span>runtimes</span></div>
    </div>
  </div>
  {"".join(groups_html)}
</div></main>
"""
    return page(
        "Capability catalog — Hearting",
        "Every Hearting capability and pipeline stage.",
        body, "map")


def main() -> int:
    check = "--check" in sys.argv[1:]
    data = load_data()
    outputs = {
        page_path("index", "en"): render_index(data, "en"),
        page_path("index", "ko"): render_index(data, "ko"),
        page_path("how", "en"): render_how(data, "en"),
        page_path("how", "ko"): render_how(data, "ko"),
        page_path("tour", "en"): render_tour("en"),
        page_path("tour", "ko"): render_tour("ko"),
        "fleet.html": render_fleet(data),
        "map.html": render_map(data),
    }
    outputs = {DOCS / path: contents for path, contents in outputs.items()}
    if check:
        stale = [
            str(path.relative_to(ROOT))
            for path, want in outputs.items()
            if not path.is_file() or path.read_text(encoding="utf-8") != want
        ]
        if stale:
            print("stale: " + ", ".join(stale))
            return 1
        print("docs/ landing up-to-date")
        return 0
    DOCS.mkdir(exist_ok=True)
    for path, want in outputs.items():
        path.write_text(want, encoding="utf-8")
        print(f"wrote {path.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
