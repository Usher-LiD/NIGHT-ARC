@echo off
setlocal
pushd "%~dp0" || exit /b 1
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0Start.ps1"
set "result=%errorlevel%"
popd
if not "%NAC_NONINTERACTIVE%"=="1" pause
exit /b %result%

