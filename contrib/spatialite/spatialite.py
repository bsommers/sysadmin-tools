#!/usr/bin/env python3
"""spatialite — ncdu-style space-usage drill-down TUI with a treemap view, built on Textual.

Run:
    python spatialite.py [path]

Keys (list view):
    ↑/↓            move selection
    →  / Enter     open the selected directory
    Esc / Backspace   go up one level

Keys (treemap view):
    arrow keys     move the highlighted block
    Enter          open the selected directory
    Esc / Backspace   go up one level
    mouse          hover selects a block, click opens a directory

Both views:
    t / Home       back to the top level
    r              rescan from the top
    h              toggle hidden files
    v              toggle list ⇄ treemap view
    /  or  F1      command palette (type to filter, Enter to run)
    q              quit

The palette deliberately uses "/" or F1 (not Ctrl-P) so it works through
terminal emulators and multiplexers that swallow ^p-style sequences.
"""
from __future__ import annotations

import asyncio
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from math import inf

from rich.text import Text
from textual import work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.events import MouseDown, MouseMove
from textual.screen import ModalScreen, Screen
from textual.widget import Widget
from textual.widgets import Footer, Header, Input, ListItem, ListView, Static

BARW_MAX = 24      # max width of the usage bar in cells
BLOCK = 512        # 512-byte block accounting, matching du(1)

# Treemap palette: subdued, easy to contrast (ncdu-like).
TREEMAP_COLORS = (
    "#3B5B7E", "#4E7B4E", "#7E6B3B", "#7E3B5E",
    "#5E3B7E", "#3B7E74", "#7E523B", "#8A8A8A",
)
TREEMAP_SEL = "#F2C14E"   # amber highlight for the selected block
TREEMAP_SELF = "#1A1A1A"  # text colour on the highlight
TREEMAP_TXT = "#FFFFFF"
TREEMAP_BG = "#10151C"    # background for unpainted cells


# ---------------------------------------------------------------------------
# filesystem
# ---------------------------------------------------------------------------

def fmt(n: float) -> str:
    """Human readable byte count."""
    if n < 1024:
        return f"{int(n)} B"
    n = float(n)
    for unit in ("K", "M", "G", "T", "P"):
        n /= 1024
        if n < 1024 or unit == "P":
            return f"{n:.1f} {unit}"
    return f"{n:.1f} P"


def dir_size(path: str) -> int:
    """Directory tree size, du-style (does not follow symlinks)."""
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda e: None):
        for name in files:
            try:
                st = os.lstat(os.path.join(root, name))
            except OSError:
                continue
            total += st.st_blocks * BLOCK
    return total


@dataclass
class Node:
    name: str
    size: int
    is_dir: bool
    path: str


def scan_dir(path: str, hide_hidden: bool) -> tuple[list[Node], int]:
    """One level of a directory: entries sorted big-first plus the level total."""
    nodes: list[Node] = []
    total = 0
    try:
        entries = list(os.scandir(path))
    except OSError:
        return [], 0
    for entry in entries:
        name = entry.name
        if hide_hidden and name.startswith("."):
            continue
        is_dir = False
        try:
            if entry.is_dir(follow_symlinks=False):
                is_dir = True
                size = dir_size(entry.path)
            else:
                size = entry.stat(follow_symlinks=False).st_blocks * BLOCK
        except OSError:
            continue
        nodes.append(Node(name, size, is_dir, entry.path))
        total += size
    nodes.sort(key=lambda n: (-n.size, n.name.lower()))
    return nodes, total


# ---------------------------------------------------------------------------
# squarified treemap layout
# ---------------------------------------------------------------------------

