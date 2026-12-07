"""gui/common.py - Shared helpers: the app name, album labels, page headings,
profiles, the app's own settings file (gui.json) and small table helpers."""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
from pathlib import Path

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QAbstractItemView, QFrame, QHeaderView, QLabel, QMenu, QStyledItemDelegate,
                               QTableWidget, QTableWidgetItem, QVBoxLayout)

from .i18n import tr
from .style import GUESSED_LABEL, STATUS, SUGGESTED_LABEL, TIER_LABELS


HERE = Path(__file__).resolve().parent.parent       # the repo root (the engine modules)
sys.path.insert(0, str(HERE))
import exclusions as ex  # noqa: E402
import plan as planmod  # noqa: E402,F401  (pages import it from here)
import profiles as pf  # noqa: E402
import reasons  # noqa: E402,F401  (pages import it from here)

APP = "TagMender"


def notify(win, setting, title, body="") -> bool:
    """Tell you something finished while TagMender is in the background, when this computer's
    settings say so (app_settings notifications.finished or .watch): the window asks for
    attention, and the desktop shows a notification where notify-send is installed. True
    when told."""
    import shutil
    import subprocess
    import app_settings
    try:
        if not app_settings.get(f"notifications.{setting}", True):
            return False
    except Exception:
        return False
    if win is None or win.isActiveWindow():
        return False
    from PySide6.QtWidgets import QApplication
    QApplication.alert(win, 0)
    tool = shutil.which("notify-send")
    if tool and os.environ.get("QT_QPA_PLATFORM") != "offscreen":
        try:
            subprocess.Popen([tool, "--app-name", APP, title, body], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL)
        except OSError:
            pass
    return True


# OUT-3: the reason codes of an album held because a database was busy or not answering
BUSY_CODES = planmod.BUSY_CODES
_BUSY_KINDS = ("outage", "rate_limited", "invalid_response")
_DATABASES = {"musicbrainz": "MusicBrainz", "mb": "MusicBrainz", "discogs": "Discogs"}


def busy_held(album) -> list:
    """OUT-3: an Unresolved album held only because MusicBrainz or Discogs was busy or not
    answering when it was looked up (OUT-2: reason rate_limited or <site>_unavailable) - no
    verdict on it: the names of the databases that did not answer ("MusicBrainz"), [] for any
    other album. The web, or a clue site (AcoustID, CUETools), not answering is no hold: they
    only add evidence (watcher._status_of)."""
    a = album or {}
    if a.get("status") != "unresolved":
        return []
    return _busy_names(a)


def _busy_names(a) -> list:
    """The databases (MusicBrainz, Discogs) album A's look-up found busy or not answering, [] when
    its reason names none."""
    ident = a.get("identification") or {}
    codes = a.get("reason_codes") or ident.get("reason_codes") or ()
    if not any(c in BUSY_CODES for c in codes):
        return []
    names = [_DATABASES[k] for k, v in (ident.get("provider_errors") or {}).items()
             if k in _DATABASES and v in _BUSY_KINDS]
    names += [_DATABASES[c[:-len("_unavailable")]] for c in codes
              if c in ("musicbrainz_unavailable", "discogs_unavailable")]
    return list(dict.fromkeys(names))


def busy_retried(album) -> list:
    """OUT-3, OUT-2/HF-4: the databases that did not answer for an album the app looks up again by
    itself - one held for them (busy_held), or one written from a busy database's closest
    (identification busy_closest: its reason promises it is looked up again), not yet applied;
    [] for any other album. Only the retry counts it: its row is ticked and labelled as before."""
    a = album or {}
    if a.get("status") == "unresolved":
        return busy_held(a)
    if a.get("status") not in ("ready", "unchanged", "skipped") or \
            not (a.get("identification") or {}).get("busy_closest"):
        return []
    return _busy_names(a)


