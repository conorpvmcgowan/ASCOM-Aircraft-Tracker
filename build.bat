@echo off
cd /d "%~dp0"
py -m pip install pyinstaller pywin32 pillow numpy zwoasi
py -m PyInstaller --noconfirm --onefile --windowed --name AircraftTracker --icon icon.ico --hidden-import win32com.client --hidden-import zwoasi aircraft_tracker.py
if not exist dist\AircraftTracker.exe (
  echo BUILD FAILED - see the errors above.
  pause
  exit /b 1
)
ie4uinit.exe -show
echo.
echo Finished. If there are no errors above, the app is in the dist folder.
pause
