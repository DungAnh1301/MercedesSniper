@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ========================================================
echo   DONG GOI MERCEDES SNIPER MAX SPEED RA DESKTOP (.EXE)
echo ========================================================
set "FFMPEG_BIN=C:\ffmpeg\bin\ffmpeg.exe"
if exist "ffmpeg.exe" set "FFMPEG_BIN=ffmpeg.exe"
set "QJS_ARG="
if not exist "qjs.exe" (
    echo [ERROR] Thieu qjs.exe de dong goi runtime.
    exit /b 1
)
python -c "import yt_dlp_ejs"
if errorlevel 1 (
    echo [ERROR] Hay cai dependencies: python -m pip install -r requirements.txt
    exit /b 1
)
set "QJS_ARG=--add-binary qjs.exe;."
python -m PyInstaller --noconfirm --clean --windowed --onefile --icon "mercedes.ico" --name "MercedesSniper_MaxSpeed" --add-binary "%FFMPEG_BIN%;." %QJS_ARG% --collect-all curl_cffi --collect-all yt_dlp_ejs --hidden-import "core.worker_bridge" --hidden-import "core.turbo_downloader" --hidden-import "core.cookie_doctor" --hidden-import "core.capcut_injector" --hidden-import "core.updater" --hidden-import "yt_dlp" --distpath "%USERPROFILE%\Desktop" app.py
if errorlevel 1 exit /b 1
echo.
echo [OK] Da xuat file: %USERPROFILE%\Desktop\MercedesSniper_MaxSpeed.exe
pause
