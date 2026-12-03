"""
screenpack-updater.py

Updates Ikemen GO screenpacks (system.def) and storyboards to newer engine versions.

Usage:
  screenpack-updater.py [options] <file> [<file> ...]

Each version step is a list of rules that rename, convert or remove parameters. A
screenpack runs every step newer than its [Info] ikemenversion, oldest first, and is
then marked with the version of the last step. A file without ikemenversion counts
as older than 1.0. Rules never overwrite a parameter the file already defines, so a
file that is patched twice keeps its values.

Windows: started without arguments, a file picker opens. In a console, a menu asks
which version to update to.
"""

import argparse
import os
import re
import shutil
import sys

VERSIONS = ["1.0", "1.1"]
LATEST = VERSIONS[-1]

MENU_SECTIONS = ("title info", "select info", "option info", "attract mode", "pause menu",
                 "training pause menu", "replay info")
MEMBER_SECTIONS = ("select info", "vs screen", "victory screen")
PLAYER_MEMBER_MAP = {1: [1, 3, 5, 7], 2: [2, 4, 6, 8]}


# ---------------------------------------------------------------------------
# Document model
# ---------------------------------------------------------------------------

SECTION_RE = re.compile(r"^([ \t]*)\[([^\]]+)\](.*)$")
KEY_RE = re.compile(r"^([ \t]*)([^;=\[\s][^=;]*?)([ \t]*=[ \t]*)(.*)$")
LANG_RE = re.compile(r"^([a-z]{2})\.(.+)$", re.IGNORECASE)


def split_value(text):
    """Split 'value ;comment' into the value and the comment with its leading spaces."""
    m = re.match(r"^(.*?)([ \t]*;.*)?$", text)
    return m.group(1), m.group(2) or ""


class Line:
    """One line of the file. Key lines keep their parts, so an edited line keeps its layout."""

    def __init__(self, raw):
        self.raw = raw
        self.key = None
        self.commented = False
        m = KEY_RE.match(raw)
        if m and not raw.lstrip().startswith(";"):
            self.indent, self.key, self.sep = m.group(1), m.group(2).strip(), m.group(3)
            self.value, self.comment = split_value(m.group(4))

    @classmethod
    def new(cls, key, value, like=None, commented=False, comment=None):
        line = cls("")
        line.indent = like.indent if like is not None and like.key is not None else ""
        line.sep = like.sep if like is not None and like.key is not None else " = "
        line.key, line.value = key, value
        line.comment = (like.comment if like is not None and like.key is not None else "") if comment is None else comment
        line.raw = None
        line.commented = commented
        return line

    @property
    def lkey(self):
        return self.key.lower()

    def set(self, key=None, value=None):
        if key is not None:
            self.key = key
        if value is not None:
            self.value = value
        self.raw = None

    def text(self):
        if self.raw is not None:
            return self.raw
        prefix = ";" if self.commented else ""
        return f"{self.indent}{prefix}{self.key}{self.sep}{self.value}{self.comment}".rstrip()


class Section:
    def __init__(self, header=None):
        self.header = header  # raw header line, None for the lines before the first section
        self.name = ""
        self.lines = []
        if header is not None:
            m = SECTION_RE.match(header)
            self.indent, self.name, self.tail = m.group(1), m.group(2).strip(), m.group(3)

    @property
    def base(self):
        """Lowercase name without a language prefix, e.g. 'en.Title Info' -> 'title info'."""
        m = LANG_RE.match(self.name)
        return (m.group(2) if m else self.name).strip().lower()

    def rename(self, name):
        self.name = name
        self.header = f"{self.indent}[{name}]{self.tail}"

    def keys(self):
        """Active key lines. Lines written commented out don't count."""
        return [ln for ln in self.lines if ln.key is not None and not ln.commented]

    def has(self, key):
        return self.get(key) is not None

    def get(self, key):
        key = key.lower()
        for ln in self.keys():
            if ln.lkey == key:
                return ln
        return None


class Document:
    def __init__(self, data):
        self.bom = data.startswith(b"\xef\xbb\xbf")
        if self.bom:
            data = data[3:]
        self.newline = "\r\n" if b"\r\n" in data else "\n"
        # surrogateescape keeps bytes that aren't UTF-8 (e.g. Shift-JIS comments) unchanged.
        text = data.decode("utf-8", "surrogateescape")
        self.final_newline = text.endswith("\n")
        lines = text.split("\n")
        if self.final_newline:
            lines.pop()
        self.sections = [Section()]
        for raw in lines:
            raw = raw[:-1] if raw.endswith("\r") else raw
            if SECTION_RE.match(raw) and not raw.lstrip().startswith(";"):
                self.sections.append(Section(raw))
            else:
                self.sections[-1].lines.append(Line(raw))

    def find(self, base):
        return [s for s in self.sections if s.header is not None and s.base == base]

    def first(self, name):
        for s in self.sections:
            if s.header is not None and s.name.lower() == name:
                return s
        return None

    def encode(self):
        out = []
        for s in self.sections:
            if s.header is not None:
                out.append(s.header)
            out.extend(ln.text() for ln in s.lines)
        text = self.newline.join(out) + (self.newline if self.final_newline else "")
        return (b"\xef\xbb\xbf" if self.bom else b"") + text.encode("utf-8", "surrogateescape")


# ---------------------------------------------------------------------------
# Rule helpers
# ---------------------------------------------------------------------------

