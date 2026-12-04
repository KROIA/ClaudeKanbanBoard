"""Generic kanban board for projects worked on by Claude agents (README.md). Stdlib only.

One board = one folder (default ./.tracker): tracker.json, README.md (agent rules), items/*.md, files/<id>/
(attachments), archive/<milestone>.zip (finished milestones), plugins/<name>/ (custom tabs), trash/.
Several projects can share one board (one id prefix + color each); boards have names (--board NAME).
One server shows all open boards as tabs; starting it again for another folder adds a tab to the running one.

python kanban.py [--dir D | --board NAME] [--port N] [--no-browser]   open a board as a tab (creates it if missing)
python kanban.py [--dir D] init [--name N] [--prefix A,B]      create a board (D: a project or a shared folder)
python kanban.py --board NAME join PREFIX [--color #rrggbb]    add the current project to a shared board
python kanban.py [--dir D] list|show|add|set|log ... [--as NAME] agent CLI (-h per command)
python kanban.py [--dir D] mcp [--as NAME]                     MCP server on stdio (for Claude Code)
python kanban.py --selftest
"""
import argparse, contextlib, importlib.util, io, json, mimetypes, os, re, shutil, subprocess, sys, tempfile, threading
import time, webbrowser, zipfile, zlib
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote
from urllib.error import HTTPError
from urllib.request import Request, urlopen

STATUSES = ["inbox", "queued", "working", "testing", "waiting", "review", "done", "rejected"]
PRIORITIES = ["critical", "high", "medium", "low"]
TYPES = ["bug", "issue", "task", "feature", "research", "design", "manual"]  # manual: a check only the user can do, starts in review
USER_STATUSES = ("queued", "rejected")  # the user's: agents set them only with --user-request (the user's words)
LOCK = threading.Lock()  # ponytail: one lock for all moves of all boards; one user
ROOT = ITEMS = None  # the board of the CLI / MCP server (--dir)
PORT = 8740  # one server for all boards (the Minecraft tracker uses 8765+)
OPEN_LIST = Path.home() / ".claude-kanban.json"  # this machine: open tabs (restored on start) + board names
REPO_URL = "https://github.com/KROIA/ClaudeKanbanBoard"  # named in every board, for machines without kanban.py
VERSION = "1.2.0"  # this tool's version (shown on the page); bump it with each change you push
SCHEMA = 3  # tracker.json "schema": layout of the board folder; older boards are upgraded on open, never downgraded
PLUGIN_API = 1  # Kanban.version / api.version for plugins; raised only when existing members change
MAX_FILE = 50 << 20  # per attachment


# ---------------------------------------------------------------- config

def read_json(p):
    try:
        return json.loads(p.read_bytes().decode("utf-8-sig"))
    except (OSError, ValueError):
        return None


def default_prefix(name):
    """'ClaudeKanbanBoard' -> 'CKB', 'my-app' -> 'MA', 'shop' -> 'SHO'."""
    words = re.findall(r"[A-Z]?[a-z0-9]+|[A-Z]+(?![a-z])", name)
    p = "".join(w[0] for w in words).upper()
    return (p if len(p) > 1 else re.sub(r"[^A-Za-z0-9]", "", name)[:3].upper() or "T")[:4]


def info(root):
    """Name and id prefixes of a board folder. Prefixes: tracker.json, else the ones in items/, else from the name."""
    root = Path(root).resolve()
    cfg = read_json(root / "tracker.json") or {}
    name = str(cfg.get("name") or (root.parent.name if root.name.startswith(".") else root.name))
    seen = sorted({m[1] for p in (root / "items").glob("*.md") if (m := re.match(r"([A-Za-z][A-Za-z0-9]*)-\d", p.stem))})
    ms = [str(m) for m in cfg.get("milestones") or []]  # planning order; current = the active one, on top
    ar = [str(m) for m in cfg.get("archived") or [] if str(m) not in ms]  # finished, oldest first
    cur = cfg.get("current") if cfg.get("current") in ms else ""
    ms = [cur] + [m for m in ms if m != cur] if cur else ms
    projects = [str(p) for p in cfg.get("prefixes") or []] or seen or [default_prefix(name)]
    return {"id": f"{zlib.crc32(str(root).lower().encode()):08x}", "root": str(root), "name": name,
            "projects": projects, "milestones": ms, "current": cur, "archived": ar,
            "colors": {p: str(c) for p, c in (cfg.get("colors") or {}).items()
                       if p in projects and re.fullmatch(r"#[0-9a-fA-F]{6}", str(c))},
            "versions": {k: str(v) for k, v in (cfg.get("versions") or {}).items() if (k in ms or k in ar) and v},
            "release_steps": str(cfg.get("release_steps") or ""),
            "plugins": sorted(p.parent.name for p in (root / "plugins").glob("*/tab.js"))}


def configure(root):
    global ROOT, ITEMS
    ROOT = Path(root).resolve()
    ITEMS = ROOT / "items"


def write_json(path, obj):
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.stem}.", suffix=".tmp")
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(obj, indent=2, ensure_ascii=False) + "\n")
    replace(tmp, path)


def registry():
    """OPEN_LIST: the server's open tabs and the board names known on this machine (name -> folder)."""
    r = read_json(OPEN_LIST) or {}
    return {"schema": 1, "boards": [str(b) for b in r.get("boards") or []],
            "names": {str(k): str(v) for k, v in (r.get("names") or {}).items()}}


def registry_save(r):
    try:
        write_json(OPEN_LIST, r)
    except OSError:
        pass  # only the tab list / a board name is lost


def register(b):
    """Remember the board's name, so agents can use --board NAME."""
    r = registry()
    if r["names"].get(b["name"]) != b["root"]:
        r["names"] = {k: v for k, v in r["names"].items() if v != b["root"]}  # renamed board
        r["names"][b["name"]] = b["root"]
        registry_save(r)


def board_named(name):
    names = registry()["names"]
    return next((Path(v) for k, v in names.items() if k.lower() == str(name).strip().lower()
                 and (Path(v) / "tracker.json").is_file()), None)


def find_board(name):
    root = board_named(name)
    if not root:
        raise ValueError(f"no board named {name!r} on this machine (known: {', '.join(registry()['names']) or 'none'}). "
                         f"Create it: kanban.py --dir <folder> init --name \"{name}\", or open its folder once (Kanban.bat <folder>)")
    return root


def upgrade(root):
    """Bring a board folder to SCHEMA. Forward only: a board saved by a newer kanban.py needs that one (git pull)."""
    root = Path(root)
    cfg = read_json(root / "tracker.json")
    if cfg is None:
        return
    v = cfg.get("schema", 1)
    if not isinstance(v, int) or v > SCHEMA:
        raise ValueError(f"{root} has file schema {v}; this kanban.py knows up to {SCHEMA}: update it (git pull)")
    if v < 2:  # archived milestones become zips (items + attachments)
        for m in cfg.get("archived") or []:
            archive_items(root, m, [i["file"] for i in load(root / "items")["items"] if i["fields"].get("milestone") == m])
    if v < 3:  # the generated README gets the current rules and names the tool's repository
        readme = root / "README.md"
        if readme.is_file() and readme.read_text(encoding="utf-8", errors="replace").startswith("# Project tracker"):
            readme.unlink()
        init(root)
    if v < SCHEMA:
        with LOCK:
            cfg = read_json(root / "tracker.json") or {}
            cfg.update(schema=SCHEMA, tool=REPO_URL)
            write_json(root / "tracker.json", cfg)


def set_project(root, prefix, color=None):
    """Add a project (id prefix) to a board and/or set its color (#rrggbb; '' = automatic)."""
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,9}", prefix or ""):
        raise ValueError("prefix: letters and digits, starting with a letter, max 10")
    if color and not re.fullmatch(r"#[0-9a-fA-F]{6}", color):
        raise ValueError("color: #rrggbb")
    path = Path(root) / "tracker.json"
    with LOCK:
        cfg = read_json(path) or {}
        ps = [str(p) for p in cfg.get("prefixes") or []] or info(root)["projects"]
        cfg["prefixes"] = ps + [prefix] * (prefix not in ps)
        if color is not None:
            cfg["colors"] = {**{k: v for k, v in (cfg.get("colors") or {}).items() if k != prefix},
                             **({prefix: color} if color else {})}
        write_json(path, cfg)
    return info(root)


def wire_project(proj, root, prefix):
    """Point a project's Claude at this board: .mcp.json server `kanban` (--as PREFIX) and a CLAUDE.md line."""
    proj, b = Path(proj).resolve(), info(root)
    path = proj / ".mcp.json"
    cfg = read_json(path) if path.exists() else {}
    if not isinstance(cfg, dict):
        raise ValueError(f"{path} is not valid JSON: fix it first")
    sel = ["--dir", ".tracker"] if Path(b["root"]) == proj / ".tracker" else ["--board", b["name"]]
    cfg.setdefault("mcpServers", {})["kanban"] = {"command": "python", "args": [
        Path(__file__).resolve().as_posix(), *sel, "mcp", "--as", prefix]}
    write_json(path, cfg)
    cm = proj / "CLAUDE.md"
    text = cm.read_text(encoding="utf-8") if cm.exists() else ""
    if "kanban board" not in text.lower():
        cm.write_text(text + ("\n" if text and not text.endswith("\n") else "") + f"Tasks live on the kanban board "
                      f"\"{b['name']}\" as project {prefix} (MCP server `kanban`, tool: {REPO_URL}); follow "
                      f"{Path(b['root'], 'README.md').as_posix()}.\n", encoding="utf-8")
    return path


def init(root, name=None, prefixes=None):
    """Create the board folder; never overwrites an existing tracker.json or README.md."""
    root = Path(root).resolve()
    cfg = root / "tracker.json"
    if not cfg.exists():
        name = name or info(root)["name"]
        has_items = any((root / "items").glob("*.md"))  # existing tracker: keep its prefixes
        ps = ([p for p in re.split(r"[,\s]+", prefixes or "") if p]
              or (info(root)["projects"] if has_items else [default_prefix(name)]))
        if any(not re.fullmatch(r"[A-Za-z][A-Za-z0-9]{0,9}", p) for p in ps):
            raise ValueError("prefixes: letters and digits, starting with a letter, max 10")
        (root / "items").mkdir(parents=True, exist_ok=True)
        cfg.write_text(json.dumps({"schema": SCHEMA, "tool": REPO_URL, "name": name, "prefixes": ps}, indent=2) + "\n", encoding="utf-8")
    (root / "items").mkdir(parents=True, exist_ok=True)
    readme, b = root / "README.md", info(root)
    if not readme.exists():
        readme.write_text(AGENT_README.format(
            rules=RULES, cli=Path(__file__).resolve().as_posix(), name=b["name"], repo=REPO_URL, root=root.as_posix(),
            sel="--dir .tracker" if root.name == ".tracker" else f'--board "{b["name"]}"',
            readme=Path(__file__).with_name("README.md").as_posix()), encoding="utf-8", newline="\n")
    return b


RULES = """\
Statuses: inbox (found, not approved) -> queued (user approved, agents may work it) -> working -> testing
-> review (user check needed) | done; waiting (blocked, waiting_on says on what); rejected (won't do).

1. Log, don't fix. A bug or idea found while working on something else becomes a new inbox item; finish the
   current task first. Exception: data loss, a security hole or a blocker: log it critical/high, tell the user,
   fix it only if the user agrees.
2. Only work on queued items (plus what the user told you to do). "Work the queue" = queued items of the
   active milestone (and unplanned queued items) in the order list shows them: the user's order (top first),
   then priority. Items of later milestones aren't listed by default and wait for theirs. Don't assign
   milestones yourself unless the user asks. On a board shared by several projects you are the project of
   your id prefix (--as): work only your project's items (list shows them; project 'all' shows everyone's).
3. Move the status as you go: queued -> working -> testing -> review | done; waiting + waiting_on when blocked.
   queued and rejected are the user's: set them only when the user asks, passing the user's words as user_request.
4. Write enough detail in an item that a fresh session can do it without this conversation: what happens,
   where (file:line), how to reproduce, what was ruled out.
5. Read the user's log lines before working an item. `user: STILL BROKEN: <text>` = the review failed, the item
   is back in queued: fix what the text says. `user: QUESTION: <text>` = answer with a log line
   `ANSWER: <text>` (no status change). At session start list open questions and answer them.
6. Types: bug, issue, task, feature, research (find out / compare; result in the log), design (decide how
   before building: UI, architecture), manual. Automate checks first. Only what really can't be automated becomes a type `manual` item (starts in review,
   setup = the environment to check it in; the board groups manual items by setup).
7. No credentials or secrets in items. Set commit (hash) when an item is done.
8. Milestones: the user plans them on the board; the active one is on top, the next planned one follows.
   A milestone can have a version the project gets at its end. When every item of the active milestone is
   done, tell the user it is ready (to release, then to activate the next one). The user starts the release
   from the board, which queues a "Release <version>" task with the steps: do it last in its milestone. If
   it says no steps are recorded, find out how the project sets its version and record the steps afterwards.
   When the user tells you how releases work (or asks you to write it down), record it with release_steps
   (CLI: release-steps --set -), {version} as the placeholder. activate_milestone, edit_milestone
   (add, rename, version, reorder, remove, restore, release) and order_items only on the user's request.
9. The user watches the board in the browser (one server for all projects, http://127.0.0.1:8740). When they
   want to see it, or it doesn't seem to run, call open_board (CLI: open): it starts the server if needed.
10. Attach logs, screenshots and other files to an item with attach_file (CLI: attach); get_item lists an
   item's files with their paths. Finished milestones are archived as zips; get_item still finds their items.
11. Custom tabs (e.g. a project-specific overview) are plugins in the board folder's plugins/<name>/; build or
   update one when the user asks (how: the Plugins section of the kanban README named in the board README).
12. Descriptions and log lines are Markdown. Write steps as a `- [ ]` checklist and tick them off (`- [x]`,
   update_item body) as you finish them; the user's clicks log `checked "..."`. Item ids (XX-12) become links,
   `![](name)` shows an attachment of the item, ```lang code blocks get highlighting, and
   `[text]{color:red; background:yellow; size:large; bold}` colors text (use it sparingly).
"""

AGENT_README = """\
# Project tracker

Managed with **Claude Kanban Board**: {repo}

If `kanban.py` is not on this machine (the path in the commands below doesn't exist), tell the user: this
project's tasks are tracked with Claude Kanban Board, installed with `git clone {repo}` (no other setup,
Python 3.9+); then the board opens with `Kanban.bat <this folder>`, and `join` (see the tool's README)
connects Claude. Until then you can read the items (`items/<ID>.md`), but don't change them by hand.

Kanban board "{name}" ({root}). The user watches it in the browser; agents use the MCP tools
(`list_items`, `get_item`, `add_item`, `update_item`, `add_log`, `attach_file`, `list_milestones`,
`release_steps`, `activate_milestone`, `edit_milestone`, `order_items`, `open_board`) or the CLI:

```bash
python "{cli}" {sel} list [--status review waiting] [--questions] [--project all]
python "{cli}" {sel} add bug high "Login fails after password reset" --as claude --body - <<'EOF'
What happens, where (file:line), how to reproduce, what was ruled out.
EOF
python "{cli}" {sel} set XX-12 --status working --as claude
python "{cli}" {sel} set XX-12 --status done --commit abc123 -m "tests green" --as claude
python "{cli}" {sel} log XX-12 "ANSWER: only on Windows" --as claude
python "{cli}" {sel} attach XX-12 build.log screenshot.png --as claude
```

Items are `items/<ID>.md` (frontmatter + description + `## Log`); edit the description by hand if needed,
keep the frontmatter intact. Use the CLI/MCP for status changes: it keeps `updated:` and the log in sync.
Attachments are in `files/<ID>/`, finished milestones in `archive/<milestone>.zip`.

Several projects can share this board, each with its own id prefix and color. To add a project, run in its
folder: `python "{cli}" {sel} join PREFIX --color "#2e7d32"` (writes the project's `.mcp.json` and a
`CLAUDE.md` line; restart Claude Code there). Its agent then works as PREFIX.

Custom tabs are plugins in `plugins/<name>/` of this folder: see the Plugins section of {readme}.

## Rules

{rules}"""


# ---------------------------------------------------------------- item files

def split(text):
    """Return (lines with endings, index of the closing '---')."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].strip() != "---":
        raise ValueError("no frontmatter")
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            return lines, i
    raise ValueError("frontmatter not closed")


def parse(path):
    return parse_text(path.read_bytes().decode("utf-8-sig"))


def parse_text(text):
    lines, end = split(text)
    fields = {}
    for ln in lines[1:end]:
        k, sep, v = ln.partition(":")
        if sep and k.strip() and not k[0].isspace():
            k, v = k.strip(), v.strip()
            fields[k] = v if k == "title" else re.sub(r"(?:^|\s+)#(?:\s.*)?$", "", v)  # template comments
    return fields, "".join(lines[end + 1:])


def load(items=None):
    items = items or ITEMS
    out, warnings, fdir = [], [], items.parent / "files"
    att = {d.name: sorted(f.name for f in d.iterdir() if f.is_file()) for d in fdir.iterdir() if d.is_dir()} \
        if fdir.is_dir() else {}
    for p in sorted(items.glob("*.md")):
        try:
            fields, body = parse(p)
            if fields.get("status") not in STATUSES:
                warnings.append(f"{p.name}: unknown status {fields.get('status')!r} (shown in Inbox)")
            out.append({"file": p.stem, "fields": fields, "body": body, "mtime": p.stat().st_mtime,
                        "open_question": open_question(body), "files": att.get(p.stem, [])})
        except Exception as e:  # half-written or broken file: report, don't crash
            warnings.append(f"{p.name}: {e}")
    return {"items": out, "warnings": warnings}


def open_question(body):
    """True if the last `user: QUESTION:` log line has no later line by another author."""
    q = False
    for author, text in re.findall(r"^- \d{4}-\d\d-\d\d \d\d:\d\d (\S+?): ?(.*)$", body, re.M):
        if author == "user":
            q = q or text.startswith("QUESTION:")
        else:
            q = False
    return q


def set_field(lines, end, key, value, nl):
    """Replace the value of `key:` in the frontmatter, keeping spacing and a trailing # comment."""
    for i in range(1, end):
        text = lines[i].rstrip("\r\n")
        m = re.match(rf"{key}:([ \t]*)(.*)()$" if key == "title" else rf"{key}:([ \t]*)(.*?)([ \t]+#.*)?$", text)
        if m:
            lines[i] = f"{key}:{m[1] or ' '}{value}{m[3] or ''}{lines[i][len(text):]}"
            return end
    lines.insert(end, f"{key}: {value}{nl}")
    return end + 1


def add_log(lines, end, entry, nl):
    start = next((i for i in range(end + 1, len(lines)) if lines[i].strip().lower() == "## log"), None)
    if start is None:
        if not lines[-1].endswith("\n"):
            lines[-1] += nl
        lines += ([nl] if lines[-1].strip() else []) + [f"## Log{nl}", f"- {entry}{nl}"]
        return
    j = next((i for i in range(start + 1, len(lines)) if re.match(r"#{1,2}\s", lines[i])), len(lines))
    while j > start + 1 and not lines[j - 1].strip():
        j -= 1
    if not lines[j - 1].endswith("\n"):
        lines[j - 1] += nl
    lines.insert(j, f"- {entry}{nl}")


ACTIONS = {"move": (None, "moved to {}"), "comment": (None, ""), "ask": (None, "QUESTION"),
           "confirm": ("done", "confirmed fixed"), "broken": ("queued", "STILL BROKEN"),
           "cancel": ("rejected", "cancelled"), "remove": (None, "removed"), "edit": (None, "updated"),
           "rank": (None, "")}  # rank: the user's order of the milestone, no log line


def clean(comment):
    """Plain-text comment: no CR, no lines that could end frontmatter or start a section."""
    lines = [ln.rstrip() for ln in str(comment).replace("\r", "").strip("\n").split("\n")]
    if any(ln.strip() == "---" or ln.lstrip().startswith("## ") for ln in lines):
        raise ValueError("comment lines may not be '---' or start with '## '")
    return "\n".join(lines).strip()


def replace(src, dst):
    for attempt in range(5):  # Windows: target briefly open in another process
        try:
            return os.replace(src, dst)
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1)


def one_line(value, what):
    value = str(value).strip()
    if "\n" in value or "\r" in value or (" #" in value and what != "title") or len(value) > 200:
        raise ValueError(f"{what} must be one line, max 200 characters, no ' #'")
    return value


def clean_body(text):
    """Description (text before ## Log): may hold its own ## sections, but no ## Log line."""
    lines = [ln.rstrip() for ln in str(text).replace("\r", "").strip("\n").split("\n")]
    if any(ln.strip().lower() == "## log" for ln in lines):
        raise ValueError("description may not contain a '## Log' line")
    return "\n".join(lines).strip()


def description(body):
    return re.split(r"^## log[ \t]*\r?$", body, maxsplit=1, flags=re.M | re.I)[0].replace("\r", "").strip()


def norm_projects(value, items):
    """'BS, SM' / ['BS', 'SM'] -> 'BS, SM'. The first project is the id prefix."""
    known = info(items.parent)["projects"]
    ps = [p for p in dict.fromkeys(value if isinstance(value, list) else re.split(r"[,\s]+", str(value))) if p]
    if not ps or any(p not in known for p in ps):
        raise ValueError(f"bad project {value!r} (this board has {', '.join(known)}; add more in tracker.json)")
    return ", ".join(ps)


def projects_of(fields):
    return [p for p in re.split(r"[,\s]+", fields.get("project", "")) if p]


def check_fields(fields, items):
    fields = {k: one_line(v, k) for k, v in fields.items()}
    if "project" in fields:
        fields["project"] = norm_projects(fields["project"], items)
    b = info(items.parent)
    if fields.get("milestone") and fields["milestone"] not in b["milestones"] + b["archived"]:
        raise ValueError(f"unknown milestone {fields['milestone']!r} (this board has: {', '.join(b['milestones']) or 'none'})")
    if fields.get("rank") and not fields["rank"].isdigit():
        raise ValueError("rank must be a number")
    if fields.get("type", TYPES[0]) not in TYPES or fields.get("priority", PRIORITIES[0]) not in PRIORITIES:
        raise ValueError("bad type or priority")
    if "title" in fields and not fields["title"]:
        raise ValueError("title must not be empty")
    return fields


