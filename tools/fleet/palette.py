"""Fleet's shared semantic palette, usable without initializing a screen."""
from .render_cells import _A_B, _A_D, _A_REVERSE, _NAME_HUE, _MUTED_256, _HARNESS_256
from .route_visibility import TEAM_TOPOLOGIES

_HUE_OF = {
    None: ("d", 0), "dim": ("d", _A_D), "head": ("d", _A_D),
    "section_head": ("w", _A_B), "unknown": ("d", _A_D),
    "version_release": ("l", _A_D), "version_build": ("d", _A_D),
    "version_dirty": ("y", _A_D), "version_method": ("d", _A_D),
    # F-76b retired "name_work"/"name_idle": names wear the harness hue now (`nm_*`).
    # `name_dim` stays, but as the general DIM-LABEL key it always also was (options
    # dial, stage prefixes) — it is not a name key and is absent from `NAME_KEYS`.
    "name_dim": ("w", _A_D), "nm_dead": ("w", _A_D),
    "grp": ("w", _A_B), "branch_s": ("d", 0), "cost_hi": ("w", _A_B),
    # F-97b: one step brighter than the dim branch/parens so a foreign-repo or
    # isolated-worktree token reads as a distinct identity signal, not decoration.
    "loc_repo": ("w", 0),
    "qa_quick": ("d", _A_D), "qa_light": ("d", _A_D), "qa_standard": ("d", 0),
    "qa_thorough": ("d", _A_B), "qa_adversarial": ("d", _A_B),
    "g_work": ("g", _A_B), "g_work_off": ("g", _A_D),
    "g_spin": ("v", 0), "g_spin_dim": ("v", _A_D), "g_idle": ("y", 0),
    "g_stale": ("d", _A_D), "g_dead": ("r", _A_B), "g_unused": ("y", _A_D),
    # F-60: `blocked` is RED, on its own key. It shares a hue with `g_dead` but never a key —
    # keeping them separate is what lets one be retuned later without moving the other. The
    # chip variant adds A_REVERSE and is used ONLY on the interaction badge; the glyph and the
    # context lead word stay plain red — no bold (v47, user 2026-08-05): the chip owns the
    # emphasis, and without color the missing bold is what separates blocked from dead (bold).
    "g_blocked": ("r", 0), "g_blocked_chip": ("r", _A_REVERSE),
    # F-100b: the `herdr` word leading the context row — soft white, plain weight (the
    # first cut was a reverse chip; user 2026-09-03 "너무 두껍고 거슬리네"), so it reads as a
    # WHERE axis distinct from both the harness hue and the status hues.
    "herdr_on": ("w", 0),
    # F-100a: the `[46]` session-tag badge — brackets dim, the tag itself in the same soft
    # white as `herdr_on` (user 2026-09-03: white, so it separates from the harness hue).
    "tag": ("w", 0), "tag_dim": ("d", _A_D),
    # F-100c: a STEWARD session (depth −1: `steward on`, or it watched/started a session) wears
    # bright pink text: distinct from white/yellow, without a special background.
    "tag_steward": ("p", _A_B),
    # 11-17 (route zones): the ROUTE box's three zone names and their marks, each its own color, none a status color
    # (green, yellow, red), a harness hue (Claude orange 209, Codex 147, OpenCode 153) or the steward pink: direct orange (208), dispatch violet,
    # request aqua. (An 8-color terminal has no color left over: there the zones read in the default color and the white,
    # still apart from every status and harness color; the names say which zone it is.)
    "zone_direct": ("zd", 0), "zone_dispatch": ("zv", 0), "zone_request": ("zq", 0),
    # 11-27 (the person: "dispatch랑 request 구분줄에 은은하게 동일 컬러로 해주라"): a zone's named rule draws its line in the
    # zone's own hue one rung down (dim), so the name stays the brighter mark and two zones' rules no longer read as one gray.
    # Where no hue is shown (mono, `NO_COLOR`, under 256 colors) the rule's line stays the plain dim line it was.
    "zoned_direct": ("zd", _A_D), "zoned_dispatch": ("zv", _A_D), "zoned_request": ("zq", _A_D),
    # This window's own number on the PEERS line: its harness hue, bold.
    "hbb_claude": ("cl", _A_B), "hbb_codex": ("cx", _A_B), "hbb_opencode": ("oc", _A_B), "hbb_other": ("d", _A_B),
    "tag_steward_dim": ("p", _A_D),
    # Badge text, NOT the glyph: plain yellow, distinct from the dim g_unused glyph so the
    # ●>○>◌ ink-weight gradient still reads.
    "g_unused_b": ("y", 0),
    "lvl_g": ("g", 0), "lvl_y": ("y", 0), "lvl_r": ("r", _A_B),
    "lvl_g_dim": ("g", _A_D), "lvl_y_dim": ("y", _A_D),
    "lvl_r_dim": ("r", _A_D), "resource_active": ("w", 0),
    "base_host": ("g", _A_B),
    # F-61: the usage header's own red — same hue and threshold as `lvl_r`, without the bold.
    # The header is always-on background information, so one meter crossing 80% must not make it
    # the heaviest ink on screen. Only the header maps onto this key; every other `lvl_r` surface
    # (context gauge, git divergence, failed route nodes) keeps the alarm weight.
    "lvl_r_flat": ("r", 0),
    "grp_live": ("g", 0), "grp_hot": ("g", _A_B), "gate_t": ("g", _A_D), "gate_u": ("y", _A_D),
    "grp_cool": ("y", _A_D), "grp_cold": ("d", _A_D),   # Cooling is dim yellow; cold is dim grey.
    "eff_low": ("d", _A_D), "eff_medium": ("d", 0), "eff_high": ("l", 0),
    "eff_xhigh": ("m", _A_B), "eff_max": ("r", _A_B),
    "effd_low": ("d", _A_D), "effd_medium": ("d", _A_D), "effd_high": ("l", _A_D),
    "effd_xhigh": ("m", _A_D), "effd_max": ("r", _A_D),
    "h_claude": ("cl", _A_D), "h_codex": ("cx", _A_D), "h_opencode": ("oc", _A_D),
    "hb_claude": ("cl", 0), "hb_codex": ("cx", 0), "hb_opencode": ("oc", 0), "hb_other": ("d", 0),
    "fam_opus": ("c", 0), "fam_sonnet": ("l", 0), "fam_haiku": ("g", 0),
    "fam_fable": ("m", 0), "fam_sol": ("y", 0), "fam_astra": ("o", 0),
    "fam_luna": ("w", 0), "fam_gpt": ("y", 0), "fam_other": ("d", 0),
    "famd_opus": ("c", _A_D), "famd_sonnet": ("l", _A_D), "famd_haiku": ("g", _A_D),
    "famd_fable": ("m", _A_D), "famd_sol": ("y", _A_D), "famd_astra": ("o", _A_D),
    "famd_luna": ("w", _A_D), "famd_gpt": ("y", _A_D), "famd_other": ("d", _A_D),
    "gpu_rtx6000": ("l", _A_D), "gpu_rtx4090": ("c", _A_D),
    "gpu_rtx5090": ("g", _A_D),
    "gpu_blackwell": ("g", _A_D), "gpu_hopper": ("m", _A_D),
    "gpu_ada": ("c", _A_D), "gpu_ampere": ("l", _A_D),
    "gpu_turing": ("y", _A_D), "gpu_legacy": ("o", _A_D), "gpu_other": ("d", _A_D),
    "gpu_rtx6000_active": ("l", 0), "gpu_rtx4090_active": ("c", 0),
    "gpu_rtx5090_active": ("g", 0),
    "gpu_blackwell_active": ("g", 0), "gpu_hopper_active": ("m", 0),
    "gpu_ada_active": ("c", 0), "gpu_ampere_active": ("l", 0),
    "gpu_turing_active": ("y", 0), "gpu_legacy_active": ("o", 0), "gpu_other_active": ("d", 0),
    # stage palette indices 0-4 = blue·cyan·green·yellow·magenta (see _stage_raw)
    "stg0_on": ("l", _A_B), "stg1_on": ("c", _A_B), "stg2_on": ("g", _A_B),
    "stg3_on": ("y", _A_B), "stg4_on": ("m", _A_B),
    "stg0_off": ("l", _A_D), "stg1_off": ("c", _A_D), "stg2_off": ("g", _A_D),
    "stg3_off": ("y", _A_D), "stg4_off": ("m", _A_D),
    # Box frame: the five stage hues at ONE stroke weight (never bold — box-drawing
    # glyphs change apparent stroke, and in some terminals advance width, under
    # A_BOLD) and now permanently DIMMED. F-72 (user 2026-08-14 "메인 세션이 가장
    # 주인인데 서브 세션이 화려해서 구분감이 줄어든다" → "일단 테두리 dim만 하자"):
    # a dispatch box drew MORE ink than the main session it sits beside, inverting
    # the ownership hierarchy. The hue still says which stage owns the unit; the
    # brightness no longer competes with the session that spawned it.
    # F-68d note kept: tinted rows resolve color through THIS table (never _COLOR),
    # so a frame key missing here silently collapses to the default dim hue.
    "frm0": ("l", _A_D), "frm1": ("c", _A_D), "frm2": ("g", _A_D),
    "frm3": ("y", _A_D), "frm4": ("m", _A_D),
    "frm_idle": ("d", _A_D),
    # F-76c (user 2026-08-14 "메인세션의 설명을 밝은 흰색으로 하라는거야"): a MAIN
    # session's second line is BRIGHT white. F-70 had dimmed it ("볼드만 유지하고 다시
    # 어둡게해") because it read as loud beside the dispatch rows — but that was before
    # F-72 dimmed the card frames and F-76b moved names onto the harness hue. With the
    # surroundings quieted, the owner's own sentence is the thing that should carry ink.
    "now_main": ("w", _A_B),
    # F-76b (user 2026-08-14 "설명을 흰색으로 바꾸고"): the subtitle/NOW sentence is
    # WHITE-hued like the main session's own second line, not the default grey. With
    # row names now wearing the harness hue (F-76b above), color separates identity
    # from prose and WEIGHT separates main (bold-dim `now_main`) from spawned.
    "now_sub": ("w", _A_D),
    # F-77: the product name. The palette reserves its hues by MEANING —
    # green/yellow/red are status, Claude's orange, Codex's lavender and OpenCode's sky are harness identity (cyan is the Opus family), soft-white
    # bold is a row's focal point — so the board's own name takes `v` (vanilla), the one
    # hue on no such axis. It shares that hue with the working spinner, which is a
    # per-row glyph and can never be confused with a word on the first line.
    "hearting_name": ("v", _A_B),
}
for _h, _hue_ch in _NAME_HUE.items():
    _HUE_OF["nm_" + _h] = (_hue_ch, 0)
    _HUE_OF["nmd_" + _h] = (_hue_ch, _A_D)
    # 11-18 (the person asked for it): a working spinner on a line that names its harness turns in that harness's
    # color (`spin_<harness>`; `spind_<harness>` on a receded row). Any other spinner keeps the vanilla `g_spin`.
    _HUE_OF["spin_" + _h] = (_hue_ch, 0)
    _HUE_OF["spind_" + _h] = (_hue_ch, _A_D)