class Patch:
    """Applies rules to one document and logs every change."""

    def __init__(self, doc, log):
        self.doc = doc
        self.log = log
        self.changes = 0

    def note(self, sec, msg):
        self.changes += 1
        self.log(f"[{sec.name}] {msg}")

    def sections(self, *bases):
        return [s for s in self.doc.sections if s.header is not None and (not bases or s.base in bases)]

    def delete(self, bases, pattern, why=""):
        rx = re.compile(pattern, re.IGNORECASE)
        for sec in self.sections(*bases):
            kept = []
            for ln in sec.lines:
                if ln.key is not None and rx.search(ln.key):
                    self.note(sec, f"removed {ln.key}{' (' + why + ')' if why else ''}")
                    continue
                kept.append(ln)
            sec.lines = kept

    def rename(self, bases, pattern, targets, value=None, comment_out=False):
        """Rename matching keys. A target the file already defines is left alone, and the
        old key stays if no target could be written."""
        rx = re.compile(pattern, re.IGNORECASE)
        targets = [targets] if isinstance(targets, str) else targets
        for sec in self.sections(*bases):
            present = {ln.lkey for ln in sec.keys()}
            written = set()
            out = []
            for ln in sec.lines:
                m = rx.search(ln.key) if ln.key is not None else None
                if not m:
                    out.append(ln)
                    continue
                new_value = value(ln.value, m) if callable(value) else ln.value
                new = []
                keep_old = False
                for t in targets:
                    key = m.expand(t)
                    lk = key.lower()
                    if lk == ln.lkey:
                        keep_old = True
                        new.append(ln)
                    elif lk in written:
                        continue  # an earlier key already gave this value
                    elif lk in present:
                        self.log(f"[{sec.name}] kept {ln.key}: {key} is already defined")
                        keep_old = True
                    else:
                        new.append(Line.new(key, new_value, like=ln, commented=comment_out))
                        written.add(lk)
                if keep_old and ln not in new:
                    new.insert(0, ln)
                for n in new:
                    if n is not ln:
                        self.note(sec, f"{ln.key} -> {';' if comment_out else ''}{n.key}")
                out.extend(new)
                if not new:
                    self.note(sec, f"removed {ln.key} ({m.expand(targets[0])} is set earlier)")
            sec.lines = out

    def values(self, bases, key_pattern, fn):
        rx = re.compile(key_pattern, re.IGNORECASE)
        for sec in self.sections(*bases):
            for ln in sec.keys():
                if rx.search(ln.key):
                    new = fn(ln.value)
                    if new != ln.value:
                        self.note(sec, f"{ln.key}: {ln.value.strip()} -> {new.strip()}")
                        ln.set(value=new)


def unquote(value):
    m = re.match(r'^\s*"(.*)"\s*$', value, re.DOTALL)
    return (True, m.group(1)) if m else (False, value)


def parse_pair(value, default):
    parts = [p.strip() for p in unquote(value)[1].split(",")]
    out = []
    for i in range(2):
        try:
            out.append(float(parts[i]) if i < len(parts) and parts[i] != "" else default)
        except ValueError:
            out.append(default)
    return out


def fmt_pair(x, y):
    return f"{x:g}, {y:g}"


# ---------------------------------------------------------------------------
# 1.0
# ---------------------------------------------------------------------------

SECTION_RENAMES_10 = [
    # Background element sections follow their BGdef name, e.g. [MenuBG 0] -> [PauseBG 0].
    (re.compile(r"^menu info$", re.I), "Pause Menu"),
    (re.compile(r"^training info$", re.I), "Training Pause Menu"),
    (re.compile(r"^menubg", re.I), "PauseBG"),
    (re.compile(r"^trainingbg", re.I), "TrainingPauseBG"),
]

ANIM_PARAMS = "anim|spr|offset|facing|scale|xshear|angle|layerno|window|localcoord"
TEXT_PARAMS = "font|offset|scale|xshear|angle|text|layerno|window|localcoord"

