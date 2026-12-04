@echo off
setlocal EnableExtensions DisableDelayedExpansion
set "launcher_result=1"

pushd "%~dp0"
if errorlevel 1 goto :folder_error

if exist "01-Start-MikroTik.exe" goto :run_standalone

set "launcher_python=runtime\python.exe"
if exist "%launcher_python%" goto :run

set "launcher_python=.venv\Scripts\python.exe"
if exist "%launcher_python%" goto :check_dependencies

py -3 -c "import sys; sys.exit(sys.version_info.major != 3)" >nul 2>&1
if not errorlevel 1 goto :create_with_py
python -c "import sys; sys.exit(sys.version_info.major != 3)" >nul 2>&1
if errorlevel 1 goto :python_missing

python -m venv .venv
if errorlevel 1 goto :venv_error
goto :check_dependencies

:create_with_py
py -3 -m venv .venv
if errorlevel 1 goto :venv_error

:check_dependencies
if not exist "%launcher_python%" goto :venv_error
"%launcher_python%" -c "import paramiko" >nul 2>&1
if not errorlevel 1 goto :run

echo Installing Python dependencies...
"%launcher_python%" -m pip --disable-pip-version-check --no-input install -r requirements.txt
if errorlevel 1 goto :dependency_error

:run
"%launcher_python%" mikrotik_provision.py --settings settings.json
set "launcher_result=%errorlevel%"
goto :finish

:run_standalone
".\01-Start-MikroTik.exe"
set "launcher_result=%errorlevel%"
popd
exit /b %launcher_result%

:python_missing
echo Download and extract the current GitHub ZIP. It includes 01-Start-MikroTik.exe.
echo https://github.com/daleka/mikrotik-provisioning/archive/refs/heads/main.zip
goto :finish

:venv_error
echo Could not set up the Python environment in .venv.
goto :finish

:dependency_error
echo Could not install dependencies. Check the error above and your Internet access.

:finish
popd
goto :hold

:folder_error
echo Could not open the folder containing this launcher.

:hold
echo.
echo Close this window with X.
timeout /t -1 /nobreak >nul 2>&1
exit /b %launcher_result%