# 11-18 (route kind color): a route's kind word (`kind_<field>`, bold) wears the hue of its field, and the intensity in
# brackets the same hue stepped by weight: `kindq_<field>` dim (quick), `kinds_<field>` plain (standard), `kindb_<field>`
# bold (strong, thorough, adversarial). Only the five fields below have a hue; any other route keeps the body color.
KIND_FIELDS = ("code", "lab", "design", "docs", "research")
# The fields a route may record (the five above hold a hue; the rest read in the body color): a unit route's first word.
ROUTE_FIELDS = ("code", "docs", "research", "lab", "design", "plan", "admin", "other")
for _f in KIND_FIELDS:
    _HUE_OF["kind_" + _f] = ("k" + _f, _A_B)
    _HUE_OF["kindq_" + _f] = ("k" + _f, _A_D)
    _HUE_OF["kinds_" + _f] = ("k" + _f, 0)
    _HUE_OF["kindb_" + _f] = ("k" + _f, _A_B)
_HUE_OF["nm_other"] = ("w", _A_B)      # unknown harness keeps the historical white name
_HUE_OF["nmd_other"] = ("w", _A_D)


# The same hue/fallback pairs paint curses tint rows and the session shell.
_HUE_PALETTE = {
    "d": (None, -1), "w": ("soft", 7), "g": ("green", 2),
    "y": ("yellow", 3), "v": ("vanilla", 3), "r": ("red", 1),
    "c": ("cyan", 6), "cl": ("claude", 6), "cx": ("codex", 5), "oc": ("opencode", 4), "m": ("magenta", 5), "o": ("orange", 3),
    "p": ("steward_pink", 5), "l": ("blue", 4),
    "zd": ("zone_direct", -1), "zv": ("zone_dispatch", 7), "zq": ("zone_request", 7),
    **{"k" + _f: ("kind_" + _f, -1) for _f in KIND_FIELDS},
}