RENAMES_10 = {
    "title info": [
        # 0.99 per-item confirm sounds. cursor.move.snd keeps its name.
        (r"^cursor\.(?!done\.|move\.)(.+)\.snd$", "cursor.done.\\1.snd"),
        (r"^menu\.accept\.key$", "menu.done.key"),
        (rf"^footer1\.({TEXT_PARAMS})$", "footer.title.\\1"),
        (rf"^footer2\.({TEXT_PARAMS})$", "footer.info.\\1"),
        (rf"^footer3\.({TEXT_PARAMS})$", "footer.version.\\1"),
        (r"^connecting\.host\.(.+)$", "connecting.\\1"),
    ],
    "select info": [
        (r"^p([12])\.teammenu\.accept\.key$", "p\\1.teammenu.done.key"),
        (r"^p([12])\.palmenu\.accept\.key$", "p\\1.palmenu.done.key"),
        (r"^p[12]\.palmenu\.random\.applypal$", "palmenu.random.applypal"),
        (r"^stage\.active\.font$", ["stage.font", "stage.active.font"]),
        (rf"^stage\.active\.({TEXT_PARAMS})$", "stage.\\1"),
        (r"^p([12])\.face\.slide\.dist$", "p\\1.face.maxdist"),
        (r"^p([12])\.face2\.slide\.dist$", "p\\1.face2.maxdist"),
    ],
    "vs screen": [
        (r"^p1\.accept\.key$", "done.key"),
        (r"^p1\.skip\.key$", "skip.key"),
        (r"^p([1-8])\.icon\.(offset|facing|scale|xshear|angle|layerno|window|localcoord)$",
         ["p\\1.icon.\\2", "p\\1.icon.done.\\2"]),
        (r"^p([12])\.slide\.dist$", "p\\1.maxdist"),
        (r"^p([12])\.face2\.slide\.dist$", "p\\1.face2.maxdist"),
    ],
    "victory screen": [
        (r"^winquote\.spacing$", "winquote.textspacing"),
        (r"^winquote\.delay$", "winquote.textdelay"),
        (r"^p([12])\.slide\.dist$", "p\\1.maxdist"),
        (r"^p([12])\.face2\.slide\.dist$", "p\\1.face2.maxdist"),
    ],
    "option info": [
        (r"^menu\.itemname\.menugame\.stunbar$", "menu.itemname.menugame.dizzy"),
        (r"^menu\.itemname\.menugame\.guardbar$", "menu.itemname.menugame.guardbreak"),
        (r"^menu\.itemname\.menugame\.redlifebar$", "menu.itemname.menugame.redlife"),
        (r"^menu\.itemname\.menuvideo\.vretrace$", "menu.itemname.menuvideo.vsync"),
        (rf"^keymenu\.bg\.active\.(.+)\.({ANIM_PARAMS})$", "keymenu.item.active.bg.\\1.\\2"),
        (rf"^keymenu\.bg\.(.+)\.({ANIM_PARAMS})$", "keymenu.item.bg.\\1.\\2"),
        (r"^keymenu\.p([12])\.pos$", "keymenu.p\\1.menuoffset"),
        (rf"^keymenu\.item\.p([12])\.({TEXT_PARAMS})$", "keymenu.p\\1.playerno.\\2"),
        # Early 1.0 nightly builds used keymenu.menu.*.
        (r"^keymenu\.menu\.(.+)$", "keymenu.\\1"),
    ],
    "training pause menu": [
        (r"^menu\.valuename\.dummycontrol\.(cooperative|ai|manual)$", "menu.valuename.dummycontrol_\\1"),
        (r"^menu\.valuename\.ailevel\.([1-8])$", "menu.valuename.ailevel_\\1"),
        (r"^menu\.valuename\.guardmode\.(none|auto)$", "menu.valuename.guardmode_\\1"),
        (r"^menu\.valuename\.dummymode\.(stand|crouch|jump|wjump)$", "menu.valuename.dummymode_\\1"),
        (r"^menu\.valuename\.distance\.(any|close|medium|far)$", "menu.valuename.distance_\\1"),
        (r"^menu\.valuename\.buttonjam\.(none|a|b|c|x|y|z|s|d|w)$", "menu.valuename.buttonjam_\\1"),
    ],
    "attract mode": [
        (r"^menu\.accept\.key$", "menu.done.key"),
    ],
    "challenger info": [
        (r"^text$", "text.text"),
    ],
    "continue screen": [
        (r"^accept\.key$", "done.key"),
    ],
    "dialogue info": [
        (r"^p([12])\.text\.spacing$", "p\\1.text.textspacing"),
        (r"^p([12])\.text\.delay$", "p\\1.text.textdelay"),
        (r"^key\.skip$", "skip.key"),
        (r"^key\.cancel$", "cancel.key"),
    ],
    "hiscore info": [
        (r"^item\.data\.(.+)$", "item.result.\\1"),
        (r"^title\.data\.(.+)$", "title.result.\\1"),
        (r"^accept\.key$", "done.key"),
    ],
}
for _sec in ("title info", "option info", "replay info", "pause menu", "training pause menu", "attract mode"):
    RENAMES_10.setdefault(_sec, [])[0:0] = [
        (rf"^menu\.bg\.active\.(.+)\.({ANIM_PARAMS})$", "menu.item.active.bg.\\1.\\2"),
        (rf"^menu\.bg\.(.+)\.({ANIM_PARAMS})$", "menu.item.bg.\\1.\\2"),
    ]

DELETES_10 = [
    (("languages",), r"^languages$", ""),
    (("vs screen",), r"^p2\.(accept|skip)\.key$", "P1's key is used"),
    (("victory screen",), r"^winquote\.time$", ""),
    (("attract mode",), r"^(credits|options)\.key$", "use the defaults"),
    (("option info",), r"^keymenu\.itemname\.playerno$", ""),
    ((), r"^menu\.uselocalcoord$", ""),
    (("title info",), r"^connecting\.join\.(?!text$).+$", "uses the connecting.* style"),
    (("continue screen", "victory screen", "win screen", "survival results screen", "time attack results screen"),
     r"^p[12]\.teammate\.(.+\.)?state$", "teammates follow the player"),
    (("select info",), r"^p[12]\.teammenu\.ratio[0-9]+\.icon\.", "Ratio moved to the ratio module"),
    (("warning info",), r"^text\.ratio\.text$", "Ratio moved to the ratio module"),
]

HISCORE_MODES = [("arcade", "Arcade"), ("teamarcade", "Team Arcade"), ("teamcoop", "Team Cooperative"),
                 ("timeattack", "Time Attack"), ("survival", "Survival"), ("survivalcoop", "Survival Cooperative")]


def rename_sections_10(p):
    for sec in p.doc.sections:
        if sec.header is None:
            continue
        m = LANG_RE.match(sec.name)
        lang, name = (m.group(1) + ".", m.group(2)) if m else ("", sec.name)
        for rx, new in SECTION_RENAMES_10:
            mm = rx.search(name.strip())
            if mm:
                renamed = lang + new + name.strip()[mm.end():]
                p.note(sec, f"section renamed to [{renamed}]")
                sec.rename(renamed)
                break


