@echo off
rem Makes a "Push button" shortcut with a red button icon on your desktop.
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0make_shortcut.ps1"
pause
