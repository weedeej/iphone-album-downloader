# iPhone Album Copier

Select albums on a USB-connected iPhone and copy their original photos and videos into separate folders on a Windows drive. The app reads album membership from the phone’s Photos catalog. An album can span any number of camera storage directories.

## Launch on Windows

Install Python 3.11 or later with Tkinter and install Apple Devices. Connect the iPhone with a USB data cable, open Apple Devices, unlock the phone, and tap **Trust** if prompted. [Apple’s USB setup instructions](https://support.apple.com/en-us/120267)

From this project folder, run the setup once in PowerShell. These commands use Python 3.12.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Double-click **Start Album Copier.cmd**, or launch it from PowerShell.

```powershell
.\.venv\Scripts\python.exe -m album_copier
```

## Build the portable Windows EXE

Use the Windows x64 build of Python 3.12 with Tcl/Tk. From the repository root, run these commands in PowerShell. If you already created `.venv` with that interpreter, start with the second command.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt PyInstaller==6.22.3 pyinstaller-hooks-contrib==2026.11
.\.venv\Scripts\python.exe -m PyInstaller .\tools\windows\iPhoneAlbumCopier.spec
```

The build produces **`dist\iPhoneAlbumCopier.exe`**. Copy that single file to another Windows x64 PC and double-click it. The EXE includes Python and Tk. Apple Devices is required on the PC that connects to the iPhone.

To record the checksum for distribution, run `Get-FileHash .\dist\iPhoneAlbumCopier.exe -Algorithm SHA256`. For a new release, update the [Windows version information](tools/windows/version.txt) before building.

## Copy albums

1. Click **Refresh** after connecting or unlocking the iPhone. The checklist shows user-created Photos albums, their item counts and the parent folders of albums with matching names.
2. Select one or more albums. Choose **Browse** to pick an existing folder on an internal drive, USB stick or external disk.
3. Click **Copy selected albums**. Selecting **Trip** with destination `E:\Pictures` creates `E:\Pictures\Trip`. A photo in two selected albums appears in each destination. A Live Photo counts as one album item and exports a still image and a motion file.

The copier checks free space and transfers up to three different originals concurrently over independent USB sessions. When an original belongs to multiple selected albums, the extra copies come from the first verified copy on the destination drive. Different originals with the same filename receive stable suffixes.

Each worker hashes the incoming bytes, flushes the staged file, then reads it back and verifies its SHA-256 digest and length before publishing the filename. A repeat run compares existing files with the originals in parallel and skips verified matches.

## Resume a copy

**Cancel** preserves completed files and saves partial transfers. If the USB connection drops during copying, the app attempts one automatic reconnect to the same phone. After a longer interruption, reconnect and unlock the iPhone, click **Refresh**, then **Resume copy**. After restarting the app, select the same albums and destination and start copying again.

Each destination album keeps its unfinished transfers in a hidden `.iphone-copy-work` folder. Keep that folder in place to resume. During transfer the copier saves progress every 8 MiB and also saves a shorter prefix on a controlled interruption. On retry it checks the iPhone, asset, source path, size and source timestamps, then rereads and hashes the saved prefix before requesting the remaining bytes over USB. Changed sources and damaged prefixes restart from the beginning. The app removes its staging files after successful publication.

If the report identifies an iCloud original, download it in Photos on the phone first. For a whole library, choose **Download and Keep Originals** in the iPhone’s iCloud Photos settings and allow time for the download. [Apple’s guide to downloading originals](https://support.apple.com/en-us/120267)

## Catalog support

The app uses Apple File Conduit through pymobiledevice3 for read-only USB access. It opens a temporary local SQLite snapshot with the phone’s committed journal changes. It resolves regular Photos albums, their folder hierarchy, and original media paths from that snapshot. Windows Explorer may display month-based folders such as `202612_a` for the same media. The copier uses each item’s catalog path directly. [Album reader reference](https://github.com/tmkaio/iphone-manager#how-it-works)

Shared Albums and system-generated collections use different representations and are outside the supported album types. An unrecognized catalog structure disables copying and shows the cause in the window.

## Tests

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

The automated tests use local SQLite fixtures and simulated USB reads, including an album spanning `202612_a` and `202612_b`. To repeat the device check, choose an album containing a known original from each source folder, copy it to an empty destination, and verify both files appear in the same album folder. Copy the album again to verify the files are reported as identical.

On an iPhone 16 running iOS 27.2.1, the app copied a 58-file album spanning the Windows folders `202610_a` and `202610_b`. SHA-256 checks matched a source original from each folder to a file in the same destination album. A repeat run verified and skipped all 58 files. That phone exposed only `202612_a` for December when tested.

On the same iPhone, a separate 59-file album (586 MiB) took 21.9 seconds with one worker and 19.8 seconds with three in one timed run per configuration. Both exports produced identical SHA-256 digests for every file. An interrupted run reused 10,446,170 saved bytes and produced the same complete export.
