@echo off
chcp 65001 >nul
setlocal
set "PY=C:\Users\boyan\AppData\Local\Programs\Python\Python311\pythonw.exe"
if not exist "%PY%" (
  where pythonw >nul 2>nul
  if errorlevel 1 (
    echo 没有找到 Python，请先安装 Python 3（安装时勾选 Add to PATH）。
    pause
    exit /b 1
  )
  set "PY=pythonw"
)
set "APP=%~dp0daily_runner.py"

rem 已经是管理员就直接启动
net session >nul 2>&1
if %errorlevel%==0 goto :run

echo 正在申请管理员权限，请在弹出窗口点“是”...
powershell -NoProfile -ExecutionPolicy Bypass -Command "Start-Process -FilePath $env:PY -ArgumentList ([char]34 + $env:APP + [char]34) -Verb RunAs"
if errorlevel 1 goto :plain
exit /b 0

:plain
rem 提权失败（被取消或被策略拦截）时，用普通权限启动，程序里会给出提示
set "DAILYRUNNER_ELEVATE_TRIED=1"
start "" "%PY%" "%APP%"
exit /b 0

:run
start "" "%PY%" "%APP%"
exit /b 0
