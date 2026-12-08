@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动琴谱识别与钢琴播放软件...
".venv\Scripts\python.exe" run.py
pause
