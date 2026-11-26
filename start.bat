@echo off
rem ---------------------------------------------------------------
rem  Shark Exchange - Index Cross bot : START
rem
rem  Opens the web dashboard at http://127.0.0.1:8777/
rem  The bot does NOT start trading by itself: press Start on the
rem  page and choose Paper or Live.
rem
rem  Usage:
rem    start.bat            dashboard on the default port (8777)
rem    start.bat 9000       dashboard on another port
rem
rem  Set SHARKBOT_NO_BROWSER=1 to skip opening the browser (useful on
rem  a machine without one, or when the page is opened by hand).
rem ---------------------------------------------------------------
setlocal EnableExtensions

rem Always work from the folder this file sits in, so a shortcut or a
rem double-click from anywhere still finds the package and the state.
cd /d "%~dp0"

set "PORT=%~1"
if "%PORT%"=="" set "PORT=8777"

echo ===============================================
echo  Shark Exchange - Index Cross bot
echo ===============================================
echo.

rem --- 1. Is Python available? -------------------------------------
set "PY="
where python >nul 2>nul && set "PY=python"
if not defined PY (
    where py >nul 2>nul && set "PY=py -3"
)
if not defined PY (
    echo ERROR: Python was not found on PATH.
    echo.
    echo Install Python 3.10 or newer from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH" during the install.
    echo.
    pause
    exit /b 1
)

rem --- 2. Is this really the bot folder? ---------------------------
if not exist "sharkbot\__main__.py" (
    echo ERROR: sharkbot\__main__.py is missing.
    echo Run this file from the project folder - the one that contains
    echo the "sharkbot" directory.
    echo.
    pause
    exit /b 1
)

rem --- 3. First run: create .env from the example -------------------
if not exist ".env" (
    if exist ".env.example" (
        echo No .env found - creating one from .env.example.
        copy /y ".env.example" ".env" >nul
        echo.
        echo IMPORTANT: open .env and fill in your real API_KEY and
        echo SECRET_KEY before the bot can talk to the exchange.
        echo.
        start "" notepad ".env"
        pause
    ) else (
        echo ERROR: no .env and no .env.example in this folder.
        echo.
        pause
        exit /b 1
    )
)

rem --- 4. Start the dashboard ---------------------------------------
echo Python  : %PY%
echo Port    : %PORT%
echo Folder  : %CD%
echo.
echo The dashboard opens in your browser.
echo Press Start on the page to begin - nothing trades on its own.
echo Close this window or press Ctrl+C here to stop the dashboard.
echo.

rem Open the page only AFTER the server has had time to bind, so the
rem browser never lands on "connection refused". Without a browser
rem (SHARKBOT_NO_BROWSER=1) this is skipped and the URL is printed.
if /i not "%SHARKBOT_NO_BROWSER%"=="1" (
    start "" cmd /c "timeout /t 3 /nobreak >nul & start "" http://127.0.0.1:%PORT%/"
) else (
    echo Open this address when the line below appears:
    echo   http://127.0.0.1:%PORT%/
    echo.
)

%PY% -m sharkbot ui --port %PORT%
set "EXITCODE=%ERRORLEVEL%"

echo.
if not "%EXITCODE%"=="0" (
    echo ===============================================
    echo  The dashboard stopped with error code %EXITCODE%.
    echo  The reason is printed above this line.
    echo  If it says "Could not listen", another copy is already
    echo  running - close it, or run: start.bat 9000
    echo ===============================================
) else (
    echo Dashboard stopped.
)
echo.
pause
endlocal
exit /b %EXITCODE%
