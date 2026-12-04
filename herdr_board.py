"""The board: every agent of a session as one cell of a square-packed grid, parents
linked to their children by lines routed through the gutters. A pure function: nodes and
a size in, a frame (a list of ANSI strings, one per row) out.

A node is a dict: code, shape, color (hex, already lightened per generation), parent (code
or None), title, model (id or ""), age (text), state ("run" | "done"), action (text) and
body (list of lines, each a list of (ansi style, text)).
"""
import heapq
import math
import re

# Anthropic's palette for the families (clay, sky, sage, mauve …); warm charcoal surfaces under everything.
FAMILY = ["#D97757", "#6A9BCC", "#8FAA6E", "#B48EAD", "#E3B363", "#5FB3A1", "#E0685A", "#8F86C9"]
BASE, SURFACE, SURFACE_SEL, HAIRLINE = "#141413", "#1F1E1D", "#2B2A28", "#3A3835"
TEXT, TEXT2, TEXT3 = "#FAF9F5", "#B0AEA5", "#6F6D66"
MODEL_COLOR = {"opus": "#D97757", "sonnet": "#6A9BCC", "haiku": "#8FAA6E", "fable": "#B48EAD"}

MIN_W, MIN_H = 16, 4      # a cell smaller than this still gets drawn, but is truncated
GUT_X, GUT_Y = 5, 1       # gutter width in columns, height in rows
RESET = "\033[0m"


def rgb(h):
    h = h.lstrip("#")
    return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))


def mix(a, b, t):
    """a moved t of the way to b."""
    x, y = rgb(a), rgb(b)
    return "#%02X%02X%02X" % tuple(round(p + (q - p) * t) for p, q in zip(x, y))


def family_color(family, depth):
    """One hue per family, a step lighter for each generation."""
    return mix(FAMILY[family % len(FAMILY)], "#FFFFFF", min(0.55, 0.16 * (depth - 1)))


def model_name(model):
    m = re.match(r"claude-([a-z]+)-(\d+)-(\d+)", model or "")
    return f"{m.group(1).title()} {m.group(2)}.{m.group(3)}" if m else ""


def model_color(model):
    m = re.match(r"claude-([a-z]+)", model or "")
    return MODEL_COLOR.get(m.group(1)) if m else None


def sgr(fg=None, bg=None, bold=False, dim=False):
    s = "\033[0"
    if bold:
        s += ";1"
    if dim:
        s += ";2"
    if fg:
        s += ";38;2;%d;%d;%d" % rgb(fg)
    if bg:
        s += ";48;2;%d;%d;%d" % rgb(bg)
    return s + "m"


# --- the grid ---------------------------------------------------------------------

def order(nodes):
    """Depth first, a family contiguous: parent, then each child's own subtree."""
    kids = {}
    for n in nodes:
        kids.setdefault(n.get("parent"), []).append(n)
    known = {n["code"] for n in nodes}
    out, seen = [], set()

    def walk(n):
        if n["code"] in seen:
            return
        seen.add(n["code"])
        out.append(n)
        for k in kids.get(n["code"], []):
            walk(k)

    for n in nodes:
        if not n.get("parent") or n["parent"] not in known:
            walk(n)
    return out


MIN_W, MIN_H, MAX_H = 30, 7, 16   # a cell grows with the pane up to MAX_H rows, below MIN_* the grid scrolls


