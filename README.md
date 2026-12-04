# Claude Kanban Board

A kanban board for projects you build with Claude. You watch and steer it in the browser; Claude agents
read and update it through an MCP server (or a CLI). One Python file, standard library only (Python 3.9+),
nothing to install: clone the repo and run it.

![The board: two projects (SB, WF) on one board, items by status](docs/board.png)

![Milestones: the active milestone's tasks in order, the next one below](docs/milestones.png)

## What the board can do

- **Columns / workflow:** Inbox → To process (`queued`) → Working → Testing → Waiting → Review → Done /
  Rejected. Agents log what they find into the Inbox; you approve items by moving them to *To process*, and
  only those get worked on. Agents can't set `queued` / `rejected` unless they quote your request.
- **Item panel:** comment, **Ask agent** (agents answer in the log), **Confirm fixed** / **Still broken**,
  edit, attach files (drop them onto the panel, images show as thumbnails), remove (goes to `trash/`).
- **Types:** bug, issue, task, feature, research, design, manual. Priorities: critical, high, medium, low.
  Click a type or priority in the legend to hide / show it.
- **Milestones** (tab *Milestones*): the active one on top, the next one below it. Per milestone: add
  tasks, order them by dragging (top = done first), drag them between status columns or onto another
  milestone, set the version it ends with, queue its **Release** task, **Activate** the next milestone.
- **Release steps:** how a project changes its version (`{version}` = placeholder). Claude records them when
  you tell it how releases work, and fills them into each release task.
- **Archive:** activating a milestone archives the old one as `archive/<milestone>.zip` (items +
  attachments). Archived items can be viewed, restored to the board or moved to another milestone.
- **Manual tests** tab: items of type `manual` (checks only you can do), grouped by setup.
- **Several projects per board:** each project has its own id prefix (`BS-12`, `MU-3`) and color; filter by
  project with the colored chips. Boards have names, so an agent can be told "use board Mods".
- **Plugins:** custom tabs per board (e.g. a "Ports" overview), see [Plugins](#plugins-custom-tabs).
- **One server, one browser tab:** http://127.0.0.1:8740 shows every open board as a sub-tab. Starting it
  again never starts a second server; it only adds the tab. **Stop** / **Restart** at the top right
  (Restart also loads a changed `kanban.py`).

## Files

A board is a folder:

| Path | Content |
|---|---|
| `tracker.json` | name, id prefixes, colors, milestones, versions, release steps, file `schema`, `tool` (this repo's URL) |
| `README.md` | the rules for agents (generated); starts with this repo's URL, so an agent on a machine without the tool can tell the user where to get it |
| `items/<ID>.md` | one item: frontmatter, description, `## Log` |
| `files/<ID>/` | attachments |
| `archive/<milestone>.zip` | finished milestones |
| `plugins/<name>/` | custom tabs |
| `trash/` | removed items and attachments |

The board folder is either `<project>/.tracker/` (a board for one project) or any shared folder (a board for
several projects). Per machine, `~/.claude-kanban.json` remembers the open tabs and the board names.

`tracker.json` has a `"schema"` number. A newer `kanban.py` upgrades older boards automatically when it
opens them (forward only); a board written by a newer `kanban.py` is refused with "update it (git pull)".

## Install and update

```bat
git clone <this repo> E:\Tools\ClaudeKanbanBoard
E:\Tools\ClaudeKanbanBoard\Kanban.bat                 :: open the board (last time's tabs)
E:\Tools\ClaudeKanbanBoard\Kanban.bat <folder|name>   :: also open a project's / shared board
```
Update: the page checks this repo's remote (`git fetch`, at most every 10 minutes) and shows **Update
available** at the top right when there are new commits (hover: what changed). **Update & restart** runs
`git pull --ff-only` and restarts the server. By hand: `git pull`, then **Restart**. Boards and plugins live
outside this repo.

## Setting up a board (instructions for Claude)

When the user asks you to use this kanban board for a project, do the following. `KANBAN` is the absolute
path of the `kanban.py` next to this README (use forward slashes). Run the commands from the project's root
folder; ask the user only what you can't decide yourself.

1. **Decide which board.**
   - *The user names a board* ("use board Mods"): run `python KANBAN --board "Mods" list --project all`.
     If it says "no board named ...", ask the user for the board's folder and register it with
     `python KANBAN --dir "<folder>" init` (an existing board is not changed, only registered).
   - *The user wants a new shared board* (several projects, files outside the projects): ask for the folder
     and name, then `python KANBAN --dir "<shared folder>" init --name "<Name>" --prefix <PREFIX>`.
   - *Otherwise* the project gets its own board in `.tracker/`:
     `python KANBAN --dir .tracker init --name "<Project name>" --prefix <PREFIX>`.
2. **Pick the id prefix** for this project: 2-4 capital letters from its name (`ShopBackend` → `SB`),
   unique on the board (`list --project all` and `tracker.json` show the existing ones). Use the user's
   choice if they gave one, also for the color (`#rrggbb`).
3. **Join the board** (adds the prefix and color, writes this project's `.mcp.json` server `kanban` and a
   line in `CLAUDE.md`):
   - shared board: `python KANBAN --board "<Name>" join <PREFIX> --color "#rrggbb"`
   - own board: `python KANBAN --dir .tracker join <PREFIX> --color "#rrggbb"`
4. **Show it:** `python KANBAN --board "<Name>" open` (or `--dir .tracker open`): starts the server in the
   background if needed and opens the browser.
5. **Tell the user** to restart Claude Code in this project so the MCP server `kanban` loads. From then on
   the board's rules arrive as MCP server instructions; they are also in the board folder's `README.md`.
   Commit `.mcp.json` and `CLAUDE.md` if the user wants that; a `.tracker/` board can be committed with
   the project or added to `.gitignore`, as the user prefers.

To check: `python KANBAN --board "<Name>" list` shows this project's open items (empty for a new board).

## Using the board as an agent

With the MCP server: `list_items`, `get_item`, `add_item`, `update_item`, `add_log`, `attach_file`,
`list_milestones`, `release_steps`, `activate_milestone`, `edit_milestone` (add, rename, version, reorder,
remove, restore, queue the release), `order_items`, `open_board`. On a shared board you act as your
project's prefix: `list_items` shows your items (`project: "all"` shows everyone's), `add_item` uses your
prefix.

Without MCP, the same through the CLI (`-h` per command):
```bash
python KANBAN --board "Mods" list [--status review waiting] [--questions] [--milestone all] [--project all]
python KANBAN --board "Mods" add bug high "Login fails after reset" --as BS --body - <<'EOF'
What happens, where (file:line), how to reproduce, what was ruled out.
EOF
python KANBAN --board "Mods" set BS-12 --status working --as BS
python KANBAN --board "Mods" set BS-12 --status done --commit abc123 -m "tests green" --as BS
python KANBAN --board "Mods" log BS-12 "ANSWER: only on Windows" --as BS
python KANBAN --board "Mods" attach BS-12 build.log screenshot.png --as BS
python KANBAN --board "Mods" show BS-12          # also archived items; lists attachments with paths
python KANBAN --board "Mods" milestones
python KANBAN --board "Mods" milestone add v2.0 2.0.0 --user-request "plan v2" --as BS   # only on request
python KANBAN --board "Mods" order BS-3 BS-1 BS-7   # the user's order, top first
python KANBAN --board "Mods" release-steps [--set -]
```
(`--dir .tracker` instead of `--board` for a project's own board.) The rules in short: work only queued
items of the active milestone (and unplanned ones) in the listed order; move the status as you go; log new
findings to the Inbox instead of fixing them on the side; answer `QUESTION:` log lines with `ANSWER:`;
activate milestones and set `queued` / `rejected` only on the user's request. The full rules are in each
board's `README.md`.

## Plugins (custom tabs)

A plugin adds a tab next to Archive for one board, e.g. a "Ports" tab that shows the branches of a project
and their porting state. It lives in the board folder, not in this repo:

```
<board>/plugins/<name>/tab.js      required: the tab (runs in the page)
<board>/plugins/<name>/server.py   optional: a JSON API for the tab (runs in the server, may use git etc.)
<board>/plugins/<name>/...         other files, served at k.url('file')
```

**tab.js** registers the tab when it loads:
```js
Kanban.tab({
  title: 'Ports',
  async render(el, k) {               // once, when the tab is opened; el = the page area
    const j = await k.api('branches') // GET /api/plugin/<name>/branches -> server.py
    el.innerHTML = j.rows.map(r => `<div>${k.esc(r.branch)}: ${k.esc(r.state)}</div>`).join('')
  },
  update(k) {}                        // optional: called when the board re-renders (items changed)
})
```
`k` gives the tab:
- `k.board`: name, projects, colors, milestones, current
- `k.items`: all items, each `{file, fields, body, files}`
- `k.api(path)`: GET to the plugin's server.py; `k.api(path, body)`: POST JSON. Both return the JSON answer
  and throw on an error.
- `k.post('/api/move', {ids, status})`: the board's own API. Also: `/api/create`, `/api/edit`, `/api/order`,
  `/api/milestones`.
- `k.card(item)`: a card; clicking it opens the item panel
- `k.open(id)`: opens an item's panel
- `k.refresh()`: reloads the items
- `k.esc` (escape text), `k.md` (markdown to HTML), `k.url(file)`, `k.version` (1)

**server.py** answers the tab's `k.api` calls:
```python
def handle(api, method, path, query, body):   # method 'GET'/'POST', path after /api/plugin/<name>/
    if path == "branches":
        return {"rows": [{"branch": "1.21", "state": "tested"}]}
    raise ValueError("unknown path")           # -> HTTP 400 {"error": ...}
```
`api` gives the server side:
- `api.version` (1), `api.root` (the board folder), `api.dir` (the plugin folder)
- `api.board()`, `api.items()`
- `api.create(project, type, priority, title, description="", queue=False, milestone="")`
- `api.update(id, status=None, comment="", **fields)`, `api.log(id, text)`
- `api.data()` / `api.save(obj)`: the plugin's own `data.json`

Edits to `server.py` take effect on the next call; edits to `tab.js` when the page reloads. The API version
(`Kanban.version`, `api.version`) only goes up when existing members change; new members can appear without
it. When a plugin breaks after an update, Claude updates it. Plugins run with the user's rights, like
`kanban.py` itself: only use plugins you or Claude wrote.

## Self-check

`python kanban.py --selftest`
