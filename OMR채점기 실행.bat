@echo off
chcp 65001 >nul
cd /d "%~dp0"
title OMR 채점기

rem Python 찾기: py 런처 -> python (스토어 바로가기는 --version 이 실패하므로 걸러진다)
set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY (python --version >nul 2>&1 && set "PY=python")
if not defined PY goto nopython

rem 업데이트가 이 파일을 바꿔도 되도록 한 줄로 둔다
(%PY% serve.py) & (if errorlevel 1 pause) & exit /b

:nopython
echo.
echo  Python이 설치되어 있지 않습니다.
echo.
echo  1. 열리는 페이지에서 Python을 내려받아 설치하세요.
echo  2. 설치 첫 화면에서 "Add python.exe to PATH" 를 꼭 체크하세요.
echo  3. 설치가 끝나면 이 파일을 다시 실행하세요.
echo.
start "" https://www.python.org/downloads/
pause