def move(ids, status=None, items=None, action="move", comment="", author="user", fields=None, body=None):
    """author: 'user' (board) or an agent name (CLI/MCP); fields: other frontmatter values to set;
    body: new description (replaces the text before ## Log)."""
    items = items or ITEMS
    if action not in ACTIONS:
        raise ValueError(f"bad action {action!r}")
    fields = check_fields(fields or {}, items)
    body = None if body is None else clean_body(body)
    new, label = ACTIONS[action]
    if action == "move":
        if status not in STATUSES:
            raise ValueError(f"bad status {status!r}")
        new, label = status, label.format(status)
    text = clean(comment)
    if action in ("comment", "ask", "broken") and not text:
        raise ValueError(f"{action} needs a comment")
    entry = f"{label}: {text}" if label and text else label or text
    now = datetime.now().strftime("%Y-%m-%d %H:%M")
    moved, errors = [], {}
    with LOCK:
        names = {p.stem for p in items.glob("*.md")}
        for id_ in dict.fromkeys(ids):
            if id_ not in names:  # only existing file stems: no path escapes
                errors[id_] = "unknown id"
                continue
            path, tmp = items / f"{id_}.md", None
            try:
                raw = path.read_bytes()  # re-read right before writing: agents edit concurrently
                bom = raw.startswith(b"\xef\xbb\xbf")
                lines, end = split(raw.decode("utf-8-sig"))
                nl = "\r\n" if lines[0].endswith("\r\n") else "\n"
                if new:
                    end = set_field(lines, end, "status", new, nl)
                for k, v in fields.items():
                    end = set_field(lines, end, k, v, nl)
                if action != "rank":
                    end = set_field(lines, end, "updated", now, nl)
                if body is not None:
                    log = next((i for i in range(end + 1, len(lines)) if lines[i].strip().lower() == "## log"), len(lines))
                    lines[end + 1:log] = [ln + nl for ln in body.split("\n")] + [nl] if body else []
                if action != "rank":
                    add_log(lines, end, f"{now} {author}: {entry}".replace("\n", nl + "  "), nl)
                fd, tmp = tempfile.mkstemp(dir=items, prefix=f".{id_}.", suffix=".tmp")
                with os.fdopen(fd, "wb") as f:
                    f.write(("\ufeff" if bom else "").encode() + "".join(lines).encode())
                replace(tmp, path)
                if action == "remove":  # soft delete: never unlink item files
                    trash = items.parent / "trash"
                    trash.mkdir(exist_ok=True)
                    dst = trash / f"{id_}.md"
                    if dst.exists():
                        dst = trash / f"{id_}.{datetime.now():%Y%m%d-%H%M%S}.md"
                    os.rename(path, dst)  # never overwrites on Windows
                moved.append(id_)
            except Exception as e:
                errors[id_] = str(e)
                if tmp and os.path.exists(tmp):
                    os.unlink(tmp)
    ms = fields.get("milestone")
    if moved and ms and action != "remove" and ms in info(items.parent)["archived"]:
        archive_items(items.parent, ms, moved)  # an archived milestone's items live in its zip
    return {"moved": moved, "errors": errors}


EDITABLE = ("title", "type", "project", "priority", "status", "setup", "milestone", "description")


def edit(id_, values, items=None, note=""):
    """Board edit dialog: values = the fields the user changed. One log line naming them (or note, e.g. which
    checkbox a click changed)."""
    items = items or ITEMS
    if id_ not in {p.stem for p in items.glob("*.md")}:
        raise ValueError("unknown id")
    fields, body = parse(items / f"{id_}.md")
    old = {**fields, "description": description(body)}
    new = {k: norm_projects(v, items) if k == "project" else clean_body(v) if k == "description" else str(v).strip()
           for k, v in values.items() if k in EDITABLE}
    changed = [k for k, v in new.items() if v != old.get(k, "")]
    status = new["status"] if "status" in changed else None
    named = [k for k in changed if k != "status"]
    if not changed:
        return {"moved": [], "errors": {}}
    return move([id_], status, items, "move" if status else "edit",
                " ".join(str(note).split())[:200] or ("changed " + ", ".join(named) if named else ""), fields={**{k: new[k] for k in named if k != "description"},
                        **({"rank": ""} if "milestone" in named else {})},  # to the end of the other milestone
                body=new["description"] if "description" in named else None)


def ms_name(name):
    name = one_line(name or "", "milestone")
    if not name or "," in name or len(name) > 60:
        raise ValueError("milestone name: one line, 1-60 characters, no comma or ' #'")
    return name


def milestones(root, action, name="", value="", author="user"):
    """Change the milestones in tracker.json. Order: the active one (current) on top, then the planned ones, the
    next first; finished ones are archived. Actions: add | remove (its items become unplanned) | left | right
    (earlier / later) | before (value = the milestone to move it in front of, '' = to the end) | rename (value = new name, the items move along) | version (value = the version the
    project gets at its end) | steps (value = how to change the version, {version} = placeholder) | release
    (queues the release task, returns {"id"}) | activate (value = the user's words, if an agent asks) | restore
    (an archived one back into the plan)."""
    root = Path(root)
    if action == "release":
        return {"id": release(root / "items", name)}
    name = "" if action == "steps" else ms_name(name)
    if action == "rename":
        value = ms_name(value)
    elif action in ("version", "steps", "activate"):
        value = str(value or "").replace("\r", "").strip()
        if action in ("version", "activate") and ("\n" in value or len(value) > (40 if action == "version" else 500)):
            raise ValueError(f"{action}: one line, max {40 if action == 'version' else 500} characters")
        if action == "steps" and len(value) > 4000:
            raise ValueError("release steps: max 4000 characters")
    path = root / "tracker.json"
    with LOCK:
        cfg = read_json(path) or {}
        ms = [str(m) for m in cfg.get("milestones") or []]
        ar = [str(m) for m in cfg.get("archived") or [] if str(m) not in ms]
        versions = {k: str(v) for k, v in (cfg.get("versions") or {}).items() if k in ms or k in ar}
        cur = old = cfg.get("current") if cfg.get("current") in ms else ""
        if action == "steps":
            cfg["release_steps"] = value
        elif action == "add":
            if name in ms + ar:
                raise ValueError("milestone exists")
            ms.append(name)
            cur = cur or name
        elif name not in ms + ar:
            raise ValueError("unknown milestone")
        elif action == "rename":
            if value in ms + ar:
                raise ValueError("a milestone with that name exists")
            lst = ms if name in ms else ar
            lst[lst.index(name)] = value
            if name in versions:
                versions[value] = versions.pop(name)
            cur = value if cur == name else cur
        elif action == "version":
            versions[name] = value
        elif action == "restore":
            if name not in ar:
                raise ValueError(f"milestone {name} is not archived")
            ar.remove(name)
            ms.append(name)
            cur = cur or name
        elif name not in ms:
            raise ValueError(f"milestone {name} is archived")
        elif action == "activate":
            if name == cur:
                raise ValueError(f"{name} is already the active milestone")
            if cur:
                ms.remove(cur)
                ar.append(cur)
            cur = name
        elif action == "remove":
            ms.remove(name)
            versions.pop(name, None)
            if cur == name:
                cur = ms[0] if ms else ""
        elif action in ("left", "right", "before"):
            if name == cur:
                raise ValueError("the active milestone stays on top")
            if action == "before":
                value = str(value or "")
                if value and value not in ms:
                    raise ValueError("unknown milestone")
                if value != name:
                    ms.remove(name)
                    ms.insert(ms.index(value) if value else len(ms), name)
            else:
                i = ms.index(name)
                j = max(1 if cur else 0, min(len(ms) - 1, i + (1 if action == "right" else -1)))
                ms[i], ms[j] = ms[j], ms[i]
        else:
            raise ValueError(f"bad action {action!r}")
        if cur:
            ms = [cur] + [m for m in ms if m != cur]
        cfg.update(milestones=ms, archived=ar, current=cur, versions={k: v for k, v in versions.items() if v})
        write_json(path, cfg)
    # items after the config (check_fields needs the new names) and outside LOCK (move takes it)
    items = root / "items"
    if action in ("rename", "restore"):  # out of the zip; a renamed archived milestone's items go back into one
        unarchive(root, name)
    its = load(items)["items"] if action in ("rename", "remove", "activate") else []
    pick = lambda test: [i["file"] for i in its if test(i["fields"].get("milestone", ""), i["fields"].get("status"))]
    fin = ("done", "rejected")
    if action == "rename":
        move(pick(lambda m, s: m == name), items=items, action="edit", comment=f"milestone renamed from {name}",
             author=author, fields={"milestone": value})
    elif action == "remove":
        move(pick(lambda m, s: m == name), items=items, action="edit", comment=f"milestone {name} removed: unplanned",
             author=author, fields={"milestone": "", "rank": ""})
    elif action == "activate":
        why = f' on the user\'s request: "{value}"' if value else ""
        if old:
            move(pick(lambda m, s: m == old and s not in fin), items=items, action="edit", author=author,
                 comment=f"still open: carried over from {old} to {name}{why}", fields={"milestone": name, "rank": ""})
            move(pick(lambda m, s: m not in ms + ar and s in fin), items=items, action="edit", author=author,
                 comment=f"archived with milestone {old}", fields={"milestone": old})  # into the zip (move)
            archive_items(root, old, pick(lambda m, s: m == old and s in fin))
        move(pick(lambda m, s: m == name and s == "inbox"), "queued", items, comment=f"milestone {name} activated{why}",
             author=author)
    return info(root)


def order(ids, items):
    """The user's order of a milestone's items (top = first): rank 1..n, written only where it changed."""
    ranks = {i["file"]: i["fields"].get("rank", "") for i in load(items)["items"]}
    if any(i not in ranks for i in ids):
        raise ValueError("unknown id")
    moved = []
    for n, id_ in enumerate(dict.fromkeys(ids), 1):
        if ranks[id_] != str(n):
            moved += move([id_], items=items, action="rank", fields={"rank": str(n)})["moved"]
    return {"moved": moved, "errors": {}}


DEFAULT_STEPS = """\
No release steps are recorded for this project yet. Find out how it sets its version: e.g. package.json,
pyproject.toml / setup.cfg / __version__, gradle.properties / build.gradle, pom.xml, *.csproj, Cargo.toml,
a VERSION file, a CHANGELOG, git tags. Set it to {version} everywhere it belongs, build and test, commit.
Ask the user before tagging or pushing. Then record the steps you used for next time ({version} as the
placeholder), via MCP set_release_steps or `kanban.py release-steps --set -`."""


def release(items, name):
    """The release task of a milestone: queued (the user started it from the board), in that milestone."""
    b = info(items.parent)
    if name not in b["milestones"]:
        raise ValueError("unknown milestone")
    v = b["versions"].get(name)
    if not v:
        raise ValueError(f"milestone {name} has no version yet")
    steps = (b["release_steps"] or DEFAULT_STEPS).replace("{version}", v)
    body = (f"Release version {v}: the end of milestone {name}.\n\nDo this last: only when every other item of "
            f"milestone {name} is done or rejected. Until then leave it queued, or set it waiting with what is "
            f"still open.\n\n### Steps\n{steps}\n\nWhen finished: commit (hash) in the item, status review.")
    return create(b["projects"][0], "task", "high", f"Release {v} (milestone {name})", body, queue=True,
                  items=items, milestone=name)


def create(project, type_, priority, title, description="", queue=False, items=None, author="user", links="", setup="",
           milestone=""):
    """New item; returns its id. Exclusive create, next number on collision.
    project: one or several ('BS, SM' or a list); the first gives the id prefix."""
    items = items or ITEMS
    project = norm_projects(project, items)
    prefix = project.split(",")[0]
    if type_ not in TYPES or priority not in PRIORITIES:
        raise ValueError("bad type or priority")
    title = title.strip()
    if not title or "\n" in title or "\r" in title or len(title) > 200:
        raise ValueError("title must be one line, 1-200 characters")
    body, links, setup = clean_body(description), one_line(links, "links"), one_line(setup, "setup")
    milestone = check_fields({"milestone": milestone}, items)["milestone"]
    status = "queued" if queue else "review" if type_ == "manual" else "inbox"
    nums = [int(m[1]) for folder in (items, items.parent / "trash") if folder.exists()
            for p in folder.glob(f"{prefix}-*.md") if (m := re.match(rf"{prefix}-(\d+)", p.stem))]
    nums += [int(m[1]) for z in (items.parent / "archive").glob("*.zip") for n in zip_names(z)
             if (m := re.fullmatch(rf"items/{prefix}-(\d+)\.md", n))]
    now = datetime.now()
    stamp = f"{now:%Y-%m-%d %H:%M}"
    start = max(nums, default=0) + 1
    for n in range(start, start + 100):
        id_ = f"{prefix}-{n}"
        text = (f"---\nid: {id_}\ntitle: {title}\ntype: {type_}\nproject: {project}\npriority: {priority}\n"
                + (f"milestone: {milestone}\n" if milestone else "") + f"status: {status}\nwaiting_on:\nlinks:{' ' + links if links else ''}\n"
                + (f"setup:{' ' + setup if setup else ''}\n" if setup or type_ == "manual" else "") + "commit:\n"
                f"found: {now:%Y-%m-%d}\nupdated: {stamp}\n---\n" + (f"{body}\n\n" if body else "")
                + f"## Log\n- {stamp} {author}: created\n")
        try:
            with open(items / f"{id_}.md", "x", encoding="utf-8", newline="\n") as f:  # agents create concurrently
                f.write(text)
            return id_
        except FileExistsError:
            continue
    raise ValueError("no free id")


# ---------------------------------------------------------------- archive (finished milestones as zips)

def zip_path(root, name):
    # ponytail: names that differ only in punctuation share a zip; harmless, items keep their milestone field
    return Path(root) / "archive" / ((re.sub(r"[^\w.-]+", "_", name).strip("._") or "_") + ".zip")


def zip_names(path):
    try:
        with zipfile.ZipFile(path) as z:
            return z.namelist()
    except (OSError, zipfile.BadZipFile):
        return []


def entry_id(n):
    """Zip entry 'items/BS-1.md' or 'files/BS-1/x.log' -> 'BS-1'."""
    p = n.split("/")
    if p[0] == "items" and len(p) == 2 and p[1].endswith(".md"):
        return p[1][:-3]
    return p[1] if p[0] == "files" and len(p) == 3 and p[2] else None


def zip_update(path, add=None, drop=lambda n: False):
    """Rewrite a zip with `add` ({name: bytes}) and without what `drop` says; deleted when empty."""
    # ponytail: the whole archive in memory; stream it if archives reach hundreds of MB
    add, keep = add or {}, {}
    if path.exists():
        with zipfile.ZipFile(path) as z:
            keep = {n: z.read(n) for n in z.namelist() if n not in add and not drop(n)}
    if not keep and not add:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".tmp")
    with os.fdopen(fd, "wb") as f, zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
        for n, data in {**keep, **add}.items():
            z.writestr(n, data)
    replace(tmp, path)


def archive_items(root, name, ids):
    """Move items with their attachments into archive/<milestone>.zip. Returns the ids moved."""
    root = Path(root)
    with LOCK:
        ids = [i for i in dict.fromkeys(ids) if (root / "items" / f"{i}.md").is_file()]
        if not ids:
            return []
        add = {}
        for i in ids:
            add[f"items/{i}.md"] = (root / "items" / f"{i}.md").read_bytes()
            for f in sorted((root / "files" / i).glob("*")):
                if f.is_file():
                    add[f"files/{i}/{f.name}"] = f.read_bytes()
        zip_update(zip_path(root, name), add, lambda n: entry_id(n) in ids)  # archived before: replaced
        for i in ids:  # only after the zip is written
            (root / "items" / f"{i}.md").unlink()
            shutil.rmtree(root / "files" / i, ignore_errors=True)
    return ids


def unarchive(root, name, ids=None):
    """Items (with attachments) of an archived milestone back into items/ and files/; all if ids is None."""
    root = Path(root).resolve()
    path = zip_path(root, name)
    with LOCK:
        if not path.exists():
            return []
        with zipfile.ZipFile(path) as z:
            names = z.namelist()
            have = [entry_id(n) for n in names if n.startswith("items/") and entry_id(n)]
            ids = have if ids is None else [i for i in dict.fromkeys(ids) if i in have]
            for i in ids:
                if (root / "items" / f"{i}.md").exists():
                    raise ValueError(f"{i} is on the board already")
            for n in names:
                dst = (root / n).resolve()
                if entry_id(n) in ids and root in dst.parents:  # a hand-made zip can't write elsewhere
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    dst.write_bytes(z.read(n))
        if ids:
            zip_update(path, drop=lambda n: entry_id(n) in ids)
    return ids


def unarchive_to(root, name, ids, to, author="user"):
    """Archived items back into a planned milestone (to='' = unplanned), at its end."""
    root = Path(root)
    check_fields({"milestone": to}, root / "items")
    got = unarchive(root, name, ids)
    move(got, items=root / "items", action="edit", comment=f"restored from the archive of {name}", author=author,
         fields={"milestone": to, "rank": ""})
    return got


def archived(root, name):
    """The items of an archived milestone, read from its zip (like load())."""
    out, path = [], zip_path(root, name)
    if not path.exists():
        return out
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        for n in names:
            i = entry_id(n)
            if not i or not n.startswith("items/"):
                continue
            try:
                fields, body = parse_text(z.read(n).decode("utf-8-sig"))
            except Exception:
                continue
            out.append({"file": i, "fields": fields, "body": body, "mtime": datetime(*z.getinfo(n).date_time).timestamp(),
                        "open_question": open_question(body),
                        "files": sorted(m.split("/")[2] for m in names if m.startswith(f"files/{i}/") and entry_id(m))})
    return out


def find_archived(root, id_):
    """(milestone zip, item text, attachment names) of an archived item, or None."""
    for z in sorted((Path(root) / "archive").glob("*.zip")):
        names = zip_names(z)
        if f"items/{id_}.md" in names:
            with zipfile.ZipFile(z) as zf:
                return z, zf.read(f"items/{id_}.md").decode("utf-8-sig"), [
                    n.split("/")[2] for n in names if n.startswith(f"files/{id_}/") and entry_id(n)]
    return None


def archive_counts(root):
    return {m: sum(n.startswith("items/") for n in zip_names(zip_path(root, m))) for m in info(root)["archived"]}


# ---------------------------------------------------------------- attachments

def file_name(name):
    name = re.sub(r'[\x00-\x1f<>:"|?*]+', "_", str(name).replace("\\", "/").rsplit("/", 1)[-1]).strip(" .")
    if not name or len(name) > 120:
        raise ValueError("file name: 1-120 characters")
    return name


def attach(items, id_, name, data, author="user"):
    """Store a file with an item: files/<id>/<name> (a number is added if the name is taken). Returns the name."""
    if id_ not in {p.stem for p in items.glob("*.md")}:
        raise ValueError("unknown id (archived items can't get files: restore them first)")
    if len(data) > MAX_FILE:
        raise ValueError(f"file too big (max {MAX_FILE >> 20} MB)")
    d = items.parent / "files" / id_
    d.mkdir(parents=True, exist_ok=True)
    stem, ext = os.path.splitext(file_name(name))
    for n in range(1, 1000):
        dst = d / (f"{stem}{ext}" if n == 1 else f"{stem} ({n}){ext}")
        try:
            with open(dst, "xb") as f:  # never overwrites
                f.write(data)
            break
        except FileExistsError:
            continue
    else:
        raise ValueError("no free file name")
    move([id_], items=items, action="comment", comment=f"attached {dst.name}", author=author)
    return dst.name


def detach(items, id_, name, author="user"):
    """Remove an attachment: it moves to trash/files/<id>/."""
    src = items.parent / "files" / id_ / file_name(name)
    if id_ not in {p.stem for p in items.glob("*.md")} or not src.is_file():
        raise ValueError("no such attachment")
    trash = items.parent / "trash" / "files" / id_
    trash.mkdir(parents=True, exist_ok=True)
    os.replace(src, trash / f"{datetime.now():%Y%m%d-%H%M%S} {src.name}")
    move([id_], items=items, action="comment", comment=f"removed attachment {src.name}", author=author)


