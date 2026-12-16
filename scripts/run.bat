@echo off
setlocal
cd /d "%~dp0\.."
set "PYTHONPATH=%CD%\src;%PYTHONPATH%"
python -m imagesorter %*
if errorlevel 1 (
  echo.
  echo [ImageSorter] 启动失败。请确认已安装 Python 3.11+ 与 Pillow（pip install -e . 或 pip install Pillow）。
  pause
)
