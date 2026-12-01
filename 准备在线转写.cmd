@echo off
setlocal EnableExtensions DisableDelayedExpansion
chcp 65001 >nul
pushd "%~dp0"
set "ASR_PY=.asr\venv\Scripts\python.exe"

if not exist "%ASR_PY%" (
    py -3 -m venv ".asr\venv"
    if errorlevel 1 goto failed
)
"%ASR_PY%" -B -X utf8 -m pip --disable-pip-version-check --timeout 60 install --only-binary=:all: "av==16.1.0"
if errorlevel 1 goto failed
echo Audio decoding is ready for DashScope.
popd
pause
exit /b 0

:failed
echo Could not prepare audio decoding. Check internet access and the x64 Python installation.
popd
pause
exit /b 1
