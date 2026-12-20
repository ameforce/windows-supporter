@ECHO OFF
setlocal EnableExtensions DisableDelayedExpansion
set "ERRORLEVEL="

REM Variables
set "EXE_BASE=windows-supporter"
set "EXE_NAME=%EXE_BASE%.exe"
set "MAIN_SOURCE=main.py"
set "CURRENT_DIR=%~dp0"
set "ROOT_EXE=%CURRENT_DIR%%EXE_NAME%"
set "STEP_LOG=%TEMP%\%EXE_BASE%-build-%RANDOM%%RANDOM%.log"
if /I "%~1"=="--workspace-child" if defined WINDOWS_SUPPORTER_BUILD_STEP_LOG set "STEP_LOG=%WINDOWS_SUPPORTER_BUILD_STEP_LOG%"
set "ARTIFACT_ONLY=0"
if /I "%WINDOWS_SUPPORTER_BUILD_ARTIFACT_ONLY%"=="1" set "ARTIFACT_ONLY=1"
set "EMIT_STEP_LOG=0"
if /I "%WINDOWS_SUPPORTER_EMIT_STEP_LOG%"=="1" set "EMIT_STEP_LOG=1"
if "%EMIT_STEP_LOG%"=="1" echo WINDOWS_SUPPORTER_STEP_LOG=%STEP_LOG%

REM Switch to repo root
cd /d "%CURRENT_DIR%"
if errorlevel 1 (
  echo Failed to change working directory to "%CURRENT_DIR%"
  exit /b 1
)

if /I "%~1"=="--workspace-child" goto :workspace_child

echo Build phase leaves the installed %EXE_NAME% process unchanged until candidate validation passes.

REM Stop leftover PyInstaller worker processes from previous failed builds
echo | set /p="Stopping stale PyInstaller workers..."
call :clear_log
powershell -NoProfile -ExecutionPolicy Bypass -File "tools\stop_stale_pyinstaller_workers.ps1" "%CURRENT_DIR:~0,-1%" > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo Failed to stop stale PyInstaller worker processes.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Remove stale virtual environment if its base Python path is no longer valid
echo | set /p="Repairing project virtual environment..."
call "tools\ensure_venv_ready.bat" "%CURRENT_DIR:~0,-1%"
if errorlevel 1 (
  echo Failed to repair the project virtual environment.
  exit /b 1
)
echo [ Success !! ]

REM Bootstrap the pinned uv build tool without modifying the global PATH
echo | set /p="Preparing pinned uv build tool..."
call :clear_log
call "tools\ensure_uv_ready.bat" "%STEP_LOG%"
if errorlevel 1 (
  echo Failure
  echo Failed to prepare the pinned uv build tool.
  call :print_log
  exit /b 1
)
echo [ Success !! ]
set "UV_PYTHON=%WINDOWS_SUPPORTER_BUILD_PYTHON%"
set "UV_PYTHON_DOWNLOADS=never"

REM Sync uv environment (PyInstaller is in the build extra)
echo | set /p="Syncing uv environment..."
call :clear_log
"%WINDOWS_SUPPORTER_UV_EXE%" sync --locked --extra build > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo uv sync failed. Check the locked dependencies and network settings.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Install bundled Playwright browser runtime into package-local path
echo | set /p="Preparing bundled Playwright Chromium runtime..."
call :clear_log
set "PLAYWRIGHT_BROWSERS_PATH=0"
"%WINDOWS_SUPPORTER_UV_EXE%" run --locked python -m playwright install chromium > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo Playwright Chromium runtime install failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM The Python producer owns a fresh workspace until this synchronous child ends.
set "WORKSPACE_KEEP="
if /I "%WINDOWS_SUPPORTER_KEEP_BUILD_ARTIFACTS%"=="1" set "WORKSPACE_KEEP=--keep"
set "WINDOWS_SUPPORTER_BUILD_STEP_LOG=%STEP_LOG%"
".venv\Scripts\python.exe" -X utf8 "tools\build_workspace.py" --kind build %WORKSPACE_KEEP% -- "%ComSpec%" /d /c build.bat --workspace-child
exit /b %ERRORLEVEL%

:workspace_child
if not defined WINDOWS_SUPPORTER_BUILD_WORKSPACE (
  echo The build workspace must be allocated by tools\build_workspace.py. 1>&2
  exit /b 1
)
set "BUILD_GENERATED_DIR=%WINDOWS_SUPPORTER_BUILD_WORKSPACE%\generated"
set "BUILD_INFO_MODULE=%BUILD_GENERATED_DIR%\windows_supporter_build_info.py"
set "VERSION_FILE=%BUILD_GENERATED_DIR%\%EXE_BASE%-version-info.txt"

