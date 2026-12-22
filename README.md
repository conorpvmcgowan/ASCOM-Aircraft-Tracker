## Download
**[Get the latest AircraftTracker.exe](https://github.com/conorpvmcgowan/ASCOM-Aircraft-Tracker/releases/latest/download/AircraftTracker.exe)**

(Use this link, not the green Code button.)

The instructions below are only if you are building from the build.bat and the separate files. You don't need to do any of these if you're just downloading from the link above as it is already done for you. Make sure you read the notes at the bottom of the readme below!

# Aircraft Tracker

Tracks aircraft with an ASCOM telescope mount (alt-az or EQ). Shows nearby planes on a map
with different symbols for jets, props and helicopters.

## Run from source
    py -m pip install pywin32
    py aircraft_tracker.py

## Build the exe (Windows)
Double-click `build.bat`. The result is `dist\AircraftTracker.exe`.

## Notes
- Needs the ASCOM Platform and your mount's driver.
- Aircraft data: adsb.fi (default) or adsb.lol, or your own receiver. Map: OpenStreetMap.
- Test carefully and keep the telescope away from the Sun unless it has a proper solar filter.
