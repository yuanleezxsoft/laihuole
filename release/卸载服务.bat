@echo off
chcp 65001 >nul
setlocal
title 才来修服务端 - 卸载Windows服务

echo ============================================
echo   才来修服务端 卸载 Windows 服务
echo ============================================
echo.

net session >nul 2>&1
if %errorlevel% neq 0 (
    echo [错误] 请以管理员身份运行本脚本！
    echo.
    pause
    exit /b 1
)

set "DIR=%~dp0"
set "NSSM=%DIR%nssm.exe"
set "SVC=clxserv"

if not exist "%NSSM%" (
    echo [错误] 未找到 %NSSM%
    echo.
    pause
    exit /b 1
)

"%NSSM%" status %SVC% >nul 2>&1
if %errorlevel% neq 0 (
    echo [提示] 服务 %SVC% 不存在，无需卸载
    echo.
    pause
    exit /b 0
)

echo 正在停止服务...
"%NSSM%" stop %SVC% >nul 2>&1
echo 正在卸载服务...
"%NSSM%" remove %SVC% confirm >nul 2>&1
if %errorlevel% equ 0 (
    echo [成功] 服务 %SVC% 已卸载
) else (
    echo [错误] 卸载失败，请检查权限
)
echo.
echo 注意: 日志目录 %DIR%logs 未删除，可手动清理
echo.
pause