def squarify(values: list[float], W: float, H: float) -> list[tuple[float, float, float, float]]:
    """Classic squarified treemap.

    `values` (biggest first, any units) are tiled to completely cover a
    W × H area.  Returns (x, y, w, h) rectangles in the same area space,
    in input order.
    """
    n = len(values)
    if n == 0 or W <= 0 or H <= 0:
        return []

    # normalise to a unit square so the maths is area-based
    raw_total = sum(values) or 1.0
    floor = raw_total * 0.0005  # zero-sized entries still get a sliver
    vals = [max(v, floor) for v in values]
    total = sum(vals)
    vals = [v / total for v in vals]

    x = y = 0.0
    w, h = float(W), float(H)
    row: list[float] = []
    rects: list[tuple[float, float, float, float]] = []

    def worst(row: list[float], side: float) -> float:
        s = sum(row)
        if s <= 0 or side <= 0:
            return inf
        hi, lo = max(row), min(row)
        if lo <= 0:
            return inf
        return max((side * side * hi) / (s * s), (s * s) / (side * side * lo))

    def commit() -> None:
        nonlocal x, y, w, h, row
        s = sum(row)
        if s <= 0 or not row:
            row = []
            return
        if w < h:
            # strip on the left
            ww = s / h if h > 0 else 0
            off = 0.0
            for v in row:
                hh = v / ww if ww > 0 else 0
                rects.append((x, y + off, ww, hh))
                off += hh
            x += ww
            w -= ww
        else:
            # tall strip on top
            hh = s / w if w > 0 else 0
            off = 0.0
            for v in row:
                ww = v / hh if hh > 0 else 0
                rects.append((x + off, y, ww, hh))
                off += ww
            y += hh
            h -= hh
        row = []

    i = 0
    while i < n:
        side = min(w, h)
        if side <= 0:
            break
        if not row or worst(row + [vals[i]], side) <= worst(row, side):
            row.append(vals[i])
            i += 1
        else:
            commit()
    if row:
        commit()
    return [(rx / W, ry / H, rw / W, rh / H) for rx, ry, rw, rh in rects]


# ---------------------------------------------------------------------------
# treemap widget
# ---------------------------------------------------------------------------

