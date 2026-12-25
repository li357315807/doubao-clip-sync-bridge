@echo off
chcp 65001 >nul
cd /d "%~dp0"
python doubao_bridge.py --install-autostart
pause