# 11-17 (route zones): the ROUTE box's three zone names. They are the one place the board needs hues that are none of its
# status colors (green, yellow, red, vanilla), harness colors (cyan, magenta, blue), the steward pink or the body white, so
# they stand outside the muted set above and are more saturated than it is: orange, violet and aqua.
_ZONE_256 = {"zone_direct": 208, "zone_dispatch": 99, "zone_request": 43}

# 11-18 (route kind color): the five fields' hues, in the same place and way as the zones' (more saturated than the muted
# set; none a status, harness, zone or steward number): code blue, lab amber, design rose, docs sand, research sky.
# Under 256 colors they have none (-1: the word keeps its plain weight).
_KIND_256 = {"kind_code": 69, "kind_lab": 214, "kind_design": 205, "kind_docs": 180, "kind_research": 38}

# The intensity words by weight (`light` is `quick`'s rung, as `qa_light`): dim, plain, bold. Fleet's short forms too.
_INTENSITY_WEIGHT = {"quick": "q", "q": "q", "light": "q", "lt": "q", "standard": "s", "std": "s",
                     "strong": "b", "thorough": "b", "thr": "b", "adversarial": "b", "adv": "b"}


def route_field(field, kind):
    """The one of the five fields a route's kind word takes its hue from, else None (the body color).

    The route's recorded field when it is one of the five; a route that records none (an older one) by its kind's name
    when that is a field's own name (``code``, ``lab``, ``design``, ``research``)."""
    field = str(field or "").strip()
    if field:
        return field if field in KIND_FIELDS else None
    kind = str(kind or "").strip()
    return kind if kind in KIND_FIELDS and kind != "docs" else None