# 1.0 rules that are safe to run on any 1.0 file, because they only touch keys 1.0 doesn't
# read. They fix screenpacks marked 1.0 by earlier versions of this updater.
RENAMES_10_LEFTOVERS = {
    "music": [
        (r"^continueend\.(.+)$", "continue.end.\\1"),
        (r"^resultslose\.(.+)$", "results.lose.\\1"),
    ],
    "title info": [(r"^connecting\.host\.(.+)$", "connecting.\\1")],
    "dialogue info": [(r"^key\.skip$", "skip.key"), (r"^key\.cancel$", "cancel.key")],
    "hiscore info": [(r"^title\.text\.([a-z]+)$", "title.\\1.text")],
    "option info": [(r"^keymenu\.menu\.(.+)$", "keymenu.\\1")],
}


def step_10_leftovers(p):
    rename_sections_10(p)
    for bases, pattern, why in DELETES_10:
        p.delete(bases, pattern, why)
    for base, rules in RENAMES_10_LEFTOVERS.items():
        for pattern, targets in rules:
            p.rename((base,), pattern, targets)
    for pattern, targets in RENAMES_10["training pause menu"]:
        if "valuename" in pattern:
            p.rename(("training pause menu",), pattern, targets)


def step_10(p):
    rename_sections_10(p)

    for bases, pattern, why in DELETES_10:
        p.delete(bases, pattern, why)

    # Values that changed format.
    pair_y = lambda v: re.sub(r"^\s*([^,]*),\s*([^,]*?)\s*$", r"\2", v)
    p.values(("victory screen",), r"^winquote\.spacing$", pair_y)
    p.values(("dialogue info",), r"^p[12]\.text\.spacing$", pair_y)
    p.values(("hiscore info",), r"^item\.name\.text$", lambda v: '"%s"' if unquote(v)[0] else "%s")

    def int_format(v):
        v = re.sub(r"%0?([0-9]+)[si]", r"%0\1d", v)
        return re.sub(r"%[si]", "%d", v)
    p.values(("hiscore info",), r"^item\.rank\.?[0-9]*\.text$", int_format)
    p.values(("hiscore info",), r"^item\.data\.(?!time\.).*text$", int_format)
    p.values(("hiscore info",), r"^item\.(data\.text\.win|rank\.text\.default|rank\.text\.[0-9]+)$", int_format)
    p.values(("continue screen", "attract mode"), r"^credits\.text$", int_format)

    normalize_key_lists(p)

    for sec in p.sections(*MEMBER_SECTIONS):
        merge_members(p, sec, "offset", 0.0, lambda a, b: a + b)
        merge_members(p, sec, "scale", 1.0, lambda a, b: a * b)

    # pN.memberM.* -> the member's own player number.
    for sec in p.sections():
        for ln in sec.keys():
            m = re.match(r"^p([12])(\..*)$", ln.key, re.I)
            mm = re.search(r"\.member([1-4])", m.group(2), re.I) if m else None
            if mm:
                rest = m.group(2)
                new = f"p{PLAYER_MEMBER_MAP[int(m.group(1))][int(mm.group(1)) - 1]}{rest[:mm.start()]}{rest[mm.end():]}"
                p.note(sec, f"{ln.key} -> {new}")
                ln.set(key=new)

    for sec in p.sections():
        for ln in sec.keys():
            m = re.match(r"^(.*\bboxcursor)\.alpharange$", ln.key, re.I)
            if m:
                p.note(sec, f"{ln.key} -> {m.group(1)}.pulse")
                ln.set(key=f"{m.group(1)}.pulse", value="30, 20, 30")

    # Empty '...itemname.*empty' entries become spacers.
    for sec in p.sections(*MENU_SECTIONS):
        used = {ln.lkey for ln in sec.keys()}
        for ln in sec.keys():
            m = re.match(r"^(.+\.itemname\..*?)empty$", ln.key, re.I)
            if m and unquote(ln.value)[1].strip() == "":
                key, n = m.group(1) + "spacer", 2
                while key.lower() in used:
                    key, n = f"{m.group(1)}spacer{n}", n + 1
                used.add(key.lower())
                p.note(sec, f"{ln.key} -> {key}")
                ln.set(key=key, value="-")

    expand_hiscore_title(p)
    slide_speed_to_velocity(p)

    # Cell overrides are 0-based: cell.<row>.<col> -> cell.<row-1>-<col-1>.
    for sec in p.sections("select info"):
        for ln in sec.keys():
            m = re.match(r"^cell\.([0-9]+)\.([0-9]+)\.(offset|facing|skip)$", ln.key, re.I)
            if m:
                new = f"cell.{int(m.group(1)) - 1}-{int(m.group(2)) - 1}.{m.group(3).lower()}"
            else:
                m = re.match(r"^p([12])\.cursor\.(active|done)\.([0-9]+)\.([0-9]+)\.(anim|spr|offset|facing|scale)$", ln.key, re.I)
                if not m:
                    continue
                new = f"p{m.group(1)}.cursor.{m.group(2).lower()}.{int(m.group(3)) - 1}-{int(m.group(4)) - 1}.{m.group(5).lower()}"
            p.note(sec, f"{ln.key} -> {new}")
            ln.set(key=new)

    for base, rules in RENAMES_10.items():
        for pattern, targets in rules:
            p.rename((base,), pattern, targets)
    normalize_key_lists(p)  # keys renamed to *.key above

    # 0.99 key menus were placed from the screen corner. Keep them there.
    for sec in p.sections("option info"):
        if any(ln.lkey.startswith("keymenu.") and ".itemname." not in ln.lkey for ln in sec.keys()):
            for key, value in (("keymenu.pos", "0, 0"), ("keymenu.window.margins.y", "0, 0"),
                               ("keymenu.window.visibleitems", "0")):
                if not sec.has(key):
                    insert_before_tail(sec, [Line.new(key, value)])
                    p.note(sec, f"added {key} = {value}")


