# Steam Game Adder

A small Windows app that scans a folder, and every folder inside it, for games and adds the ones you tick to Steam as non-Steam games.

## Use it

1. Install [Python](https://www.python.org/downloads/) 3.12 or newer.
2. Download `SteamGameAdder.pyw` from the [latest release](https://github.com/gruzzistaken/steam-game-adder/releases/latest) and open it.
3. Choose your games folder. The app remembers it and scans it again each time you open it.
4. Check the ticked programs, then click **Add to Steam**.

The app picks the likeliest program for each game and hides uninstallers, redistributables and crash handlers. "Show every program found" shows them all. Double-click a name to change it.

## What it does to Steam

Steam overwrites its list of non-Steam games when it closes. The app therefore asks first, closes Steam normally, adds your games and opens Steam again. Games already in the list stay as they are, and a backup named `shortcuts.vdf.before-adder-<time>` is saved next to the list before each change.

## Updates

Each time it opens, the app asks GitHub for the latest release. A newer version is downloaded, checked against its checksum and installed by itself, and is used from the next start. The version before it is kept as `SteamGameAdder.pyw.previous`. To turn updates off, set `UPDATE_REPO = ""` near the top of the file.

Apart from that, the app doesn't go online and sends nothing about your games.