def grid(n, cols, rows):
    """(columns, cell width, cell height, grid rows, visible grid rows, usable cols) for n cells in a
    cols x rows pane: as many columns as fit MIN_W, cells stretched to fill the pane; when even
    MIN_H rows per cell don't fit, the grid scrolls (one column is kept for the scrollbar)."""
    for usable in (cols, cols - 1):
        c = max(1, (usable + GUT_X) // (MIN_W + GUT_X))
        cw = max(1, (usable + GUT_X) // c - GUT_X)
        r = max(1, math.ceil(n / c))
        ch = (rows + GUT_Y) // r - GUT_Y
        if ch >= MIN_H:
            return c, cw, min(ch, MAX_H), r, r, usable
        ch = min(MIN_H, rows)
        fit = max(1, (rows + GUT_Y) // (ch + GUT_Y))
        if r <= fit:
            return c, cw, ch, r, fit, usable
    return c, cw, ch, r, fit, usable


def place(nodes, cols, rows, scroll=0):
    """code -> (x, y, w, h) of each node's cell (the visible grid rows from `scroll` on), plus
    the grid's columns and visible rows."""
    c, cw, ch, r, fit, _ = grid(len(nodes), cols, rows)
    skip = max(0, min(scroll, r - fit))
    pos = {}
    for i, n in enumerate(nodes):
        ri, ci = divmod(i, c)
        if skip <= ri < skip + fit:
            pos[n["code"]] = (ci * (cw + GUT_X), (ri - skip) * (ch + GUT_Y), cw, ch)
    return pos, c, min(r, fit)


# --- lines --------------------------------------------------------------------------

N, E, S, W = 1, 2, 4, 8
STEP = {N: (0, -1), E: (1, 0), S: (0, 1), W: (-1, 0)}
OPP = {N: S, S: N, E: W, W: E}
GLYPH = {N: "│", S: "│", N | S: "│", E: "─", W: "─", E | W: "─", N | E: "╰", N | W: "╯", S | E: "╭",
         S | W: "╮", N | E | S: "├", N | S | W: "┤", E | S | W: "┬", N | E | W: "┴", N | E | S | W: "┼"}
ARROW = {N: "▲", S: "▼", E: "►", W: "◄"}  # keyed by the way the arrow points


def sides(rect, W_, H_):
    """The gutter cell next to the middle of each side of a cell, with the direction
    that leads into the cell from there."""
    x, y, w, h = rect
    cand = [((x - 1, y + h // 2), E), ((x + w, y + h // 2), W),
            ((x + w // 2, y - 1), S), ((x + w // 2, y + h), N)]
    return [(p, d) for p, d in cand if 0 <= p[0] < W_ and 0 <= p[1] < H_]


def route(blocked, W_, H_, starts, goals, used, family):
    """Cheapest path (few turns, merges into lines of the same family) from one of the
    start cells to one of the goal cells, through free cells only."""
    goal = {p: d for p, d in goals}
    heap, best = [], {}
    for p, d in starts:
        if not blocked[p[1]][p[0]]:
            heapq.heappush(heap, (0, p, -1, (p, -1)))
    prev = {}
    while heap:
        cost, p, d, key = heapq.heappop(heap)
        if key in best:
            continue
        best[key] = cost
        if p in goal:
            path = [p]
            while prev.get(key):
                key = prev[key]
                path.append(key[0])
            return path[::-1], goal[p]
        for nd, (dx, dy) in STEP.items():
            q = (p[0] + dx, p[1] + dy)
            if not (0 <= q[0] < W_ and 0 <= q[1] < H_) or blocked[q[1]][q[0]]:
                continue
            step = 1 + (2 if d not in (-1, nd) else 0)
            if (q[0] > 0 and blocked[q[1]][q[0] - 1]) or (q[0] + 1 < W_ and blocked[q[1]][q[0] + 1]):
                step += 0.6  # keep to the middle of a gutter, off the cell borders
            who = used.get(q)
            if who is not None:
                step = 0.02 if family in who else step + 3
            k2 = (q, nd)
            if k2 not in best:
                prev.setdefault(k2, (p, d))
                heapq.heappush(heap, (cost + step, q, nd, k2))
    return None, None


# --- drawing ------------------------------------------------------------------------

def clip(s, n):
    return s if len(s) <= n else s[: max(0, n - 1)] + "…"


def render(nodes, cols, rows, selected=None, now_tick=0, scroll=0):
    """The frame for `nodes` in a cols x rows pane."""
    canvas = [[(" ", sgr(TEXT3, BASE)) for _ in range(cols)] for _ in range(rows)]
    if not nodes:
        msg = "no agents yet"
        for i, ch in enumerate(msg):
            canvas[rows // 2][(cols - len(msg)) // 2 + i] = (ch, sgr(TEXT3, BASE))
        return ["".join(c[1] + c[0] for c in row) + RESET for row in canvas]
    nodes = order(nodes)
    by = {n["code"]: n for n in nodes}
    pos, c, r = place(nodes, cols, rows, scroll)

    blocked = [[False] * cols for _ in range(rows)]
    for x, y, w, h in pos.values():
        for yy in range(max(0, y), min(rows, y + h)):
            for xx in range(max(0, x), min(cols, x + w)):
                blocked[yy][xx] = True

    # lines: one mask per gutter cell, so lines in a shared gutter merge into a trunk
    mask, used, arrows, tint = {}, {}, {}, {}
    entry = {}
    for n in nodes:
        p = n.get("parent")
        if p not in pos or n["code"] not in pos:
            continue
        starts = [(pt, -1) for pt, d in sides(pos[n["code"]], cols, rows)]
        if p in entry:  # the parent has its arrowhead: join the trunk that leads to it
            goals = [(pt, None) for pt, who in used.items() if p in who]
        else:
            goals = sides(pos[p], cols, rows)
        path, into = route(blocked, cols, rows, starts, goals, used, p)
        if not path:
            continue
        if p not in entry:
            entry[p] = path[-1]
        col = n["color"]
        for i, pt in enumerate(path):
            used.setdefault(pt, set()).add(p)
            tint[pt] = col
            m = 0
            if i > 0:
                a, b = path[i - 1], pt
                m |= {(1, 0): W, (-1, 0): E, (0, 1): N, (0, -1): S}[(b[0] - a[0], b[1] - a[1])]
            if i + 1 < len(path):
                a, b = pt, path[i + 1]
                m |= {(1, 0): E, (-1, 0): W, (0, 1): S, (0, -1): N}[(b[0] - a[0], b[1] - a[1])]
            if i == 0:  # leaves the child's cell
                for q, d in sides(pos[n["code"]], cols, rows):
                    if q == pt:
                        m |= OPP[d]
            mask[pt] = mask.get(pt, 0) | m
        if into is not None:
            arrows[path[-1]] = into  # the last cell points into the parent
            mask[path[-1]] = 0

    for (x, y), m in mask.items():
        if (x, y) in arrows:
            continue
        if m:
            canvas[y][x] = (GLYPH.get(m, "·"), sgr(mix(tint[(x, y)], BASE, 0.25), BASE))
    for (x, y), d in arrows.items():
        canvas[y][x] = (ARROW[d], sgr(tint[(x, y)], BASE, bold=True))

    # cells
    for n in nodes:
        if n["code"] not in pos:
            continue
        x, y, w, h = pos[n["code"]]
        chosen = n["code"] == selected
        done = n.get("state") != "run"
        surface = SURFACE_SEL if chosen else SURFACE
        edge = n["color"] if chosen else mix(n["color"], BASE, 0.62 if not done else 0.85)
        put(canvas, x, y, w, h, surface, edge)
        # header: "● A1  title" on the top border, the model chip on the second row
        head = f" {n['shape']} {n['code']} "
        title = clip(n.get("title") or "", max(0, w - 4 - len(head)))
        write(canvas, x + 2, y, head, sgr(n["color"], surface, bold=True, dim=done), w - 3)
        write(canvas, x + 2 + len(head), y, title + " " if title else "", sgr(TEXT if not done else TEXT2, surface), w - 3 - len(head))
        # sub-header row inside the cell
        chip = model_name(n.get("model"))
        mc = model_color(n.get("model")) or TEXT2
        info = f"{n.get('age', '')}{'  ✓' if done else ''}"
        row = y + 1
        cx = x + 2
        if chip:
            dot = "● "
            write(canvas, cx, row, dot, sgr(mc, surface), w - 3)
            write(canvas, cx + 2, row, clip(chip, w - 4), sgr(TEXT2, surface), w - 5)
            cx += 2 + len(chip) + 1
        if x + w - 2 - len(info) > cx:
            write(canvas, x + w - 2 - len(info), row, info, sgr(TEXT3, surface), len(info))
        # body: the newest lines, as many as fit
        room = h - 3
        lines = list(n.get("body") or [])
        if not lines and n.get("action"):
            lines = [[(sgr(TEXT2, surface), n["action"])]]
        for i, segs in enumerate(lines[-room:] if room > 0 else []):
            xx = x + 2
            for st, tx in segs:
                tx = clip(tx, max(0, x + w - 2 - xx))
                fgc = TEXT3 if "\033[2m" in (st or "") else TEXT if "\033[1m" in (st or "") else TEXT2
                write(canvas, xx, y + 2 + i, tx, sgr(fgc, surface), len(tx))
                xx += len(tx)
    _, _, ch_, tot, fit_, _ = grid(len(nodes), cols, rows)
    if tot > fit_:  # scrollbar in the last column
        top = max(0, min(scroll, tot - fit_))
        a, b = rows * top // tot, max(rows * top // tot + 1, rows * (top + fit_) // tot)
        for y in range(rows):
            canvas[y][cols - 1] = ("█" if a <= y < b else "│", sgr(TEXT2 if a <= y < b else TEXT3, BASE))
    return ["".join(c[1] + c[0] for c in row) + RESET for row in canvas]


def put(canvas, x, y, w, h, surface, edge):
    st = sgr(edge, surface)
    rows, cols = len(canvas), len(canvas[0])
    for yy in range(y, y + h):
        if not 0 <= yy < rows:
            continue
        for xx in range(x, x + w):
            if not 0 <= xx < cols:
                continue
            top, bot, left, right = yy == y, yy == y + h - 1, xx == x, xx == x + w - 1
            ch = " "
            if top and left:
                ch = "╭"
            elif top and right:
                ch = "╮"
            elif bot and left:
                ch = "╰"
            elif bot and right:
                ch = "╯"
            elif top or bot:
                ch = "─"
            elif left or right:
                ch = "│"
            canvas[yy][xx] = (ch, st)


def write(canvas, x, y, text, style, room):
    rows, cols = len(canvas), len(canvas[0])
    if not 0 <= y < rows:
        return
    for i, ch in enumerate(text[: max(0, room)]):
        if 0 <= x + i < cols:
            canvas[y][x + i] = (ch, style)