def label_for(album):
    """'Ignored' / 'Skipped' for excluded albums (never 'Unresolved'), else the status word."""
    st = album["status"]
    if st in ("excluded", "skipped") and album.get("label"):
        return STATUS[st][0], album["label"]
    sym, word = STATUS.get(st, ("·", st.title()))[:2]
    word = tr(word)
    busy = busy_held(album) if st == "unresolved" else []
    if busy:                                           # (OUT-3: no verdict - "Unresolved · MusicBrainz busy")
        return sym, tr("{0} · {1} busy").format(word, " / ".join(busy))
    if st == planmod.LISTED and planmod.plain_pending(album):
        return sym, tr("{0} · Edited, not saved").format(word)       # (EDT-2: Save Tags writes it)
    # how far identification got, beside the status: an album whose pressing, or release, is not
    # proven says so ("Ready · Partial")
    tier = (album.get("identification") or {}).get("tier")
    if st not in ("unresolved", "excluded", "skipped") and tier in TIER_LABELS:
        # (TIE-1: a pressing a tie-break proposed says so: "Ready · Album known · pressing suggested")
        known = tier == "album_only" and suggested_pressing(album)
        word = f"{word} · {tr(SUGGESTED_LABEL if known else TIER_LABELS[tier])}"
    elif st not in ("unresolved", "excluded", "skipped") and \
            ((album.get("identification") or {}).get("guessed") or {}).get("ref"):
        # (TIE-1, 2026-11-20: a guessed pressing is written in full, its tier exact - never a plain
        # "Ready" beside a proven one)
        word = f"{word} · {tr(GUESSED_LABEL)}"
    return sym, word


def suggested_pressing(album) -> dict:
    """TIE-1: the pressing a tie-break proposed for the album (the plan's identification
    "suggested": its "ref", "id", "url", "by", "others" ...), or {} when there is none."""
    sg = ((album or {}).get("identification") or {}).get("suggested") or {}
    return sg if isinstance(sg, dict) and sg.get("ref") else {}


# the order a summary lists statuses in: what can be applied first, then what needs a look
ORDER = ("ready", "unresolved", "blocked", "conflict", "failed", "done", "unchanged", "excluded", "skipped")


def plural(n, word, many=None) -> str:
    """'1 file', '11 files'."""
    return f"{n} {word if n == 1 else (many or word + 's')}"


def counts_text(counts) -> str:
    """{"ready": 3, "unchanged": 1} as the status column says it: "3 Ready, 1 Up to date"."""
    keys = sorted(counts, key=lambda k: (ORDER.index(k) if k in ORDER else len(ORDER), k))
    return ", ".join(f"{counts[k]} {tr(STATUS[k][1]) if k in STATUS else k.replace('_', ' ').capitalize()}"
                     for k in keys if counts[k])


def counts_by_label(albums) -> str:
    """The summary as the rows say it: "3 Ready, 1 Ignored, 1 Skipped" (an excluded album is
    counted by its label, as label_for names it; a tier such as "Partial" is not split out)."""
    counts, order = {}, {}
    for a in albums:
        st = a["status"]
        word = a["label"] if st in ("excluded", "skipped") and a.get("label") else \
            (tr(STATUS[st][1]) if st in STATUS else st.replace("_", " ").capitalize())
        counts[word] = counts.get(word, 0) + 1
        order.setdefault(word, ORDER.index(st) if st in ORDER else len(ORDER))
    return ", ".join(f"{n} {w}" for w, n in sorted(counts.items(), key=lambda x: (order[x[0]], x[0])))


def album_words(path, root=None) -> str:
    """An album folder as every list names it: its own name first, then the folder it is in -
    unless that folder is `root` (a watched folder: "Moss — inbox" would read as an artist)."""
    p = Path(str(path))
    if root is not None and os.path.normpath(str(p.parent)) == os.path.normpath(str(root)):
        return p.name or str(path)
    return f"{p.name} — {p.parent.name}" if p.parent.name else (p.name or str(path))


def music_paths(mime) -> list:
    """The dropped folders and audio files (an image, a PDF or a web link is not music)."""
    out = []
    for u in mime.urls() if mime is not None and mime.hasUrls() else []:
        if not u.isLocalFile():
            continue
        p = u.toLocalFile()
        if os.path.splitext(p)[1].lower() in ex.AUDIO_EXT or os.path.isdir(p):
            out.append(p)
    return out


LOGO = Path(__file__).resolve().parent.parent / "assets" / "icon" / "tagmender-icon.svg"
LOGO_PX, RULE_W = 26, 220


