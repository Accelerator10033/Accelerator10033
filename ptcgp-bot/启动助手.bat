@echo off
title PTCG Pocket 自动日常助手
cd /d "%~dp0"

rem 使用 pythonw.exe 启动（GUI 子系统，不弹出黑色控制台窗口）
set PYW=
if exist "%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe" (
  set PYW="%LOCALAPPDATA%\Programs\Python\Python313\pythonw.exe"
)
if not defined PYW (
  for /f "delims=" %%i in ('where pythonw') do set PYW=%%i
)
if not defined PYW (
  echo [错误] 未找到 pythonw.exe，请确认已安装 Python。
  pause
  exit /b 1
)

rem 带参数（一键清日常传入 --autorun）：同步等待助手退出并透传退出码，
rem 让调度方（DailyRunner）能据此判定成功/失败；
rem 无参数（直接双击）：仍用 start 非阻塞启动，不留黑框。
if "%~1"=="" (
  start "" %PYW% main.py
  exit /b 0
)
%PYW% main.py %*
exit /b %ERRORLEVEL%
