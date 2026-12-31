@echo off
chcp 936 >nul 2>&1
title LANPush 防火墙设置
cd /d "%~dp0"
net session >nul 2>&1
if errorlevel 1 (
  echo   正在请求管理员权限...
  powershell -NoProfile -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
  exit /b
)
echo   正在为 LANPush 添加专用网络防火墙放行规则...
netsh advfirewall firewall delete rule name="LANPush 主控端" >nul 2>&1
netsh advfirewall firewall delete rule name="LANPush 被控端" >nul 2>&1
netsh advfirewall firewall delete rule name="LANPush 发现端口" >nul 2>&1
netsh advfirewall firewall delete rule name="LANPush 控制台端口" >nul 2>&1
rem 放行所有版本化的主控端 / 被控端程序
for %%F in ("%~dp0LANPush-Host-*.exe") do (
  netsh advfirewall firewall add rule name="LANPush 主控端" dir=in action=allow program="%%F" enable=yes profile=private >nul 2>&1
)
if exist "%~dp0LANPush-Host.exe" netsh advfirewall firewall add rule name="LANPush 主控端" dir=in action=allow program="%~dp0LANPush-Host.exe" enable=yes profile=private >nul 2>&1
for %%F in ("%~dp0LANPush-Agent-*.exe") do (
  netsh advfirewall firewall add rule name="LANPush 被控端" dir=in action=allow program="%%F" enable=yes profile=private >nul 2>&1
)
if exist "%~dp0LANPush-Agent.exe" netsh advfirewall firewall add rule name="LANPush 被控端" dir=in action=allow program="%~dp0LANPush-Agent.exe" enable=yes profile=private >nul 2>&1
netsh advfirewall firewall add rule name="LANPush 发现端口" dir=in action=allow protocol=UDP localport=8098,8099 enable=yes profile=private >nul 2>&1
netsh advfirewall firewall add rule name="LANPush 控制台端口" dir=in action=allow protocol=TCP localport=8080-8091 enable=yes profile=private >nul 2>&1
echo.
echo   完成：已放行主控端与被控端程序，以及 UDP 8098/8099、TCP 8080-8091（仅限专用网络）。
echo   如果仍搜不到主控端，请退出多余的主控端进程，只保留一个主控端。
echo.
pause