def normalize_key_lists(p):
    """Key lists have no quotes, '$' or '&'."""
    for sec in p.sections():
        for ln in sec.keys():
            if not (ln.lkey.endswith(".key") or ln.lkey == "glyphs"):
                continue
            v = ln.value.replace('"', "")
            if ln.lkey.endswith(".key"):
                v = v.replace("$", "")
                if "&" in v:
                    v = ", ".join(t.strip() for t in v.split("&") if t.strip())
                elif v != ln.value:
                    v = v.strip()
            if v != ln.value:
                p.note(sec, f"{ln.key}: {ln.value.strip()} -> {v.strip()}")
                ln.set(value=v)


def merge_members(p, sec, prop, default, combine):
    """0.99 pN.memberM.* values add to pN.*. Write one value per player. A computed value also
    gets a .done copy; a value that didn't change is inherited by .done in 1.0."""
    groups = {}
    for i, ln in enumerate(sec.lines):
        if ln.key is None:
            continue
        m = re.match(rf"^p([12])\.(?:member([1-4])\.)?(face2?\.)?{prop}$", ln.key, re.I)
        if m:
            g = groups.setdefault((int(m.group(1)), (m.group(3) or "").lower()), {"base": None, "members": {}, "lines": []})
            val = parse_pair(ln.value, default)
            if m.group(2):
                g["members"][int(m.group(2))] = val
            else:
                g["base"] = val
            g["lines"].append(i)
    if not groups:
        return
    present = {ln.lkey for ln in sec.keys()}
    replace = {}
    drop = set()
    for (player, kind), g in groups.items():
        members = set(g["members"])
        if g["base"] is not None:
            members.add(1)
        anchor = sec.lines[g["lines"][0]]
        new = []
        for member in sorted(members):
            n = PLAYER_MEMBER_MAP[player][member - 1]
            bx, by = g["base"] or (default, default)
            mx, my = g["members"].get(member, (default, default))
            key = f"p{n}.{kind}{prop}"
            value = fmt_pair(combine(bx, mx), combine(by, my))
            if member == 1 and not g["members"]:
                new.append(sec.lines[g["lines"][0]])  # unchanged base value
                continue
            new.append(Line.new(key, value, like=anchor))
            done = f"p{n}.{kind}done.{prop}"
            if sec.base in ("select info", "vs screen") and done.lower() not in present:
                new.append(Line.new(done, value, like=anchor))
        for ln in new:
            if ln is not anchor:
                p.note(sec, f"{ln.key} = {ln.value}")
        replace[g["lines"][0]] = new
        drop.update(g["lines"][1:])
    out = []
    for i, ln in enumerate(sec.lines):
        if i in replace:
            out.extend(replace[i])
        elif i not in drop:
            out.append(ln)
    sec.lines = out


def slide_speed_to_velocity(p):
    """slide.speed -> velocity. The X speed takes the sign of the portrait's facing."""
    for sec in p.sections(*MEMBER_SECTIONS):
        facing = {}
        for ln in sec.keys():
            m = re.match(r"^p([0-9]+)\.(?:(face2?)\.)?facing$", ln.key, re.I)
            if m:
                try:
                    facing[(int(m.group(1)), (m.group(2) or "plain").lower())] = float(ln.value.split(",")[0] or 1)
                except ValueError:
                    pass
        pattern = r"^p([0-9]+)\.(face2?)\.slide\.speed$" if sec.base == "select info" else r"^p([0-9]+)\.(face2\.)?slide\.speed$"
        for ln in sec.keys():
            m = re.match(pattern, ln.key, re.I)
            if not m:
                continue
            player = int(m.group(1))
            kind = (m.group(2) or "plain").rstrip(".").lower()
            other = "face" if kind == "plain" else "plain"
            f = facing.get((player, kind), facing.get((player, other), 1.0))
            vx, vy = parse_pair(ln.value, 0.0)
            key = f"p{player}.velocity" if kind == "plain" else f"p{player}.{kind}.velocity"
            if sec.has(key):
                p.log(f"[{sec.name}] kept {ln.key}: {key} is already defined")
                continue
            p.note(sec, f"{ln.key} -> {key} (facing {f:g})")
            ln.set(key=key, value=fmt_pair(vx * f, vy))


def expand_hiscore_title(p):
    """0.99 filled title.text's %s with the mode name. 1.0 has a title per mode."""
    names = dict(HISCORE_MODES)
    for sec in p.doc.find("select info"):
        for mode, _ in HISCORE_MODES:
            ln = sec.get(f"title.{mode}.text")
            if ln is not None:
                names[mode] = unquote(ln.value)[1]
    for sec in p.sections("hiscore info"):
        title = sec.get("title.text")
        if title is None:
            continue
        quoted, text = unquote(title.value)
        new = []
        for mode, _ in HISCORE_MODES:
            key = f"title.{mode}.text"
            if sec.has(key):
                continue
            value = text.replace("%s", names[mode], 1) if "%s" in text else text
            new.append(Line.new(key, f'"{value}"' if quoted else value, like=title, comment=""))
        if new:
            i = sec.lines.index(title)
            sec.lines[i + 1:i + 1] = new
            p.note(sec, f"title.text -> title.<mode>.text for {len(new)} modes")


