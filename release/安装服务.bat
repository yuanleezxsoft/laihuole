@echo off
chcp 65001 >nul
setlocal EnableDelayedExpansion
title 才来修服务端 - 安装为Windows服务

echo ============================================
echo   才来修服务端 安装为 Windows 服务
echo ============================================
echo.

:: 检查管理员权限
net session >nul 2>&1
if %errorlevel% neq 0 (
    echo [错误] 请以管理员身份运行本脚本！
    echo 右键本文件 -^> 以管理员身份运行
    echo.
    pause
    exit /b 1
)

:: 定位路径（脚本所在目录）
set "DIR=%~dp0"
set "EXE=%DIR%clxserv.exe"
set "NSSM=%DIR%nssm.exe"
set "SVC=clxserv"

if not exist "%EXE%" (
    echo [错误] 未找到 %EXE%
    echo 请把本脚本、nssm.exe、clxserv.exe 放在同一目录
    echo.
    pause
    exit /b 1
)
if not exist "%NSSM%" (
    echo [错误] 未找到 %NSSM%
    echo.
    pause
    exit /b 1
)

echo 服务端程序: %EXE%
echo NSSM工具  : %NSSM%
echo.

:: 若服务已存在，先移除
"%NSSM%" status %SVC% >nul 2>&1
if %errorlevel% equ 0 (
    echo [提示] 服务 %SVC% 已存在，正在停止并移除...
    "%NSSM%" stop %SVC% >nul 2>&1
    "%NSSM%" remove %SVC% confirm >nul 2>&1
)

:: 安装服务
echo 正在安装服务...
"%NSSM%" install %SVC% "%EXE%"
if %errorlevel% neq 0 (
    echo [错误] 服务安装失败
    pause
    exit /b 1
)

:: 配置服务
echo 正在配置服务...
"%NSSM%" set %SVC% AppDirectory "%DIR%"
"%NSSM%" set %SVC% DisplayName "才来修服务端"
"%NSSM%" set %SVC% Description "cailaixiu IT报修系统服务端"
"%NSSM%" set %SVC% Start SERVICE_AUTO_START
"%NSSM%" set %SVC% AppExit Default Restart
"%NSSM%" set %SVC% AppRestartDelay 5000

:: 日志
if not exist "%DIR%logs" mkdir "%DIR%logs"
"%NSSM%" set %SVC% AppStdout "%DIR%logs\clxserv-out.log"
"%NSSM%" set %SVC% AppStderr "%DIR%logs\clxserv-err.log"

:: 启动服务
echo 正在启动服务...
"%NSSM%" start %SVC%
timeout /t 3 >nul

echo.
echo ============================================
"%NSSM%" status %SVC%
echo ============================================
echo.
echo 安装完成！
echo 服务名: %SVC%  （开机自动启动，崩溃后自动重启）
echo 访问地址: http://localhost:8080
echo 管理员: admin / admin
echo 日志目录: %DIR%logs
echo 卸载服务: 运行 卸载服务.bat
echo.
pause
