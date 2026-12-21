@echo off
setlocal
cd /d "%~dp0.."
set "PYTHONPATH=%CD%\src;%PYTHONPATH%"

if exist "%CD%\.venv\Scripts\python.exe" (
  "%CD%\.venv\Scripts\python.exe" -m imagesorter %*
  goto :after_run
)
if exist "%CD%\venv\Scripts\python.exe" (
  "%CD%\venv\Scripts\python.exe" -m imagesorter %*
  goto :after_run
)
where python >nul 2>&1
if not errorlevel 1 (
  python -m imagesorter %*
  goto :after_run
)
where py >nul 2>&1
if not errorlevel 1 (
  py -3 -m imagesorter %*
  goto :after_run
)

echo.
echo [ImageSorter] Python 3.11+ was not found in .venv or PATH.
echo [ImageSorter] Please install Python 3.11+ and run: pip install -e .
pause
exit /b 1

:after_run
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
  echo.
  echo [ImageSorter] Launch failed ^(exit code %EXIT_CODE%^).
  echo [ImageSorter] Please ensure Python 3.11+ and Pillow are installed:
  echo   pip install -e .
  echo   ^(or: pip install Pillow^)
  pause
)
exit /b %EXIT_CODE%