def insert_before_tail(sec, lines):
    """Insert before the blank and comment lines that end a section, which usually belong to the next one."""
    i = len(sec.lines)
    while i > 0 and sec.lines[i - 1].key is None and (not sec.lines[i - 1].text().strip() or sec.lines[i - 1].text().lstrip().startswith(";")):
        i -= 1
    sec.lines[i:i] = lines


# ---------------------------------------------------------------------------
# 1.1
# ---------------------------------------------------------------------------

# Engine buttons of 1.0 key lists. Names are case-sensitive: d is the D button, D is down.
KEY_TOKENS = {
    "a": "BTN:a", "b": "BTN:b", "c": "BTN:c", "x": "BTN:x", "y": "BTN:y", "z": "BTN:z",
    "d": "BTN:d", "w": "BTN:w", "s": "BTN:start", "m": "BTN:menu",
    "U": "BTN:up", "D": "BTN:down", "L": "BTN:left", "B": "BTN:left", "R": "BTN:right", "F": "BTN:right",
}

# 1.0 key settings whose action has another name.
ACTION_RENAMES_11 = {
    "challenger info": {"key": "action"},
    "infobox": {"keycode": "action"},
    "continue screen": {"skip.key": "cancel.action"},
    "dialogue info": {"skip.key": "done.action"},
    "victory screen": {"skip.key": "done.action"},
    "win screen": {"cancel.key": "done.action"},
    "survival results screen": {"cancel.key": "done.action"},
    "time attack results screen": {"cancel.key": "done.action"},
    "vs screen": {"skip.key": "order.done.action"},
    "hiscore info": {"cancel.key": "done.action"},
    "scenedef": {"key.skip": "skip.action", "key.cancel": "cancel.action"},
}

DELETES_11 = [
    (("select info",), r"^stage\.randomselect$", "Random follows select.def randomselect lines"),
    (("hiscore info",), r"^timer\.displaytime$", ""),
    (("warning info",), r"^text\.(keys|pad|reload|noreload)\.", "removed with Key Config"),
    (("option info",), r"^keymenu\.", "Key Config is replaced by Input Settings"),
    (("option info",), r"^menu\.item\.(info|value\.conflict)\.", "removed with Key Config"),
    (("option info",), r"^menu\.valuename\.(esc|f|page)$", "removed with Key Config"),
    (("option info", "pause menu", "training pause menu"), r"^menu\.itemname\.(.+\.)?(keyboard|gamepad)$",
     "Key Config is replaced by Input Settings"),
    (("title info", "option info"), r"^textinput\.(?!.+\.text$)", "text prompts use [Keyboard Info]"),
    (("pause menu", "training pause menu"), r"^movelist\.(glyphs|overlay)\.", "movelists use the pause menu layout"),
]

# Movelist layout params that move to movelist.menu.*. Movelists now inherit the pause menu
# look, so these are written commented out.
MOVELIST_11 = [
    (r"^movelist\.text\.(?!offset$|text$)(.+)$", "movelist.menu.item.\\1"),
    (r"^movelist\.arrow\.(up|down)\.(.+)$", "movelist.menu.arrow.\\1.\\2"),
    (r"^movelist\.window\.(.+)$", "movelist.menu.window.\\1"),
]

DEFAULT_FONTS_10 = {"font2": "f-6x9.def", "font3": "jg.fnt"}


def convert_tokens(value, keycode):
    tokens = []
    for t in re.split(r"[,&]", unquote(value)[1].replace('"', "").replace("$", "")):
        t = t.strip()
        if not t:
            continue
        if keycode:
            t = t if t.upper().startswith("KEY:") else f"KEY:{t}"
        else:
            t = KEY_TOKENS.get(t, t)
        if t not in tokens:
            tokens.append(t)
    return ", ".join(tokens)


def step_11(p):
    step_10_leftovers(p)
    p.rename(("select info",), r"^p([12])\.swap\.snd$", "p\\1.slot.snd")
    p.rename(("option info",), r"^menu\.valuename\.(yes|enabled)$", "menu.valuename.on")
    p.rename(("option info",), r"^menu\.valuename\.(no|disabled)$", "menu.valuename.off")
    add_default_fonts(p)

    for bases, pattern, why in DELETES_11:
        p.delete(bases, pattern, why)

    p.rename(("vs screen",), r"^orderselect\.enabled$", "order.enabled")
    p.rename(("vs screen",), r"^done\.time$", "order.done.time")
    p.rename(("vs screen",), r"^timer\.(.+)$", "order.timer.\\1")
    p.rename(("select info",), r"^paletteselect$", "palette.select")

    # Pause menus have Battle Controls instead of the Button Config submenu.
    for sec in p.sections("pause menu", "training pause menu"):
        out = []
        for ln in sec.lines:
            if ln.key is not None and re.match(r"^menu\.itemname\.menuinput\.", ln.key, re.I):
                p.note(sec, f"removed {ln.key} (Battle Controls replace Button Config)")
                continue
            if ln.key is not None and ln.lkey == "menu.itemname.menuinput":
                if sec.has("menu.itemname.buttonsetup"):
                    p.note(sec, f"removed {ln.key}")
                    continue
                p.note(sec, f"{ln.key} -> menu.itemname.buttonsetup")
                ln.set(key="menu.itemname.buttonsetup")
            out.append(ln)
        sec.lines = out

    convert_movelists(p)
    convert_actions(p)


