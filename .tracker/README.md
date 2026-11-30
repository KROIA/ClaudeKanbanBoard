# Project tracker

Kanban board "Claude Kanban Board" (E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/.tracker). The user watches it in the browser; agents use the MCP tools
(`list_items`, `get_item`, `add_item`, `update_item`, `add_log`, `attach_file`, `list_milestones`,
`release_steps`, `activate_milestone`, `open_board`) or the CLI:

```bash
python "E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/kanban.py" --dir .tracker list [--status review waiting] [--questions] [--project all]
python "E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/kanban.py" --dir .tracker add bug high "Login fails after password reset" --as claude --body - <<'EOF'
What happens, where (file:line), how to reproduce, what was ruled out.
EOF
python "E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/kanban.py" --dir .tracker set XX-12 --status working --as claude
python "E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/kanban.py" --dir .tracker set XX-12 --status done --commit abc123 -m "tests green" --as claude
python "E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/kanban.py" --dir .tracker log XX-12 "ANSWER: only on Windows" --as claude
python "E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/kanban.py" --dir .tracker attach XX-12 build.log screenshot.png --as claude
```

Items are `items/<ID>.md` (frontmatter + description + `## Log`); edit the description by hand if needed,
keep the frontmatter intact. Use the CLI/MCP for status changes: it keeps `updated:` and the log in sync.
Attachments are in `files/<ID>/`, finished milestones in `archive/<milestone>.zip`.

Several projects can share this board, each with its own id prefix and color. To add a project, run in its
folder: `python "E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/kanban.py" --dir .tracker join PREFIX --color "#2e7d32"` (writes the project's `.mcp.json` and a
`CLAUDE.md` line; restart Claude Code there). Its agent then works as PREFIX.

Custom tabs are plugins in `plugins/<name>/` of this folder: see the Plugins section of E:/Dokumente/ClaudeCode/ClaudeKanbanBoard/README.md.

## Rules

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
   (CLI: release-steps --set -), {version} as the placeholder. activate_milestone only on the user's request.
9. The user watches the board in the browser (one server for all projects, http://127.0.0.1:8740). When they
   want to see it, or it doesn't seem to run, call open_board (CLI: open): it starts the server if needed.
10. Attach logs, screenshots and other files to an item with attach_file (CLI: attach); get_item lists an
   item's files with their paths. Finished milestones are archived as zips; get_item still finds their items.
11. Custom tabs (e.g. a project-specific overview) are plugins in the board folder's plugins/<name>/; build or
   update one when the user asks (how: the Plugins section of the kanban README named in the board README).
