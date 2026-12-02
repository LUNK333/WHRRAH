@echo off
rem Double-click to launch WHRRAH (or drag a .csv/.xrk log onto this file).
rem Uses the first installed Python that has WHRRAH's requirements.
setlocal
set "SCRIPT=%~dp0WHRRAH.py"
for %%V in (3.15 3.14 3.13 3.12 3.11 3.10 3.9) do (
  py -%%V -c "import PyQt6, cv2, av, telemetry_parser" >nul 2>&1 && (
    start "" pyw -%%V "%SCRIPT%" %*
    exit /b
  )
)
echo Couldn't find a Python with WHRRAH's requirements installed.
echo Install them with:  py -m pip install -r "%~dp0..\requirements.txt"
pause
