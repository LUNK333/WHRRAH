@echo off
rem Drag a folder of videos onto this file, or double-click and pick one.
setlocal
set "SCRIPT=%~dp0source\video_compress.py"
for %%V in (3.15 3.14 3.13 3.12 3.11 3.10 3.9) do (
  py -%%V -c "import PyQt6, telemetry_parser" >nul 2>&1 && (
    start "" pyw -%%V "%SCRIPT%" %*
    exit /b
  )
)
echo Couldn't find a Python with WHRRAH's requirements installed - see README.md.
pause
