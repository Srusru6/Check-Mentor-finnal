@echo off
setlocal enabledelayedexpansion

set "ROOT=%~dp0"
set "VENV=%ROOT%.venv"
set "REQ=%ROOT%requirements.txt"

where py >nul 2>nul
if %errorlevel% equ 0 (
    set "PY=py -3"
) else (
    where python >nul 2>nul
    if %errorlevel% equ 0 (
        set "PY=python"
    ) else (
        echo [ERROR] 未找到 Python，请先安装 Python 3.10+ 并勾选加入 PATH。
        exit /b 1
    )
)

echo [1/4] 创建虚拟环境...
if not exist "%VENV%" (
    %PY% -m venv "%VENV%"
    if errorlevel 1 goto :fail
) else (
    echo     虚拟环境已存在，跳过创建。
)

echo [2/4] 升级 pip...
call "%VENV%\Scripts\python.exe" -m pip install --upgrade pip
if errorlevel 1 goto :fail

echo [3/4] 安装依赖...
if exist "%REQ%" (
    call "%VENV%\Scripts\python.exe" -m pip install -r "%REQ%"
) else (
    echo     未找到 requirements.txt，跳过依赖安装。
)
if errorlevel 1 goto :fail

echo [4/4] 配置完成。
echo.
echo 之后可使用以下命令启动项目：
echo   "%VENV%\Scripts\python.exe" "%ROOT%main.py"
echo.
echo 或先激活环境：
echo   call "%VENV%\Scripts\activate.bat"
echo   python main.py
exit /b 0

:fail
echo.
echo [ERROR] 环境配置失败，请检查 Python、网络连接或依赖安装日志。
exit /b 1