class TitleLabel(QLabel):
    """A page's title with the TagMender logo before it and a thin rule under it in the logo's
    green and red (drawn, so the title stays one label: its text can still be set)."""

    _logo = None

    def __init__(self, text=""):
        super().__init__(text)
        self._brand = None
        self.setContentsMargins(0, 0, 0, 0)

    def branded(self) -> bool:
        """Every screen's title: the main window's pages, Preferences (Profiles and Setup among
        them) and the dialogs with a page title."""
        return True

    def showEvent(self, e):
        super().showEvent(e)
        on = self.branded()
        if on != self._brand:
            self._brand = on
            self.setContentsMargins(LOGO_PX + 10, 0, 0, 7) if on else self.setContentsMargins(0, 0, 0, 0)
            self.setMinimumHeight(LOGO_PX + 7 if on else 0)

    def paintEvent(self, e):
        super().paintEvent(e)
        if not self._brand:
            return
        from PySide6.QtGui import QColor, QIcon, QLinearGradient, QPainter
        from .style import tokens
        p = QPainter(self)
        if TitleLabel._logo is None:
            TitleLabel._logo = QIcon(str(LOGO)) if LOGO.exists() else False
        h = self.height() - 7
        if TitleLabel._logo:
            p.drawPixmap(0, max(0, (h - LOGO_PX) // 2), TitleLabel._logo.pixmap(LOGO_PX, LOGO_PX))
        t = tokens()
        g = QLinearGradient(0, 0, RULE_W, 0)
        for at, key in ((0.0, "brand_green"), (1.0, "brand_red")):
            r, gr, b, alpha = (float(x) for x in t[key].strip("rgba() ").split(","))
            g.setColorAt(at, QColor.fromRgbF(r / 255, gr / 255, b / 255, alpha))
        p.fillRect(0, self.height() - 3, min(RULE_W, self.width()), 3, g)
        p.end()


def heading(text, hint=""):
    """A page's title (the logo before it, the green-to-red rule under it), then its hint."""
    box = QVBoxLayout()
    box.setSpacing(4)
    t = TitleLabel(text)
    t.setProperty("role", "title")
    t.setAccessibleName(text)
    box.addWidget(t)
    if hint:
        h = QLabel(hint)
        h.setProperty("role", "hint")
        h.setWordWrap(True)
        box.addWidget(h)
    return box


def separator():
    """A hairline between sections (instead of a box)."""
    f = QFrame()
    f.setProperty("role", "separator")
    f.setFrameShape(QFrame.NoFrame)
    f.setFixedHeight(1)
    return f


def section(text):
    """A section headline with a hairline above it."""
    box = QVBoxLayout()
    box.setContentsMargins(0, 8, 0, 0)
    box.setSpacing(8)
    box.addWidget(separator())
    t = QLabel(text)
    t.setProperty("role", "headline")
    t.setAccessibleName(text)
    box.addWidget(t)
    return box


def filter_table(table, text):
    """Hide the rows of a QTableWidget that do not hold text (any column, any case)."""
    text = (text or "").casefold()
    for r in range(table.rowCount()):
        cells = (table.item(r, c) for c in range(table.columnCount()))
        table.setRowHidden(r, bool(text) and not any(it and (text in it.text().casefold() or
                                                            text in it.toolTip().casefold()) for it in cells))


def profile_names():
    return ["default"] + [n for n in pf.names()]


def load_profile(name):
    return pf.default() if name == "default" else pf.load(name)


_COLOURS: dict = {}                     # profile name -> its colour (PROFILE_TINTS' name, "#RRGGBB" or "")
# a profile with no colour of its own: one by its name first (the person's choice, 2026-11-17), then
# one of these, given in the order of the profiles' names, skipping the colours already taken - never
# written into the profile; Preferences › Profiles › Colour sets one (or None, chosen)
NAME_COLOURS = (("lossyless", "green"), ("extreme", "orange"))
AUTO_COLOURS = ("blue", "purple", "teal", "pink", "amber", "grey", "red", "green", "orange")


def default_colour(name) -> str:
    """The colour a profile's name gives it ("" when its name gives none)."""
    low = str(name or "").lower()
    return next((c for word, c in NAME_COLOURS if word in low), "")


def _own_colour(name):
    """The colour saved in profile NAME ("none": none, chosen), or None when it has none."""
    try:
        own = (pf.raw_file(name) if name != "default" else {}).get("colour")
    except Exception:
        return None
    return own.strip() if isinstance(own, str) and own.strip() else None


def _colours():
    """Every profile's colour (made once, until forget_profile_colours): its own, else its name's,
    else the next of AUTO_COLOURS not taken, profiles in the order of their names - so a profile
    keeps its colour from run to run until profiles are added, renamed or given colours."""
    if "\0done" in _COLOURS:
        return _COLOURS
    try:
        names = sorted(profile_names(), key=str.lower)
    except Exception:
        names = []
    own = {n: _own_colour(n) for n in names}
    rule = {n: default_colour(n) for n in names}
    taken = {c for c in own.values() if c and c != "none"} | {rule[n] for n in names if rule[n] and own[n] is None}
    free = [c for c in AUTO_COLOURS if c not in taken] or list(AUTO_COLOURS)
    k = 0
    for n in names:
        if own[n] is not None:
            _COLOURS[n] = "" if own[n] == "none" else own[n]
            _COLOURS["\0auto:" + n] = rule[n] or free[k % len(free)] if not rule[n] else rule[n]
            if not rule[n]:
                k += 1
        elif rule[n]:
            _COLOURS[n] = _COLOURS["\0auto:" + n] = rule[n]
        else:
            _COLOURS[n] = _COLOURS["\0auto:" + n] = free[k % len(free)]
            k += 1
    _COLOURS["\0done"] = ""
    return _COLOURS


def profile_colour(name) -> str:
    """The colour profile NAME's rows are tinted and dotted with: its own ("" for None, chosen),
    else its name's, else one given automatically (_colours). A profile no longer saved: its name's."""
    if not name:
        return ""
    got = _colours().get(name)
    return got if got is not None else default_colour(name)


def auto_colour(name) -> str:
    """The colour Automatic gives profile NAME (whatever it has chosen)."""
    got = _colours().get("\0auto:" + str(name))
    return got if got is not None else default_colour(name)


def forget_profile_colours():
    _COLOURS.clear()


def open_folder(path):
    QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))


