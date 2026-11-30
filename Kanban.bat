@echo off
rem Open the kanban board in the browser.
rem   Kanban.bat                    open the board with last time's project tabs
rem   Kanban.bat <project folder>   also open that project as a tab (or drag the folder onto this file)
rem One server for all projects: if it is already running, this only adds the tab / reopens the browser tab.
rem Stop or restart the server with the buttons at the top right of the page.
if "%~1"=="" (
  start "" pythonw "%~dp0kanban.py"
) else (
  start "" pythonw "%~dp0kanban.py" --dir "%~1"
)
