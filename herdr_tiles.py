"""Agent tiles: the subagents and background shells of a Claude session in herdr, laid out
in the session's own tab.

claude-herdr-tabs (the Claude Code hook) drops event files into $STATE/events; the
watcher calls tick() every poll. Per session:

  * every subagent gets an index: a code giving its place in the family tree
    (A, B … for the session's own agents, A1, A2 for their children, then A1a, A1a1),
    a color for its family (the session agent it descends from; lighter per
    generation) and a shape for its generation (● ▲ ◆ ■). Shells are $ in their
    owner's color, the session itself ◉.
  * the main Claude pane keeps the left part of the tab. The right column starts with
    the roster (the whole tree, live) and holds a tile per agent: session agents stack
    down the column, a child splits its parent's tile (to the right at odd generations,
    down at even ones), and a shell takes a strip at the bottom of its owner's tile
    (the main pane for the session's own shells). A tile that would get smaller than
    MIN_ROWS x MIN_COLS isn't made: that agent is in the roster only.
  * claude-herdr-view draws the tiles: a header bar in the family color with the
    agent's code and the one it reports to, its work below. A tile closes itself a
    while after its work ends; the roster goes once nothing has run for ROSTER_IDLE s.

A tile is a view: closing it (q in the tile, or the roster) leaves the work going, and
the roster (Enter on a row, or the prefix+a popup) opens it again. An agent whose tile
was closed by hand stays without one when it wakes up again, until it is opened.

State lives in $STATE/sessions/<session id>/: layout.json (codes, tiles), roster.json
(what the roster shows), done/<agent id> (stop markers the views watch), requests/
(open/close requests from the roster).
"""
import glob
import json
import os
import re
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.realpath(__file__))
sys.path.insert(0, HERE)
import herdr_board  # noqa: E402
STATE = os.path.join(os.environ.get("XDG_RUNTIME_DIR") or "/tmp", "claude-herdr")
EVENTS = os.path.join(STATE, "events")
SESSIONS = os.path.join(STATE, "sessions")
CONFIG = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.expanduser("~/.claude")
VIEW = os.path.join(HERE, "claude-herdr-view")

# Apple's dark system colors; every cell also carries its code and shape, so the family never rests on color alone
PALETTE = herdr_board.FAMILY
SHAPES = {1: "●", 2: "▲", 3: "◆"}
DEEP_SHAPE = "■"
MAIN_SHAPE, SHELL_SHAPE = "◉", "$"
MIN_ROWS, MIN_COLS = 6, 30
MAIN_KEEP = 0.55      # share of the tab the main pane keeps when the column opens
ROSTER_KEEP = 0.3     # share of the column the roster keeps above the first agent tile
SHELL_OWNER_KEEP = 0.7
ROSTER_IDLE = 60      # s without running agents or open tiles before the roster closes
META_WAIT = 10        # s an agent-start event waits for the agent's meta file


def log(msg):
    print(f"tiles: {msg}", flush=True)


# --- herdr ---------------------------------------------------------------------

def herdr(sock, *args):
    env = dict(os.environ, HERDR_SOCKET_PATH=sock) if sock else None
    r = subprocess.run(["herdr", *args], capture_output=True, text=True, timeout=10, env=env)
    try:
        resp = json.loads(r.stdout)
    except ValueError:
        return None
    if resp.get("error"):
        log(f"herdr {' '.join(args[:2])}: {resp['error'].get('message')}")
        return None
    return resp.get("result") or {}


def rects(sock, pane):
    """pane id -> rect for every pane in the tab of `pane`."""
    lay = (herdr(sock, "pane", "layout", "--pane", pane) or {}).get("layout") or {}
    return {p["pane_id"]: p["rect"] for p in lay.get("panes", []) if "rect" in p}


def fits(rect, direction, keep):
    if not rect:
        return False
    if direction == "down":
        a = int(rect["height"] * keep)
        return a >= MIN_ROWS and rect["height"] - a - 1 >= MIN_ROWS
    a = int(rect["width"] * keep)
    return a >= MIN_COLS and rect["width"] - a - 1 >= MIN_COLS