TYPES_BY_EXT = {".js": "text/javascript", ".mjs": "text/javascript", ".css": "text/css", ".html": "text/html",
                ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png", ".log": "text/plain"}


def ctype_of(name, data=b""):
    t = TYPES_BY_EXT.get(os.path.splitext(name)[1].lower()) or mimetypes.guess_type(name)[0] \
        or ("text/plain" if b"\0" not in data[:4096] else "application/octet-stream")
    return t + "; charset=utf-8" if t.startswith("text/") else t


# ---------------------------------------------------------------- plugins (custom tabs; README: Plugins)

class PluginAPI:
    """What a plugin's server.py gets: handle(api, method, path, query, body) -> JSON-able. Members are only
    added, never changed, while PLUGIN_API stays the same."""
    version = PLUGIN_API

    def __init__(self, root, name):
        self.root, self.name = Path(root), name
        self.dir, self.items_dir = self.root / "plugins" / name, self.root / "items"

    def board(self):
        return info(self.root)

    def items(self):
        return load(self.items_dir)["items"]

    def create(self, project, type_, priority, title, description="", **kw):
        return create(project, type_, priority, title, description, items=self.items_dir, author=self.name, **kw)

    def update(self, id_, status=None, comment="", **fields):
        return move([id_], status, self.items_dir, "move" if status else "edit", comment, self.name, fields)

    def log(self, id_, text):
        return move([id_], None, self.items_dir, "comment", text, self.name)

    def data(self):
        return read_json(self.dir / "data.json") or {}

    def save(self, obj):
        write_json(self.dir / "data.json", obj)


PLUGINS = {}  # server.py -> (mtime, module): an edited plugin reloads on its next call


def plugin_call(root, name, method, path, query, body):
    f = Path(root) / "plugins" / name / "server.py"
    if name not in info(root)["plugins"] or not f.is_file():
        raise ValueError(f"no plugin {name!r} with a server.py on this board")
    mt = f.stat().st_mtime
    if PLUGINS.get(f, (None,))[0] != mt:
        spec = importlib.util.spec_from_file_location("kanban_plugin_" + re.sub(r"\W", "_", name), f)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        PLUGINS[f] = (mt, mod)
    return PLUGINS[f][1].handle(PluginAPI(root, name), method, path, query, body)


# ---------------------------------------------------------------- self-update (this repo, git)

UPDATE = {"t": 0.0, "res": None}


def git(*args, timeout=60):
    """git in this kanban.py's folder; never prompts (no console window, no credential prompt)."""
    r = subprocess.run(["git", "-C", str(Path(__file__).resolve().parent), *args], capture_output=True, text=True,
                       timeout=timeout, stdin=subprocess.DEVNULL, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    if r.returncode:
        raise ValueError((r.stderr or r.stdout).strip() or f"git {args[0]} failed")
    return r.stdout.strip()


def update_check(force=False):
    """Commits of the upstream branch this checkout doesn't have yet (git fetch at most every 10 minutes)."""
    if force or time.time() - UPDATE["t"] > 600:
        try:
            git("fetch", "--quiet")
            log = git("log", "--format=%h %s", "HEAD..@{u}").splitlines()
            res = {"behind": len(log), "log": log[:15]}
        except (OSError, ValueError, subprocess.SubprocessError) as e:  # no git, no upstream, offline
            res = {"behind": 0, "error": str(e)[:300]}
        UPDATE.update(t=time.time(), res=res)
    return UPDATE["res"]


# ---------------------------------------------------------------- web server

BOARDS = {}  # id -> root, insertion order = tab order
FOCUS = [0, None]  # (seq, id): the page switches to the board opened last
BOARDS_LOCK = threading.Lock()


def board_root(path):
    """A project folder -> its .tracker; a board folder (items/ or tracker.json, or named .tracker) stays."""
    d = Path(path).expanduser().resolve()
    root = d if d.name == ".tracker" or (d / "items").is_dir() or (d / "tracker.json").is_file() else d / ".tracker"
    if not root.parent.is_dir():
        raise ValueError(f"no such folder: {root.parent}")
    return root


def boards_save():
    r = registry()
    r["boards"] = list(BOARDS.values())
    registry_save(r)


def boards_open(path, focus=True):
    """path: a project or board folder, or a board name known on this machine."""
    root = board_named(path) or board_root(path)
    upgrade(root)
    b = info(root) if (root / "items").is_dir() else init(root)
    register(b)
    with BOARDS_LOCK:
        BOARDS[b["id"]] = b["root"]
        if focus:
            FOCUS[:] = [FOCUS[0] + 1, b["id"]]
        boards_save()
    return b


def boards_close(id_):
    with BOARDS_LOCK:
        if BOARDS.pop(id_, None):
            boards_save()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send(self, code, body, ctype="application/json", headers=()):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        for k, v in headers:
            self.send_header(k, v)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def local(self):  # blocks DNS rebinding; JSON content type blocks cross-site form posts
        return self.headers.get("Host", "").rsplit(":", 1)[0] in ("127.0.0.1", "localhost")

    def board(self, query):
        """items/ of the board named by ?b=<id>; only boards opened in this server."""
        root = BOARDS.get((parse_qs(query).get("b") or [""])[0])
        if not root:
            raise ValueError("board not open (closed in another tab?)")
        return Path(root) / "items"

    def plugin(self, path, query, body):
        """/api/plugin/<name>/<path>: the plugin's server.py handle()."""
        parts = path.split("/", 4)
        q = {k: v[-1] for k, v in parse_qs(query).items() if k != "b"}
        try:
            res = plugin_call(self.board(query).parent, unquote(parts[3]), self.command, unquote(parts[4]) if
                              len(parts) > 4 else "", q, body)
        except Exception as e:
            return self.send(400, {"error": f"{type(e).__name__}: {e}"})
        return self.send(200, res)

    def do_GET(self):
        if not self.local():
            return self.send(403, {"error": "forbidden"})
        path, _, query = self.path.partition("?")
        try:
            if path == "/":
                return self.send(200, PAGE.encode(), "text/html; charset=utf-8")
            if path == "/api/boards":
                self.server.page_seen = time.time()
                return self.send(200, {"app": "kanban", "pid": os.getpid(), "focus": FOCUS, "plugin_api": PLUGIN_API,
                                       "version": VERSION, "boards": [{**info(r), "archive": archive_counts(r)} for r in list(BOARDS.values())]})
            if path == "/api/items":
                return self.send(200, load(self.board(query)))
            if path == "/api/archive":
                return self.send(200, {"items": archived(self.board(query).parent, parse_qs(query)["ms"][0])})
            if path.startswith("/files/") and path.count("/") == 3:  # /files/<id>/<name>[?ms=archived milestone]
                root, (_, _, id_, name) = self.board(query).parent, map(unquote, path.split("/"))
                ms, name = (parse_qs(query).get("ms") or [""])[0], file_name(name)
                if ms:
                    with zipfile.ZipFile(zip_path(root, ms)) as z:
                        data = z.read(f"files/{id_}/{name}")
                else:
                    f = (root / "files" / id_ / name).resolve()
                    if (root / "files").resolve() not in f.parents or not f.is_file():
                        raise ValueError("no such file")
                    data = f.read_bytes()
                return self.send(200, data, ctype_of(name, data), [  # someone else's HTML/SVG: no script on this origin
                    ("Content-Security-Policy", "sandbox"), ("X-Content-Type-Options", "nosniff"),
                    ("Content-Disposition", "inline; filename*=UTF-8''" + quote(name))])
            if path.startswith("/plugins/") and path.count("/") >= 3:  # /plugins/<name>/<file>: a plugin's tab.js etc.
                root, (_, _, name, rel) = self.board(query).parent, path.split("/", 3)
                base = (root / "plugins" / unquote(name)).resolve()
                f = (base / unquote(rel)).resolve()
                if unquote(name) not in info(root)["plugins"] or base not in f.parents or not f.is_file():
                    return self.send(404, {"error": "not found"})
                return self.send(200, f.read_bytes(), ctype_of(f.name))
            if path.startswith("/api/plugin/"):
                return self.plugin(path, query, None)
            if path == "/api/update":
                return self.send(200, update_check("force" in query))
        except Exception as e:
            return self.send(400, {"error": str(e) or "bad request"})
        self.send(404, {"error": "not found"})

    def do_POST(self):
        path, _, query = self.path.partition("?")
        ctype = self.headers.get("Content-Type", "")
        if path == "/api/attach" and self.local() and ctype.startswith("application/octet-stream") \
                and self.headers.get("X-Kanban") == "1":  # custom header: other sites can't send it without CORS
            try:
                n, qd = int(self.headers.get("Content-Length", 0)), parse_qs(query)
                if n > MAX_FILE:
                    raise ValueError(f"file too big (max {MAX_FILE >> 20} MB)")
                return self.send(200, {"name": attach(self.board(query), qd["id"][0], qd["name"][0], self.rfile.read(n))})
            except (KeyError, ValueError) as e:
                return self.send(400, {"error": str(e) or "expected ?id=&name= and the file as the body"})
        if not self.local() or not ctype.startswith("application/json"):
            return self.send(403, {"error": "forbidden"})
        if path.startswith("/api/plugin/"):
            try:
                body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 1 << 24)) or b"null")
            except ValueError:
                return self.send(400, {"error": "bad JSON"})
            return self.plugin(path, query, body)
        if path not in ("/api/move", "/api/delete", "/api/create", "/api/edit", "/api/open", "/api/close",
                        "/api/stop", "/api/restart", "/api/milestones", "/api/order", "/api/detach", "/api/unarchive", "/api/update"):
            return self.send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length", 0))
            req = json.loads(self.rfile.read(min(n, 1 << 20)))
            if path == "/api/update":  # pull the update, then restart like /api/restart
                out = git("pull", "--ff-only", timeout=120)
                UPDATE["t"] = 0.0
            if path in ("/api/stop", "/api/restart", "/api/update"):
                self.server.restart = path != "/api/stop"
                self.send(200, {"ok": True, **({"output": out} if path == "/api/update" else {})})
                return threading.Thread(target=self.server.shutdown).start()  # not from this thread: it would wait on itself
            if path == "/api/open":
                d = req.get("dir")
                if not isinstance(d, str):
                    raise ValueError("expected {dir: a project folder}")
                window = time.time() - self.server.page_seen < 10  # a tab is open and polling
                return self.send(200, {"board": boards_open(d.strip().strip('"')) if d.strip() else None,
                                       "window": window})
            if path == "/api/close":
                boards_close(str(req.get("b")))
                return self.send(200, {"ok": True})
            items = self.board(query)
            if path == "/api/milestones":
                return self.send(200, milestones(items.parent, req.get("action"), req.get("name"), req.get("value", "")))
            if path == "/api/detach":
                detach(items, str(req.get("id")), str(req.get("name")))
                return self.send(200, {"ok": True})
            if path == "/api/unarchive":
                ids, to = req.get("ids"), req.get("to", "")
                if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or not isinstance(to, str):
                    raise ValueError("expected {ms, ids:[str], to: milestone or ''}")
                return self.send(200, {"moved": unarchive_to(items.parent, str(req.get("ms")), ids, to)})
            if path == "/api/order":
                if not isinstance(req.get("ids"), list) or not all(isinstance(i, str) for i in req["ids"]):
                    raise ValueError("expected {ids:[str]} in the new order")
                return self.send(200, order(req["ids"], items))
            if path == "/api/edit":
                v = req.get("values")
                if not isinstance(req.get("id"), str) or not isinstance(v, dict) or not all(
                        isinstance(x, str) or k == "project" and isinstance(x, list) and all(isinstance(p, str) for p in x)
                        for k, x in v.items()):
                    raise ValueError("expected {id:str, values:{field:str, project:[str]}}")
                return self.send(200, edit(req["id"], v, items, str(req.get("note") or "")))
            if path == "/api/create":
                title, desc, setup, proj = req.get("title"), req.get("description", ""), req.get("setup", ""), req.get("project")
                ms = req.get("milestone", "")
                if not all(isinstance(v, str) for v in (title, desc, setup, ms)) or not (
                        isinstance(proj, str) or isinstance(proj, list) and all(isinstance(p, str) for p in proj)):
                    raise ValueError("title, description and setup must be text, project text or a list")
                return self.send(200, {"id": create(proj, req.get("type", "bug"), req.get("priority", "medium"),
                                                    title, desc, req.get("queue") is True, items, setup=setup, milestone=ms)})
            ids, comment = req["ids"], req.get("comment", "")
            if not isinstance(ids, list) or not all(isinstance(i, str) for i in ids) or not isinstance(comment, str):
                raise ValueError("expected {ids:[str], status, action, comment:str}")
            action = "remove" if path == "/api/delete" else req.get("action", "move")
            if action == "remove" and path != "/api/delete":
                raise ValueError("use /api/delete")
            res = move(ids, req.get("status"), items, action=action, comment=comment)
        except Exception as e:
            return self.send(400, {"error": str(e) or "bad request"})
        self.send(200, res)


class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"  # on Windows reuse would let us bind a port already in use
    daemon_threads = True
    page_seen, restart = 0.0, False

    def handle_error(self, request, client_address):
        if not isinstance(sys.exc_info()[1], ConnectionError):  # browser left mid-reply (reload, tab switch): harmless
            super().handle_error(request, client_address)


def hand_over(url, folder):
    """Give folder to a server already running on url. Returns its answer, or None if nothing listens there."""
    req = Request(url + "api/open", json.dumps({"dir": str(folder or "")}).encode(), {"Content-Type": "application/json"})
    try:
        with urlopen(req, timeout=5) as r:
            return json.load(r)
    except HTTPError as e:  # it answered: our server refusing the folder, or some other program
        try:
            return json.loads(e.read())
        except ValueError:
            return {"error": f"port is used by another program (HTTP {e.code}): start with --port N"}
    except OSError:
        return None


def serve(folder=None, port=PORT, browser=True):
    """Open folder as a tab of the running server, or start the server (with last time's tabs)."""
    url = f"http://127.0.0.1:{port}/"
    res = hand_over(url, folder)
    if res is not None:  # already running: never a second server, just show the tab if none is open
        if "error" in res:
            sys.exit(f"error: {res['error']}")
        print(f"Kanban already running on {url}" + (f", opened {res['board']['name']}" if res.get("board") else ""))
        if browser and not res.get("window"):
            webbrowser.open(url)
        return
    try:
        srv = Server(("127.0.0.1", port), Handler)
    except OSError:
        sys.exit(f"port {port} is used by another program: start with --port N")
    for root in registry()["boards"]:  # last time's tabs, if they still exist
        if (Path(root) / "items").is_dir():
            try:
                boards_open(root, focus=False)
            except ValueError as e:  # e.g. saved by a newer kanban.py
                print(f"error: {e}", flush=True)
    if folder:
        try:
            boards_open(folder)
        except ValueError as e:  # bad folder: still start with the other tabs
            print(f"error: {e}", flush=True)
    print(f"Kanban on {url} with {len(BOARDS)} board(s)  (Ctrl+C to stop)", flush=True)
    if browser:
        webbrowser.open(url)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    srv.server_close()  # free the port before the new process binds it
    if srv.restart:  # same interpreter and script: picks up code changes; the open tab reloads itself
        spawn_server(port)


def spawn_server(port, folder=None):
    """Start the server as its own background process: outlives the caller (an MCP server, a CLI call)."""
    argv = [sys.executable, str(Path(__file__).resolve()), "--port", str(port), "--no-browser",
            *(["--dir", str(folder)] if folder else [])]
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    kw = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if os.name != "nt":
        return subprocess.Popen(argv, start_new_session=True, **kw)
    try:  # leave the caller's job object, or closing Claude Code would take the server with it
        return subprocess.Popen(argv, creationflags=flags | 0x01000000, **kw)  # CREATE_BREAKAWAY_FROM_JOB
    except OSError:  # the job forbids breakaway
        return subprocess.Popen(argv, creationflags=flags, **kw)


def open_board(root, port=PORT, browser=True):
    """For agents: show this board in the running server, starting the server if needed. Returns a status line."""
    url = f"http://127.0.0.1:{port}/"
    res, started = hand_over(url, root), False
    if res is None:
        spawn_server(port)
        started = True
        for _ in range(100):  # up to 10 s
            time.sleep(0.1)
            res = hand_over(url, root)
            if res is not None:
                break
        else:
            raise ValueError(f"the server did not start on {url}; the user can run Kanban.bat")
    if "error" in res:
        raise ValueError(res["error"])
    shown = browser and not res.get("window")
    if shown:
        webbrowser.open(url)
    return (f"{'started the server, ' if started else ''}board {res['board']['name']} is a tab on {url}"
            + ("; opened the browser" if shown else "; a browser tab was already open" if res.get("window") else ""))


# ---------------------------------------------------------------- agent CLI

CLI = ("list", "show", "add", "set", "log", "milestones", "milestone", "order", "release-steps", "open", "activate",
       "attach", "join")
MS_ACTIONS = ("add", "rename", "version", "before", "remove", "restore", "release")
SETUP_HELP = "manual items: the environment to check it in, e.g. 'windows chrome', 'staging' (the board groups by it)"


def author_ok(name):
    if not re.fullmatch(r"[A-Za-z0-9_.-]{1,30}", name or "") or name.lower() == "user":
        raise ValueError("--as: 1-30 letters, digits, _ . - and not 'user' (that's the human on the board)")
    return name


def cli(argv, items=None):
    """Agent commands. Prints one short result; exit code 1 on error."""
    items = items or ITEMS
    if not items.is_dir():
        print(f"error: no board at {items.parent} (start the board or run: kanban.py --dir {items.parent} init)",
              file=sys.stderr)
        return 1
    cfg = info(items.parent)
    NAME, PROJECTS = cfg["name"], cfg["projects"]
    ap = argparse.ArgumentParser(prog="kanban.py", description=f"Board items of {NAME}, rules in README.md")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("list", help="one line per item: id status priority title (Q = open user question)")
    p.add_argument("--project", choices=PROJECTS + ["all"])
    p.add_argument("--milestone", help="a milestone name, 'current', 'none' (unplanned) or 'all'; "
                   "default: the active milestone + unplanned")
    p.add_argument("--status", nargs="+", choices=STATUSES, help="default: all but done and rejected")
    p.add_argument("--questions", action="store_true", help="only items with an open user QUESTION (any status)")
    p = sub.add_parser("show", help="print an item file and its attachments (also archived items)")
    p.add_argument("id")
    p = sub.add_parser("add", help="new item (inbox; type manual: review), prints its id")
    p.add_argument("type", choices=TYPES)
    p.add_argument("priority", choices=PRIORITIES)
    p.add_argument("title")
    p.add_argument("--project", help=f"one or several, comma separated: {', '.join(PROJECTS)} (default: --as if "
                   f"it is one of them, else {PROJECTS[0]})")
    p.add_argument("--body", default="", help="description; '-' reads it from stdin (heredoc)")
    p.add_argument("--links", default="", help="other IDs, comma separated")
    p.add_argument("--setup", default="", help=SETUP_HELP)
    p.add_argument("--milestone", default="", help="only when the user asks; see the milestones command")
    p = sub.add_parser("set", help="change status/fields, appends a log line")
    p.add_argument("id")
    p.add_argument("--status", choices=STATUSES)
    p.add_argument("--user-request", help="required with --status queued or rejected: the user's words asking for it")
    p.add_argument("--title")
    p.add_argument("--type", choices=TYPES)
    p.add_argument("--priority", choices=PRIORITIES)
    p.add_argument("--setup", help=SETUP_HELP)
    p.add_argument("--waiting-on", help="required with --status waiting")
    p.add_argument("--milestone", help="only when the user asks; '' removes it")
    p.add_argument("--commit")
    p.add_argument("--links")
    p.add_argument("--body", help="replace the description; '-' reads it from stdin")
    p.add_argument("-m", "--message", default="", help="log text")
    sub.add_parser("milestones", help="the milestones in planning order, version, open/total items, * = current")
    p = sub.add_parser("release-steps", help="how this project changes its version ({version} = placeholder)")
    p.add_argument("--set", help="record new steps; '-' reads them from stdin")
    p = sub.add_parser("open", help="show this board in the browser; starts the board server if it isn't running")
    p.add_argument("--no-browser", action="store_true", help="only make sure the server runs with this tab")
    p = sub.add_parser("activate", help="only on the user's request: make NAME the active milestone (archives "
                       "the old one; its open items move to NAME)")
    p.add_argument("name")
    p.add_argument("--user-request", required=True, help="the user's words asking for it")
    p = sub.add_parser("milestone", help="only on the user's request: add NAME [VERSION] | rename NAME NEW | version "
                       "NAME VERSION ('' = none) | before NAME OTHER ('' = to the end) | remove NAME (items become "
                       "unplanned) | restore NAME (archived back into the plan) | release NAME (queue its release task)")
    p.add_argument("action", choices=MS_ACTIONS)
    p.add_argument("name")
    p.add_argument("value", nargs="?", default="")
    p.add_argument("--user-request", required=True, help="the user's words asking for it")
    p = sub.add_parser("order", help="only on the user's request: the order of a milestone's items, top = first")
    p.add_argument("ids", nargs="+")
    p = sub.add_parser("log", help="append a log line, e.g. 'ANSWER: ...'")
    p.add_argument("id")
    p.add_argument("text")
    p = sub.add_parser("attach", help="attach files (logs, screenshots, ...) to an item: copied into the board")
    p.add_argument("id")
    p.add_argument("files", nargs="+")
    p = sub.add_parser("join", help="add a project (id prefix + color) to this board and point that project's Claude "
                       "at it: writes .mcp.json (server kanban, --as PREFIX) and a CLAUDE.md line in --project-dir")
    p.add_argument("prefix")
    p.add_argument("--color", help="#rrggbb (default: automatic; '' resets)")
    p.add_argument("--project-dir", default=os.environ.get("CLAUDE_PROJECT_DIR") or ".", help="default: this project")
    p.add_argument("--no-wire", action="store_true", help="only add the prefix / set the color")
    for name in ("add", "set", "log", "activate", "milestone", "attach"):
        sub.choices[name].add_argument("--as", dest="author", default="agent", help="your name in the log (default agent)")
    a = ap.parse_args(argv)
    try:
        for v in argv:  # Git Bash turns an argument starting with '/' into its install path
            if re.match(r"[A-Za-z]:/(Program Files/Git|msys64)/", v):
                raise ValueError(f"{v!r}: Git Bash rewrote a leading '/' into a path. Start the text with something "
                                 "else (e.g. `/command` in backticks) or run with MSYS_NO_PATHCONV=1")
        cur, known = cfg["current"], cfg["milestones"] + cfg["archived"]
        ms_of = lambda i: i["fields"].get("milestone", "") if i["fields"].get("milestone", "") in known else ""
        if a.cmd == "list":
            rows = [i for i in load(items)["items"] if (a.project in (None, "all") or a.project in projects_of(i["fields"]))
                    and (a.status is None and a.questions or i["fields"].get("status") in
                         (a.status or [s for s in STATUSES if s not in ("done", "rejected")]))
                    and (not a.questions or i["open_question"])
                    and (a.milestone == "all" or ms_of(i) in (("", cur) if a.milestone is None else
                                                              ({"current": cur, "none": ""}.get(a.milestone, a.milestone),)))]
            rank = lambda i: (ms_of(i) != cur or not cur, int(i["fields"]["rank"]) if i["fields"].get("rank", "").isdigit()
                              else 1e9, PRIORITIES.index(i["fields"].get("priority")) if i["fields"].get("priority")
                              in PRIORITIES else 9, [int(t) if t.isdigit() else t for t in re.split(r"(\d+)", i["file"])])
            for i in sorted(rows, key=rank):
                f = i["fields"]
                wait = f" (on {f['waiting_on']})" if f.get("status") == "waiting" and f.get("waiting_on") else ""
                print(f"{i['file']:9} {f.get('status', '?'):8} {f.get('priority', '?'):8} {f.get('title', '')}{wait}"
                      + (f"  @{f['milestone']}" if f.get("milestone") else "") + ("  Q" if i["open_question"] else ""))
            return 0
        if a.cmd == "milestones":
            its = load(items)["items"]
            for m in known:
                mine = [i for i in its if i["fields"].get("milestone") == m and i["fields"].get("status") != "rejected"]
                n_open = sum(i["fields"].get("status") != "done" for i in mine)
                v = cfg["versions"].get(m)
                print(f"{'*' if m == cfg['current'] else ' '} {m}" + (f"  version {v}" if v else "")
                      + f"  ({n_open} open / {len(mine)})" + ("  archived" if m in cfg["archived"] else ""))
            return 0
        if a.cmd == "open":
            print(open_board(items.parent, browser=not a.no_browser))
            return 0
        if a.cmd == "release-steps":
            if a.set is None:
                print(cfg["release_steps"] or "(none recorded yet)")
            else:
                milestones(items.parent, "steps", value=sys.stdin.read() if a.set == "-" else a.set)
                print("ok")
            return 0
        if a.cmd == "show":
            if a.id in {p.stem for p in items.glob("*.md")}:
                text, files = (items / f"{a.id}.md").read_bytes().decode("utf-8-sig"), [
                    str(f) for f in sorted((items.parent / "files" / a.id).glob("*")) if f.is_file()]
            elif hit := find_archived(items.parent, a.id):
                text, files = hit[1] + f"\n(archived in {hit[0]}: read-only; the user can restore it)\n", [
                    f"{hit[0]}!files/{a.id}/{n}" for n in hit[2]]
            else:
                raise ValueError("unknown id")
            print(text.replace("\r", ""), end="")
            if files:
                print("\n## Attachments\n" + "\n".join(files))
            return 0
        if a.cmd == "join":
            b = set_project(items.parent, a.prefix, a.color)
            print(f"{a.prefix} is a project of board {b['name']}" + ("" if a.no_wire else
                  f"; wrote {wire_project(a.project_dir, items.parent, a.prefix)} and CLAUDE.md there "
                  "(restart Claude Code in that project to load the MCP server)"))
            return 0
        if a.cmd == "order":
            print(f"{len(order(a.ids, items)['moved'])} item(s) reordered")
            return 0
        author_ok(a.author)
        if a.cmd == "attach":
            for f in map(Path, a.files):
                if not f.is_file():
                    raise ValueError(f"no such file: {f}")
                if f.stat().st_size > MAX_FILE:
                    raise ValueError(f"{f}: too big (max {MAX_FILE >> 20} MB)")
                print(attach(items, a.id, f.name, f.read_bytes(), a.author))
            return 0
        if a.cmd == "activate":
            if not a.user_request.strip():
                raise ValueError("--user-request: the user's words asking for it")
            milestones(items.parent, "activate", a.name, a.user_request.strip(), a.author)
            print(f"{a.name} is the active milestone")
            return 0
        if a.cmd == "milestone":
            if not a.user_request.strip():
                raise ValueError("--user-request: the user's words asking for it")
            r = milestones(items.parent, "add" if a.action == "add" else a.action, a.name,
                           "" if a.action == "add" else a.value, a.author)
            if a.action == "add" and a.value.strip():
                milestones(items.parent, "version", a.name, a.value, a.author)
            print(f"queued {r['id']}" if a.action == "release" else "ok")
            return 0
        if a.cmd == "add":
            if a.type == "manual" and not a.setup.strip():
                raise ValueError("type manual needs --setup")
            body = sys.stdin.read() if a.body == "-" else a.body
            a.project = a.project or (a.author if a.author in PROJECTS else PROJECTS[0])
            print(create(a.project, a.type, a.priority, a.title, body, items=items, author=a.author, links=a.links,
                         setup=a.setup, milestone=a.milestone))
            return 0
        if a.cmd == "set":
            fields = {k: v for k, v in [("title", a.title), ("priority", a.priority), ("commit", a.commit),
                                        ("links", a.links), ("type", a.type), ("setup", a.setup),
                                        ("milestone", a.milestone)] if v is not None}
            if (a.status in USER_STATUSES) != bool((a.user_request or "").strip()):
                raise ValueError("--status queued/rejected needs --user-request \"<the user's words>\" (and only they take that flag)")
            if a.status in USER_STATUSES:
                a.message = f"on the user's request: \"{a.user_request.strip()}\"" + (f" {a.message}" if a.message else "")
            if a.status == "waiting" and not a.waiting_on:
                raise ValueError("--status waiting needs --waiting-on")
            if a.status:
                fields["waiting_on"] = a.waiting_on if a.status == "waiting" else ""
            elif a.waiting_on is not None:
                fields["waiting_on"] = a.waiting_on
            body = sys.stdin.read() if a.body == "-" else a.body
            if not a.status and not fields and body is None:
                raise ValueError("nothing to set")
            msg = a.message or ("changed description" if body is not None and not a.status else "")
            res = move([a.id], a.status, items, "move" if a.status else "edit", msg, a.author, fields, body)
        else:
            res = move([a.id], None, items, "comment", a.text, a.author)
        if res["errors"]:
            raise ValueError(res["errors"][a.id])
        print(f"{a.id} ok")
        return 0
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1


