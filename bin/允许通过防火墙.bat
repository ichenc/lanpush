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
netsh advfirewall firewall add rule name="LANPush 主控端" dir=in action=allow program="%~dp0LANPush-Host.exe" enable=yes profile=private >nul 2>&1
netsh advfirewall firewall add rule name="LANPush 被控端" dir=in action=allow program="%~dp0LANPush-Agent.exe" enable=yes profile=private >nul 2>&1
netsh advfirewall firewall add rule name="LANPush 发现端口" dir=in action=allow protocol=UDP localport=8098,8099 enable=yes profile=private >nul 2>&1
netsh advfirewall firewall add rule name="LANPush 控制台端口" dir=in action=allow protocol=TCP localport=8080-8091 enable=yes profile=private >nul 2>&1
echo.
echo   完成：已放行主控端与被控端程序，以及 UDP 8098/8099、TCP 8080-8091（仅限专用网络）。
echo   如果仍搜不到主控端，请退出多余的主控端进程，只保留一个主控端。
echo.
pause
