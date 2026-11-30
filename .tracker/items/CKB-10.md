---
id: CKB-10
title: Shared board: init in a shared folder, join a second project
type: manual
project: CKB
priority: high
milestone: v1.0
status: review
waiting_on:
links:
setup: windows browser
commit:
found: 2026-11-30
updated: 2026-11-30 20:30
---
python kanban.py --dir D:\Boards\Test init --name Test --prefix AA; in another project folder: python kanban.py --board Test join BB --color "#2e7d32". Check .mcp.json + CLAUDE.md there, the colored chips on the board, and that a Claude session in that project sees only BB items.

## Log
- 2026-11-30 20:30 claude: created