def route_word(field, unit=None):
    """The word a route (or a called unit) shows for its recorded field, the one place that decides it: the panel and Fleet read
    it. The field itself (``code``, ``docs``), except ``other``, which says nothing about the work: the unit's own last word
    stands for it (``general/explore`` reads ``explore``). What is recorded, ``ROUTE_FIELDS`` and the field's hue are untouched."""
    field = str(field or "").strip()
    if field == "other":
        return str(unit or "").strip().rsplit("/", 1)[-1] or field
    return field


def kind_word_key(field):
    return "kind_" + field if field in KIND_FIELDS else None


def route_form(capability, shape, field=None):
    """The word for HOW a route in the dispatch zone runs, the one place that decides it (the panel carries it as ``kind_form``,
    Fleet's tables and the panel's first popup page read it; to rename a form, change it here). ``shape`` is the route's
    ``execution_topology`` (never ``selection.shape``: ``compose --shape solo --signal …`` seals a team node under a ``solo``
    selection, and its topology says ``staged``). The forms read as who makes the work: ``unit`` (a unit route: one unit called, no
    owner; its field recorded), ``solo`` (``one-shot-owner``/``solo``: the owner alone does the whole procedure), ``team``
    (``staged``, ``staged+resource``, ``transactional-owner``, ``map-reduce``: the owner and a worker for each stage). English in
    every language; ``direct`` is the zone that has no bracket. Any other shape (a frame, an older record) has none: ``""``."""
    if str(capability or "").strip() == "unit":
        return "unit" if str(field or "").strip() in ROUTE_FIELDS else ""
    shape = str(shape or "").strip()
    if shape in ("one-shot-owner", "solo"):
        return "solo"
    return "team" if shape in TEAM_TOPOLOGIES else ""