class TreemapWidget(Widget):
    """A squarified treemap on the terminal cell grid.

    Selection can be moved by the app (keyboard) or the mouse; the widget
    repaints whenever selection or data change.
    """

    can_focus = False

    DEFAULT_CSS = """
    TreemapWidget {
        display: none;
    }
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.nodes: list[Node] = []
        self.total = 0
        self.selected: str | None = None
        self._owner: list[list[int]] = []
        self._rects: list[tuple[float, float, float, float]] = []

    # -- data ---------------------------------------------------------------

    def set_nodes(self, nodes: list[Node], total: int, selected: str | None) -> None:
        self.nodes = nodes
        self.total = total
        paths = {n.path for n in nodes}
        if selected not in paths:
            selected = nodes[0].path if nodes else None
        self.selected = selected
        self.refresh()

    def set_selected(self, path: str) -> None:
        if self.selected == path:
            return
        if any(n.path == path for n in self.nodes):
            self.selected = path
            self.refresh()

    def node_at_path(self, path: str) -> Node | None:
        for n in self.nodes:
            if n.path == path:
                return n
        return None

    def centers(self) -> dict[str, tuple[float, float]]:
        out: dict[str, tuple[float, float]] = {}
        for n, (rx, ry, rw, rh) in zip(self.nodes, self._rects):
            out[n.path] = (rx + rw / 2.0, ry + rh / 2.0)
        return out

    # -- painting -------------------------------------------------------------

    def _style_for(self, i: int) -> str:
        if self.nodes[i].path == self.selected:
            return f"bold,{TREEMAP_SELF},on {TREEMAP_SEL}"
        count = len(self.nodes)
        idx = 0 if i == count - 1 else i % (count - 1)
        return f"{TREEMAP_TXT},on {TREEMAP_COLORS[idx]}"

    def render(self) -> Text:
        W = max(8, self.size.width)
        H = max(3, self.size.height)
        text = Text(no_wrap=True)
        if not self.nodes:
            empty = "  (empty)".ljust(W)
            for _ in range(H):
                text.append(empty, style=f"dim, on {TREEMAP_BG}")
                text.append("\n")
            return text

        values = [float(max(1, n.size)) for n in self.nodes]
        rects = squarify(values, W, H)
        self._rects = rects

        # grid owner (node index per cell); later/smaller nodes win border slivers
        owner = [[-1] * W for _ in range(H)]
        for i, (rx, ry, rw, rh) in enumerate(rects):
            x0 = max(0, int(rx * W))
            y0 = max(0, int(ry * H))
            x1 = min(W, max(x0 + 1, int(round((rx + rw) * W))))
            y1 = min(H, max(y0 + 1, int(round((ry + rh) * H))))
            for yy in range(y0, y1):
                for xx in range(x0, x1):
                    owner[yy][xx] = i
        self._owner = owner

        # per-node label (first line = name, second = size)
        labels: list[tuple[str, str]] = []
        for n, (rx, ry, rw, rh) in zip(self.nodes, rects):
            cw = max(1, int(round(rw * W)))
            ch = max(1, int(round(rh * H)))
            l1 = n.name[: max(0, cw - 1)] if cw >= 4 else ""
            l2 = (fmt(n.size) + ("" if n.size else " ")).rstrip()[: max(0, cw - 1)] if ch >= 2 and cw >= 6 else ""
            labels.append((l1, l2))

        for yy in range(H):
            spans: list[tuple[str, str]] = []
            for xx in range(W):
                i = owner[yy][xx]
                if i < 0:
                    ch, style = " ", f"dim, on {TREEMAP_BG}"
                else:
                    rx, ry, _rw, _rh = rects[i]
                    ldx = xx - int(rx * W)
                    ldy = yy - int(ry * H)
                    l1, l2 = labels[i]
                    ch = l1[ldx] if ldy == 0 and 0 <= ldx < len(l1) else (
                        l2[ldx] if ldy == 1 and 0 <= ldx < len(l2) else " "
                    )
                    style = self._style_for(i)
                if spans and spans[-1][1] == style and spans[-1][0][-1:] == ch:
                    spans[-1] = (spans[-1][0] + ch, style)
                else:
                    spans.append((ch, style))
            painted = 0
            for chunk, style in spans:
                text.append(chunk, style=style)
                painted += len(chunk)
            if painted < W:
                text.append(" " * (W - painted), style=f"dim, on {TREEMAP_BG}")
            text.append("\n")
        return text

    # -- mouse ----------------------------------------------------------------

    def _node_at_cell(self, x: int, y: int) -> Node | None:
        try:
            i = self._owner[y][x]
        except (IndexError, TypeError):
            return None
        if 0 <= i < len(self.nodes):
            return self.nodes[i]
        return None

    def on_mouse_move(self, event: MouseMove) -> None:
        node = self._node_at_cell(event.x, event.y)
        if node is not None:
            self.set_selected(node.path)

    def on_mouse_down(self, event: MouseDown) -> None:
        node = self._node_at_cell(event.x, event.y)
        if node is not None:
            self.set_selected(node.path)
            if node.is_dir:
                self.app.open_path(node.path)


# ---------------------------------------------------------------------------
# list view
# ---------------------------------------------------------------------------

class EntryItem(ListItem):
    """One row of the list view."""

    def __init__(self, line: Text, node: Node) -> None:
        self.node = node
        self.line = line
        super().__init__()

    def render(self) -> Text:
        return self.line


# ---------------------------------------------------------------------------
# command palette
# ---------------------------------------------------------------------------

@dataclass
class Command:
    name: str
    keywords: str
    run: Callable[[], None]


class PaletteScreen(ModalScreen):
    """Type-to-filter, Enter-to-run command palette.

    Hotkeys are scoped to the main screen, so typing in the filter box
    never triggers them (the modal boundary cuts the binding chain).
    """

    CSS = """
    #pal-panel {
        width: 66;
        max-width: 90%;
        height: auto;
        min-height: 16;
        margin: 4 0;
        border: round $primary;
        background: $surface;
        layout: vertical;
    }
    #pal-list {
        height: 9;
        padding: 0 1;
    }
    #pal-hint {
        width: 100%;
        text-align: center;
        text-style: dim;
    }
    """

    BINDINGS = [
        Binding("up", "move_up", "Up", show=False),
        Binding("down", "move_down", "Down", show=False),
        Binding("escape", "close", "Close"),
        Binding("ctrl+k", "close", "Close", show=False),
    ]

    def __init__(self, commands: list[Command], **kwargs) -> None:
        self.commands = commands
        self._query = ""
        self._index = 0
        super().__init__(**kwargs)

    def compose(self) -> ComposeResult:
        with Static(id="pal-panel", layers=True):
            yield Input(placeholder="type to filter commands…", id="pal-input")
            yield Static("", id="pal-list")
            yield Static("↵ run      ↑↓ select      esc close", id="pal-hint")

    def on_mount(self) -> None:
        self._render()
        self.query_one("#pal-input", Input).focus()

    def _visible(self) -> list[Command]:
        q = self._query.strip().lower()
        if not q:
            return self.commands
        return [c for c in self.commands
                if q in c.name.lower() or q in c.keywords.lower()]

    def _render(self) -> None:
        vis = self._visible()
        if vis and self._index >= len(vis):
            self._index = len(vis) - 1
        t = Text()
        if not vis:
            t.append("  no match", style="dim")
        for i, c in enumerate(vis):
            mark = " >" if i == self._index else "  "
            t.append(f"{mark} {c.name}", style="bold" if i == self._index else "dim")
            t.append("\n")
        self.query_one("#pal-list", Static).update(t)

    def on_input_changed(self, event: Input.Changed) -> None:
        self._query = event.value
        self._index = 0
        self._render()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        vis = self._visible()
        if vis:
            self._run(vis[self._index].run)

    def action_move_up(self) -> None:
        vis = self._visible()
        if vis:
            self._index = (self._index - 1) % len(vis)
            self._render()

    def action_move_down(self) -> None:
        vis = self._visible()
        if vis:
            self._index = (self._index + 1) % len(vis)
            self._render()

    def action_close(self) -> None:
        self.app.pop_screen()

    def _run(self, run: Callable[[], None]) -> None:
        self.app.pop_screen()
        self.app.call_later(run)


# ---------------------------------------------------------------------------
# main screen
# ---------------------------------------------------------------------------

class MainScreen(Screen):
    """List view + treemap view; owner of all application hotkeys."""

    CSS = """
    Header {
        background: $boost;
        color: $text;
    }
    #status {
        height: 1;
        background: $boost;
        color: $text;
        padding: 0 1;
        text-style: bold;
    }
    ListItem {
        height: 1;
        padding: 0 1;
    }
    ListItem.-highlight {
        background: $accent;
        color: $ansi-foreground;
    }
    TreemapWidget {
        width: 100%;
        height: 1fr;
    }
    """

    BINDINGS = [
        Binding("enter", "open_selected", "Open"),
        Binding("right", "open_selected", "Open", show=False),
        Binding("down", "cursor_down", "Down", show=False),
        Binding("up", "cursor_up", "Up", show=False),
        Binding("left", "up_level", "Parent"),
        Binding("escape", "up_level", "Parent", show=False),
        Binding("backspace", "up_level", "Parent", show=False),
        Binding("t", "top", "Top", show=True),
        Binding("home", "top", "Top", show=False),
        Binding("r", "rescan", "Rescan", show=True),
        Binding("h", "hidden", "Hidden", show=True),
        Binding("v", "view", "View", show=True),
        Binding("q", "quit", "Quit", show=True),
        Binding("/", "palette", "Palette"),
        Binding("f1", "palette", "Palette", show=False),
        Binding("ctrl+k", "palette", "Palette", show=False),
    ]

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Static("starting…", id="status")
        with ListView():
            pass
        yield TreemapWidget(id="treemap")
        yield Footer()

    # -- actions (thin delegations to the app) --------------------------------

    def action_open_selected(self) -> None:
        self.app.open_selected()

    def action_cursor_down(self) -> None:
        self.app.move_cursor("down")

    def action_cursor_up(self) -> None:
        self.app.move_cursor("up")

    def action_up_level(self) -> None:
        self.app.up_level()

    def action_top(self) -> None:
        self.app.to_top()

    def action_rescan(self) -> None:
        self.app.rescan()

    def action_hidden(self) -> None:
        self.app.toggle_hidden()

    def action_view(self) -> None:
        self.app.toggle_view()

    def action_palette(self) -> None:
        self.app.open_palette()

    def action_quit(self) -> None:
        self.app.quit()


# ---------------------------------------------------------------------------
# app
# ---------------------------------------------------------------------------

class SpatialiteApp(App):
    """Drill-down space usage: list + treemap + command palette."""

    def __init__(self, root: str | None = None) -> None:
        super().__init__()
        self.root_path = os.path.abspath(root or os.getcwd())
        if not os.path.isdir(self.root_path):
            raise SystemExit(f"not a directory: {self.root_path}")
        self.current = self.root_path
        self.hide_hidden = False
        self.view = "list"
        self.nodes: list[Node] = []
        self.total = 0
        self.prefer: str | None = None  # path to pre-select on return (treemap)
        self.cache: dict[str, tuple[list[Node], int]] = {}

    def compose(self) -> ComposeResult:
        yield MainScreen()

    def on_mount(self) -> None:
        self.title = "spatialite"
        self.scan_start(self.root_path)

    # -- helpers ---------------------------------------------------------------

    def set_view(self, view: str) -> None:
        view = view if view in ("list", "tree") else "list"
        self.view = view
        lv = self.query_one(MainScreen).query_one(ListView)
        tm = self.query_one(MainScreen).query_one("#treemap", TreemapWidget)
        lv.display = "block" if view == "list" else "none"
        tm.display = "block" if view == "tree" else "none"
        self.render_dir(self.current, self.nodes, self.total)
        if view == "list":
            self.reset_view()

    def toggle_view(self) -> None:
        self.set_view("tree" if self.view == "list" else "list")

    # -- rendering ---------------------------------------------------------------

    def set_status(self, text: str) -> None:
        self.query_one(MainScreen).query_one("#status", Static).update(text)

    def status_line(self) -> str:
        parts = [self.current, fmt(self.total), f"{len(self.nodes)} items"]
        if self.hide_hidden:
            parts.append("hidden off")
        parts.append(f"view {self.view}")
        return "   |   ".join(parts)

    @staticmethod
    def build_items(nodes: list[Node], total: int, width: int) -> list[EntryItem]:
        barw = max(8, min(BARW_MAX, width // 6))
        name_w = max(8, min(64, width - barw - 26))
        items: list[EntryItem] = []
        for node in nodes:
            pct = node.size / total if total else 0.0
            filled = min(barw, max(0, round(pct * barw)))
            bar = "█" * filled + "░" * (barw - filled)
            t = Text()
            t.append("▸ " if node.is_dir else "   ",
                     style="blue" if node.is_dir else "dim")
            t.append(node.name, style="bold" if node.is_dir else "")
            pad = name_w - len(node.name)
            if pad > 0:
                t.append(" " * pad)
            t.append(" " + fmt(node.size))
            t.append("  " + bar, style="cyan" if node.is_dir else "grey63")
            t.append(f"  {pct * 100:5.1f}%", style="dim")
            items.append(EntryItem(t, node))
        return items

    def render_dir(self, path: str, nodes: list[Node], total: int) -> None:
        self.current = path
        self.nodes = nodes
        self.total = total
        self.title = f"spatialite — {path}"
        self.set_status(self.status_line())
        if self.view == "tree":
            sel = self.prefer
            self.prefer = None
            tm = self.query_one(MainScreen).query_one("#treemap", TreemapWidget)
            tm.set_nodes(nodes, total, sel)
            return
        lv = self.query_one(MainScreen).query_one(ListView)
        lv.clear()
        lv.extend(self.build_items(nodes, total, self.size.width))
        lv.call_after_refresh(self.reset_view)

    def reset_view(self) -> None:
        lv = self.query_one(MainScreen).query_one(ListView)
        if self.nodes and not lv.children:
            lv.call_after_refresh(self.reset_view)
            return
        if lv.children:
            lv.index = 0
        lv.scroll_home()
        lv.focus()

    # -- scanning ------------------------------------------------------------

    @work(exclusive=True, group="scan")
    async def scan_start(self, path: str) -> None:
        if not os.path.isdir(path):
            return
        hit = self.cache.get(path)
        if hit is None:
            self.set_status(f"scanning {path}…")
            nodes, total = await asyncio.to_thread(scan_dir, path, self.hide_hidden)
            self.cache[path] = (nodes, total)
        else:
            nodes, total = hit
        self.render_dir(path, nodes, total)

    # -- navigation ------------------------------------------------------------

    def open_path(self, path: str) -> None:
        self.prefer = self.current
        self.scan_start(path)

    def open_selected(self) -> None:
        if self.view == "tree":
            tm = self.query_one(MainScreen).query_one("#treemap", TreemapWidget)
            node = tm.node_at_path(tm.selected or "")
            if node and node.is_dir:
                self.open_path(node.path)
            return
        lv = self.query_one(MainScreen).query_one(ListView)
        item = lv.highlighted_child
        if isinstance(item, EntryItem) and item.node.is_dir:
            self.open_path(item.node.path)

    def move_cursor(self, direction: str) -> None:
        if self.view == "tree":
            self.open_level(direction)
            return
        lv = self.query_one(MainScreen).query_one(ListView)
        if direction == "down":
            lv.action_cursor_down()
            return
        lv.action_cursor_up()

    def open_level(self, direction: str) -> None:
        """Move the treemap highlight to the nearest block in `direction`."""
        tm = self.query_one(MainScreen).query_one("#treemap", TreemapWidget)
        if not tm.nodes:
            return
        centers = tm.centers()
        sel = tm.selected
        if sel not in centers:
            return
        cx, cy = centers[sel]
        best: str | None = None
        best_d = inf
        for path, (x, y) in centers.items():
            if path == sel:
                continue
            if direction == "up" and not (y < cy):
                continue
            if direction == "down" and not (y > cy):
                continue
            if direction == "left" and not (x < cx):
                continue
            if direction == "right" and not (x > cx):
                continue
            d = (x - cx) ** 2 + (y - cy) ** 2
            if d < best_d:
                best_d, best = d, path
        if best is not None:
            tm.set_selected(best)

    def up_level(self) -> None:
        if self.current == self.root_path:
            return
        self.prefer = self.current
        self.scan_start(os.path.dirname(self.current) or "/")

    def to_top(self) -> None:
        self.prefer = self.current
        self.scan_start(self.root_path)

    def rescan(self) -> None:
        self.cache.clear()
        self.prefer = None
        self.scan_start(self.root_path)

    def toggle_hidden(self) -> None:
        self.hide_hidden = not self.hide_hidden
        self.cache.clear()
        self.scan_start(self.current)

    def quit(self) -> None:
        self.exit()

    # -- palette ----------------------------------------------------------------

    def open_palette(self) -> None:
        commands = [
            Command("list view", "list rows table", lambda: self.set_view("list")),
            Command("treemap view", "treemap tree map blocks", lambda: self.set_view("tree")),
            Command("open selected directory", "open enter folder", self.open_selected),
            Command("parent directory", "up level escape", self.up_level),
            Command("top level", "top root home", self.to_top),
            Command("rescan from top", "rescan refresh", self.rescan),
            Command("toggle hidden files", "hidden show dot", self.toggle_hidden),
            Command("quit", "quit exit", self.quit),
        ]
        self.push_screen(PaletteScreen(commands))

    # -- events ------------------------------------------------------------------

    def on_list_view_selected(self, event: "ListView.Selected") -> None:
        item = event.item
        if isinstance(item, EntryItem) and item.node.is_dir:
            self.open_path(item.node.path)


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else None
    try:
        SpatialiteApp(path).run()
    except SystemExit as exc:
        if exc.code:
            raise
        return


if __name__ == "__main__":
    main()
