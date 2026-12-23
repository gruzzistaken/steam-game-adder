# Steam Game Adder

A small Windows app that scans a folder, and every folder inside it, for games and adds the ones you tick to Steam as non-Steam games.

![The app's window with a list of made-up games](docs/app.png)

[Website](https://gruzzistaken.github.io/steam-game-adder/) · [Download](https://github.com/gruzzistaken/steam-game-adder/releases/latest/download/SteamGameAdder.pyw)

## Install

You need Windows 10 or 11, and Steam with your account signed in at least once.

1. Install Python, which the app runs on. Skip this if you already have Python 3.12 or newer. In PowerShell, run:

   ```powershell
   winget install Python.Python.3.13
   ```

2. Download [`SteamGameAdder.pyw`](https://github.com/gruzzistaken/steam-game-adder/releases/latest/download/SteamGameAdder.pyw). If your browser asks whether to keep it, choose Keep.
3. Move it to a folder where it can stay, such as a new folder in Documents. It updates itself there.
4. Double-click it. If Windows asks which app to use, pick Python.

For a desktop shortcut, right-click the file and choose Show more options (on Windows 11) > Send to > Desktop (create shortcut).

To uninstall, delete the file and the folder `%APPDATA%\SteamGameAdder`. Games you added stay in Steam.

## Use it

1. Choose your games folder. The app remembers it and scans it again each time you open it.
2. Check the ticked programs. The app picks the likeliest one for each game and hides uninstallers, redistributables and crash handlers. "Show every program found" shows them all. Double-click a name to change it.
3. Click **Add to Steam**. The games also go into a library collection called "Non-Steam", unless you untick that.

## What it does to Steam

Steam overwrites its list of non-Steam games when it closes. The app therefore asks first, closes Steam normally, adds your games and opens Steam again. Games already in the list stay as they are, and a backup named `shortcuts.vdf.before-adder-<time>` is saved next to the list before each change.

Steam's collections file gets the same care: only the "Non-Steam" collection is changed, and a backup is saved first. Collections sync with your Steam account, so it can also show up on your other computers. The first time, games that were already in Steam as non-Steam games are put in it too.

## Updates

Each time it opens, the app asks GitHub for the latest release. A newer version is downloaded, checked against its checksum and installed by itself, and is used from the next start. The version before it is kept as `SteamGameAdder.pyw.previous`. To turn updates off, set `UPDATE_REPO = ""` near the top of the file.

Apart from that, the app doesn't go online and sends nothing about your games.
