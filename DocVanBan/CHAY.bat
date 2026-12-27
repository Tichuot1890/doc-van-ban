@echo off
setlocal DisableDelayedExpansion
chcp 65001 >nul
title Doc Van Ban
cd /d "%~dp0"
if not exist "%~dp0app.py" (
  echo Hay giai nen toan bo file ZIP ra mot thu muc roi chay lai CHAY.bat
  pause
  exit /b 1
)

set "APP=%LOCALAPPDATA%\DocVanBan"
set "DVB_DATA=%APP%"
set "HF_HOME=%APP%\models"
set "UV_INSTALL_DIR=%APP%\uv"
set "UV_NO_MODIFY_PATH=1"
set "UV_CACHE_DIR=%APP%\cache"
set "UV_PYTHON_INSTALL_DIR=%APP%\python"
set "PYTHONUTF8=1"
set "PY=%APP%\venv\Scripts\python.exe"
set "REQ=%~dp0requirements.txt"
rem Ban 1.0 va 1.1 chua luu danh sach thu vien
if exist "%APP%\installed-1" if not exist "%APP%\requirements.txt" copy /y "%REQ%" "%APP%\requirements.txt" >nul
if not exist "%PY%" goto setup
fc /b "%REQ%" "%APP%\requirements.txt" >nul 2>nul && goto run

:setup

echo.
echo  Dang cai dat thu vien. Can co mang, vui long cho vai phut...
echo  Cua so nay chi hien khi cai dat va se tu dong dong lai.
echo.
if not exist "%APP%" mkdir "%APP%"
if not exist "%APP%\uv\uv.exe" powershell -NoProfile -ExecutionPolicy Bypass -Command "irm https://astral.sh/uv/install.ps1 | iex"
if not exist "%APP%\uv\uv.exe" goto fail
if not exist "%PY%" "%APP%\uv\uv.exe" venv --clear --managed-python --python 3.12 "%APP%\venv" || goto fail
"%APP%\uv\uv.exe" pip install --python "%PY%" -r "%REQ%" || goto fail
echo ok> "%APP%\installed-1"
copy /y "%REQ%" "%APP%\requirements.txt" >nul

:run
rem Giu trong mot khoi de file nay duoc thay an toan khi cap nhat
set "PYW=%APP%\venv\Scripts\pythonw.exe"
(
  if exist "%PYW%" (
    start "" "%PYW%" "%~dp0app.py"
  ) else (
    "%PY%" "%~dp0app.py"
    if errorlevel 1 pause
  )
  exit /b 0
)

:fail
echo.
echo  Cai dat chua xong. Kiem tra mang roi chay lai CHAY.bat
echo  Neu van loi, chup man hinh cua so nay gui lai cho Claude.
pause
exit /b 1
