@echo off
rem The big red button: commit and push every git project in the folder above this one.
rem Double-click it (or the desktop shortcut that "Put on desktop.bat" makes).
cd /d "%~dp0"
set "PYW=%USERPROFILE%\.conda\envs\servellm\pythonw.exe"
if exist "%PYW%" goto run
for %%P in (pythonw.exe pyw.exe) do (
  where %%P >nul 2>nul && (set "PYW=%%P" & goto run)
)
echo Couldn't find Python. Install it from python.org, then try again.
pause
exit /b 1
:run
start "" "%PYW%" "%~dp0push_button.py"