def add_default_fonts(p):
    """1.0 declared font2 and font3 by default. Keep them for screenpacks that use them."""
    files = p.doc.find("files")
    if not files:
        return
    declared = {ln.lkey for s in files for ln in s.keys()}
    used = set()
    for sec in p.sections():
        for ln in sec.keys():
            if ln.lkey.endswith("font") or ln.lkey.endswith(".font"):
                first = unquote(ln.value)[1].split(",")[0].strip()
                if first.isdigit():
                    used.add(f"font{first}")
    new = [Line.new(k, v) for k, v in DEFAULT_FONTS_10.items() if k in used and k not in declared]
    if new:
        sec = files[0]
        last = max((i for i, ln in enumerate(sec.lines) if ln.key is not None and re.match(r"^font[0-9]+$", ln.key, re.I)), default=None)
        if last is None:
            insert_before_tail(sec, new)
        else:
            sec.lines[last + 1:last + 1] = [Line.new(n.key, n.value, like=sec.lines[last], comment="") for n in new]
        for n in new:
            p.note(sec, f"added {n.key} = {n.value} (1.0 default)")


def convert_movelists(p):
    for sec in p.sections("pause menu", "training pause menu"):
        old = [ln for ln in sec.keys() if re.match(r"^movelist\.(pos|text\.|arrow\.|window\.)", ln.key, re.I)]
        if not old:
            continue
        # The title was placed from movelist.pos. It's placed from the screen corner now.
        pos = sec.get("movelist.pos")
        title = sec.get("movelist.title.offset")
        px, py = parse_pair(pos.value, 0.0) if pos else (10.0, 20.0)
        tx, ty = parse_pair(title.value, 0.0) if title else (150.0, 0.0)
        if pos is not None or title is not None:
            value = fmt_pair(px + tx, py + ty)
            if title is not None:
                p.note(sec, f"movelist.title.offset: {title.value.strip()} -> {value} (no longer relative to movelist.pos)")
                title.set(value=value)
            else:
                i = sec.lines.index(pos)
                sec.lines.insert(i, Line.new("movelist.title.offset", value, like=pos, comment=""))
                p.note(sec, f"added movelist.title.offset = {value} (no longer relative to movelist.pos)")
        # Rows started at movelist.pos + movelist.text.offset.
        text = sec.get("movelist.text.offset")
        ox, oy = parse_pair(text.value, 0.0) if text else (0.0, 12.0)
        out = []
        for ln in sec.lines:
            if ln in (pos, text):
                if ln is pos and not sec.has("movelist.menu.pos"):
                    value = fmt_pair(px + ox, py + oy)
                    out.append(Line.new("movelist.menu.pos", value, like=ln, commented=True))
                    p.note(sec, f"movelist.pos, movelist.text.offset -> ;movelist.menu.pos = {value}")
                continue
            out.append(ln)
        sec.lines = out
        p.delete((sec.base,), r"^movelist\.text\.text$", "movelist rows show the movelist lines")
        for pattern, target in MOVELIST_11:
            p.rename((sec.base,), pattern, target, comment_out=True)
    p.rename(("pause menu", "training pause menu"), r"^movelist\.title\.uppercase$", "movelist.menu.title.uppercase")


def convert_actions(p):
    """.key and .keycode settings -> commented-out .action. The engine defaults apply, and the
    old buttons stay one uncomment away."""
    for sec in p.doc.sections:
        if sec.header is None:
            continue
        renames = ACTION_RENAMES_11.get(sec.base, {})
        written = {}
        palette = None
        out = []
        for ln in sec.lines:
            if ln.key is None:
                out.append(ln)
                continue
            lk = ln.lkey
            target = renames.get(lk)
            keycode = lk.endswith("keycode")
            if target is None:
                if lk.endswith(".key"):
                    target = ln.key[:-4] + ".action"
                elif lk.endswith(".keycode"):
                    target = ln.key[:-8] + ".action"
                else:
                    out.append(ln)
                    continue
            value = convert_tokens(ln.value, keycode)
            tl = target.lower()
            if sec.has(target):
                p.log(f"[{sec.name}] removed {ln.key}: {target} is already defined")
                p.changes += 1
                continue
            if tl in written:
                # Two old keys for one action: keep both button lists.
                prev = written[tl]
                merged = ", ".join(dict.fromkeys([t.strip() for t in (prev.value + "," + value).split(",") if t.strip()]))
                prev.set(value=merged)
                p.note(sec, f"{ln.key} -> ;{target} (merged)")
                continue
            new = Line.new(target, value, like=ln, commented=True)
            written[tl] = new
            p.note(sec, f"{ln.key} -> ;{target} = {value}")
            out.append(new)
            # 1.0 picked the palette with the confirm button. Show how to keep that.
            if sec.base == "select info" and lk == "done.key" and len(value.split(",")) > 1:
                palette = (new, value)
        sec.lines = out
        if palette is not None and not sec.has("palette.action"):
            new, value = palette
            i = sec.lines.index(new)
            sec.lines.insert(i + 1, Line.new("palette.action", value, like=new, commented=True, comment=""))
            p.note(sec, f"added ;palette.action = {value}")


# ---------------------------------------------------------------------------
# Files and versions
# ---------------------------------------------------------------------------

STEPS = {"1.0": step_10, "1.1": step_11}


def parse_version(text):
    m = re.match(r"^\s*\"?\s*([0-9]+)(?:\.([0-9]+))?", text or "")
    return (int(m.group(1)), int(m.group(2) or 0)) if m else None


def vtuple(v):
    return tuple(int(x) for x in v.split("."))


def file_kind(doc):
    names = {s.base for s in doc.sections if s.header is not None}
    if names & {"title info", "select info", "option info", "vs screen"}:
        return "screenpack"
    if "scenedef" in names:
        return "storyboard"
    return None