# ---------------------------------------------------------------- MCP server (stdio, newline-delimited JSON-RPC)

def current_ms():
    b = info(ITEMS.parent)
    v = b["versions"].get(b["current"])
    return (f"Current milestone: {b['current']}" + (f" (ends with version {v})" if v else "") + "."
            if b["current"] else "")


def mcp_tools():
    PROJECTS = info(ITEMS.parent)["projects"]
    s = lambda **kw: {"type": "string", **kw}
    au = {"author": s(description="your name in the log (default: the server's --as)")}
    return [
        {"name": "list_items", "description": "List board items, one line each: id status priority title "
            "(Q = open user question), in work order. Default: all but done and rejected, of the active milestone "
            "and unplanned.",
         "inputSchema": {"type": "object", "properties": {
             "project": s(enum=PROJECTS + ["all"], description="default: your project (--as) on a shared board"),
             "status": {"type": "array", "items": s(enum=STATUSES)},
             "milestone": s(description="a milestone name, 'current', 'none' (unplanned) or 'all'"),
             "questions": {"type": "boolean", "description": "only items with an open user QUESTION"}}}},
        {"name": "get_item", "description": "Full item file: frontmatter, description and log.",
         "inputSchema": {"type": "object", "properties": {"id": s()}, "required": ["id"]}},
        {"name": "add_item", "description": "Create an item (status inbox; type manual starts in review). Returns its id.",
         "inputSchema": {"type": "object", "properties": {
             "type": s(enum=TYPES), "priority": s(enum=PRIORITIES), "title": s(description="one line, plain language"),
             "body": s(description="what, where (file:line), how to reproduce, what was ruled out"),
             "project": s(description=f"one or several, comma separated: {', '.join(PROJECTS)} (default {PROJECTS[0]})"),
             "links": s(description="other ids, comma separated"), "setup": s(description=SETUP_HELP),
             "milestone": s(description="only when the user asks"), **au},
             "required": ["type", "priority", "title"]}},
        {"name": "update_item", "description": "Change status and/or fields of an item; appends a log line.",
         "inputSchema": {"type": "object", "properties": {
             "id": s(), "status": s(enum=STATUSES),
             "user_request": s(description="required for status queued/rejected: the user's words asking for it"),
             "waiting_on": s(description="required with status waiting"), "commit": s(), "links": s(),
             "title": s(), "type": s(enum=TYPES), "priority": s(enum=PRIORITIES), "setup": s(),
             "milestone": s(description="only when the user asks; '' removes it"),
             "body": s(description="replaces the description"), "message": s(description="log text"), **au},
             "required": ["id"]}},
        {"name": "list_milestones", "description": "Milestones in planning order with their version and open/total "
            "items; * marks the current one (the one agents work on).", "inputSchema": {"type": "object", "properties": {}}},
        {"name": "release_steps", "description": "How this project changes its version ({version} = placeholder). "
            "Without text: returns them. With text: records them (after a release task that had none).",
         "inputSchema": {"type": "object", "properties": {"text": s()}}},
        {"name": "activate_milestone", "description": "Only when the user asks: make a planned milestone the active "
            "one. Archives the active milestone (its finished items and finished unplanned ones), moves its open items "
            "to the new one and queues the new one's inbox items.",
         "inputSchema": {"type": "object", "properties": {"name": s(), "user_request": s(
             description="the user's words asking for it"), **au}, "required": ["name", "user_request"]}},
        {"name": "edit_milestone", "description": "Only when the user asks: plan milestones. add (value = its "
            "target version, optional) | rename (value = new name, its items move along) | version (value = the version, "
            "'' = none) | before (value = the milestone to move it in front of, '' = to the end; the active one stays on "
            "top) | remove (its items become unplanned) | restore (an archived one back into the plan) | release (queue "
            "its release task). Activating is activate_milestone.",
         "inputSchema": {"type": "object", "properties": {"action": s(enum=list(MS_ACTIONS)), "name": s(), "value": s(),
             "user_request": s(description="the user's words asking for it"), **au},
             "required": ["action", "name", "user_request"]}},
        {"name": "order_items", "description": "Only when the user asks: set the order of a milestone's items "
            "(top = done first). Give the ids in the new order; ids left out keep their rank.",
         "inputSchema": {"type": "object", "properties": {"ids": {"type": "array", "items": s()}}, "required": ["ids"]}},
        {"name": "open_board", "description": "Show this board to the user: starts the board server if it isn't "
            "running, adds this project's tab, opens the browser if no board tab is open.",
         "inputSchema": {"type": "object", "properties": {"browser": {"type": "boolean", "description": "default true"}}}},
        {"name": "attach_file", "description": "Attach a file (log, screenshot, ...) to an item: copied into the "
            "board. get_item lists an item's files with their paths.",
         "inputSchema": {"type": "object", "properties": {"id": s(), "path": s(description="the file's path"), **au},
                         "required": ["id", "path"]}},
        {"name": "add_log", "description": "Append a log line to an item, e.g. 'ANSWER: ...' to a user question.",
         "inputSchema": {"type": "object", "properties": {"id": s(), "text": s(), **au}, "required": ["id", "text"]}},
    ]


def tool_argv(name, a, author):
    """MCP call -> CLI argv: one code path, one set of checks. Options as --k=v, positionals after '--'."""
    a = {k: v for k, v in a.items() if v is not None}
    if a.get("body") == "-":
        a["body"] = " -"  # '-' would read stdin, which is the MCP stream
    opts = lambda *ks: [f"--{k.replace('_', '-')}={a[k]}" for k in ks if k in a]
    au = [f"--as={a.get('author') or author}"]
    if name == "list_items":
        if "project" not in a and author in info(ITEMS.parent)["projects"]:
            a["project"] = author  # a shared board: the agent's own project
        return ["list", *opts("project", "milestone"), *(["--status", *a["status"]] if a.get("status") else []),
                *(["--questions"] if a.get("questions") else [])]
    if name == "get_item":
        return ["show", "--", a["id"]]
    if name == "list_milestones":
        return ["milestones"]
    if name == "activate_milestone":
        return ["activate", *opts("user_request"), *au, "--", a["name"]]
    if name == "edit_milestone":
        return ["milestone", *opts("user_request"), *au, "--", a["action"], a["name"], a.get("value", "")]
    if name == "order_items":
        return ["order", "--", *a["ids"]]
    if name == "open_board":
        return ["open", *([] if a.get("browser", True) else ["--no-browser"])]
    if name == "release_steps":
        return ["release-steps", *([f"--set={a['text'] if a['text'] != '-' else ' -'}"] if "text" in a else [])]
    if name == "add_item":
        return ["add", *opts("project", "body", "links", "setup", "milestone"), *au, "--", a["type"], a["priority"], a["title"]]
    if name == "update_item":
        return ["set", *opts("status", "user_request", "waiting_on", "commit", "links", "title", "type", "priority",
                             "setup", "milestone", "body", "message"), *au, "--", a["id"]]
    if name == "add_log":
        return ["log", *au, "--", a["id"], a["text"]]
    if name == "attach_file":
        return ["attach", *au, "--", a["id"], a["path"]]
    raise ValueError(f"unknown tool {name!r}")


def mcp(inp, out, author="claude"):
    def send(msg):
        out.write((json.dumps(msg, ensure_ascii=False) + "\n").encode())
        out.flush()
    for line in inp:
        try:
            msg = json.loads(line)
        except ValueError:
            continue
        if not isinstance(msg, dict) or "id" not in msg:  # notification
            continue
        method, params = msg.get("method"), msg.get("params") or {}
        res = None
        if method == "initialize":
            b = info(ITEMS.parent)
            me = (f" You are project {author} on this board (shared by {', '.join(b['projects'])}): list_items shows "
                  f"your project's items, add_item uses your prefix." if author in b["projects"] and len(b["projects"]) > 1 else "")
            res = {"protocolVersion": params.get("protocolVersion", "2025-06-18"), "capabilities": {"tools": {}},
                   "serverInfo": {"name": "kanban", "version": "1.0"},
                   "instructions": f"Kanban board of {info(ITEMS.parent)['name']} ({ITEMS.parent}). {current_ms()}{me} The user watches it; keep it current.\n{RULES}"}
        elif method == "ping":
            res = {}
        elif method == "tools/list":
            res = {"tools": mcp_tools()}
        elif method == "tools/call":
            buf = io.StringIO()
            try:
                argv = tool_argv(params.get("name"), params.get("arguments") or {}, author)
                with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
                    try:
                        rc = cli(argv)
                    except SystemExit as e:  # argparse rejected the arguments
                        rc = e.code
            except (KeyError, ValueError) as e:
                rc, buf = 1, io.StringIO(f"error: {e}")
            text = buf.getvalue().strip() or "(no items)"
            res = {"content": [{"type": "text", "text": text}], "isError": rc != 0}
        if res is None:
            send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"unknown method {method}"}})
        else:
            send({"jsonrpc": "2.0", "id": msg["id"], "result": res})


# ---------------------------------------------------------------- self-check

def selftest():
    sample = ("---\nid: BS-1\ntitle: Fix # sign in title\ntype: bug            # bug | issue\nproject: BS\n"
              "priority: high\nstatus: inbox        # see Status\nwaiting_on:\nupdated: 2026-11-11 16:05\n---\n"
              "Body with **bold**.\n\n## Log\n- 2026-11-11 16:05 BS: found\n\n## Notes\nx\n")
    nolog = sample.split("\n## Log")[0].replace("BS-1", "BS-3")
    assert (default_prefix("ClaudeKanbanBoard"), default_prefix("my-app"), default_prefix("shop")) == ("CKB", "MA", "SHO")
    with tempfile.TemporaryDirectory() as root:
        d = Path(root) / "items"  # trash/ goes next to items/
        d.mkdir()
        (Path(root) / "tracker.json").write_text('{"prefixes": ["BS", "SM", "MU"]}')
        files = {"BS-1": sample, "BS-2": sample.replace("BS-1", "BS-2").replace("\n", "\r\n"), "BS-3": nolog}
        for k, v in files.items():
            (d / f"{k}.md").write_bytes(v.encode())
        (d / "broken.md").write_bytes(b"no frontmatter here\n")
        data = load(d)
        assert [i["file"] for i in data["items"]] == ["BS-1", "BS-2", "BS-3"], data
        assert len(data["warnings"]) == 1 and "broken.md" in data["warnings"][0]
        f = data["items"][0]["fields"]
        assert (f["status"], f["type"], f["title"], f["waiting_on"]) == ("inbox", "bug", "Fix # sign in title", "")
        res = move(["BS-1", "BS-2", "BS-3", "../README", "nope"], "queued", d)
        assert res["moved"] == ["BS-1", "BS-2", "BS-3"] and set(res["errors"]) == {"../README", "nope"}, res
        try:
            move(["BS-1"], "bogus", d)
            raise AssertionError("bad status accepted")
        except ValueError:
            pass
        for k, before in files.items():
            after = (d / f"{k}.md").read_bytes().decode()
            now = re.search(r"updated: (.*?)\r?$", after, re.M)[1]
            nl = "\r\n" if k == "BS-2" else "\n"
            log = f"- {now} user: moved to queued{nl}"
            exp = before.replace("status: inbox", "status: queued").replace("updated: 2026-11-11 16:05", f"updated: {now}")
            exp = exp.replace(f"BS: found{nl}", f"BS: found{nl}{log}") if k != "BS-3" else exp + f"{nl}## Log{nl}{log}"
            assert after == exp, (k, after)
        assert not list(d.glob("*.tmp")) and not list(d.glob(".*"))
        res = move(["BS-2"], items=d, action="comment", comment="line one\r\nline two\n")
        after = (d / "BS-2.md").read_text(encoding="utf-8", newline="")
        assert res["moved"] == ["BS-2"] and "user: line one\r\n  line two\r\n" in after and "status: queued" in after
        for action, comment in [("broken", " \n"), ("comment", ""), ("ask", ""), ("comment", "a\n---"), ("comment", "## Log")]:
            try:
                move(["BS-1"], items=d, action=action, comment=comment)
                raise AssertionError(f"{action} {comment!r} accepted")
            except ValueError:
                pass
        move(["BS-1"], items=d, action="broken", comment="crashes again")
        assert "status: queued" in (d / "BS-1.md").read_text() and "user: STILL BROKEN: crashes again" in (d / "BS-1.md").read_text()
        move(["BS-1"], items=d, action="ask", comment="which branch?")
        assert {i["file"]: i["open_question"] for i in load(d)["items"]} == {"BS-1": True, "BS-2": False, "BS-3": False}
        with open(d / "BS-1.md", "a") as f:
            f.write("- 2026-11-11 17:00 BS: ANSWER: main\n")
        assert not open_question((d / "BS-1.md").read_text())
        assert move(["BS-3"], items=d, action="remove")["moved"] == ["BS-3"]
        assert not (d / "BS-3.md").exists() and "user: removed" in (Path(root) / "trash" / "BS-3.md").read_text()
        (d / "BS-12.md").write_text(sample.replace("BS-1", "BS-12"))
        (Path(root) / "trash" / "SM-7.md").write_text(sample.replace("BS-1", "SM-7"))
        assert create("BS", "bug", "high", " Crash on login ", "Steps:\r\n1. log in", True, d) == "BS-13"
        assert create("SM", "feature", "medium", "From trash count", items=d) == "SM-8"
        for args in [("XX", "bug", "low", "t"), ("BS", "bug", "low", ""), ("BS", "bug", "low", "a\nb"),
                     ("BS", "bug", "low", "x" * 201), ("BS", "bug", "low", "t", "a\n## Log"), ([], "bug", "low", "t")]:
            try:
                create(*args, items=d)
                raise AssertionError(f"create {args} accepted")
            except ValueError:
                pass
        f, body = parse(d / "BS-13.md")
        assert (f["id"], f["title"], f["status"]) == ("BS-13", "Crash on login", "queued")
        assert body.startswith("Steps:\n1. log in\n\n## Log\n- ") and body.endswith(" user: created\n")
        assert create(["SM", "BS", "SM"], "issue", "low", "Both", items=d) == "SM-9" and parse(d / "SM-9.md")[0]["project"] == "SM, BS"
        res = edit("BS-2", {"title": "New # title", "project": ["BS", "SM"], "priority": "low", "status": "review",
                            "description": "New text\n\n## Manual test\nsteps"}, d)
        f, body = parse(d / "BS-2.md")
        assert (f["title"], f["project"], f["status"]) == ("New # title", "BS, SM", "review") and "## Notes\r\nx" in body
        assert "user: moved to review: changed title, project, priority, description" in body
        assert edit("BS-2", {"description": "New text\n\n## Manual test\nsteps\n"}, d)["moved"] == []
        edit("BS-2", {"description": "- [x] Run it"}, d, 'checked "Run it"\n')
        assert 'user: updated: checked "Run it"\r\n' in parse(d / "BS-2.md")[1]
    cli_selftest()
    board_selftest()
    md_selftest()
    print("selftest ok")


