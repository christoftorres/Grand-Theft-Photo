# 📸 Grand Theft Photo

**The perfect photo heist: choose a year, and this Python script grabs every photo and video from your iPhone and makes a clean getaway to your computer.**

No memories are harmed in the process: nothing is deleted from your iPhone unless you ask for it, and only after every file was checked against its copy.

## What it does

- Connects to your iPhone over a USB cable
- Reads the date inside each file and lists how many photos and videos you have per year and how much space they take
- Copies everything from the year you pick into its own folder: photos, videos, edited versions and the moving part of Live Photos
- Can delete copied files from the iPhone to free up space, after comparing each one with its copy
- Skips files you already copied, so you can safely run it again
- Supports HEIC, JPG, PNG, DNG, GIF, WebP and TIFF photos, and MOV, MP4 and M4V videos

```text
Year       📷 Photos      🎬 Videos  ✨ Live clips      🎨 Edited       🧮 Total        💾 Size
-----------------------------------------------------------------------------------------------
2022             812             64            530             41           1447         6.2 GB
2023            1204             98            790             77           2169         9.5 GB   ⚠️  37 by file date
2024             956             71            655             52           1734         7.4 GB
-----------------------------------------------------------------------------------------------
Total           2972            233           1975            170           5350        23.1 GB

📅 Type a year to copy it, for example 2023
🧹 Type 'delete 2023' to delete copied files from the iPhone
👉 Your choice (or q to quit): 2023
🚚 Copying ███████████░░░░░░░░░░░░░░░░░░░  38%  824/2169 files, 3.61/9.50 GB
```

## Installation

You need:

- Python 3.9 or newer
- An iPhone and a USB cable
- A Mac. Linux (with `usbmuxd`) and Windows (with Apple's device drivers, installed with iTunes or the Apple Devices app) may work too, but are untested.

1. Download or clone this repository and open a terminal in its folder.
2. Optional, but recommended: create a virtual environment.

   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. Install the one dependency, [pymobiledevice3](https://github.com/doronz88/pymobiledevice3):

   ```bash
   python3 -m pip install pymobiledevice3
   ```

## Running it

1. Connect your iPhone with the cable and unlock it.
2. Start the script:

   ```bash
   python3 grand_theft_photo.py
   ```

3. If the iPhone asks, tap **Trust** and enter your passcode.
4. Type a year from the list and press Enter. Pick another year afterwards, or type `q` to quit.

On a Mac, files are saved to `Pictures/<year>` in your home folder, for example `Pictures/2023`. On other systems, they go to `Pictures/iPhone Photos/<year>`. The year folder is created if it doesn't exist yet, and files you copied there before are skipped.

To save them somewhere else:

```bash
python3 grand_theft_photo.py --dest "/path/to/folder"
```

### Freeing up space on the iPhone

> **Warning:** deleting can't be undone. The files don't go to "Recently Deleted". Make a second backup first, because the copies on your computer may be the only ones left.

After copying a year, type `delete` and the year, for example `delete 2023`. The script then:

1. Asks whether iCloud Photos is turned on. If it is, the script stops; delete the photos in the Photos app instead, which also removes them from iCloud and your other devices.
2. Compares every file on the iPhone, byte by byte, with its copy in the year folder. Files without an identical copy stay on the iPhone. Files that belong together, such as a Live Photo and its clip, are only deleted together.
3. Shows how much space will be freed, and how much is free before and after.
4. Deletes only if you type `DELETE`.

The Photos app keeps its own list of photos, so it may keep showing previews of deleted ones. **Try it with a year that has only a few photos first.**

If a file stays on the iPhone although you copied it, the copy is different or was moved, renamed or changed. Remove that copy from the year folder, copy the year again and retry.

### What the files are called

| File | What it is |
| --- | --- |
| `IMG_0001.HEIC` | The original photo |
| `IMG_0001.MOV` | A video, or the moving part of the Live Photo with the same name |
| `IMG_0001_edited.HEIC` | The version you edited in the Photos app |
| `100APPLE_IMG_0001.HEIC` | iPhones sometimes reuse a name; the folder name then keeps the files apart |

## Good to know

- **iCloud:** with "Optimize iPhone Storage" turned on, some originals exist only in iCloud. The script can't see or copy those.
- **Files without a date:** some screenshots and files from messaging apps have no date inside them. The script uses the file's date instead and marks them "by file date", so their year may be wrong.
- **Edited photos and videos:** you get both the original and the edited version, in the same year folder.
- **Recently deleted items** may be counted and copied too, because they stay on the iPhone for a while. To leave them out, empty "Recently Deleted" in the Photos app first. That deletes them for good.
- **Hidden photos** are copied like any others.

## Troubleshooting

| Problem | What to try |
| --- | --- |
| No iPhone found | Check the cable, unlock the iPhone and run the script again |
| The iPhone is locked or not trusted | Unlock it, reconnect the cable and tap **Trust** |
| The connection was lost | Reconnect and run the script again; it skips what you already have |
| `Missing package` | Run the install command above with the same Python you use to start the script |