def kind_intensity_key(field, word):
    """The key of the whole bracket after a kind word (``(standard)``, ``(dev·q)``): the field's hue at the weight of the
    intensity it holds (the last of its ``·``-joined words that names one); a bracket with none (a mode alone) is plain."""
    if field not in KIND_FIELDS:
        return None
    weight = "s"
    for piece in str(word or "").strip("() ").split("·"):
        weight = _INTENSITY_WEIGHT.get(piece.strip().casefold(), weight)
    return {"q": "kindq_", "s": "kinds_", "b": "kindb_"}[weight] + field


def harness_spin(key, harness):
    """The key a working spinner is drawn with on a line of ``harness``: its harness color for a vanilla ``g_spin`` (``spin``,
    ``g_spin_dim`` at the receded weight), else ``key`` itself (a harness Fleet does not name, or a glyph that is not the spinner)."""
    if harness in _HARNESS_256 and key in ("spin", "g_spin", "g_spin_dim"):
        return ("spind_" if key == "g_spin_dim" else "spin_") + harness
    return key


def hue_colors(colors=256):
    named = {**_MUTED_256, **_HARNESS_256, **_ZONE_256, **_KIND_256}
    return {hue: (named[name] if colors >= 256 and name else fallback)
            for hue, (name, fallback) in _HUE_PALETTE.items()}


def style_components(key, *, colors=256, no_color=False):
    """Shared semantic style as bounded data for a non-curses terminal painter."""
    from .explorer.style import CHOICE_DETAIL, RECOMMENDATION, normalize_style, question_style_parts
    markdown = question_style_parts(key)
    if markdown:
        base, flags = markdown
        key = base
    key, _tint = normalize_style(key)
    hue, attrs = _HUE_OF.get(key, ("d", 0))
    result = {"foreground": None if no_color else hue_colors(colors).get(hue, -1),
              "bold": bool(attrs & _A_B) and not no_color,
              "dim": bool(attrs & _A_D) and not no_color,
              "reverse": bool(attrs & _A_REVERSE) and not no_color}
    if markdown:
        role = {CHOICE_DETAIL: "choice-detail", RECOMMENDATION: "choice-recommendation"}
        result.update(role=role.get(base, "question-markdown"), bold=result["bold"] or "b" in flags,
                      dim=bool(attrs & _A_D))
        result.update({name: True for flag, name in (("i", "italic"), ("u", "underline"),
                                                     ("s", "strike"), ("c", "code")) if flag in flags})
        if no_color and "c" in flags:
            result["underline"] = True
    return result


def ansi_segments(parts, *, colors=256, no_color=False):
    """Encode the same semantic spans for a native statusline callback."""
    result = []
    for text, key in parts:
        style = style_components(key, colors=colors, no_color=no_color)
        codes = [0]
        for attr, code in (("bold", 1), ("dim", 2), ("italic", 3), ("underline", 4), ("reverse", 7), ("strike", 9)):
            if style.get(attr):
                codes.append(code)
        foreground = style["foreground"]
        if foreground is not None and foreground >= 0:
            codes.extend((38, 5, foreground)) if colors >= 256 else codes.append(30 + foreground)
        result.append("\x1b[" + ";".join(map(str, codes)) + "m" + text)
    return "".join(result) + "\x1b[0m"