def md_selftest():
    """The page's markdown renderer (links, refused schemes, checkbox numbering); skipped without node."""
    if not shutil.which("node"):
        return print("md selftest skipped: no node")
    a = PAGE.index("// ---- markdown of descriptions")
    js = re.search(r"^const esc=.*$", PAGE, re.M)[0] + PAGE[a:PAGE.index("async function toggleTask")] + r"""
const assert=require('assert'),f=n=>'/f/'+encodeURIComponent(n);
let h=md('see https://a.com/x?a=1&b=2. [d](https://d.io) [x](javascript:alert(1)) ![p](a b.png) <b>',{file:f});
assert(h.includes('<a href="https://a.com/x?a=1&amp;b=2" target="_blank" rel="noopener">https://a.com/x?a=1&amp;b=2</a>.'),h);
assert(h.includes('href="https://d.io"')&&!h.includes('href="javascript')&&h.includes('<img src="/f/a%20b.png"')&&h.includes('&lt;b&gt;'),h);
h=md('| a | b |\n|---|--:|\n| 1 | 2 |\n- one\n  - two');assert(h.includes('<td style="text-align:right">2</td>')&&h.includes('<li>one<ul><li>two</li></ul></li></ul>'),h);
const d='- [ ] a\n```\n- [ ] code\n```\n- [x] b';h=md(d+'\n## Log\n- [ ] l',{tasks:true});
assert(h.includes('data-task="1" checked')&&!h.includes('data-task="2"')&&h.includes('disabled'),h);
assert.deepStrictEqual(taskLines(d)[1],[0,4]);
h=md('# A & B\nsee CKB-1, XX-2 and `CKB-1`\n```\nx\n```\n## Log\n- l',{ids:i=>i==='CKB-1',open:k=>k!=='Log'});
assert(h.includes('<details class="sec" data-sec="A &amp; B" open>')&&h.includes('<details class="sec" data-sec="Log"><summary>')&&h.endsWith('</details>'),h);
assert(h.includes('<a href="#" data-open="CKB-1"')&&h.includes('XX-2')&&!h.includes('data-open="XX-2"')&&h.includes('<code>CKB-1</code>')&&h.includes('<button class="cp"'),h);
h=md('[red **b**]{color:red; size:large; bold} [x]{color:red;x:1} [y]{color:url(a)}\n```Python\nx=1\n```');
assert(h.includes('<span style="color:red;font-size:large;font-weight:bold">red <b>b</b></span>')&&h.includes('[x]{color:red;x:1}')&&h.includes('[y]{color:url(a)}')&&h.includes('<code class="language-python">'),h);"""
    r = subprocess.run(["node", "-e", js], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def cli_selftest():
    with tempfile.TemporaryDirectory() as root:
        d = Path(root) / "items"
        d.mkdir()
        (Path(root) / "tracker.json").write_text('{"prefixes": ["SM", "BS", "MU"]}')

        def run(*argv):
            out = io.StringIO()
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                try:
                    rc = cli(list(argv), d)
                except SystemExit as e:
                    rc = e.code
            return rc, out.getvalue().strip()
        assert run("add", "bug", "high", "Price chart blank", "--as", "claude", "--links", "BS-1") == (0, "SM-1")  # default project
        f, body = parse(d / "SM-1.md")
        assert (f["status"], f["links"]) == ("inbox", "BS-1") and body.rstrip().endswith("claude: created"), (f, body)
        assert run("add", "bug", "low", "x", "--as", "user")[0] == 1  # agents can't write as the user
        assert run("add", "bug", "low", "x", "--project", "XX")[0] == 1
        assert run("set", "SM-1", "--status", "queued", "--as", "SM")[0] == 1  # queued only on the user's request
        assert run("set", "SM-1", "--status", "working", "--user-request", "x")[0] == 1
        assert run("set", "SM-1", "--status", "queued", "--user-request", "queue it", "--as", "MU") == (0, "SM-1 ok")
        assert 'MU: moved to queued: on the user\'s request: "queue it"' in parse(d / "SM-1.md")[1]
        assert run("set", "SM-1", "--status", "waiting")[0] == 1
        assert run("set", "SM-1", "--status", "waiting", "--waiting-on", "MU-145b") == (0, "SM-1 ok")
        assert run("list") == (0, "SM-1      waiting  high     Price chart blank (on MU-145b)")
        assert run("set", "SM-1", "--status", "done", "--commit", "abc123", "-m", "fixed") == (0, "SM-1 ok")
        f, body = parse(d / "SM-1.md")
        assert (f["status"], f["waiting_on"], f["commit"]) == ("done", "", "abc123") and "agent: moved to done: fixed" in body
        assert run("list") == (0, "") and run("list", "--status", "done")[1].startswith("SM-1")
        move(["SM-1"], items=d, action="ask", comment="which version?")
        assert run("list", "--questions")[1].endswith("  Q")
        assert run("log", "SM-1", "ANSWER: 1.2", "--as", "SM") == (0, "SM-1 ok") and run("list", "--questions") == (0, "")
        assert run("log", "../README", "x")[0] == 1 and run("set", "SM-1")[0] == 1 and run("show", "../x")[0] == 1
        assert run("set", "SM-1", "--commit", "a #b")[0] == 1
        assert run("add", "bug", "low", "C:/Program Files/Git/bank cmd")[0] == 1  # mangled '/bank'
        assert run("add", "manual", "medium", "Chart zoom", "--project", "BS")[0] == 1  # manual needs a setup
        assert run("add", "manual", "medium", "Chart zoom", "--project", "BS, SM", "--setup", "win chrome") == (0, "BS-1")
        f, _ = parse(d / "BS-1.md")
        assert (f["type"], f["status"], f["setup"], f["project"]) == ("manual", "review", "win chrome", "BS, SM"), f
        assert run("list", "--project", "SM", "--status", "review")[1].startswith("BS-1")
        assert run("set", "BS-1", "--title", "Zoom", "--priority", "high", "--body", "new text") == (0, "BS-1 ok")
        f, body = parse(d / "BS-1.md")
        assert (f["title"], f["priority"]) == ("Zoom", "high") and body.startswith("new text\n\n## Log")
        assert run("show", "BS-1")[1].startswith("---\nid: BS-1")
        assert run("set", "BS-1", "--milestone", "v1")[0] == 1  # unknown milestone
        assert milestones(root, "add", "v1")["current"] == "v1" and milestones(root, "add", "v2")["current"] == "v1"
        milestones(root, "add", "v3")
        assert milestones(root, "left", "v3")["milestones"] == ["v1", "v3", "v2"]
        assert milestones(root, "before", "v3", "")["milestones"] == ["v1", "v2", "v3"]
        assert milestones(root, "before", "v3", "v1")["milestones"] == ["v1", "v3", "v2"]  # the active one stays on top
        assert milestones(root, "before", "v3", "v2")["milestones"] == ["v1", "v3", "v2"]
        assert milestones(root, "remove", "v3")["milestones"] == ["v1", "v2"]
        # the same through the agent CLI (MCP edit_milestone / order_items)
        assert run("milestone", "add", "v4", "4.0", "--as", "claude")[0] == 2  # argparse: --user-request missing
        assert run("milestone", "add", "v4", "4.0", "--user-request", "plan v4") == (0, "ok")
        assert info(root)["milestones"] == ["v1", "v2", "v4"] and info(root)["versions"] == {"v4": "4.0"}
        assert run("milestone", "before", "v4", "v2", "--user-request", "x") == (0, "ok")
        assert run("milestone", "rename", "v4", "v5", "--user-request", "x") == (0, "ok")
        assert info(root)["milestones"] == ["v1", "v5", "v2"] and info(root)["versions"] == {"v5": "4.0"}
        assert run("milestone", "remove", "v5", "--user-request", "x") == (0, "ok") and info(root)["milestones"] == ["v1", "v2"]
        assert run("set", "BS-1", "--milestone", "v1") == (0, "BS-1 ok") and parse(d / "BS-1.md")[0]["milestone"] == "v1"
        assert run("add", "task", "low", "Later", "--milestone", "v2") == (0, "SM-2")
        assert parse(d / "SM-2.md")[0]["milestone"] == "v2"
        assert run("order", "SM-2", "BS-1") == (0, "2 item(s) reordered") and parse(d / "BS-1.md")[0]["rank"] == "2"
        assert run("list", "--milestone", "current") == (0, "BS-1      review   high     Zoom  @v1")
        assert "SM-2" not in run("list")[1] and "SM-2" in run("list", "--milestone", "all")[1]  # planned: waits
        assert run("list", "--milestone", "v2")[1].startswith("SM-2")
        assert run("milestones") == (0, "* v1  (1 open / 1)\n  v2  (1 open / 1)")
        assert run("set", "SM-2", "--milestone", "") == (0, "SM-2 ok") and run("list", "--milestone", "none")[1].startswith("SM-2")
        assert milestones(root, "remove", "v2")["current"] == "v1"
        for args in [("add", "v1"), ("add", ""), ("add", "a,b"), ("activate", "nope"), ("activate", "v1"),
                     ("right", "v1"), ("restore", "v1"), ("bogus", "v1")]:
            try:
                milestones(root, *args)
                raise AssertionError(f"milestones {args} accepted")
            except ValueError:
                pass
        # MCP: same checks through the CLI, '-' never reads the protocol stream
        global ITEMS
        old, ITEMS = ITEMS, d
        try:
            reqs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                    {"jsonrpc": "2.0", "method": "notifications/initialized"},
                    {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
                    {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "add_item", "arguments": {
                        "type": "task", "priority": "low", "title": "-starts with dash", "body": "-", "milestone": "v1"}}},
                    {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "update_item", "arguments": {
                        "id": "SM-3", "status": "rejected"}}},
                    {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "list_items", "arguments": {
                        "status": ["inbox"]}}},
                    {"jsonrpc": "2.0", "id": 6, "method": "bogus"}]
            out = io.BytesIO()
            mcp(io.StringIO("".join(json.dumps(r) + "\n" for r in reqs)), out, "tester")
            res = {m["id"]: m for m in map(json.loads, out.getvalue().decode().splitlines())}
            assert sorted(res) == [1, 2, 3, 4, 5, 6] and res[1]["result"]["capabilities"] == {"tools": {}}
            assert len(res[2]["result"]["tools"]) == 12 and res[6]["error"]["code"] == -32601
            assert res[3]["result"] == {"content": [{"type": "text", "text": "SM-3"}], "isError": False}, res[3]
            assert res[4]["result"]["isError"] and "user-request" in res[4]["result"]["content"][0]["text"]
            assert res[5]["result"]["content"][0]["text"].endswith("-starts with dash  @v1\nSM-2      inbox    low      Later")
            f, body = parse(d / "SM-3.md")
            assert f["title"] == "-starts with dash" and body.startswith("-\n\n## Log") and "tester: created" in body
        finally:
            ITEMS = old
        # rename moves the items along; a version + release creates the queued release task with the steps
        assert milestones(root, "rename", "v1", "1.x")["milestones"] == ["1.x"]
        f, body = parse(d / "BS-1.md")
        assert f["milestone"] == "1.x" and "milestone renamed from v1" in body and parse(d / "SM-3.md")[0]["milestone"] == "1.x"
        for args in [("rename", "1.x", ""), ("rename", "nope", "x"), ("release", "1.x"), ("version", "1.x", "a\nb")]:
            try:
                milestones(root, *args)
                raise AssertionError(f"milestones {args} accepted")
            except ValueError:
                pass
        assert milestones(root, "version", "1.x", "1.2.0")["versions"] == {"1.x": "1.2.0"}
        f, body = parse(d / (milestones(root, "release", "1.x")["id"] + ".md"))
        assert (f["status"], f["milestone"], f["title"]) == ("queued", "1.x", "Release 1.2.0 (milestone 1.x)")
        assert "Set it to 1.2.0 everywhere" in body, body
        assert run("release-steps") == (0, "(none recorded yet)")
        assert run("release-steps", "--set", "bump {version} in app.json") == (0, "ok")
        assert run("release-steps") == (0, "bump {version} in app.json")
        assert "bump 1.2.0 in app.json" in parse(d / (milestones(root, "release", "1.x")["id"] + ".md"))[1]
        assert run("milestones") == (0, "* 1.x  version 1.2.0  (4 open / 4)")
        assert milestones(root, "version", "1.x", "")["versions"] == {}
        # activate: the old milestone is archived with its finished items (and finished unplanned ones), its open
        # items move along, the new one's inbox items are queued; order sets rank without a log line
        milestones(root, "add", "2.0")
        nid = run("add", "task", "low", "Next", "--milestone", "2.0")[1]
        assert run("activate", "2.0", "--user-request", " ")[0] == 1
        assert run("activate", "2.0", "--user-request", "go", "--as", "claude") == (0, "2.0 is the active milestone")
        b = info(root)
        assert (b["current"], b["milestones"], b["archived"]) == ("2.0", ["2.0"], ["1.x"]), b
        ms = {i["file"]: (i["fields"].get("milestone", ""), i["fields"]["status"]) for i in load(d)["items"]}
        assert ms["BS-1"] == ("2.0", "review") and ms["SM-3"] == ("2.0", "inbox") and "SM-1" not in ms  # in the zip
        assert [i["file"] for i in archived(root, "1.x")] == ["SM-1"] and run("show", "SM-1")[1].startswith("---\nid: SM-1")
        assert ms["SM-2"] == ("", "inbox") and ms[nid] == ("2.0", "queued"), ms
        assert 'claude: moved to queued: milestone 2.0 activated on the user\'s request: "go"' in parse(d / f"{nid}.md")[1]
        assert "carried over from 1.x to 2.0" in parse(d / "BS-1.md")[1]
        before = parse(d / f"{nid}.md")[1]
        assert order([nid, "BS-1"], d)["moved"] == [nid, "BS-1"] and parse(d / f"{nid}.md")[1] == before
        assert [ln.split()[0] for ln in run("list")[1].splitlines()][:2] == [nid, "BS-1"]
        assert run("list")[1].splitlines()[-1].startswith("SM-2")  # unplanned after the active milestone
        edit("BS-1", {"milestone": ""}, d)
        assert parse(d / "BS-1.md")[0]["rank"] == ""  # another milestone: to its end
        assert milestones(root, "restore", "1.x")["milestones"] == ["2.0", "1.x"]
        assert parse(d / "SM-1.md")[0]["milestone"] == "1.x" and not zip_path(root, "1.x").exists()


def board_selftest():
    """Shared boards (names, projects, colors), attachments, the zip archive, the schema upgrade, plugins."""
    global OPEN_LIST

    def fails(fn, *args):
        try:
            fn(*args)
        except ValueError:
            return True
        raise AssertionError(f"{fn.__name__}{args} accepted")
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        old_reg, OPEN_LIST = OPEN_LIST, tmp / "registry.json"
        try:
            root = tmp / "shared"  # a shared board outside any project
            b = init(root, "Mods", "MU")
            register(b)
            assert read_json(root / "tracker.json")["schema"] == SCHEMA and '--board "Mods"' in (root / "README.md").read_text()
            assert read_json(root / "tracker.json")["tool"] == REPO_URL and f"git clone {REPO_URL}" in (root / "README.md").read_text()
            assert find_board(" mods ") == root.resolve() and fails(find_board, "nope")
            set_project(root, "BS", "#2e7d32")
            assert (info(root)["projects"], info(root)["colors"]) == (["MU", "BS"], {"BS": "#2e7d32"})
            assert fails(set_project, root, "b s") and fails(set_project, root, "BS", "red")
            proj = tmp / "proj"
            proj.mkdir()
            (proj / ".mcp.json").write_text('{"mcpServers": {"other": {}}}')
            wire_project(proj, root, "BS")
            m = read_json(proj / ".mcp.json")["mcpServers"]
            assert "other" in m and m["kanban"]["args"][1:] == ["--board", "Mods", "mcp", "--as", "BS"], m
            assert 'board "Mods" as project BS' in (proj / "CLAUDE.md").read_text() and REPO_URL in (proj / "CLAUDE.md").read_text()
            # attachments
            items = root / "items"
            i1 = create("BS", "bug", "high", "Crash", items=items)
            assert attach(items, i1, "C:\\logs\\..\\evil name?.log", b"line\n") == "evil name_.log"
            assert attach(items, i1, "evil name_.log", b"x") == "evil name_ (2).log"
            assert load(items)["items"][0]["files"] == ["evil name_ (2).log", "evil name_.log"]
            detach(items, i1, "evil name_ (2).log")
            assert load(items)["items"][0]["files"] == ["evil name_.log"] and "removed attachment" in parse(items / f"{i1}.md")[1]
            assert fails(attach, items, "../x", "a", b"") and fails(detach, items, i1, "nope") and fails(file_name, " .. ")
            # activate: finished items go into the zip with their files; ids keep counting past them
            milestones(root, "add", "1")
            milestones(root, "add", "2")
            move([i1], "done", items)
            edit(i1, {"milestone": "1"}, items)
            i2 = create("MU", "task", "low", "Open", items=items, milestone="1")
            milestones(root, "activate", "2")
            assert [i["file"] for i in load(items)["items"]] == [i2] and not (root / "files" / i1).exists()
            a = archived(root, "1")
            assert [x["file"] for x in a] == [i1] and a[0]["files"] == ["evil name_.log"], a
            assert archive_counts(root) == {"1": 1} and create("BS", "bug", "low", "Next", items=items) == "BS-2"
            milestones(root, "rename", "1", "One")  # the zip is renamed, the items say so
            assert not zip_path(root, "1").exists() and [x["fields"]["milestone"] for x in archived(root, "One")] == ["One"]
            assert unarchive_to(root, "One", [i1], "2") == [i1] and not zip_path(root, "One").exists()
            assert parse(items / f"{i1}.md")[0]["milestone"] == "2" and (root / "files" / i1 / "evil name_.log").read_bytes() == b"line\n"
            edit(i1, {"milestone": "One"}, items)  # onto an archived milestone: into its zip
            assert [x["file"] for x in archived(root, "One")] == [i1] and not (items / f"{i1}.md").exists()
            assert fails(unarchive_to, root, "One", [i1], "nope")
            # schema 1 -> 2: archived milestones' items move into zips, the generated README is renewed
            old = tmp / "old"
            (old / "items").mkdir(parents=True)
            (old / "tracker.json").write_text('{"prefixes": ["OL"], "milestones": ["b"], "current": "b", "archived": ["a"]}')
            (old / "README.md").write_text("# Project tracker\nold rules")
            create("OL", "task", "low", "Old", items=old / "items", milestone="a")
            upgrade(old)
            assert read_json(old / "tracker.json")["schema"] == SCHEMA and [x["file"] for x in archived(old, "a")] == ["OL-1"]
            assert read_json(old / "tracker.json")["tool"] == REPO_URL and f"git clone {REPO_URL}" in (old / "README.md").read_text()
            assert "old rules" not in (old / "README.md").read_text() and not list((old / "items").glob("*.md"))
            (old / "tracker.json").write_text('{"schema": 99}')
            assert fails(upgrade, old)
            # plugins: tab.js makes a tab, server.py answers /api/plugin/<name>/...
            pd = root / "plugins" / "hello"
            pd.mkdir(parents=True)
            (pd / "tab.js").write_text("Kanban.tab({title: 'Hello', render(el) {}})")
            (pd / "server.py").write_text("def handle(api, method, path, query, body):\n    api.save({'n': len(api.items())})\n"
                                          "    return {'path': path, 'n': api.data()['n'], 'v': api.version}\n")
            assert info(root)["plugins"] == ["hello"]
            assert plugin_call(root, "hello", "GET", "x", {}, None) == {"path": "x", "n": 2, "v": PLUGIN_API}
            assert fails(plugin_call, root, "nope", "GET", "", {}, None)
        finally:
            OPEN_LIST = old_reg


def main():
    pre = argparse.ArgumentParser(add_help=False)
    pre.add_argument("--dir")
    pre.add_argument("--board", help="a board name known on this machine (instead of --dir)")
    ns, rest = pre.parse_known_args()
    if rest == ["--selftest"]:
        return selftest()
    try:
        named = find_board(ns.board) if ns.board else None
        configure(named or ns.dir or Path(os.environ.get("CLAUDE_PROJECT_DIR", ".")) / ".tracker")  # CLI / MCP board
        if (ROOT / "tracker.json").is_file() and (rest and rest[0] in CLI + ("mcp",) or named):
            upgrade(ROOT)
            register(info(ROOT))
    except ValueError as e:
        sys.exit(f"error: {e}")
    if rest and rest[0] in CLI + ("mcp",):
        try:
            sys.stdout.reconfigure(errors="replace")  # titles with characters the Windows console can't print
        except AttributeError:
            pass
        if rest[0] == "mcp":
            ap = argparse.ArgumentParser(prog="kanban.py mcp")
            ap.add_argument("--as", dest="author", default="claude")
            a = ap.parse_args(rest[1:])
            author_ok(a.author)
            sys.stdin.reconfigure(encoding="utf-8")
            return mcp(sys.stdin, sys.stdout.buffer, a.author)
        sys.exit(cli(rest))
    if rest and rest[0] == "init":
        ap = argparse.ArgumentParser(prog="kanban.py init")
        ap.add_argument("--name")
        ap.add_argument("--prefix", help="id prefixes, comma separated; the first is the default")
        a = ap.parse_args(rest[1:])
        d = Path(ns.dir or ".").expanduser().resolve()  # an empty or new folder: the board itself (a shared one)
        b = init(d if ns.dir and (not d.exists() or not any(d.iterdir())) else board_root(d), a.name, a.prefix)
        register(b)
        cli_ = Path(__file__).resolve().as_posix()
        return print(f"Board '{b['name']}' ({', '.join(b['projects'])}) in {b['root']}\n" + (
            f"Project {b['projects'][0]}: python \"{cli_}\" --dir .tracker join {b['projects'][0]}  (writes .mcp.json "
            "and CLAUDE.md)" if Path(b["root"]).name == ".tracker" else
            f"In each project folder: python \"{cli_}\" --board \"{b['name']}\" join PREFIX --color \"#rrggbb\""))
    ap = argparse.ArgumentParser(description="Kanban board (see the module docstring for the commands)")
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--no-browser", action="store_true")
    a = ap.parse_args(rest)
    serve(named or ns.dir, a.port, not a.no_browser)


