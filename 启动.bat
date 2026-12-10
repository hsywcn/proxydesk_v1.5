@echo off
cd /d "%~dp0"
python proxydesk_tk.py
if errorlevel 1 pause