REM Generate build-time version metadata from Git tags and current commit
echo | set /p="Generating version metadata..."
call :clear_log
"%WINDOWS_SUPPORTER_UV_EXE%" run --locked python "tools\generate_build_metadata.py" --repo-root "%CURRENT_DIR:~0,-1%" --module-output "%BUILD_INFO_MODULE%" --version-file "%VERSION_FILE%" --exe-name "%EXE_NAME%" > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo Version metadata generation failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Stage Tcl/Tk script libraries as real directories. Tcl's runtime self-mount
REM of a frozen onefile bundle can fail when the OS _MEI temp parent is not
REM enumerable (for example C:\Windows\Temp under an elevated launch), leaving
REM the app without init.tcl. Shipping extracted _tcl_data/_tk_data avoids the
REM ZipFS lookup. Use a per-user root independent of CWD and TEMP/TMP.
REM Double percent signs preserve the variable for bootloader-time expansion;
REM a single percent pair would embed the build account's absolute path.
echo | set /p="Staging Tcl/Tk runtime libraries..."
call :clear_log
"%WINDOWS_SUPPORTER_UV_EXE%" run --locked python "tools\stage_tcltk_runtime.py" --dest "%BUILD_GENERATED_DIR%\tcltk" > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo Tcl/Tk runtime staging failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Build the executable
echo | set /p="Building %MAIN_SOURCE% to %EXE_NAME%..."
call :clear_log
"%WINDOWS_SUPPORTER_UV_EXE%" run --locked python -m PyInstaller -n "%EXE_BASE%" --onefile --noconsole --workpath "%WINDOWS_SUPPORTER_BUILD_WORKSPACE%\work" --specpath "%WINDOWS_SUPPORTER_BUILD_WORKSPACE%\spec" --distpath "%CURRENT_DIR%dist" --runtime-tmpdir "%%LOCALAPPDATA%%\windows-supporter\runtime" --icon "%CURRENT_DIR%src\utils\windows_supporter.ico" --version-file "%VERSION_FILE%" --paths "%BUILD_GENERATED_DIR%" --hidden-import windows_supporter_build_info --collect-all playwright --add-data "%CURRENT_DIR%tools\frozen\comtypes\gen\__init__.py;comtypes\gen" --add-data "%CURRENT_DIR%src\utils\windows_supporter.ico;src\utils" --add-data "%CURRENT_DIR%src\apps\resources\google_desktop_oauth.json;src\apps\resources" --add-data "%BUILD_GENERATED_DIR%\tcltk\_tcl_data;_tcl_data" --add-data "%BUILD_GENERATED_DIR%\tcltk\_tk_data;_tk_data" "%CURRENT_DIR%%MAIN_SOURCE%" > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo PyInstaller build failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Validate the staged onefile archive before replacing the current executable
echo | set /p="Validating PyInstaller archive..."
call :clear_log
if not exist "dist\%EXE_NAME%" (
  > "%STEP_LOG%" echo Expected build artifact was not found: dist\%EXE_NAME%
  echo Failure
  echo PyInstaller archive validation failed.
  call :print_log
  exit /b 1
)
"%WINDOWS_SUPPORTER_UV_EXE%" run --locked python "tools\verify_pyinstaller_archive.py" "dist\%EXE_NAME%" --entry "playwright\driver\node.exe" --entry "src\apps\resources\google_desktop_oauth.json" --entry "_tcl_data\init.tcl" --entry "_tk_data\tk.tcl" --entry "comtypes\gen\__init__.py" --match-file ".venv\Lib\site-packages\playwright\driver\node.exe" --match-file "src\apps\resources\google_desktop_oauth.json" --match-file "%BUILD_GENERATED_DIR%\tcltk\_tcl_data\init.tcl" --match-file "%BUILD_GENERATED_DIR%\tcltk\_tk_data\tk.tcl" --match-file "tools\frozen\comtypes\gen\__init__.py" > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo PyInstaller archive validation failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Check COM wrapper generation in the extracted bundle with the TEMP fallback blocked.
echo | set /p="Validating frozen comtypes runtime..."
call :clear_log
".venv\Scripts\python.exe" -X utf8 -m tools.verify_frozen_startup "dist\%EXE_NAME%" --comtypes-runtime-smoke > "%STEP_LOG%" 2>&1
if not "%ERRORLEVEL%"=="0" (
  echo Failure
  echo Frozen comtypes runtime validation failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Exercise the bundled OAuth resource through the frozen importlib.resources loader
echo | set /p="Validating frozen Google Calendar resource loader..."
call :clear_log
".venv\Scripts\python.exe" -X utf8 -m tools.verify_frozen_startup "dist\%EXE_NAME%" --google-calendar-resource-smoke > "%STEP_LOG%" 2>&1
if not "%ERRORLEVEL%"=="0" (
  echo Failure
  echo Frozen Google Calendar resource loader validation failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Exercise the bundled Tcl/Tk runtime inside the frozen process. This must run
REM a real Tcl/Tk init, not just an archive listing, so a missing or unmountable
REM script library fails the build instead of reaching users.
echo | set /p="Validating frozen Tcl/Tk runtime..."
call :clear_log
set "WINDOWS_SUPPORTER_SAVED_TEMP=%TEMP%"
set "WINDOWS_SUPPORTER_SAVED_TMP=%TMP%"
set "TEMP=%SystemRoot%\Temp"
set "TMP=%SystemRoot%\Temp"
".venv\Scripts\python.exe" -X utf8 -m tools.verify_frozen_startup "dist\%EXE_NAME%" --tcl-runtime-smoke > "%STEP_LOG%" 2>&1
set "TCL_RUNTIME_SMOKE_EXIT=%ERRORLEVEL%"
set "TEMP=%WINDOWS_SUPPORTER_SAVED_TEMP%"
set "TMP=%WINDOWS_SUPPORTER_SAVED_TMP%"
if not "%TCL_RUNTIME_SMOKE_EXIT%"=="0" (
  echo Failure
  echo Frozen Tcl/Tk runtime validation failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

REM Exercise frozen multiprocessing re-entry and Windows Job containment
echo | set /p="Validating Codex usage worker boundary..."
call :clear_log
"%WINDOWS_SUPPORTER_UV_EXE%" run --locked python "tools\verify_codex_usage_worker_smoke.py" "dist\%EXE_NAME%" > "%STEP_LOG%" 2>&1
if errorlevel 1 (
  echo Failure
  echo Codex usage worker boundary validation failed.
  call :print_log
  exit /b 1
)
echo [ Success !! ]

if "%ARTIFACT_ONLY%"=="1" (
  echo Artifact-only build complete: dist\%EXE_NAME%
  echo The repo-root executable was not replaced and no application was launched.
  call :clear_log
  endlocal
  exit /b 0
)

REM Deploy only after all candidate validation passes. The helper owns exact-process
REM shutdown, backup, atomic replacement, readiness verification, and rollback.
echo | set /p="Deploying verified %EXE_NAME% transaction..."
call :clear_log
set "DEPLOY_RECEIPT=%STEP_LOG%.deploy-receipt.json"
set "DEPLOY_DIAGNOSTIC=%STEP_LOG%.deploy-stderr.log"
"%WINDOWS_SUPPORTER_UV_EXE%" run --locked python "tools\deploy_runtime.py" --candidate "dist\%EXE_NAME%" --target "%ROOT_EXE%" 1> "%DEPLOY_RECEIPT%" 2> "%DEPLOY_DIAGNOSTIC%"
set "DEPLOY_EXIT_CODE=%ERRORLEVEL%"
if exist "%DEPLOY_DIAGNOSTIC%" type "%DEPLOY_DIAGNOSTIC%" 1>&2
echo WINDOWS_SUPPORTER_DEPLOY_RECEIPT=%DEPLOY_RECEIPT%
if not "%DEPLOY_EXIT_CODE%"=="0" (
  echo Failure
  echo Transactional runtime deployment failed. 1>&2
  exit /b %DEPLOY_EXIT_CODE%
)
if exist "%DEPLOY_DIAGNOSTIC%" del "%DEPLOY_DIAGNOSTIC%" > NUL 2>&1
echo [ Success !! ]

call :clear_log
endlocal
exit /b 0

:clear_log
if exist "%STEP_LOG%" del "%STEP_LOG%" > NUL 2>&1
exit /b 0

:print_log
if exist "%STEP_LOG%" (
  echo ----- begin command log -----
  type "%STEP_LOG%"
  echo ----- end command log -----
)
exit /b 0