PAGE = r"""<!doctype html><html><head><meta charset="utf-8"><title>Kanban</title>
<meta name="viewport" content="width=device-width,initial-scale=1"><style>
:root{--bg:#f4f5f7;--col:#e9ebef;--card:#fff;--fg:#172b4d;--mut:#5e6c84;--bd:#d5d9e0;--sel:#2684ff;--crit:#d32f2f;--high:#e8710a;--onhigh:#fff;
--bug:#fde8e7;--issue:#fff1dc;--task:#e4eefc;--feature:#e3f4e6;--manual:#f1e6fa;--research:#dff3f2;--design:#fbe9f2;color-scheme:light dark}
@media (prefers-color-scheme:dark){:root{--bg:#15191c;--col:#1e2327;--card:#2a3036;--fg:#dfe1e6;--mut:#9fadbc;--bd:#3a434c;--sel:#7ab4ff;--crit:#e5484d;--high:#f5a347;--onhigh:#1a1a1a;
--bug:#3d2628;--issue:#3b301f;--task:#1f2c40;--feature:#1f3527;--manual:#32243f;--research:#1c3536;--design:#3b2333}}
*{box-sizing:border-box}
body{margin:0;font:13px/1.4 system-ui,"Segoe UI",sans-serif;background:var(--bg);color:var(--fg);height:100vh;display:flex;flex-direction:column}
header{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:8px 12px;border-bottom:1px solid var(--bd)}
button{font:inherit;color:var(--fg);background:var(--card);border:1px solid var(--bd);border-radius:4px;padding:1px 7px;cursor:pointer}
.chip{border-radius:12px;color:#fff;border:0;opacity:.3;font-weight:600}.chip.on{opacity:1}
#q{font:inherit;padding:3px 8px;border:1px solid var(--bd);border-radius:4px;background:var(--card);color:var(--fg);width:200px}
#bar{display:flex;gap:4px;align-items:center;flex-wrap:wrap}#warn{color:var(--crit);margin-left:auto}
#upd{background:#00875a;color:#fff;border-radius:4px;padding:1px 4px 1px 8px;margin-left:6px;font-weight:600;cursor:help}#upd button{margin-left:6px}#ver{margin-left:6px;font-size:11px;opacity:.6}
main{flex:1;display:flex;gap:8px;padding:8px;overflow-x:auto;min-height:0}
.col{flex:1 0 210px;max-width:330px;background:var(--col);border-radius:8px;display:flex;flex-direction:column;min-height:0}
.col.over{outline:2px dashed var(--sel)}
.col h2{font-size:12px;text-transform:uppercase;letter-spacing:.04em;margin:0;padding:8px 10px;display:flex;justify-content:space-between;gap:6px;color:var(--mut);cursor:pointer;user-select:none}
.col.folded{flex:0 0 42px}.col.folded .list{display:none}.col.folded h2{writing-mode:vertical-rl;justify-content:flex-start}.col.folded h2 button{display:none}
.list{flex:1;overflow-y:auto;padding:0 6px 6px}
.card{background:var(--card);border-radius:6px;padding:6px 8px;margin-bottom:6px;box-shadow:0 1px 2px rgba(0,0,0,.15);cursor:pointer;border-left:4px solid transparent;user-select:none}
.ty-bug{background:var(--bug)}.ty-issue{background:var(--issue)}.ty-task{background:var(--task)}.ty-feature{background:var(--feature)}.ty-manual{background:var(--manual)}.ty-research{background:var(--research)}.ty-design{background:var(--design)}
.grp{font-size:11px;font-weight:700;color:var(--mut);margin:8px 2px 4px}.grp:first-child{margin-top:0}
.ptabs{display:flex;gap:2px;margin-right:8px}.ptab{padding:3px 12px}.ptab.on{border-color:var(--sel);background:var(--sel);color:var(--bg);font-weight:600}
.card.critical{border-left:7px solid var(--crit)}.card.high{border-left-color:var(--high)}
.card.sel{outline:3px solid var(--sel);outline-offset:1px;box-shadow:0 0 0 5px color-mix(in srgb,var(--sel) 30%,transparent)}
.ty{font-size:10px;text-transform:uppercase;letter-spacing:.03em}
.pri{border-radius:4px;padding:0 5px;font-size:10px;font-weight:700;text-transform:uppercase;border:1px solid transparent}
.pri.critical{background:var(--crit);color:#fff}.pri.high{background:var(--high);color:var(--onhigh)}
.pri.medium{border-color:var(--fg);color:var(--fg)}.pri.low{background:var(--col);color:var(--mut);font-weight:400}
#legend{display:flex;gap:4px;align-items:center;font-size:11px}#legend .sw{border:1px solid var(--bd);border-radius:4px;padding:0 5px;cursor:pointer;user-select:none}.att{margin:8px 0}.att img{display:block;max-width:100%;max-height:160px;border:1px solid var(--bd);border-radius:4px;margin-top:2px}
.fi{display:inline-block;margin:2px 10px 2px 0;vertical-align:top}.fi button{padding:0 4px;margin-left:3px}.up{cursor:pointer;color:var(--sel)}
.plugin{flex:1;min-width:0;overflow:auto;padding:10px}#legend .pri{cursor:pointer;user-select:none}#legend .off{opacity:.35;text-decoration:line-through}
.t{margin-top:2px}.meta{display:flex;gap:6px;align-items:center;flex-wrap:wrap;font-size:11px;color:var(--mut)}
.b{color:#fff;border-radius:4px;padding:0 5px;font-weight:600;font-size:10px;background:#777}
.wait{color:var(--high);font-size:11px}
.qb{background:#8e44ad;color:#fff;border-radius:9px;padding:0 6px;font-weight:700;font-size:11px}
#cm{width:100%;font:inherit;background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:4px;padding:4px}
dialog{background:var(--card);color:var(--fg);border:1px solid var(--bd);border-radius:8px;width:min(540px,95vw)}
dialog label{display:block;margin:6px 0}dialog input:not([type]),dialog textarea,dialog select{font:inherit;background:var(--bg);color:var(--fg);border:1px solid var(--bd);border-radius:4px;padding:3px}
dialog input:not([type]),dialog textarea{width:100%}.pj{white-space:nowrap;margin-left:8px}
#nd.editing .nw,#nd:not(.editing) .ed{display:none}
.acts{display:flex;gap:4px;flex-wrap:wrap;margin:4px 0 12px}.acts .rv{border-color:var(--sel);font-weight:600}
#panel{position:fixed;top:0;right:0;bottom:0;width:min(540px,100vw);background:var(--card);border-left:1px solid var(--bd);box-shadow:-4px 0 16px rgba(0,0,0,.25);overflow:auto;padding:14px 18px;display:none}
#panel.open{display:block}#panel h3{margin:0 0 8px}
.f td{padding:1px 10px 1px 0;vertical-align:top}.f td:first-child{color:var(--mut)}
.md img{max-width:100%;border-radius:4px}.md hr{border:0;border-top:1px solid var(--bd)}.md blockquote{margin:6px 0;padding:2px 10px;border-left:3px solid var(--bd);opacity:.85}
.mt{border-collapse:collapse;margin:6px 0}.mt th,.mt td{border:1px solid var(--bd);padding:2px 6px}li.task{list-style:none;margin-left:-1.3em}li.task input{margin:0 4px 0 0;vertical-align:-2px}.prog.all{color:#2e7d32}.dl{margin:6px 0 2px}
.tb{display:flex;flex-wrap:wrap;gap:3px;align-items:center;margin:2px 0;font-size:12px}.tb button{min-width:26px}.cg{display:inline-flex;align-items:center}.tb input[type=color]{width:22px;height:22px;padding:0;border:0;background:none;cursor:pointer}
.md pre code.hljs{background:none;padding:0}
.md summary{cursor:pointer}.md summary>*{display:inline}.md pre{position:relative}.cp{position:absolute;top:4px;right:4px;font-size:11px;opacity:.6}.cp:hover{opacity:1}#addtask input{width:100%;box-sizing:border-box;margin-top:4px}
pre{background:var(--col);padding:8px;border-radius:4px;overflow:auto}code{background:var(--col);padding:0 3px;border-radius:3px}pre code{padding:0}
#tabs{display:flex;gap:2px;align-items:flex-end;padding:6px 12px 0;background:var(--col);border-bottom:1px solid var(--bd);overflow-x:auto}
.tab{display:flex;align-items:center;gap:6px;padding:5px 10px;border:1px solid var(--bd);border-bottom:0;border-radius:6px 6px 0 0;background:var(--bg);color:var(--mut);cursor:pointer;white-space:nowrap}
.tab.on{background:var(--card);color:var(--fg);font-weight:600;margin-bottom:-1px;padding-bottom:6px}
.tab .x{border:0;background:none;padding:0 2px;color:var(--mut)}.tab .x:hover{color:var(--crit)}
#srv{margin-left:auto;display:flex;gap:4px;padding-bottom:4px}
#empty{margin:40px auto;color:var(--mut);text-align:center}
.mst{border:1px solid var(--bd);border-radius:4px;padding:0 4px;font-size:10px}.stt{font-size:10px;text-transform:uppercase;font-weight:600}
.mact{display:flex;gap:3px;flex-wrap:wrap;padding:0 8px 6px}.mact button{font-size:11px;padding:0 5px}
.col.cur{outline:2px solid var(--sel)}.prog{height:4px;background:var(--bd);border-radius:2px;margin:0 10px 6px}.prog i{display:block;height:100%;background:#00875a;border-radius:2px}
.mut{color:var(--mut)}.mnav{flex:0 0 260px;max-width:260px}.med{flex:1 1 auto;max-width:none;min-width:0}.mcols{flex:1;min-height:0;display:flex;gap:6px;overflow-x:auto;padding:0 6px 6px}.mcols .col{background:var(--bg)}
.mi{background:var(--card);border-radius:6px;padding:6px 8px;margin-bottom:6px;cursor:pointer;border:2px solid transparent;box-shadow:0 1px 2px rgba(0,0,0,.15)}
.mi.on{border-color:var(--sel)}.mi.over{outline:2px dashed var(--sel)}.mi .nm{font-weight:600}.mi .prog{margin:4px 0 0}
.mtag{font-size:10px;text-transform:uppercase;font-weight:700;color:var(--sel)}.medh{padding:10px 10px 6px}.mname{font-size:16px;font-weight:700}.mfield{font:inherit;background:transparent;color:inherit;border:1px solid transparent;border-radius:4px;padding:1px 4px}.mfield:hover,.mfield:focus{border-color:var(--bd)}
.medh .mact{padding:6px 0 4px;align-items:center}.addrow{display:flex;gap:4px;padding:0 10px 8px;max-width:910px}
.addrow input,.addrow select,#mto{font:inherit;padding:2px 6px;border:1px solid var(--bd);border-radius:4px;background:var(--card);color:var(--fg)}.addrow input{flex:1}
.card.dim{opacity:.55}.card.over{box-shadow:0 -3px 0 var(--sel)}.tasks.over{box-shadow:inset 0 -3px 0 var(--sel)}
</style>
<link rel="stylesheet" media="(prefers-color-scheme: light)" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github.min.css" integrity="sha384-eFTL69TLRZTkNfYZOLM+G04821K1qZao/4QLJbet1pP4tcF+fdXq/9CdqAbWRl/L" crossorigin="anonymous">
<link rel="stylesheet" media="(prefers-color-scheme: dark)" href="https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/styles/github-dark.min.css" integrity="sha384-wH75j6z1lH97ZOpMOInqhgKzFkAInZPPSPlZpYKYTOqsaizPvhQZmAtLcPKXpLyH" crossorigin="anonymous">
</head><body>
<nav id="tabs"><span id="tl" style="display:contents"></span><button id="add" title="Open a project folder as a new tab">+</button>
<span id="srv"><button id="restart" title="Restart the board server (reloads kanban.py)">Restart</button><button id="stop" title="Stop the board server">Stop</button><span id="upd" hidden></span><span id="ver" title="Claude Kanban Board version"></span></span></nav>
<header><span class="ptabs"><button class="ptab" data-view="ms" title="Plan the milestones and the order of their tasks">Milestones</button><button class="ptab" data-view="board" title="The active milestone and the unplanned items">Board</button><button class="ptab" data-view="manual" title="Review items of type manual (checks only you can do), per project, grouped by setup">Manual tests</button><button class="ptab" data-view="arch" title="Finished milestones and their items">Archive</button><span id="plugtabs" style="display:contents"></span></span><button id="new">+ New</button><span id="chips"></span><input id="q" type="search" placeholder="Search"><span id="legend"><span class="sw ty-bug">bug</span><span class="sw ty-issue">issue</span><span class="sw ty-task">task</span><span class="sw ty-feature">feature</span><span class="sw ty-research">research</span><span class="sw ty-design">design</span><span class="sw ty-manual">manual</span>
<span class="pri critical">critical</span><span class="pri high">high</span><span class="pri medium">medium</span><span class="pri low">low</span></span><span id="bar"></span><span id="qn" class="qb" title="items with an open question to the agents" hidden></span><span id="warn"></span></header>
<main id="board"></main><aside id="panel"></aside>
<dialog id="nd"><form id="nf"><h3 style="margin-top:0" id="nh">New item</h3>
<label id="pjl" title="several allowed; the first one checked gives a new item's id prefix">Project <span id="pjs"></span></label>
<label class="ed">Status <select name="status"><option value="inbox">Inbox<option value="queued">To process<option value="working">Working<option value="testing">Testing<option value="waiting">Waiting<option value="review">Review<option value="done">Done<option value="rejected">Rejected</select></label>
<label>Type <select name="type"><option>bug<option>issue<option>task<option>feature<option>research<option>design<option>manual</select></label>
<label>Setup (manual tests) <input name="setup" maxlength="200" placeholder="e.g. windows chrome"></label>
<label>Milestone <select name="milestone"></select></label>
<label>Priority <select name="priority"><option>critical<option>high<option selected>medium<option>low</select></label>
<label>Title <input name="title" required maxlength="200"></label>
<div class="dl">Description</div><div class="tb"></div><textarea name="description" rows="10"></textarea>
<label class="nw"><input type="checkbox" name="queue"> queue for agents now</label>
<button type="submit" id="nsub">Create</button> <button type="button" id="ncancel">Cancel</button></form></dialog>
<dialog id="rd"><form id="rf"><h3 style="margin-top:0">Release steps</h3>
<p class="mut" style="margin:0 0 6px">How Claude changes this project's version at the end of a milestone. <code>{version}</code> = the milestone's version.
Empty: Claude finds out from the code and records them after the first release.</p>
<textarea name="steps" rows="12" style="width:100%" placeholder="e.g.&#10;1. Set &quot;version&quot; in package.json to {version}&#10;2. Add a {version} section to CHANGELOG.md&#10;3. npm test, commit &quot;release {version}&quot;, tag v{version} (ask before pushing)"></textarea>
<button type="submit">Save</button> <button type="button" id="rcancel">Cancel</button></form></dialog>
<script>
const TYPES=['bug','issue','task','feature','research','design','manual'];
const COLS=[['inbox','Inbox'],['queued','To process'],['working','Working'],['testing','Testing'],['waiting','Waiting'],['review','Review'],['done','Done'],['rejected','Rejected']];
let B=null,PROJ=[],MULTI=false,focusSeq=-1;const PRI={critical:0,high:1,medium:2,low:3},DONE_DAYS=14;
let items=[],last='',lastDraw=0,sel=new Set(),anchor=null,openId=null,panelKey='',dragging=false,msDrag=null,doneAll=false;
let projOn=new Set();const folded=new Set(['rejected']);
const $=s=>document.querySelector(s);
const projs=f=>String(f.project||'').split(/[,\s]+/).filter(Boolean);  // 'BS, SM': first = id prefix
const descOf=it=>it.body.split(/^## log[ \t]*\r?$/im)[0].replace(/\r/g,'').trim();
const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const hue=p=>[...p].reduce((h,c)=>(h*31+c.charCodeAt(0))>>>0,7)%360;
const pcol=p=>B&&B.colors&&B.colors[p]||`hsl(${hue(p)} 55% 40%)`;  // tracker.json colors, else from the name
function prog(it){const [ls,at]=taskLines(descOf(it));if(!at.length)return '';const n=at.filter(i=>!/\[ \]/.test(ls[i].match(TASK)[0])).length;
  return `<span class="prog${n===at.length?' all':''}" title="checklist: ${n} of ${at.length} checked">☑${n}/${at.length}</span>`}
const badge=p=>`<span class="b" style="background:${pcol(p)}">${esc(p)}</span>`;
function when(it){const u=it.fields.updated,d=/^\d{4}-\d\d-\d\d \d\d:\d\d/.test(u||'')?new Date(u.replace(' ','T')):null;return d&&!isNaN(d)?d:new Date(it.mtime*1000)}
function ago(d){const m=(Date.now()-d)/60000;return m<1?'just now':m<60?Math.floor(m)+'m ago':m<1440?Math.floor(m/60)+'h ago':Math.floor(m/1440)+'d ago'}
const colOf=it=>COLS.some(c=>c[0]===it.fields.status)?it.fields.status:'inbox';
function visible(it){const f=it.fields,q=$('#q').value.trim().toLowerCase();if(typeOff.has(f.type)||priOff.has(f.priority))return false;
  const ps=projs(f).filter(p=>PROJ.includes(p));if(ps.length&&!ps.some(p=>projOn.has(p)))return false;
  if((view==='board'||view==='manual')&&!onBoard(it))return false;
  return !q||(it.file+' '+Object.values(f).join(' ')+' '+it.body).toLowerCase().includes(q)}
function inCol(st){return items.filter(it=>colOf(it)===st&&visible(it)).sort((a,b)=>
  (st==='done'?0:grp(a)-grp(b)||RANK(a)-RANK(b)||(PRI[a.fields.priority]??9)-(PRI[b.fields.priority]??9))||when(b)-when(a))}
function card(it){const f=it.fields,p=PRI[f.priority]!==undefined?f.priority:'',ty=TYPES.includes(f.type)?' ty-'+f.type:'';
  return `<div class="card ${p}${ty}${sel.has(it.file)?' sel':''}${view!=='board'&&!OPEN(it)?' dim':''}" draggable="true" data-id="${esc(it.file)}">
<div class="meta">${MULTI?projs(f).map(p=>badge(p)).join(''):''}<b>${esc(f.id||it.file)}</b><span class="ty">${esc(f.type)}</span>
${p?`<span class="pri ${p}">${p}</span>`:''}${it.open_question?'<span class="qb" title="open question to the agents">?</span>':''}${(it.files||[]).length?`<span title="${esc(it.files.join('\n'))}">📎${it.files.length}</span>`:''}${prog(it)}<span style="margin-left:auto" title="${esc(f.updated)}">${ago(when(it))}</span></div>
<div class="t">${esc(f.title)}</div>${view==='ms'||view==='arch'?`<div class="stt">${esc(COLS.find(c=>c[0]===colOf(it))[1])}</div>`:''}${f.waiting_on?`<div class="wait">waiting on: ${esc(f.waiting_on)}</div>`:''}</div>`}
let view='board';try{view=localStorage.getItem('kanban.view')||'board'}catch(e){}if(!['board','ms','manual','arch'].includes(view)&&!view.startsWith('p:'))view='ms';
function setView(v){view=v;if(v==='arch')arch.ms=null;try{localStorage.setItem('kanban.view',view)}catch(e){}sel.clear();openId=null;render()}
// ---- milestones: the active one (B.current) is on top and alone on the board; the next planned one follows
const OPEN=it=>!['done','rejected'].includes(it.fields.status);
const msOf=it=>{const m=it.fields.milestone||'';return B.milestones.includes(m)||B.archived.includes(m)?m:''};
const onBoard=it=>msOf(it)===(B.current||'');  // unplanned items only show while no milestone is active
const RANK=it=>/^\d+$/.test(it.fields.rank||'')?+it.fields.rank:1e9;
const grp=it=>msOf(it)&&msOf(it)===B.current?0:1;
const byPlan=(a,b)=>RANK(a)-RANK(b)||(PRI[a.fields.priority]??9)-(PRI[b.fields.priority]??9)||when(a)-when(b);
function msSelect(){$('#nf').elements.milestone.innerHTML='<option value="">(unplanned)</option>'+B.milestones.map(m=>`<option value="${esc(m)}">${esc(m)}${m===B.current?' (active)':''}</option>`).join('')}
function pick(kind,list,dflt){let v=null;try{v=localStorage.getItem('kanban.'+kind+'.'+B.id)}catch(e){}return v!==null&&list.includes(v)?v:dflt}
function setPick(kind,v){try{localStorage.setItem('kanban.'+kind+'.'+B.id,v)}catch(e){}}
const msPick=()=>pick('msel',[...B.milestones,''],B.current||B.milestones[0]||'');
const arPick=()=>pick('asel',B.archived,B.archived[B.archived.length-1]||'');
function mItem(m,tag,on){const all=items.filter(it=>msOf(it)===m&&it.fields.status!=='rejected'),open=all.filter(OPEN).length,done=all.length-open,v=B.versions[m];
  return `<div class="mi${on?' on':''}" data-ms="${esc(m)}"${m&&m!==B.current?' draggable="true" title="Drag to reorder"':''}><div><span class="nm">${m?esc(m):'Unplanned'}</span>${v?` <span class="mst" title="version at the end of this milestone">→ ${esc(v)}</span>`:''}${tag?` <span class="mtag">${tag}</span>`:''}</div>
<div class="meta">${open} open${m?` · ${done}/${all.length} done`:''}</div>${m?`<div class="prog"><i style="width:${all.length?Math.round(100*done/all.length):0}%"></i></div>`:''}</div>`}
function msPage(){const s=msPick(),act=s&&s===B.current,next=B.milestones.find(m=>m!==B.current),list=items.filter(it=>msOf(it)===s&&visible(it)).sort(byPlan);
  const nav=`<section class="col mnav" data-m="nav"><h2><span>Milestones</span><span title="the active one on top, the next one follows">${B.milestones.length}</span></h2><div class="list">`+
    B.milestones.map(m=>mItem(m,m===B.current?'active':m===next?'next':'',m===s)).join('')+mItem('','',s==='')+
    `<button data-mact="add">+ Milestone</button> <button data-mact="steps" title="How Claude changes the version of this project">Release steps${B.release_steps?'':' (none yet)'}</button></div></section>`;
  const v=B.versions[s],btn=(a,t,tip)=>`<button data-mact="${a}"${tip?` title="${tip}"`:''}>${t}</button>`;
  const head=s?`<div class="medh"><input class="mfield mname" id="mnm" value="${esc(s)}" title="Name (Enter or click away to save; its items move along)" size="${Math.max(8,s.length+1)}"> → <input class="mfield" id="mvr" value="${esc(v||'')}" placeholder="target version" title="The version the project gets at the end of this milestone (empty = none)" size="12"> ${act?'<span class="mtag">active</span>':s===next?'<span class="mtag">next</span>':''}
<div class="mact">${act?'':btn('activate','Activate','Archive the active milestone and bring this one onto the board')}${v?btn('release','Release','Queue the release task (version change) for the agents'):''}${act?'':btn('left','▲','Earlier')+btn('right','▼','Later')}${btn('remove','Remove','Remove the milestone; its items become unplanned')}</div>
<div class="mut">Drag tasks within a column to order them (top = first), to another column to change their status, or onto a milestone on the left to move them there.</div></div>`
    :`<div class="medh"><span class="mname">Unplanned</span><div class="mut">Items without a milestone are not on the board while a milestone is active. Drag them onto a milestone on the left to plan them.</div></div>`;
  const add=`<form class="addrow" id="af"><select name="type">${TYPES.map(t=>`<option${t==='task'?' selected':''}>${t}</option>`).join('')}</select><select name="priority">${Object.keys(PRI).map(p=>`<option${p==='medium'?' selected':''}>${p}</option>`).join('')}</select><input name="tt" placeholder="New task in ${s?esc(s):'unplanned'} (Enter)" maxlength="200"><button>Add</button></form>`;
  const cols=COLS.map(([st,n])=>{const mine=list.filter(it=>colOf(it)===st);
    return `<section class="col${msFolded.has(st)?' folded':''}" data-st="${st}"><h2 data-act="fold" title="Click to fold"><span>${n}</span><span>${mine.length}</span></h2><div class="list tasks">${mine.map(card).join('')}</div></section>`}).join('');
  return nav+`<section class="col med" data-m="ed" data-ms="${esc(s)}">${head}${add}<div class="mcols">${cols}</div></section>`}
const msFolded=new Set(COLS.map(c=>c[0]).filter(st=>!['inbox','queued'].includes(st)));  // most planned tasks land in these two
let arch={ms:null,items:[]};  // the selected archived milestone's items, read from its zip
async function loadArch(ms){arch={ms,items:[]};
  try{const j=await(await fetch(q('/api/archive')+'&ms='+encodeURIComponent(ms),{cache:'no-store'})).json();if(arch.ms===ms){arch.items=j.items||[];render()}}catch(e){}}
async function unarch(to){if(!sel.size)return alert('Select cards first (click, Ctrl/Shift+click).');
  if(await post(q('/api/unarchive'),{ms:arch.ms,ids:[...sel],to})){sel.clear();openId=null}arch.ms=null;await pollBoards(true);poll(true)}
function archPage(){const s=arPick();if(s&&arch.ms!==s)loadArch(s);
  const nav=`<section class="col mnav" data-m="anav"><h2><span>Archive</span><span>${B.archived.length}</span></h2><div class="list">`+
    ([...B.archived].reverse().map(m=>`<div class="mi${m===s?' on':''}" data-ms="${esc(m)}"><div><span class="nm">${esc(m)}</span>${B.versions[m]?` <span class="mst">→ ${esc(B.versions[m])}</span>`:''}</div><div class="meta">${(B.archive||{})[m]??0} item(s), zipped</div></div>`).join('')||'<div class="mut">Nothing archived yet. Activating the next milestone archives the active one here.</div>')+'</div></section>';
  if(!s)return nav;
  const list=arch.items.filter(visible).sort(byPlan),v=B.versions[s];
  return nav+`<section class="col med" data-m="aed" data-ms="${esc(s)}"><div class="medh"><span class="mname">${esc(s)}</span>${v?` <span class="mst">→ ${esc(v)}</span>`:''} <span class="mtag">archived</span>
<div class="mact"><button data-mact="restore" title="Back into the plan, at the end">Restore milestone</button><button data-mact="rename">Rename</button></div>
<div class="mact">Selected cards: <button data-mact="toboard" title="Into the active milestone">Restore to board</button><select id="mto"><option value="">Move to …</option>${B.milestones.map(m=>`<option value="${esc(m)}">${esc(m)}${m===B.current?' (active)':''}</option>`).join('')}<option value="-">Unplanned</option></select></div></div>
<div class="list tasks">${list.map(card).join('')||'<div class="mut" style="padding:8px">Empty.</div>'}</div></section>`}
async function msAct(action,name,value=null){
  if(action==='steps'){$('#rf').elements.steps.value=B.release_steps;return $('#rd').showModal()}
  if(action==='toboard')return unarch(B.current);
  if(action==='add'){name=prompt('New milestone (e.g. v1.1, "Beta", "Later"):');if(!name||!name.trim())return;value=prompt(`Target version at the end of "${name.trim()}" (empty = none):`,'')||''}
  if(action==='rename'&&value===null){value=prompt(`Rename milestone "${name}" to (its items move along):`,name);if(!value||!value.trim()||value.trim()===name)return}
  if(action==='version'&&value===null){value=prompt(`Version the project gets at the end of milestone "${name}" (empty = none):`,B.versions[name]||'');if(value===null)return}
  if(action==='release'){const n=items.filter(it=>msOf(it)===name&&OPEN(it)).length;
    if(!confirm(`Queue the task "Release ${B.versions[name]}" in milestone "${name}"?\nThe agents do it after the ${n} open item(s) of the milestone, using the release steps${B.release_steps?'':' (none recorded yet: Claude finds out and records them)'}.`))return}
  if(action==='activate'){const c=B.current,open=c?items.filter(it=>msOf(it)===c&&OPEN(it)).length:0,
      fin=c?items.filter(it=>(msOf(it)===c||!msOf(it))&&!OPEN(it)).length:0;
    if(!confirm(`Activate milestone "${name}"?\n`+(c?`\n• "${c}" is archived with ${fin} finished item(s), the finished unplanned ones included (see Archive).`+
      (open?`\n• Its ${open} open item(s) move to "${name}".`:''):'')+`\n• The items of "${name}" come onto the board; its inbox items go to To process.`))return}
  if(action==='remove'){const n=items.filter(it=>msOf(it)===name).length;if(!confirm(`Remove milestone "${name}"?`+(n?` Its ${n} item(s) become unplanned.`:'')))return}
  const j=await post(q('/api/milestones'),{action,name:name.trim(),value:action==='add'?'':value??''});arch.ms=null;if(!j)return;
  if(action==='add'&&value.trim())await post(q('/api/milestones'),{action:'version',name:name.trim(),value});
  if(action==='add')setPick('msel',name.trim());if(action==='rename')setPick(view==='arch'?'asel':'msel',value.trim());
  await pollBoards(true);if(j.id){await poll(true);openId=j.id;sel=new Set([j.id]);anchor=j.id;render()}}
$('#rf').onsubmit=async e=>{e.preventDefault();if(await post(q('/api/milestones'),{action:'steps',value:e.target.elements.steps.value})){$('#rd').close();pollBoards(true)}};
$('#rcancel').onclick=()=>$('#rd').close();
async function setMilestone(m){
  for(const id of [...sel]){const it=items.find(i=>i.file===id);if(it&&(it.fields.milestone||'')!==m&&!await post(q('/api/edit'),{id,values:{milestone:m}}))break}
  poll(true)}
async function msDrop(st,before){const list=[...document.querySelectorAll('.mcols .card')].map(c=>c.dataset.id),
    moving=list.filter(id=>sel.has(id)),rest=list.filter(id=>!sel.has(id)),
    chg=moving.filter(id=>(items.find(x=>x.file===id)||{fields:{}}).fields.status!==st);
  if(!moving.length)return render();
  if(chg.length&&!await post(q('/api/move'),{ids:chg,status:st}))return poll(true);
  if(!(before&&sel.has(before))){const i=before?rest.indexOf(before):rest.length;  // the order: top = first
    await post(q('/api/order'),{ids:[...rest.slice(0,i),...moving,...rest.slice(i)]})}
  poll(true)}
let keepAf=null;  // the add-task row survives re-renders
const isManual=it=>it.fields.status==='review'&&it.fields.type==='manual';
const NOSETUP='setup not set';
function manualCols(){const ms=items.filter(it=>isManual(it)&&visible(it));
  return PROJ.filter(p=>projOn.has(p)).map(p=>{const g={};
    for(const it of ms.filter(i=>projs(i.fields).includes(p)))(g[it.fields.setup||NOSETUP]??=[]).push(it);
    const keys=Object.keys(g).sort((a,b)=>(a===NOSETUP)-(b===NOSETUP)||a.localeCompare(b,undefined,{numeric:true}));
    return `<section class="col" data-m="${esc(p)}"><h2><span>${badge(p)} manual tests</span><span>${keys.reduce((n,k)=>n+g[k].length,0)}</span></h2><div class="list">`+
      keys.map(k=>`<div class="grp">${esc(k)} · ${g[k].length}</div>`+g[k].sort((a,b)=>(PRI[a.fields.priority]??9)-(PRI[b.fields.priority]??9)).map(card).join('')).join('')+'</div></section>'}).join('')}
function render(){
  if(dragging)return;
  if(!B){$('#board').innerHTML='<div id="empty">No project open. Click <b>+</b> to open a project folder, or start Kanban.bat with one.</div>';$('#panel').classList.remove('open');return}
  const ids=new Set([...items,...view==='arch'?arch.items:[]].map(i=>i.file));for(const s of [...sel])if(!ids.has(s))sel.delete(s);
  const key=c=>c.dataset.st||c.dataset.m||'ms:'+c.dataset.ms;
  const sc={};document.querySelectorAll('.col').forEach(c=>sc[key(c)]=c.lastChild.scrollTop);
  document.querySelectorAll('.ptab').forEach(b=>b.classList.toggle('on',b.dataset.view===view));
  $('.ptab[data-view=manual]').textContent=`Manual tests (${items.filter(it=>isManual(it)&&onBoard(it)).length})`;
  $('.ptab[data-view=arch]').textContent=`Archive (${B.archived.length})`;
  if(view.startsWith('p:')&&!(B.plugins||[]).includes(view.slice(2)))view='board';
  $('#plugtabs').innerHTML=(B.plugins||[]).map(n=>{const d=(PLUG[B.id]||{})[n];return `<button class="ptab${view==='p:'+n?' on':''}" data-view="p:${esc(n)}" title="Plugin ${esc(n)} (plugins/${esc(n)}/ of the board folder)">${esc(d?d.title:n)}</button>`}).join('');
  if(view.startsWith('p:')){plugPage();bar();panel();lastDraw=Date.now();return}
  const af=$('#af'),keep=keepAf||af&&{ty:af.elements.type.value,p:af.elements.priority.value,t:af.elements.tt.value,focus:document.activeElement===af.elements.tt};keepAf=null;
  const fa=document.activeElement,fk=fa?.classList.contains('mfield')&&{id:fa.id,v:fa.value,s:fa.selectionStart};
  $('#board').innerHTML=view==='manual'?manualCols():view==='ms'?msPage():view==='arch'?archPage():COLS.map(([st,name])=>{let all=inCol(st),shown=all,extra='';
    if(st==='done'){if(!doneAll)shown=all.filter(it=>Date.now()-when(it)<DONE_DAYS*864e5);
      extra=`<button data-act="all" title="Done shows the last ${DONE_DAYS} days">${doneAll?'recent':'all '+all.length}</button>`}
    return `<section class="col${folded.has(st)?' folded':''}" data-st="${st}"><h2 data-act="fold" title="Click to fold"><span>${name}</span><span>${extra} ${shown.length}</span></h2><div class="list">${shown.map(card).join('')}</div></section>`}).join('');
  document.querySelectorAll('.col').forEach(c=>c.lastChild.scrollTop=sc[key(c)]||0);
  const fe=fk&&document.getElementById(fk.id);if(fe){fe.value=fk.v;fe.focus();fe.setSelectionRange(fk.s,fk.s)}
  const af2=$('#af');if(af2&&keep){af2.elements.type.value=keep.ty;af2.elements.priority.value=keep.p;af2.elements.tt.value=keep.t;if(keep.focus)af2.elements.tt.focus()}
  const nq=items.filter(i=>i.open_question).length;$('#qn').hidden=!nq;$('#qn').textContent=nq+' open question'+(nq>1?'s':'');
  bar();panel();lastDraw=Date.now()}
function bar(){$('#bar').innerHTML=sel.size&&view!=='ms'?`<b>${sel.size} selected</b> move to:`+COLS.map(([s,n])=>`<button data-to="${s}">${n}</button>`).join('')+'<button data-to="">clear</button>':''}
const targets=()=>sel.size>1?[...sel]:openId?[openId]:[];
const itemOf=id=>items.find(i=>i.file===id)||(view==='arch'?arch.items.find(i=>i.file===id):null);
const IMG=/\.(png|jpe?g|gif|webp|bmp|svg)$/i;
const fileUrl=(it,ro)=>n=>q(`/files/${encodeURIComponent(it.file)}/${encodeURIComponent(n)}`)+(ro?'&ms='+encodeURIComponent(arch.ms):'');
function filesHtml(it,ro){const u=fileUrl(it,ro);
  return `<div class="att"><b>Files</b> `+(it.files||[]).map(n=>`<span class="fi">${IMG.test(n)?`<a href="${u(n)}" target="_blank"><img src="${u(n)}" alt=""></a>`:''}<a href="${u(n)}" target="_blank">${esc(n)}</a>${ro?'':`<button data-detach="${esc(n)}" title="Remove (moves to the board's trash/ folder)">×</button>`}</span>`).join('')+
    (ro?(it.files||[]).length?'':'<span class="mut">none</span>':`<label class="up" title="or drop files onto this panel">+ attach<input type="file" id="upf" multiple hidden></label>`)+'</div>'}
async function upload(files){const id=openId;if(!id||!items.some(i=>i.file===id))return;
  for(const f of files){const r=await fetch(q('/api/attach')+`&id=${encodeURIComponent(id)}&name=${encodeURIComponent(f.name)}`,
      {method:'POST',headers:{'Content-Type':'application/octet-stream','X-Kanban':'1'},body:f});
    if(!r.ok){alert('Failed: '+((await r.json().catch(()=>({}))).error||r.status));break}}
  poll(true)}
function panel(){const p=$('#panel'),multi=sel.size>1,it=itemOf(openId),ro=view==='arch';
  if(!it)openId=null;
  if(!multi&&!it){panelKey='';p.classList.remove('open');return}
  const k=multi?'multi:'+[...sel]:JSON.stringify(it);if(k===panelKey)return;panelKey=k;
  const top=p.scrollTop,draft=$('#cm')?.value||'',focus=document.activeElement?.id==='cm',rv=!multi&&it.fields.status==='review'?' class="rv"':'';
  const acts=ro?'<p class="mut">Archived (read-only): restore it to change it.</p>':`<div class="tb">${tbh()}</div><textarea id="cm" rows="3" placeholder="Comment / question / what is still broken"></textarea><div class="acts">
<button data-a="comment">Add comment</button><button data-a="ask">Ask agent</button>
<button data-a="confirm"${rv}>Confirm fixed</button><button data-a="broken"${rv}>Still broken</button>
<button data-a="cancel">Cancel</button><button data-a="remove">Remove card</button></div>`;
  p.innerHTML=`<button id="x" style="float:right">close</button>`+(multi||ro?'':`<button id="ed" style="float:right;margin-right:4px" title="title, type, projects, priority, status, description">edit</button>`)+(multi?`<h3>${sel.size} selected</h3>${acts}`:
    `<h3>${esc(it.fields.id||it.file)}: ${esc(it.fields.title)}</h3>${acts}<table class="f">`+
    Object.entries(it.fields).map(([k,v])=>`<tr><td>${esc(k)}</td><td>${esc(v)}</td></tr>`).join('')+
    `<tr><td>file changed</td><td>${new Date(it.mtime*1000).toLocaleString()}</td></tr></table>${filesHtml(it,ro)}<div class="md">${md(it.body,{file:fileUrl(it,ro),tasks:!ro,ids:id=>items.some(i=>i.file===id),open:h=>secOpen.get(it.file+'\n'+h)??!(h.toLowerCase()==='log'&&(it.body.split(/^## log[ \t]*\r?$/im)[1]||'').split('\n- ').length>11)})}</div>`+
    (ro?'':`<form id="addtask"><input name="t" placeholder="+ checklist item (Enter)" maxlength="300"></form>`));
  if($('#cm')){$('#cm').value=draft;if(focus)$('#cm').focus()}p.classList.add('open');p.scrollTop=top;hl(p)}
const q=u=>u+'?b='+encodeURIComponent(B.id);
async function post(url,body){
  try{const r=await fetch(url,{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),j=await r.json();
    if(r.ok&&!Object.keys(j.errors||{}).length)return j;alert('Failed: '+JSON.stringify(j.errors||j.error))}
  catch(e){alert('Failed: '+e)}
  return false}
async function doAct(a){const ids=targets(),comment=$('#cm').value;if(!ids.length)return;
  if(['comment','ask','broken'].includes(a)&&!comment.trim())return alert('Write the text in the box first.');
  if(a==='remove'&&!confirm(`Remove ${ids.length} card(s)? The files move to the board's trash/ folder.`))return;
  if(await post(q(a==='remove'?'/api/delete':'/api/move'),{ids,action:a,comment})){$('#cm').value='';if(a==='remove'){openId=null;sel.clear()}}
  poll(true)}
// ---- markdown of descriptions and log lines (input is escaped first, so only the tags made here exist)
const TASK=/^(\s*(?:[-*+]|\d+\.)\s+\[)[ xX](\](?:\s|$))/;
const unesc=s=>s.replace(/&(amp|lt|gt|quot|#39);/g,(_,e)=>({amp:'&',lt:'<',gt:'>',quot:'"','#39':"'"}[e]));
// http(s)/mailto/#anchor as is, other schemes (javascript: ...) refused, the rest = an attachment name of the item
function safeUrl(u,fu){if(/^(https?:|mailto:)/i.test(u)||u[0]==='#')return u;if(/^[a-z][\w+.-]*:/i.test(u)||u.startsWith('//'))return '';
  return fu?esc(fu(unesc(u))):u}
function inline(s,o={}){const keep=[],K=h=>`\x00${keep.push(h)-1}\x00`,fu=o.file;
  s=s.replace(/`([^`]+)`/g,(_,c)=>K(`<code>${c}</code>`))
    .replace(/!\[([^\]]*)\]\(\s*([^)\s][^)]*?)\s*\)/g,(m,a,u)=>(u=safeUrl(u,fu))?K(`<img src="${u}" alt="${a}">`):m)
    .replace(/\[([^\]]+)\]\(\s*([^)\s][^)]*?)\s*\)/g,(m,t,u)=>(u=safeUrl(u,fu))?K(`<a href="${u}" target="_blank" rel="noopener">${t}</a>`):m)
    .replace(/\[([^\]]+)\]\{([^}]+)\}/g,(m,t,a)=>{const st=fmtStyle(a);return st?K(`<span style="${st}">`)+t+K('</span>'):m})
    .replace(/https?:\/\/[^\s<\x00]+/g,u=>{const t=(u.match(/(?:&gt;|&quot;|&#39;|[.,;:!?)\]])+$/)||[''])[0];u=u.slice(0,u.length-t.length);
      return K(`<a href="${u}" target="_blank" rel="noopener">${u}</a>`)+t})
    .replace(/\b[A-Z][A-Za-z0-9]*-\d+\b/g,id=>o.ids?.(id)?K(`<a href="#" data-open="${id}" title="open ${id}">${id}</a>`):id)
    .replace(/\*\*(.+?)\*\*|__(.+?)__/g,(_,a,b)=>`<b>${a??b}</b>`).replace(/~~(.+?)~~/g,'<s>$1</s>')
    .replace(/(^|[^\w*])\*(?!\s)(.+?)\*(?!\w)/g,'$1<i>$2</i>').replace(/(^|\W)_(?!\s)(.+?)_(?!\w)/g,'$1<i>$2</i>');
  while(/\x00\d+\x00/.test(s))s=s.replace(/\x00(\d+)\x00/g,(_,i)=>keep[i]);return s}
// [text]{color:red; background:#ff0; size:large; bold; italic; underline}: only these, values checked
function fmtStyle(a){const COL=/^(#[0-9a-f]{3,8}|[a-z]{3,20})$/i,SZ=/^(small|smaller|large|larger|x-large|xx-large|\d{1,2}(\.\d)?(px|em|%))$/,
  F={bold:'font-weight:bold',italic:'font-style:italic',underline:'text-decoration:underline'},out=[];
  for(const part of a.split(';').map(x=>x.trim()).filter(Boolean)){const [k,v='']=part.split(':').map(x=>x.trim());
    if(F[k]&&!v)out.push(F[k]);else if((k==='color'||k==='background')&&COL.test(v))out.push(`${k}:${v}`);else if(k==='size'&&SZ.test(v))out.push(`font-size:${v}`);else return ''}
  return out.join(';')}
const cells=l=>l.trim().replace(/^\||\|$/g,'').split('|').map(c=>c.trim());
// o.file(name) = url of an attachment; o.tasks: checkboxes of the description can be clicked (data-task = their index);
// o.ids(id): item id that exists (links to it); o.open(heading) false = that section starts folded
function md(src,o={}){const out=[],L=esc(src).split(/\r?\n/),il=s=>inline(s,o);let code=null,lang='',para=[],quote=[],stack=[],task=0,live=!!o.tasks,sec=false;
  const pre=c=>`<pre><button class="cp" title="copy to clipboard">copy</button><code${lang?` class="language-${lang}"`:''}>${c.join('\n')}</code></pre>`;
  const endPara=()=>{if(para.length)out.push('<p>'+il(para.join(' '))+'</p>');para=[]};
  const endQuote=()=>{if(quote.length)out.push('<blockquote>'+quote.map(il).join('<br>')+'</blockquote>');quote=[]};
  const endList=(ind=-1)=>{while(stack.length&&stack.at(-1).ind>ind)out.push(`</li></${stack.pop().t}>`)};
  const end=()=>{endPara();endQuote();endList()};
  for(let i=0;i<L.length;i++){const ln=L[i];let m;
    if(code){if(/^\s*```/.test(ln)){out.push(pre(code));code=null}else code.push(ln);continue}
    if(m=ln.match(/^\s*```\s*([\w+#.-]*)/)){end();code=[];lang=m[1].toLowerCase();continue}
    if(m=ln.match(/^(#{1,6})\s+(.*)/)){end();if(/^##\s+log\s*$/i.test(ln))live=false;const n=Math.min(m[1].length+2,6),k=m[2].trim();
      out.push(`${sec?'</details>':''}<details class="sec" data-sec="${k}"${o.open?.(unesc(k))===false?'':' open'}><summary><h${n}>${il(m[2])}</h${n}></summary>`);sec=true;continue}
    if(/^\s*([-*_])(\s*\1){2,}\s*$/.test(ln)){end();out.push('<hr>');continue}
    if(ln.includes('|')&&/^\s*\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?\s*$/.test(L[i+1]||'')&&L[i+1].includes('-')){end();
      const al=cells(L[++i]).map(c=>c.endsWith(':')?(c.startsWith(':')?'center':'right'):'left'),row=(l,t)=>'<tr>'+cells(l).map((c,j)=>`<${t} style="text-align:${al[j]||'left'}">${il(c)}</${t}>`).join('')+'</tr>';
      let h='<table class="mt"><thead>'+row(ln,'th')+'</thead><tbody>';while(i+1<L.length&&L[i+1].includes('|')&&L[i+1].trim())h+=row(L[++i],'td');out.push(h+'</tbody></table>');continue}
    if(m=ln.match(/^\s*&gt;\s?(.*)/)){endPara();endList();quote.push(m[1]);continue}
    if(m=ln.match(/^(\s*)([-*+]|\d+\.)\s+(.*)/)){endPara();endQuote();const ind=m[1].length,t=/\d/.test(m[2])?'ol':'ul';endList(ind);const top=stack.at(-1);
      if(top&&top.ind===ind&&top.t===t)out.push('</li>');else{if(top&&top.ind===ind)out.push(`</li></${stack.pop().t}>`);out.push(`<${t}>`);stack.push({ind,t})}
      const c=m[3].match(/^\[([ xX])\](?:\s+|$)(.*)/);
      out.push(c?`<li class="task"><input type="checkbox"${live?` data-task="${task++}"`:' disabled'}${c[1]===' '?'':' checked'}> ${il(c[2])}`:'<li>'+il(m[3]));continue}
    if(stack.length&&/^\s+\S/.test(ln)){out.push('<br>'+il(ln.trim()));continue}
    if(!ln.trim()){end();continue}
    endQuote();endList();para.push(ln)}
  if(code)out.push(pre(code));end();if(sec)out.push('</details>');return out.join('')}
// the description's task lines (outside ``` blocks), in the order md() numbers its checkboxes
function taskLines(text){const ls=text.split('\n'),at=[];let f=false;ls.forEach((l,i)=>{if(/^\s*```/.test(l))f=!f;else if(!f&&TASK.test(l))at.push(i)});return [ls,at]}
const secOpen=new Map();  // item id + '\n' + heading -> section open, while the page is open
async function addTask(id,text){const it=items.find(i=>i.file===id);if(!it||!text.trim())return;const [ls,at]=taskLines(descOf(it));
  if(at.length){const l=at.at(-1),m=ls[l].match(/^(\s*(?:[-*+]|\d+\.)\s+)/);ls.splice(l+1,0,`${m[1]}[ ] ${text.trim()}`)}else ls.push(...(ls.join('').trim()?['']:[]),`- [ ] ${text.trim()}`);
  if(await post(q('/api/edit'),{id,values:{description:ls.join('\n')}}))poll(true)}
async function toggleTask(id,n,on){const it=items.find(i=>i.file===id);if(!it)return;const [ls,at]=taskLines(descOf(it));
  if(at[n]!=null){const t=ls[at[n]].replace(TASK,'').trim();ls[at[n]]=ls[at[n]].replace(TASK,`$1${on?'x':' '}$2`);
    await post(q('/api/edit'),{id,values:{description:ls.join('\n')},note:`${on?'checked':'unchecked'} "${t}"`})}poll(true)}
// ---- highlight.js from cdnjs, loaded once when a panel shows code; offline the code stays plain
let hlLoad=null;
function hl(root){const cs=[...root.querySelectorAll('.md pre code:not(.hljs)')];if(!cs.length)return;
  hlLoad=hlLoad||new Promise((ok,no)=>{const x=document.createElement('script');x.src='https://cdnjs.cloudflare.com/ajax/libs/highlight.js/11.9.0/highlight.min.js';
    x.integrity='sha384-F/bZzf7p3Joyp5psL90p/p89AZJsndkSoGwRpXcZhleCWhd8SnRuoYo4d0yirjJp';x.crossOrigin='anonymous';x.onload=ok;x.onerror=no;document.head.append(x)});
  hlLoad.then(()=>cs.forEach(c=>{if(!c.isConnected)return;const l=(c.className.match(/language-(\S+)/)||[])[1];
    if(l&&!hljs.getLanguage(l))c.classList.add('hljs');else hljs.highlightElement(c)}),()=>{})}
// ---- formatting toolbar over the description editor and the comment box (wraps the selection)
// color buttons apply the shown color to the selection; the swatch next to them picks another one (and applies it)
const TBC={color:'#d32f2f',background:'#fff59d'},colBtn=f=>f==='color'?`color:${TBC.color};font-weight:bold;border-bottom:4px solid ${TBC.color}`:`background:${TBC.background};color:#000`;
const tbh=()=>`<button type="button" data-w="**|**" title="bold"><b>B</b></button><button type="button" data-w="*|*" title="italic"><i>I</i></button><button type="button" data-w="~~|~~" title="strikethrough"><s>S</s></button><button type="button" data-w="code" title="code (block if several lines)">&lt;/&gt;</button><button type="button" data-w="[|](https://)" title="link">🔗</button><button type="button" data-w="task" title="checklist">☑</button>
<select data-f="size" title="font size"><option value="">size</option><option>small</option><option>large</option><option>x-large</option><option>xx-large</option></select>
<span class="cg"><button type="button" data-c="color" style="${colBtn('color')}" title="give the selected text this color">Text color</button><input type="color" data-f="color" value="${TBC.color}" title="choose the text color"></span>
<span class="cg"><button type="button" data-c="background" style="${colBtn('background')}" title="give the selected text this background (highlight)">Background</button><input type="color" data-f="background" value="${TBC.background}" title="choose the background color"></span>`;
function wrap(ta,a,b){const s=ta.selectionStart,e=ta.selectionEnd,t=ta.value.slice(s,e)||'text';ta.focus();
  ta.setRangeText(a+t+b,s,e);ta.setSelectionRange(s+a.length,s+a.length+t.length);ta.dispatchEvent(new Event('input'))}
function tbDo(x){const ta=x.closest('.tb')?.nextElementSibling;if(!ta||ta.tagName!=='TEXTAREA')return;const w=x.dataset.w;
  if(x.dataset.c)return wrap(ta,'[',`]{${x.dataset.c}:${TBC[x.dataset.c]}}`);
  if(x.dataset.f){if(!x.value)return;if(x.type==='color')setColor(x.dataset.f,x.value);
    wrap(ta,'[',`]{${x.dataset.f}:${x.value}}`);if(x.tagName==='SELECT')x.value='';return}
  if(w==='task'||w==='code'&&ta.value.slice(ta.selectionStart,ta.selectionEnd).includes('\n')){
    const s=ta.value.lastIndexOf('\n',ta.selectionStart-1)+1,e=ta.selectionEnd,t=ta.value.slice(s,e);ta.focus();
    ta.setRangeText(w==='task'?(t||'item').split('\n').map(l=>'- [ ] '+l).join('\n'):'```\n'+t+'\n```',s,e,'select');return}
  const [a,b]=w==='code'?['`','`']:w.split('|');wrap(ta,a,b)}
function setColor(f,v){TBC[f]=v;document.querySelectorAll(`.tb [data-c="${f}"]`).forEach(b=>b.style.cssText=colBtn(f));
  document.querySelectorAll(`.tb input[data-f="${f}"]`).forEach(i=>i.value=v)}
document.addEventListener('click',e=>{const b=e.target.closest('.tb button');if(b)tbDo(b)});
document.addEventListener('input',e=>{const x=e.target;if(x.matches?.('.tb input[type=color]'))setColor(x.dataset.f,x.value)});
document.addEventListener('change',e=>{if(e.target.closest('.tb')&&e.target.dataset.f)tbDo(e.target)});
document.querySelectorAll('.tb').forEach(x=>x.innerHTML=tbh());
// ---- item links push browser history: back / forward (also the mouse's side buttons) go between the items
function show(id){if(id){sel=new Set([id]);anchor=id;openId=id}else{openId=null;sel.clear()}render()}
window.addEventListener('popstate',e=>{if(e.state&&'open' in e.state)show(e.state.open)});
async function moveTo(st){
  const ids=[...sel].filter(id=>{const it=items.find(i=>i.file===id);return it&&it.fields.status!==st});if(!ids.length)return;
  await post(q('/api/move'),{ids,status:st});poll(true)}
async function poll(force){if(!B)return render();const id=B.id;
  try{const t=await(await fetch(q('/api/items'),{cache:'no-store'})).text(),j=JSON.parse(t);
    if(!B||B.id!==id)return;  // switched tabs meanwhile
    if(j.error){$('#warn').textContent=j.error;return}
    $('#warn').textContent=j.warnings.length?j.warnings.length+' file warning(s)':'';$('#warn').title=j.warnings.join('\n');
    if(force===true||t!==last||Date.now()-lastDraw>60000){last=t;items=j.items;render()}}
  catch(e){$('#warn').textContent='server unreachable';$('#warn').title=''}}
function setBoard(b){if(B)saveQ();$('#q').value=b?qOf(b.id):'';B=b;PROJ=b?b.projects:[];MULTI=PROJ.length>1;projOn=new Set(PROJ);
  items=[];last='';sel.clear();openId=null;anchor=null;panelKey='';
  try{localStorage.setItem('kanban.board',b?b.id:'')}catch(e){}
  document.title=b?b.name+' · Kanban':'Kanban';
  chips();msSelect();tabs();loadPlugins();poll(true)}
function chips(){$('#chips').innerHTML=MULTI?PROJ.map(p=>`<button class="chip${projOn.has(p)?' on':''}" data-p="${esc(p)}" style="background:${pcol(p)}">${esc(p)}</button>`).join(' '):'';
  $('#pjs').innerHTML=PROJ.map((p,i)=>`<span class="pj"><input type="checkbox" name="project" value="${esc(p)}"${i?'':' checked'}> ${esc(p)}</span>`).join('');
  $('#pjl').hidden=!MULTI}
// ---- tabs: one per open project; the server's list is the truth (Kanban.bat adds tabs, other tabs close them)
let boards=[],serverPid=null;
function tabs(){$('#tl').innerHTML=boards.map(b=>`<span class="tab${B&&b.id===B.id?' on':''}" data-b="${esc(b.id)}" title="${esc(b.root)}">${esc(b.name)}<button class="x" data-close="${esc(b.id)}" title="Close tab (the board files stay)">×</button></span>`).join('')}
async function pollBoards(force){
  try{const j=await(await fetch('/api/boards',{cache:'no-store'})).json();
    if(serverPid&&j.pid!==serverPid)return location.reload();  // restarted: load the new page
    serverPid=j.pid;boards=j.boards;$('#ver').textContent='v'+j.version;
    let want=B&&boards.find(b=>b.id===B.id);
    if(j.focus[0]!==focusSeq){if(focusSeq>=0||!want)want=boards.find(b=>b.id===j.focus[1])||want;focusSeq=j.focus[0]}  // opened from Kanban.bat
    if(!want){let saved='';try{saved=localStorage.getItem('kanban.board')}catch(e){}want=boards.find(b=>b.id===saved)||boards[0]||null}
    if((want&&want.id)!==(B&&B.id))return setBoard(want);
    const sig=b=>JSON.stringify([b.milestones,b.current,b.archived,b.versions,b.release_steps,b.projects,b.colors,b.plugins,b.archive]),changed=want&&sig(want)!==sig(B);
    if(want)B=want;tabs();
    if(changed){arch.ms=null;const np=B.projects.filter(p=>!PROJ.includes(p));PROJ=B.projects;MULTI=PROJ.length>1;np.forEach(p=>projOn.add(p));chips();loadPlugins()}
    if(changed||force){msSelect();render()}}
  catch(e){$('#warn').textContent='server not running (start Kanban.bat)';$('#warn').title=''}}
$('#tl').onclick=async e=>{const x=e.target.closest('[data-close]');
  if(x){e.stopPropagation();await post('/api/close',{b:x.dataset.close});if(B&&B.id===x.dataset.close)B=null;return pollBoards()}
  const t=e.target.closest('[data-b]');if(t)setBoard(boards.find(b=>b.id===t.dataset.b))};
$('#add').onclick=async()=>{const d=prompt('Project folder (its board is kept in <folder>\\.tracker, created if missing):');
  if(!d||!d.trim())return;const j=await post('/api/open',{dir:d});if(j&&j.board){await pollBoards();setBoard(boards.find(b=>b.id===j.board.id))}};
$('#stop').onclick=async()=>{if(!confirm('Stop the board server? Start it again with Kanban.bat.'))return;
  await post('/api/stop',{});serverPid=null;document.body.innerHTML='<div id="empty">Board server stopped. Start Kanban.bat to open it again.</div>'};
$('#restart').onclick=async()=>{await post('/api/restart',{});$('#warn').textContent='restarting ...'};
$('#chips').onclick=e=>{const b=e.target.closest('[data-p]');if(!b)return;const p=b.dataset.p;
  projOn.has(p)?projOn.delete(p):projOn.add(p);b.classList.toggle('on');render()};
// search: one per board, remembered in this browser
function qOf(id){try{return localStorage.getItem('kanban.q.'+id)||''}catch(e){return ''}}
function saveQ(){try{localStorage.setItem('kanban.q.'+B.id,$('#q').value)}catch(e){}}
$('#q').oninput=()=>{if(B)saveQ();render()};
// update banner: new commits in this tool's git repo -> pull + restart
async function checkUpdate(force){try{const j=await(await fetch('/api/update'+(force?'?force':''),{cache:'no-store'})).json(),u=$('#upd');
  u.hidden=!j.behind;if(j.behind){u.innerHTML=`Update available (${j.behind} commit${j.behind>1?'s':''})<button id="updb">Update &amp; restart</button>`;u.title=j.log.join('\n')}}catch(e){}}
$('#upd').onclick=async e=>{if(e.target.id!=='updb')return;
  if(!confirm('Download the update (git pull) and restart the board server?'))return;e.target.disabled=true;
  if(await post('/api/update',{})){$('#upd').hidden=true;$('#warn').textContent='updated, restarting ...'}else e.target.disabled=false};
checkUpdate();setInterval(checkUpdate,15*60000);
// type / priority filter: click one in the legend to hide / show it (remembered in this browser)
const loadSet=k=>{try{return new Set(JSON.parse(localStorage.getItem(k)||'[]'))}catch(e){return new Set()}};
const typeOff=loadSet('kanban.typesOff'),priOff=loadSet('kanban.prisOff');
const offOf=x=>x.classList.contains('sw')?[typeOff,'kanban.typesOff']:[priOff,'kanban.prisOff'];
function legend(){document.querySelectorAll('#legend .sw,#legend .pri').forEach(x=>{const t=x.textContent,off=offOf(x)[0].has(t);
  x.classList.toggle('off',off);x.title=off?`${t} hidden: click to show`:`click to hide ${t} items`})}
$('#legend').onclick=e=>{const x=e.target.closest('.sw,.pri');if(!x)return;const t=x.textContent,[set,key]=offOf(x);
  set.has(t)?set.delete(t):set.add(t);try{localStorage.setItem(key,JSON.stringify([...set]))}catch(e){}sel.clear();legend();render()};
legend();
$('#bar').onclick=e=>{const b=e.target.closest('button');if(!b)return;if(b.dataset.to)moveTo(b.dataset.to);else{sel.clear();render()}};
$('#panel').addEventListener('toggle',e=>{const d=e.target;if(d.dataset?.sec!=null&&openId)secOpen.set(openId+'\n'+d.dataset.sec,d.open)},true);
$('#panel').onsubmit=e=>{if(e.target.id!=='addtask')return;e.preventDefault();const t=e.target.elements.t;addTask(openId,t.value);t.value=''};
$('#panel').onclick=e=>{const o=e.target.closest('[data-open]'),cp=e.target.closest('.cp');
  if(o){e.preventDefault();history.replaceState({open:openId},'');history.pushState({open:o.dataset.open},'');show(o.dataset.open)}
  else if(cp)navigator.clipboard.writeText(cp.nextElementSibling.textContent).then(()=>{cp.textContent='copied';setTimeout(()=>cp.textContent='copy',1200)},()=>alert('Copy failed'));
  else if(e.target.id==='x'){openId=null;if(sel.size>1)sel.clear();render()}
  else if(e.target.id==='ed')openForm(items.find(i=>i.file===openId));else if(e.target.dataset.a)doAct(e.target.dataset.a);
  else if(e.target.dataset.detach&&confirm(`Remove ${e.target.dataset.detach}? It moves to the board's trash/ folder.`))
    post(q('/api/detach'),{id:openId,name:e.target.dataset.detach}).then(()=>poll(true))};
$('#panel').onchange=e=>{if(e.target.id==='upf')upload([...e.target.files]);else if(e.target.dataset.task)toggleTask(openId,+e.target.dataset.task,e.target.checked)};
$('#panel').ondragover=e=>{if(e.dataTransfer.types.includes('Files')&&view!=='arch')e.preventDefault()};
$('#panel').ondrop=e=>{if(!e.dataTransfer.files.length)return;e.preventDefault();upload([...e.dataTransfer.files])};
// ---- plugins: <board>/plugins/<name>/tab.js calls Kanban.tab({title, render(el,k), update(k)}) (README: Plugins)
const PLUG={},plugTried=new Set();
window.Kanban={version:1,tab(def){const s=document.currentScript,b=s&&s.dataset.b,n=s&&s.dataset.name;
  if(!b||!def||typeof def.render!=='function')return console.error('Kanban.tab({title, render(el,k)}): call it while tab.js loads');
  (PLUG[b]??={})[n]={title:n,...def,name:n};if(B&&B.id===b)render()}};
function loadPlugins(){if(!B)return;for(const n of B.plugins||[]){const k=B.id+'/'+n;if(plugTried.has(k))continue;plugTried.add(k);
  const s=document.createElement('script');s.src=`/plugins/${encodeURIComponent(n)}/tab.js?b=${encodeURIComponent(B.id)}`;s.dataset.b=B.id;s.dataset.name=n;
  s.onerror=()=>console.error(`plugin ${n}: tab.js did not load`);document.head.appendChild(s)}}
const kctx=d=>({board:B,items,esc,card,md,version:1,
  api:async(path,body)=>{const r=await fetch(q(`/api/plugin/${encodeURIComponent(d.name)}/${path}`),body===undefined?{cache:'no-store'}:
    {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)}),j=await r.json();if(!r.ok)throw new Error(j.error||r.status);return j},
  post:(path,body)=>post(q(path),body),refresh:()=>poll(true),open:id=>{sel=new Set([id]);anchor=id;openId=id;render()},
  url:path=>q(`/plugins/${encodeURIComponent(d.name)}/${path}`)});
function plugPage(){const n=view.slice(2),d=(PLUG[B.id]||{})[n],host=$('#board > .plugin'),key=B.id+'/'+n;
  if(!d){$('#board').innerHTML='<div id="empty">Loading the plugin …</div>';return}
  try{if(host&&host.dataset.p===key)return d.update&&d.update(kctx(d));
    $('#board').innerHTML=`<div class="plugin" data-p="${esc(key)}"></div>`;d.render($('#board > .plugin'),kctx(d))}
  catch(e){console.error(e);$('#board').innerHTML=`<div id="empty">Plugin ${esc(n)} failed: ${esc(e.message||e)}</div>`}}
// one dialog for new and edit; edit sends only what the user changed, so concurrent agent changes survive
let editId=null,editOrig=null;
const EDIT_KEYS=['title','type','priority','status','setup','milestone','description'];
function openForm(it){const f=$('#nf');if(it||editId)f.reset();editId=it?it.file:null;
  $('#nd').classList.toggle('editing',!!it);$('#nh').textContent=it?`Edit ${it.fields.id||it.file}`:'New item';$('#nsub').textContent=it?'Save':'Create';
  if(it){const x=it.fields;editOrig={description:descOf(it),project:projs(x)};
    if(x.milestone&&!B.milestones.includes(x.milestone))f.elements.milestone.add(new Option(x.milestone+' (not in the list)',x.milestone));
    for(const k of EDIT_KEYS)if(k!=='description')editOrig[k]=x[k]||'';
    for(const k of EDIT_KEYS)f.elements[k].value=editOrig[k];
    f.querySelectorAll('[name=project]').forEach(c=>c.checked=editOrig.project.includes(c.value))}
  else f.elements.milestone.value=view==='ms'?msPick():B.current||''
  $('#nd').showModal()}
$('#new').onclick=()=>openForm(null);
document.querySelector('.ptabs').onclick=e=>{const b=e.target.closest('[data-view]');if(b)setView(b.dataset.view)};
$('#ncancel').onclick=()=>$('#nd').close();
$('#nf').onsubmit=async e=>{e.preventDefault();const f=e.target,fd=new FormData(f),v=Object.fromEntries(fd),ps=fd.getAll('project');
  if(!ps.length)return alert('Check at least one project.');
  if(editId){const o=editOrig,vals={};
    for(const k of EDIT_KEYS)if(v[k].trim()!==o[k].trim())vals[k]=v[k];
    if(ps.length!==o.project.length||ps.some(p=>!o.project.includes(p)))  // keep the old order: first = id prefix
      vals.project=[...o.project.filter(p=>ps.includes(p)),...ps.filter(p=>!o.project.includes(p))];
    if(Object.keys(vals).length&&!await post(q('/api/edit'),{id:editId,values:vals}))return;
    $('#nd').close();return poll(true)}
  const j=await post(q('/api/create'),{...v,project:ps,queue:f.queue.checked});if(!j)return;
  f.reset();$('#nd').close();await poll(true);openId=j.id;sel=new Set([j.id]);anchor=j.id;render()};
document.onkeydown=e=>{if(e.key!=='Escape'||$('#nd').open||$('#rd').open)return;if(openId&&sel.size<2)openId=null;else sel.clear();render()};
const board=$('#board');
board.onclick=e=>{if(e.target.closest('form,select,input')||view.startsWith('p:')&&!e.target.closest('.card'))return;
  const ma=e.target.closest('[data-mact]');if(ma)return msAct(ma.dataset.mact,ma.closest('[data-ms]')?.dataset.ms??'');
  const mi=e.target.closest('.mi');if(mi){setPick(view==='arch'?'asel':'msel',mi.dataset.ms);sel.clear();openId=null;return render()}
  const a=e.target.closest('[data-act]');
  if(a){const st=a.closest('.col').dataset.st;const fs=view==='ms'?msFolded:folded;if(a.dataset.act==='all')doneAll=!doneAll;else fs.has(st)?fs.delete(st):fs.add(st);return render()}
  const c=e.target.closest('.card');if(!c){sel.clear();anchor=null;return render()}
  const id=c.dataset.id,order=[...c.parentNode.children].map(x=>x.dataset.id);
  if(e.shiftKey&&order.includes(anchor)){if(!e.ctrlKey&&!e.metaKey)sel.clear();
    const i=order.indexOf(anchor),j=order.indexOf(id);order.slice(Math.min(i,j),Math.max(i,j)+1).forEach(x=>sel.add(x));return render()}
  if(e.ctrlKey||e.metaKey){sel.has(id)?sel.delete(id):sel.add(id);anchor=id;return render()}
  sel=new Set([id]);anchor=id;openId=id;render()};
board.ondragstart=e=>{const c=e.target.closest('.card'),md=!c&&e.target.closest('.mnav .mi[draggable]');
  if(md){msDrag=md.dataset.ms;e.dataTransfer.setData('text/plain',msDrag);e.dataTransfer.effectAllowed='move';dragging=true;return}
  if(!c)return;
  if(!sel.has(c.dataset.id)){sel=new Set([c.dataset.id]);anchor=c.dataset.id;document.querySelectorAll('.card.sel').forEach(x=>x.classList.remove('sel'));c.classList.add('sel')}
  e.dataTransfer.setData('text/plain',[...sel].join(','));e.dataTransfer.effectAllowed='move';dragging=true;bar()};
function dropAt(e){if(!dragging)return null;
  if(msDrag!==null){const t=e.target.closest('.mnav .mi');if(!t||t.dataset.ms===msDrag)return null;  // a milestone takes the dropped-on one's place
    const o=B.milestones,i=o.indexOf(msDrag),j=t.dataset.ms?o.indexOf(t.dataset.ms):o.length;
    return{el:t,go:()=>msAct('before',msDrag,j>i?o[j+1]||'':o[j])}}const mi=e.target.closest('.mi');if(mi)return{el:mi,go:()=>setMilestone(mi.dataset.ms)};
  const mc=view==='ms'&&e.target.closest('.mcols .col');if(mc){const c=e.target.closest('.card');return{el:c||mc,go:()=>msDrop(mc.dataset.st,c&&c.dataset.id)}}
  const col=e.target.closest('.col[data-st]');return col&&{el:col,go:()=>moveTo(col.dataset.st)}}
board.ondragover=e=>{const t=dropAt(e);if(!t)return;e.preventDefault();
  document.querySelectorAll('.over').forEach(x=>x!==t.el&&x.classList.remove('over'));t.el.classList.add('over')};
board.ondrop=e=>{const t=dropAt(e);if(!t)return;e.preventDefault();t.go();dragging=false;msDrag=null};
board.onchange=e=>{const mf=e.target.closest('.mfield');if(mf){const m=mf.closest('[data-ms]').dataset.ms,v=mf.value.trim();
    if(mf.id==='mvr')return msAct('version',m,v);if(!v||v===m){mf.value=m;return}return msAct('rename',m,v)}
  if(e.target.id!=='mto'||!e.target.value)return;
  if(!sel.size){e.target.value='';return alert('Select cards first (click, Ctrl/Shift+click).')}unarch(e.target.value==='-'?'':e.target.value)};
board.onsubmit=async e=>{if(e.target.id!=='af')return;e.preventDefault();const f=e.target.elements,t=f.tt.value.trim();if(!t)return;
  const j=await post(q('/api/create'),{type:f.type.value,priority:f.priority.value,title:t,project:[PROJ[0]],
    milestone:e.target.closest('[data-ms]').dataset.ms,queue:true,description:''});
  if(!j)return;keepAf={ty:f.type.value,p:f.priority.value,t:'',focus:true};  // new tasks go to the end of the order
  await post(q('/api/order'),{ids:[...[...document.querySelectorAll('.mcols .card')].map(c=>c.dataset.id),j.id]});poll(true)};
board.ondragend=()=>{dragging=false;msDrag=null;render()};
pollBoards();setInterval(pollBoards,3000);setInterval(poll,3000);
</script></body></html>"""

if __name__ == "__main__":
    main()