def search_web(album):
    """The system browser, searching for the album (no embedded browser)."""
    ident = album.get("identification") or {}
    rel = album.get("release") or {}
    words = " ".join(filter(None, [(rel.get("albumartist") or [""])[0], (rel.get("album") or [""])[0]])) \
        or Path(album["source_dir"]).name + " " + Path(album["source_dir"]).parent.name
    QDesktopServices.openUrl(QUrl("https://duckduckgo.com/?q=" + urllib.parse.quote(words + " album")))
    return ident


def watch_does(p, folder=None) -> str:
    """What a profile does with an album dropped into one of its watched folders (FOLDER: that
    folder, whose own destination is named when it has one)."""
    dest = (p.source_destination(folder) if folder and hasattr(p, "source_destination") else "") \
        or p["destination"] or "?"
    return {"move": tr("Moved into {dest}").format(dest=dest),
            "copy": tr("Copied into {dest} (the drop stays)").format(dest=dest)}.get(
        p["operation"], tr("Tagged and renamed where it is (not moved)"))


def music_folder() -> str:
    """Where folder choosers start: Preferences › General › Music folder, else ~/Music (else
    the home folder)."""
    try:
        import app_settings
        chosen = os.path.expanduser(str(app_settings.get("library_folder") or ""))
    except (OSError, ValueError):
        chosen = ""
    if chosen and os.path.isdir(chosen):
        return chosen
    music = Path.home() / "Music"
    return str(music if music.is_dir() else Path.home())


def _gui_prefs() -> dict:
    try:
        return json.loads((ex.CONFIG_DIR / "gui.json").read_text())
    except (OSError, ValueError):
        return {}


def _set_gui_pref(key, value):
    d = _gui_prefs()
    d[key] = value
    try:
        ex.CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = ex.CONFIG_DIR / ".gui.json.tmp"
        tmp.write_text(json.dumps(d, indent=1))
        os.replace(tmp, ex.CONFIG_DIR / "gui.json")
    except OSError:
        pass


# reduced motion: Preferences, else the desktop's "enable-animations", read once off the UI thread
_desktop_animations = None


def read_desktop_motion():
    """Ask the desktop (gsettings) on a plain thread; the answer is kept for reduced_motion()."""
    import threading

    def ask():
        global _desktop_animations
        import subprocess
        try:
            out = subprocess.run(["gsettings", "get", "org.gnome.desktop.interface", "enable-animations"],
                                 capture_output=True, text=True, timeout=3).stdout.strip()
            _desktop_animations = out != "false"
        except (OSError, subprocess.SubprocessError):
            _desktop_animations = True
    threading.Thread(target=ask, daemon=True).start()


def reduced_motion() -> bool:
    v = _gui_prefs().get("reduce_motion")
    if v is not None:
        return bool(v)
    return _desktop_animations is False


