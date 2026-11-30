# Claude Kanban Board

A kanban board for any project you build with Claude: one Python file, standard library only (Python 3.9+),
nothing to install.

- **The board is plain files.** A board folder holds:
  - `tracker.json`: name, id prefixes, colors, milestones, file schema
  - `README.md`: the rules for agents
  - `items/<ID>.md`: one file per item
  - `files/<ID>/`: attachments
  - `archive/<milestone>.zip`: finished milestones
  - `plugins/<name>/`: custom tabs
  - `trash/`
- **One browser tab, one sub-tab per board.** One server (http://127.0.0.1:8740) shows every open board as a
  tab. Starting `Kanban.bat` again never starts a second server: it adds the tab to the running one. Open tabs
  and board names are remembered per machine in `~/.claude-kanban.json`.
- **Stop / Restart** at the top right. Restart also loads a changed `kanban.py`, and the page reloads itself.
- **An MCP server** for Claude Code: `list_items`, `get_item`, `add_item`, `update_item`, `add_log`,
  `attach_file`, `list_milestones`, `release_steps`, `activate_milestone`, `open_board`, plus the workflow
  rules as server instructions.

## Install and update (git)

```bat
git clone <this repo> E:\Tools\ClaudeKanbanBoard
E:\Tools\ClaudeKanbanBoard\Kanban.bat
```
To update: `git pull`, then **Restart** on the board. Boards live outside this repo (in the projects or in
a shared folder), so pulling never touches them. Plugins live in the board folders too.

**File schema.** `tracker.json` has a `"schema"` number. When a newer `kanban.py` changes the folder layout,
it upgrades a board the first time it opens it. Upgrades only go forward. A board saved by a newer
`kanban.py` is refused with "update it (git pull)".

## Boards: one project or several

**One project (default).** The board is `<project>/.tracker/`. It's created when you first open the
project (`Kanban.bat <project folder>`, or **+** in the tab bar). It takes the folder name as its name and the
initials as its id prefix (`ClaudeKanbanBoard` → `CKB-1`).

**Shared board (several projects).** Put the board in a shared folder, outside any project:
```bash
python kanban.py --dir D:\Boards\Mods init --name "Mods" --prefix MU
```
An empty or new folder becomes the board itself, while an existing project folder gets a `.tracker/`. The
name is registered on this machine, so agents and commands can say `--board "Mods"`. Then add each project,
**from inside that project's folder** (or tell Claude in that project: *"use the kanban board Mods as
project BS, color #2e7d32"*):
```bash
python E:/Tools/ClaudeKanbanBoard/kanban.py --board "Mods" join BS --color "#2e7d32"
```
`join` does the following:
- adds the id prefix and color to the board
- writes the project's `.mcp.json` (MCP server `kanban`, `--board "Mods" ... --as BS`)
- adds a line to the project's `CLAUDE.md`

Restart Claude Code in that project afterwards. Its agent then works as BS: `list_items` shows BS items
(`project: "all"` shows everyone's), and new items get `BS-<n>`. On the board, each project has a colored
chip to filter by, and an item can belong to several projects. To change a color, run `join` again
(`--no-wire` only changes the board).

On another machine, open the shared folder once (`Kanban.bat D:\Boards\Mods`, or `init` there) so it knows
the name.

## Pages and milestones

Page tabs: **Milestones**, **Board**, **Manual tests**, **Archive**, then plugin tabs.

**Milestones.** The list on the left shows the milestones with their target version and progress. The
**active** one is on top, and the **next** one follows. **Unplanned** at the bottom holds the items without a
milestone. Click a milestone to open its editor:
- **Add tasks:** type, priority, title, Enter.
- **Columns:** Inbox and To process are open; the other status columns are folded.
- **Order tasks:** drag them within a column; the top one is served first.
- **Change status:** drag a task to another column.
- **Move tasks:** drag them onto another milestone on the left.
- **Buttons:** Activate, Rename, Version, Release, ▲▼, Remove (its items become unplanned).

**Release steps** records how Claude changes the project's version (`{version}` = placeholder). Claude also
writes them when you tell it how releases work (`release_steps`).

**Board** shows the active milestone and the unplanned items. Click a type or priority in the legend to hide
or show it.

**Activate** (on the next milestone):
- The active milestone is archived with its finished items, the finished unplanned ones included.
- Its open items move to the new milestone.
- The new milestone's inbox items go to *To process*.

Claude activates only when you ask. **Release** queues the task "Release 1.2.0 (milestone …)" with the steps.

**Archive.** An archived milestone is stored as `archive/<milestone>.zip`, with its items and their
attachments. Select cards there to **Restore to board** or **Move to** another milestone, or use **Restore
milestone** to bring the whole milestone back. Archived items are read-only, but `get_item` / `show` still
finds them, and their ids are never reused.

**Attachments.** In an item's panel, use **+ attach** or drop files onto the panel: logs, screenshots, any
file up to 50 MB. Images show as thumbnails. **×** moves a file to `trash/`. Agents use `attach_file` (CLI:
`attach ID FILE...`), and `get_item` lists the files with their paths.

Types: bug, issue, task, feature, research, design, manual.

## Connect Claude Code (MCP)

In a project with its own board, run `python kanban.py --dir .tracker join <PREFIX>` (it writes `.mcp.json`
and the `CLAUDE.md` line), or by hand:
```bash
claude mcp add kanban -s project -- python E:/Tools/ClaudeKanbanBoard/kanban.py --dir .tracker mcp --as claude
```
`open_board` (CLI: `open`) starts the server in the background if it isn't running and shows the board. Without
MCP, agents use the CLI: `python kanban.py --dir .tracker|--board NAME list|show|add|set|log|attach ...`
(`-h` per command).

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
  update(k) {}                        // optional: the board's items changed (every few seconds at most)
})
```
`k` gives the tab:
- `k.board`: name, projects, colors, milestones, current
- `k.items`: all items, each `{file, fields, body, files}`
- `k.api(path)`: GET to the plugin's server.py; `k.api(path, body)`: POST JSON. Both return the JSON answer
  and throw on an error.
- `k.post('/api/move', {ids, status})`: the board's own API. Also available: `/api/create`, `/api/edit`,
  `/api/order`, `/api/milestones`.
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

Edits to `server.py` take effect on the next call. Edits to `tab.js` take effect when the page reloads.

Compatibility: the API version (`Kanban.version`, `api.version`) only goes up when existing members change.
New members can appear without a version change. When a plugin breaks after an update, ask Claude to update
it.

Plugins run with your user rights, like `kanban.py` itself. Only use plugins you or Claude wrote.

## Workflow

The columns are Inbox → To process (`queued`) → Working → Testing → Waiting → Review → Done / Rejected.
- Agents log what they find to the Inbox.
- You approve items by moving them to *To process*, and only those get worked on.
- Agents can't set `queued` or `rejected` unless they quote your request.
- In the item panel you can comment, **Ask agent** (the agents answer in the log), use **Confirm fixed** /
  **Still broken**, edit, attach files, or remove the item.
- Items of type `manual` are listed under **Manual tests**, grouped by setup.

`python kanban.py --selftest` runs the self-check.