def detect_version(doc):
    info = doc.first("info")
    ln = info.get("ikemenversion") if info is not None else None
    return (ln.value.strip() if ln is not None else None), (parse_version(ln.value) if ln is not None else None)


def set_version(doc, version):
    info = doc.first("info")
    if info is None:
        # The engine reads [Info] wherever it is. Put it first, like the screenpacks that have one.
        info = Section("[Info]")
        info.lines = [Line.new("ikemenversion", version), Line("")]
        doc.sections.insert(0, info)
        return
    ln = info.get("ikemenversion")
    if ln is not None:
        ln.set(value=version)
    else:
        info.lines.insert(0, Line.new("ikemenversion", version, like=next(iter(info.keys()), None), comment=""))


def update(data, target, assume=None, log=print):
    """Return (new bytes or None, message). assume overrides the file's ikemenversion."""
    doc = Document(data)
    kind = file_kind(doc)
    if kind is None:
        return None, "not a screenpack or storyboard file, nothing changed"
    p = Patch(doc, log)
    if kind == "storyboard":
        if vtuple(target) >= (1, 1):
            convert_actions(p)
        if not p.changes:
            return None, "storyboard is up to date"
        return doc.encode(), f"storyboard updated ({p.changes} changes)"

    raw, current = detect_version(doc)
    if assume is not None:
        current = vtuple(assume)
    steps = [v for v in VERSIONS if vtuple(v) <= vtuple(target) and (current is None or vtuple(v) > current)]
    if not steps:
        return None, f"ikemenversion {raw} is already {target} or newer, nothing changed"
    for v in steps:
        log(f"--- updating to {v}")
        STEPS[v](p)
    set_version(doc, steps[-1])
    source = raw or "no ikemenversion"
    if assume is not None:
        source += f", treated as {assume}"
    return doc.encode(), f"updated from {source} to {steps[-1]} ({p.changes} changes)"


def backup_path(path):
    candidate = path + ".bak"
    n = 2
    while os.path.exists(candidate):
        candidate, n = f"{path}.bak{n}", n + 1
    return candidate


def choose_target(path, raw):
    """Console menu. Returns (target, assume) or None to skip the file."""
    print(f"\n{path}")
    print(f"ikemenversion: {raw or 'none'}")
    current = parse_version(raw) if raw else None
    options = []
    for v in reversed(VERSIONS):
        if current is None or vtuple(v) > current:
            options.append((f"Update to {v}" + (" (latest)" if v == LATEST else ""), (v, None)))
    if current is None:
        options.append((f"The file is already a 1.0 screenpack: update it to {LATEST}", (LATEST, "1.0")))
    if not options:
        print("Already up to date.")
        return None
    for i, (label, _) in enumerate(options, 1):
        print(f"  {i}) {label}")
    print("  0) Skip this file")
    while True:
        answer = input("Choose [1]: ").strip() or "1"
        if answer == "0":
            return None
        if answer.isdigit() and 1 <= int(answer) <= len(options):
            return options[int(answer) - 1][1]


def pause():
    try:
        if sys.stdin.isatty():
            input("Press Enter to exit...")
    except Exception:
        pass


def pick_files():
    import tkinter as tk
    from tkinter import filedialog
    root = tk.Tk()
    root.withdraw()
    root.update()
    paths = filedialog.askopenfilenames(
        title="Select screenpack files to update (system.def, storyboards)",
        filetypes=[("Screenpack files", "*.def"), ("INI files", "*.ini"), ("All files", "*.*")],
    )
    root.destroy()
    return list(paths)


def main(argv=None):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    parser = argparse.ArgumentParser(description="Update Ikemen GO screenpacks (system.def) and storyboards.")
    parser.add_argument("paths", nargs="*", help="files to update")
    parser.add_argument("--target", choices=VERSIONS, help=f"version to update to (default {LATEST})")
    parser.add_argument("--from", dest="assume", choices=VERSIONS[:-1],
                        help="treat the files as this version, e.g. a 1.0 screenpack without ikemenversion")
    parser.add_argument("--stdout", action="store_true", help="print the result instead of changing the file")
    parser.add_argument("--quiet", action="store_true", help="only print the summary")
    args = parser.parse_args(argv)

    paths = args.paths
    if not paths:
        if sys.platform != "win32":
            parser.print_help(sys.stderr)
            sys.exit(1)
        try:
            paths = pick_files()
        except Exception as e:
            print(f"Error opening file dialog: {e}", file=sys.stderr)
        if not paths:
            print("No file selected.", file=sys.stderr)
            pause()
            return
    interactive = args.target is None and sys.stdin.isatty() and not args.stdout
    log = (lambda msg: None) if args.quiet else (lambda msg: print(msg, file=sys.stderr))

    for path in paths:
        try:
            with open(path, "rb") as f:
                data = f.read()
        except OSError as e:
            print(f"{path}: {e}", file=sys.stderr)
            continue
        target, assume = args.target or LATEST, args.assume
        if interactive:
            doc = Document(data)
            if file_kind(doc) == "screenpack":
                choice = choose_target(path, detect_version(doc)[0])
                if choice is None:
                    continue
                target, assume = choice
        new, message = update(data, target, assume, log)
        if args.stdout:
            sys.stdout.buffer.write(new if new is not None else data)
            sys.stdout.flush()
        elif new is not None:
            backup = backup_path(path)
            shutil.copy2(path, backup)
            with open(path, "wb") as f:
                f.write(new)
            message += f", backup: {backup}"
        print(f"{path}: {message}", file=sys.stderr)
    if interactive or not args.paths:
        pause()


if __name__ == "__main__":
    main()