def left_header(view):
    """Column titles over the start of their column, as the cells are (Qt centres them); and, as
    in a folder, a rectangle dragged across the list selects its rows (gui.rubber: only where
    several rows can be selected)."""
    view.horizontalHeader().setDefaultAlignment(Qt.AlignLeft | Qt.AlignVCenter)
    from .rubber import RubberBand
    RubberBand.on(view)


class MiddleElide(QStyledItemDelegate):
    """A column of paths: shortened in the middle, so the start and the folder's own name both
    stay in view (prose columns are shortened at the end, so they read from the start)."""

    PAD = 16                                         # (the cell's padding, both sides: style.py)

    def initStyleOption(self, option, index):
        super().initStyleOption(option, index)
        width = option.rect.width() - self.PAD - (option.decorationSize.width() + 4 if not option.icon.isNull() else 0)
        if width > 0 and option.fontMetrics.horizontalAdvance(option.text) > width:
            option.text = option.fontMetrics.elidedText(option.text, Qt.ElideMiddle, width)


def path_column(view, col):
    d = MiddleElide(view)
    view.setItemDelegateForColumn(col, d)
    view._path_delegates = getattr(view, "_path_delegates", []) + [d]       # (kept alive with the view)


def say(lb, key, text):
    """A label whose text changes: a screen reader gets "Key: the text" (a fixed accessible name
    would be read instead of the text, and the text never)."""
    lb.setText(text)
    plain = re.sub(r"<[^>]+>", "", text or "").strip()
    lb.setAccessibleName(f"{key}: {plain}" if plain else key)


def popup_menu(parent, view, pos, actions):
    """A table's context menu, for the mouse and for the Menu key or Shift+F10 (whose position
    does not reliably land on the current row): the row under pos, else the current row. Asked
    from the keyboard (the mouse is not at pos), the current row, wherever pos says."""
    from PySide6.QtGui import QCursor
    by_mouse = (view.viewport().mapFromGlobal(QCursor.pos()) - pos).manhattanLength() <= 4
    cur = view.currentIndex()
    if not by_mouse and cur.isValid() and view.selectionModel() is not None and \
            view.selectionModel().hasSelection():
        pos = view.visualRect(cur).center()
    if not view.indexAt(pos).isValid():
        cur = view.currentIndex()
        if not (cur.isValid() and view.selectionModel() is not None and view.selectionModel().hasSelection()):
            return None
        pos = view.visualRect(cur).center()
    m = QMenu(parent)
    for a in actions:
        if a is None:
            m.addSeparator()
        else:
            m.addAction(a)
    from .actions import mac_menu
    mac_menu(m)
    m.exec(view.viewport().mapToGlobal(pos))
    return m


def _table(cols, stretch=0, fit=()):
    """A list as every page shows one: rows, no grid, alternate row shading, no edits."""
    t = QTableWidget(0, len(cols))
    t.setHorizontalHeaderLabels([tr(c) for c in cols])
    t.setShowGrid(False)
    t.setAlternatingRowColors(True)
    t.setTextElideMode(Qt.ElideRight)
    left_header(t)
    t.horizontalHeader().setSectionResizeMode(stretch, QHeaderView.Stretch)
    for c in fit:
        t.horizontalHeader().setSectionResizeMode(c, QHeaderView.ResizeToContents)
    t.setSelectionBehavior(QAbstractItemView.SelectRows)
    t.setEditTriggers(QAbstractItemView.NoEditTriggers)
    t.verticalHeader().hide()
    return t


def _fill(table, rows):
    table.setRowCount(len(rows))
    for i, r in enumerate(rows):
        for j, v in enumerate(r):
            table.setItem(i, j, QTableWidgetItem(str(v)))


def status_cell(it, key, word, icon=None):
    """A status cell: a Lucide icon, the word and the colour of a style.STATUS key (the icon set
    the inspector uses; never a typed glyph, whose weight depends on the font installed)."""
    from . import icons, style
    it.setText(word)
    it.setIcon(icons.icon(icon or style.status_icon(key), key, 14))
    it.setForeground(style.status_color(key))
    it.setData(Qt.AccessibleTextRole, word)
    return it


def folder_item(path, album=False, root=None):
    """A table cell that names a folder by its last part (an album: its name, then its
    parent's unless that is `root`), the whole path in its tooltip and behind Qt.UserRole (what
    the page acts on)."""
    path = str(path)
    it = QTableWidgetItem(album_words(path, root) if album else (Path(path).name or path))
    it.setToolTip(path)
    it.setData(Qt.UserRole, path)
    return it