def split(sock, pane, direction, keep, cwd):
    r = herdr(sock, "pane", "split", pane, "--direction", direction, "--ratio", f"{keep:.2f}",
              "--cwd", cwd or os.path.expanduser("~"), "--no-focus")
    return ((r or {}).get("pane") or {}).get("pane_id")


def start_view(sock, pane, spec, label):
    path = os.path.join(STATE, f"view.{time.time_ns()}.json")
    with open(path, "w") as f:
        json.dump(spec, f)
    herdr(sock, "pane", "run", pane, f"exec {VIEW} {path}")
    herdr(sock, "pane", "rename", pane, label[:40])


# --- index ---------------------------------------------------------------------

def family_letters(i):
    s = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        s = chr(65 + r) + s
    return s


def child_code(parent_code, parent_depth, n):
    """n-th child (1-based): digits under letter generations, letters under digit ones."""
    if parent_depth % 2:  # A -> A1, A1a -> A1a1
        return f"{parent_code}{n}"
    return parent_code + family_letters(n - 1).lower()  # A1 -> A1a


def color(family, depth):
    return herdr_board.family_color(family, depth)


def shape(depth):
    return SHAPES.get(depth, DEEP_SHAPE)


# --- sessions ------------------------------------------------------------------

class Session:
    def __init__(self, sid):
        self.sid = sid
        self.dir = os.path.join(SESSIONS, sid)
        os.makedirs(os.path.join(self.dir, "done"), exist_ok=True)
        os.makedirs(os.path.join(self.dir, "requests"), exist_ok=True)
        self.d = {"main": None, "sock": "", "cpid": 0, "cwd": None, "transcript": None, "roster": None,
                  "agents": {}, "shells": {}, "families": 0, "children": {}, "idle_since": time.time()}
        try:
            with open(os.path.join(self.dir, "layout.json")) as f:
                self.d.update(json.load(f))
        except (OSError, ValueError):
            pass
        self.d["idle_since"] = time.time()  # a restart doesn't count as idle time
        self.roster_json = None

    def save(self):
        tmp = os.path.join(self.dir, "layout.json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.d, f)
        os.replace(tmp, os.path.join(self.dir, "layout.json"))

    # where things go ------------------------------------------------------------

    def ensure_column(self, alive):
        """The right column (roster at its top); False when there's no room for it."""
        d = self.d
        if d["roster"] in alive:
            return True
        main = d["main"]
        r = rects(d["sock"], main).get(main)
        if not fits(r, "right", MAIN_KEEP):
            return False
        pane = split(d["sock"], main, "right", MAIN_KEEP, d["cwd"])
        if not pane:
            return False
        d["roster"] = pane
        start_view(d["sock"], pane, {"mode": "board", "roster": os.path.join(self.dir, "roster.json"),
                                     "pid": d["cpid"]}, f"{MAIN_SHAPE} agents")
        alive.add(pane)
        return True

    def place_agent(self, a, alive):
        d = self.d
        if not self.ensure_column(alive):
            return None
        lay = rects(d["sock"], d["roster"])
        parent = d["agents"].get(a.get("parent") or "")
        if parent and parent.get("tile") in alive:
            first = "right" if parent["depth"] % 2 else "down"
            for direction in (first, "down" if first == "right" else "right"):
                if fits(lay.get(parent["tile"]), direction, 0.5):
                    return split(d["sock"], parent["tile"], direction, 0.5, d["cwd"])
            return None
        # A session agent (or a child whose parent has no tile): stack down the column,
        # below the roster at first, then by halving the tallest agent tile.
        tiles = [x["tile"] for x in d["agents"].values() if x.get("tile") in alive and x["depth"] == 1]
        if not tiles:
            if fits(lay.get(d["roster"]), "down", ROSTER_KEEP):
                return split(d["sock"], d["roster"], "down", ROSTER_KEEP, d["cwd"])
            return None
        tallest = max(tiles, key=lambda p: (lay.get(p) or {}).get("height", 0))
        if fits(lay.get(tallest), "down", 0.5):
            return split(d["sock"], tallest, "down", 0.5, d["cwd"])
        return None

    def place_shell(self, owner_pane, alive):
        d = self.d
        lay = rects(d["sock"], owner_pane)
        strips = [s["tile"] for s in d["shells"].values()
                  if s.get("tile") in alive and s.get("under") == owner_pane]
        if strips:
            last = strips[-1]
            if fits(lay.get(last), "right", 0.5):
                return split(d["sock"], last, "right", 0.5, d["cwd"])
            return None
        if fits(lay.get(owner_pane), "down", SHELL_OWNER_KEEP):
            return split(d["sock"], owner_pane, "down", SHELL_OWNER_KEEP, d["cwd"])
        return None

    # events ---------------------------------------------------------------------

    def agent_start(self, ev, alive):
        d, inp = self.d, ev["input"]
        aid = inp.get("agent_id")
        if not aid:
            return True
        tp = inp.get("transcript_path") or d["transcript"] or ""
        at = os.path.join(tp[:-6] if tp.endswith(".jsonl") else tp, "subagents", f"agent-{aid}.jsonl")
        if not os.path.exists(at):  # workflow agents: subagents/workflows/<run>/
            found = glob.glob(os.path.join(glob.escape(os.path.dirname(at)), "workflows", "*", f"agent-{aid}.jsonl"))
            at = found[0] if found else at
        meta_path = at[:-6] + ".meta.json"
        try:
            with open(meta_path) as f:
                meta = json.load(f)
        except (OSError, ValueError):
            if time.time() - ev["_at"] < META_WAIT:
                return False  # try again next poll
            meta = {}
        a = d["agents"].get(aid)
        if a is None:
            parent = d["agents"].get(meta.get("parentAgentId") or "")
            if parent:
                depth, family = parent["depth"] + 1, parent["family"]
                d["children"][parent["code"]] = d["children"].get(parent["code"], 0) + 1
                code = child_code(parent["code"], parent["depth"], d["children"][parent["code"]])
            else:
                depth, family = 1, d["families"]
                d["families"] += 1
                code = family_letters(family)
            a = d["agents"][aid] = {
                "code": code, "depth": depth, "family": family, "parent": parent and meta.get("parentAgentId"),
                "type": inp.get("agent_type") or meta.get("agentType") or "agent",
                "description": meta.get("description") or "", "fork": bool(meta.get("isFork")),
                "transcript": at, "meta": meta_path, "started": time.time(), "tile": None, "done": None,
                "hidden": False}
        a["done"] = None  # (again) at work
        try:
            os.unlink(os.path.join(self.dir, "done", aid))
        except OSError:
            pass
        if a.get("tile") in alive or a.get("hidden"):
            return True  # its view goes on, or it was closed by hand and stays so
        self.open_agent(aid, alive)
        return True

    def open_agent(self, aid, alive):
        """Every agent is a cell of the board; the board pane is its tile."""
        a = self.d["agents"][aid]
        if not self.ensure_column(alive):
            return False
        a["tile"], a["hidden"] = self.d["roster"], False
        return True

    def agent_stop(self, ev, alive):
        aid = ev["input"].get("agent_id")
        a = self.d["agents"].get(aid or "")
        if a:
            a["done"] = time.time()
            open(os.path.join(self.dir, "done", aid), "w").close()
        return True

    def shell(self, ev, alive):
        return True  # background shells are not displayed on the board
        d, inp = self.d, ev["input"]
        tid = (inp.get("tool_response") or {}).get("backgroundTaskId")
        if not tid or tid in d["shells"]:
            return True
        hits = (glob.glob(f"/tmp/claude-{os.getuid()}/*/{self.sid}/tasks/{tid}.output")
                or glob.glob(f"/tmp/claude-{os.getuid()}/*/*/tasks/{tid}.output"))
        if not hits:
            return time.time() - ev["_at"] > META_WAIT  # the file shows up a moment later
        owner_id = inp.get("agent_id") or ""
        ti = inp.get("tool_input") or {}
        d["shells"][tid] = {"owner": d["agents"][owner_id]["code"] if owner_id in d["agents"] else "main",
                            "owner_id": owner_id if owner_id in d["agents"] else None,
                            "description": ti.get("description") or "", "command": ti.get("command") or "",
                            "output": hits[0], "tile": None, "under": None, "started": time.time(), "hidden": False}
        self.open_shell(tid, alive)
        return True

    def open_shell(self, tid, alive):
        d, sh = self.d, self.d["shells"][tid]
        owner = d["agents"].get(sh.get("owner_id") or "")
        under = owner["tile"] if owner and owner.get("tile") in alive else d["main"]
        pane = self.place_shell(under, alive)
        if not pane:
            return False
        sh["tile"], sh["under"], sh["hidden"] = pane, under, False
        alive.add(pane)
        start_view(d["sock"], pane, {
            "mode": "shell", "output": sh["output"], "pid": d["cpid"], "description": sh["description"],
            "command": sh["command"], "owner": sh["owner"], "id": tid,
            "color": color(owner["family"], owner["depth"]) if owner else None, "shape": SHELL_SHAPE},
            f"{SHELL_SHAPE} {sh['owner']}: {sh['description'] or tid}")
        return True

    def requests(self, alive):
        """Open or close tiles as the roster asks (requests/*.json: toggle, open_all, hide_all)."""
        d = self.d
        for path in sorted(glob.glob(os.path.join(self.dir, "requests", "*.json"))):
            try:
                with open(path) as f:
                    req = json.load(f)
            except (OSError, ValueError):
                req = {}
            os.unlink(path)
            keys = []
            if req.get("toggle"):
                keys = [req["toggle"]]
            elif req.get("open_all") or req.get("hide_all"):
                want_open = bool(req.get("open_all"))
                keys = [f"agent:{k}" for k, a in d["agents"].items()
                        if (a.get("tile") in alive) != want_open and (not want_open or not a.get("done"))]
                keys += [f"shell:{k}" for k, x in d["shells"].items()
                         if (x.get("tile") in alive) != want_open and (not want_open or self.shell_running(x))]
            for key in keys:
                kind, _, ident = key.partition(":")
                item = (d["agents"] if kind == "agent" else d["shells"]).get(ident)
                if not item:
                    continue
                if item.get("tile") in alive:  # close the view; the work goes on
                    herdr(d["sock"], "pane", "close", item["tile"])
                    alive.discard(item["tile"])
                    item["tile"], item["hidden"] = None, True
                elif kind == "agent":
                    if not self.open_agent(ident, alive):
                        item["noroom"] = time.time()
                elif not self.open_shell(ident, alive):
                    item["noroom"] = time.time()

    @staticmethod
    def shell_running(sh):
        try:
            return time.time() - os.path.getmtime(sh["output"]) < 3600
        except (OSError, KeyError):
            return False

    # roster -----------------------------------------------------------------------

    def shell_row(self, tid, s, col, depth, alive, now):
        on = s.get("tile") in alive
        return {"key": f"shell:{tid}", "code": s["owner"], "shape": SHELL_SHAPE, "color": col, "depth": depth,
                "description": s["description"] or tid, "started": s["started"],
                "state": "run" if on or (s.get("hidden") and self.shell_running(s)) else "done", "tile": on,
                "hidden": bool(s.get("hidden")), "noroom": now - s.get("noroom", 0) < 10, "action": ""}

    def roster(self, live, alive, now):
        """Write roster.json; close the roster when nothing has run for a while."""
        d = self.d
        running = {a.get("id"): a for a in (live or {}).get("agents", []) if isinstance(a, dict)}
        for a in d["agents"].values():
            if a.get("tile") and a["tile"] not in alive:  # its view closed
                a["hidden"] = a.get("hidden") or not a.get("done")  # before the end: closed by hand
                a["tile"] = None
        for x in d["shells"].values():
            if x.get("tile") and x["tile"] not in alive:
                x["tile"] = None
        rows = []

        def walk(parent, depth):
            kids = [(aid, a) for aid, a in d["agents"].items() if (a.get("parent") or None) == parent]
            for aid, a in sorted(kids, key=lambda x: x[1]["started"]):
                r = running.get(aid) or {}
                act = r.get("action") or {}
                # Running from its start event until its stop event; an agent with neither a
                # tile nor a place in sessions.sh's list after a while is over too.
                if a.get("done"):
                    state = "done"
                elif aid in running or now - a["started"] < 20:
                    state = "run"
                else:
                    state = "done"
                rows.append({"key": f"agent:{aid}", "code": a["code"], "shape": shape(a["depth"]),
                             "color": color(a["family"], a["depth"]), "depth": a["depth"],
                             "description": a["description"] or a["type"],
                             "started": (r.get("startedAt") or a["started"] * 1000) / 1000, "state": state,
                             "tile": a.get("tile") in alive, "hidden": bool(a.get("hidden")), "fork": a.get("fork"),
                             "noroom": now - a.get("noroom", 0) < 10,
                             "parent": (d["agents"].get(a.get("parent") or "") or {}).get("code"),
                             "transcript": a.get("transcript"), "done_at": a.get("done"),
                             "action": " ".join(str(x) for x in (act.get("tool"), act.get("detail")) if x)})
                for sid_, s in d["shells"].items():
                    if s.get("owner_id") == aid:
                        rows.append(self.shell_row(sid_, s, color(a["family"], a["depth"]), a["depth"] + 1, alive, now))
                walk(aid, depth + 1)

        walk(None, 1)
        for sid_, s in d["shells"].items():
            if not s.get("owner_id"):
                rows.append(self.shell_row(sid_, s, None, 1, alive, now))
        reset = False
        busy = any(r["state"] == "run" for r in rows)
        if busy:
            d["idle_since"] = now
        if d["roster"] in alive and not busy and now - d["idle_since"] > ROSTER_IDLE:
            herdr(d["sock"], "pane", "close", d["roster"])
            d["roster"] = None
            d["agents"], d["shells"], d["families"], d["children"] = {}, {}, 0, {}
            rows, reset = [], True  # an empty roster for the prefix+a popup
        doc = json.dumps({"rows": rows, "session": d["main"]}, sort_keys=True)
        if doc != self.roster_json:
            self.roster_json = doc
            tmp = os.path.join(self.dir, "roster.json.tmp")
            with open(tmp, "w") as f:
                f.write(doc)
            os.replace(tmp, os.path.join(self.dir, "roster.json"))
        return reset


_sessions = {}


def session(sid):
    if sid not in _sessions:
        _sessions[sid] = Session(sid)
    return _sessions[sid]


def load_all():
    """Sessions with tiles from before a watcher restart."""
    for path in glob.glob(os.path.join(SESSIONS, "*", "layout.json")):
        session(os.path.basename(os.path.dirname(path)))


def active():
    """Whether some session has tiles, or events are waiting."""
    return any(s.d.get("roster") for s in _sessions.values()) or bool(glob.glob(os.path.join(EVENTS, "*.json")))


def codes(sid):
    """agent id -> (shape code, depth) for the sidebar."""
    s = _sessions.get(sid)
    if not s:
        return {}
    return {aid: (f"{shape(a['depth'])} {a['code']}", a["depth"]) for aid, a in s.d["agents"].items()}


def synth(live_by_sid, where_by_sid, alive_by_sock, now):
    """Workflow agents fire no SubagentStart/Stop hooks: start a tile for each running agent
    sessions.sh lists that has none, and stop the ones it no longer lists."""
    for sid, (sock, pane, cpid) in where_by_sid.items():
        alive = alive_by_sock.get(sock)
        live = live_by_sid.get(sid)
        if alive is None or live is None:
            continue
        s = session(sid)
        d = s.d
        running = {a.get("id"): a for a in live.get("agents", []) if isinstance(a, dict) and a.get("id")}
        for aid, a in list(d["agents"].items()):
            if a.get("synth") and not a.get("done") and aid not in running and now - a["started"] > 20:
                s.agent_stop({"input": {"agent_id": aid}}, alive)
        new = [aid for aid in running if aid not in d["agents"]]
        if not new:
            continue
        d["sock"], d["main"], d["cpid"] = sock, d["main"] or pane, d["cpid"] or cpid
        d["cwd"] = d["cwd"] or live.get("cwd")
        d["transcript"] = d["transcript"] or next(iter(glob.glob(os.path.expanduser(f"~/.claude/projects/*/{sid}.jsonl"))), None)
        for aid in new:
            try:
                s.agent_start({"input": {"agent_id": aid, "agent_type": running[aid].get("type")}, "_at": now}, alive)
                if aid in d["agents"]:
                    d["agents"][aid]["synth"] = True
            except (OSError, subprocess.SubprocessError, KeyError, TypeError) as e:
                log(f"synth {aid}: {e!r}")
        s.save()


def tick(alive_by_sock, live_by_sid, where_by_sid=None):
    """Apply new events, keep rosters current. `alive_by_sock`: socket -> pane ids herdr
    has; `live_by_sid`: sessions.sh entries by session id."""
    os.makedirs(EVENTS, exist_ok=True)
    now = time.time()
    touched = set()
    if where_by_sid:
        synth(live_by_sid, where_by_sid, alive_by_sock, now)
    for path in sorted(glob.glob(os.path.join(EVENTS, "*.json"))):
        try:
            with open(path) as f:
                ev = json.load(f)
        except (OSError, ValueError):
            os.unlink(path)
            continue
        m = re.match(r"(\d+)-", os.path.basename(path))
        ev["_at"] = int(m.group(1)) / 1e9 if m else now
        inp = ev.get("input") or {}
        sid = inp.get("session_id")
        if not sid or not ev.get("sock"):
            os.unlink(path)
            continue
        s = session(sid)
        d = s.d
        d["main"], d["cpid"] = ev.get("pane") or d["main"], ev.get("cpid") or d["cpid"]
        d["sock"] = ev["sock"]
        d["cwd"] = inp.get("cwd") or d["cwd"]
        d["transcript"] = d["transcript"] or inp.get("transcript_path")
        alive = alive_by_sock.get(d["sock"])
        if alive is None:
            continue  # this herdr server wasn't polled yet
        handler = {"agent-start": s.agent_start, "agent-stop": s.agent_stop, "shell": s.shell}.get(ev.get("event"))
        try:
            finished = handler(ev, alive) if handler else True
        except (OSError, subprocess.SubprocessError, KeyError, TypeError) as e:
            log(f"{ev.get('event')}: {e!r}")
            finished = True
        if finished:
            os.unlink(path)
        touched.add(sid)
    for sid in list(_sessions):
        s = _sessions[sid]
        alive = alive_by_sock.get(s.d["sock"])
        if alive is None or (s.d["main"] not in alive and not s.d["roster"]):
            continue
        try:  # one session's trouble mustn't stop the others
            if glob.glob(os.path.join(s.dir, "requests", "*.json")):
                s.requests(alive)
                touched.add(sid)
            if s.roster(live_by_sid.get(sid), alive, now) or sid in touched:
                s.save()
        except Exception as e:  # noqa: BLE001
            log(f"{sid[:8]}: {e!r}")
            s.save()
    return touched


def sockets():
    """The herdr sockets sessions with tiles talk to."""
    return {s.d["sock"] for s in _sessions.values() if s.d.get("sock")} | {
        e.get("sock") for e in _pending_socks() if e.get("sock")}


def _pending_socks():
    out = []
    for path in glob.glob(os.path.join(EVENTS, "*.json")):
        try:
            with open(path) as f:
                out.append(json.load(f))
        except (OSError, ValueError):
            pass
    return out
