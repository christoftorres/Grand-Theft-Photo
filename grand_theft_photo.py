#!/usr/bin/env python3
"""Grand Theft Photo: copy one year of photos and videos from an iPhone to this computer.

Lists the photos and videos on a USB-connected iPhone by year and copies the year you pick:
originals, edited versions and the moving part of Live Photos.

Setup:   python3 -m pip install pymobiledevice3
Run:     python3 grand_theft_photo.py
Options: --dest FOLDER   where to put the year folders
                         (default: Pictures on a Mac, Pictures/iPhone Photos on other systems)

Copying only reads from the iPhone. Files are deleted from it only if you choose that in the menu,
after each one was compared byte by byte with its copy on this computer, and after you confirm.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
import posixpath
import re
import shutil
import struct
import sys
import time
import warnings
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

if sys.platform == "win32":
    os.system("")  # switches on colors in older Windows terminals


def red(text: str, stream=None) -> str:
    """Color an error message, but only in a terminal, so saved output stays readable."""
    if (stream or sys.stdout).isatty() and "NO_COLOR" not in os.environ:
        return f"\033[1;31m{text}\033[0m"
    return text


def stop(message: str) -> None:
    """Show an error message and end the script."""
    sys.exit(red(message, sys.stderr))


try:
    from PIL import Image
    from pymobiledevice3 import usbmux
    from pymobiledevice3.exceptions import (
        AfcException,
        ConnectionFailedToUsbmuxdError,
        ConnectionTerminatedError,
        PairingError,
        PasswordRequiredError,
        NotTrustedError,
        UserDeniedPairingError,
    )
    from pymobiledevice3.lockdown import create_using_usbmux
    from pymobiledevice3.services.afc import AfcService
except ImportError as exc:
    stop(f"Missing package ({exc}).\nInstall it with:  {sys.executable} -m pip install pymobiledevice3")

# DCIM holds the camera roll. CPLAssets holds photos that arrived through iCloud.
MEDIA_ROOTS = ["/DCIM", "/PhotoData/CPLAssets"]
# Edited versions: <EDITS_ROOT>/DCIM/100APPLE/IMG_0001/Adjustments/FullSizeRender.heic
EDITS_ROOT = "/PhotoData/Mutations"
PHOTO_EXTENSIONS = {".heic", ".heif", ".jpg", ".jpeg", ".png", ".dng", ".gif", ".webp", ".tif", ".tiff"}
VIDEO_EXTENSIONS = {".mov", ".mp4", ".m4v"}

# Partly read files make Pillow warn; the script reads further by itself in that case.
warnings.filterwarnings("ignore", module="PIL")

CHUNK = 4 * 1024 * 1024
# Usually the date is near the start of the file, so read a little first and more only if needed.
READ_STEPS = [64 * 1024, 1024 * 1024, 200 * 1024 * 1024]
PARALLEL_READS = 8

TIFF_START = rb"(?:II\*\x00|MM\x00\*)"
EXIF_BLOCK = re.compile(rb"(?:Exif\x00\x00|eXIf)(?=" + TIFF_START + rb")")
EXIF_DATE = re.compile(r"(\d{4}):(\d\d):(\d\d) (\d\d):(\d\d):(\d\d)")
VIDEO_DATE = re.compile(rb"(\d{4})-(\d\d)-(\d\d)T(\d\d):(\d\d):(\d\d)")
MAX_VIDEO_HEADER = 64 * 1024 * 1024


@dataclass
class Item:
    """One file to copy."""
    path: str
    kind: str  # "photo", "video", "live" (moving part of a Live Photo) or "edited"
    folder: str  # folder of the original, such as 100APPLE
    stem: str  # name of the original without extension, such as IMG_0001
    size: int
    taken: datetime
    has_date: bool  # False: no date inside the file, so the file date was used
    modified: datetime  # to notice changes before deleting
    group: tuple[str, str]  # files that belong together, such as a Live Photo and its clip
    complete: bool = True  # False: another file of the group could not be read


@dataclass
class Group:
    """All files that belong to one name in one folder, such as IMG_0001 in /DCIM/100APPLE."""
    directory: str
    stem: str
    photos: list[str] = field(default_factory=list)
    videos: list[str] = field(default_factory=list)
    edits: list[str] = field(default_factory=list)


def default_destination() -> Path:
    pictures = Path.home() / "Pictures"
    return pictures if sys.platform == "darwin" else pictures / "iPhone Photos"


class ProgressBar:
    """Reading dates  [#####-----]  50%  detail"""

    def __init__(self, label: str, total: int) -> None:
        self.label, self.total, self.last_drawn = label, total, 0.0

    def update(self, done: int, detail: str) -> None:
        now = time.monotonic()
        if done < self.total and now - self.last_drawn < 0.1:
            return  # redrawing too often slows the script down
        self.last_drawn = now
        share = min(done / self.total, 1) if self.total else 1
        space = shutil.get_terminal_size().columns - len(self.label) - len(detail) - 14
        width = max(5, min(30, space))
        filled = int(share * width)
        bar = "█" * filled + "░" * (width - filled)
        # The code at the end clears what is left of a longer previous line.
        print(f"\r{self.label} {bar} {share:4.0%}  {detail}\033[K", end="", flush=True)


# ---------- reading the date ----------

def exif_date(data: bytes, complete: bool) -> datetime | None:
    """Find the capture date in the raw bytes of a HEIC, JPEG, PNG or DNG file.

    The last-modified date is a fallback, used only once the whole file has been read:
    before that, the real capture date may still be further on.
    """
    if re.match(TIFF_START, data):
        starts = [0]  # DNG and TIFF files are themselves TIFF blocks
    else:
        starts = [m.end() for m in EXIF_BLOCK.finditer(data)]

    for start in starts:
        try:
            exif = Image.Exif()
            exif.load(b"Exif\x00\x00" + data[start:])
            details = exif.get_ifd(0x8769)
            candidates = [details.get(0x9003), details.get(0x9004)]  # taken, digitized
            if complete:
                candidates.append(exif.get(0x0132))  # last modified
        except Exception:  # damaged or cut-off block
            continue
        for value in candidates:
            match = EXIF_DATE.match(str(value or ""))
            if match:
                try:
                    date = datetime(*map(int, match.groups()))
                except ValueError:
                    continue
                if date.year >= 1900:
                    return date
    return None


async def photo_date(afc, handle: int, size: int) -> datetime | None:
    data = b""
    for step in READ_STEPS:
        wanted = min(step, size) - len(data)
        if wanted <= 0:
            break
        data += await afc.fread(handle, wanted)
        date = exif_date(data, complete=len(data) >= min(size, READ_STEPS[-1]))
        if date:
            return date
    return None


async def video_date(afc, handle: int, size: int) -> datetime | None:
    """Find the recording date in the 'moov' header, which can be anywhere in the file."""
    position = 0
    while position + 8 <= size:
        await afc.fseek(handle, position)
        head = await afc.fread(handle, min(16, size - position))
        length, name = struct.unpack(">I4s", head[:8])
        if length == 1 and len(head) == 16:
            length = struct.unpack(">Q", head[8:])[0]
        elif length == 0:
            length = size - position
        if length < 8:
            return None
        if name == b"moov":
            await afc.fseek(handle, position)
            return moov_date(await afc.fread(handle, min(length, size - position, MAX_VIDEO_HEADER)))
        position += length
    return None


def moov_date(moov: bytes) -> datetime | None:
    # iPhones store the local time of the recording here.
    if b"com.apple.quicktime.creationdate" in moov:
        match = VIDEO_DATE.search(moov)
        if match:
            with contextlib.suppress(ValueError):
                return datetime(*map(int, match.groups()))
    # Other videos: seconds since 1904, in UTC.
    start = moov.find(b"mvhd") + 4
    if start >= 4 and len(moov) >= start + 12:
        wide = moov[start] == 1
        seconds = struct.unpack_from(">Q" if wide else ">I", moov, start + 4)[0]
        with contextlib.suppress(OverflowError, ValueError, OSError):
            date = datetime(1904, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=seconds)
            if date.year >= 1990:
                return date.astimezone().replace(tzinfo=None)
    return None


async def read_date(afc, path: str, info: dict) -> tuple[datetime, bool]:
    """Return the date, and whether it came from inside the file."""
    find_date = video_date if extension(path) in VIDEO_EXTENSIONS else photo_date
    handle = await afc.fopen(path)
    try:
        date = await find_date(afc, handle, info["st_size"])
    finally:
        await afc.fclose(handle)
    if date:
        return date, True
    return min(info["st_birthtime"], info["st_mtime"]), False


# ---------- scanning ----------

def extension(path: str) -> str:
    return posixpath.splitext(path)[1].lower()


async def find_media(afc, folder: str) -> list[str]:
    try:
        names = await afc.listdir(folder)
    except ConnectionTerminatedError:
        raise
    except AfcException:
        return []  # folder does not exist on this iPhone
    found = []
    for name in sorted(names):
        if name.startswith("."):
            continue
        path = posixpath.join(folder, name)
        if extension(name) in PHOTO_EXTENSIONS | VIDEO_EXTENSIONS:
            found.append(path)
        elif not extension(name) and await afc.isdir(path):
            found += await find_media(afc, path)
    return found


def group_files(media: list[str], edits: list[str]) -> list[Group]:
    groups: dict[tuple[str, str], Group] = {}

    def group(directory: str, stem: str) -> Group:
        return groups.setdefault((directory.lower(), stem.lower()), Group(directory, stem))

    stems = {posixpath.splitext(path)[0].lower() for path in media}
    for path in media:
        directory, name = posixpath.split(path)
        stem = posixpath.splitext(name)[0]
        # Some iOS versions keep the edited IMG_0001 as IMG_E0001 beside the original.
        original = re.sub(r"^IMG_E(?=\d+$)", "IMG_", stem)
        if original != stem and posixpath.join(directory, original).lower() in stems:
            group(directory, original).edits.append(path)
        elif extension(path) in VIDEO_EXTENSIONS:
            group(directory, stem).videos.append(path)
        else:
            group(directory, stem).photos.append(path)

    for path in edits:
        if posixpath.splitext(posixpath.basename(path))[0].lower() != "fullsizerender":
            continue  # intermediate files that the Photos app keeps for itself
        original = posixpath.dirname(posixpath.dirname(path))[len(EDITS_ROOT):]
        target = group(*posixpath.split(original))
        is_video = extension(path) in VIDEO_EXTENSIONS
        if not any((extension(e) in VIDEO_EXTENSIONS) == is_video for e in target.edits):
            target.edits.append(path)
    return list(groups.values())


async def read_group(afc, group: Group, failed: list[str]) -> list[Item]:
    items = []
    complete = True

    async def add(path: str, kind: str, date: tuple[datetime, bool] | None = None) -> None:
        nonlocal complete
        try:
            info = await afc.stat(path)
            taken, has_date = date or await read_date(afc, path, info)
        except ConnectionTerminatedError:
            raise
        except AfcException:
            failed.append(path)
            complete = False
            return
        folder = posixpath.basename(group.directory)
        key = (group.directory.lower(), group.stem.lower())
        items.append(Item(path, kind, folder, group.stem, info["st_size"], taken, has_date, info["st_mtime"], key))

    for path in group.photos:
        await add(path, "photo")
    for path in group.videos:
        # A .mov next to a photo of the same name is its moving part.
        if items and items[0].kind == "photo" and extension(path) == ".mov":
            await add(path, "live", (items[0].taken, items[0].has_date))
        else:
            await add(path, "video")
    for path in group.edits:
        # Same date as the original, so that both end up in the same year.
        await add(path, "edited", (items[0].taken, items[0].has_date) if items else None)
    for item in items:
        item.complete = complete
    return items


async def scan(afc) -> tuple[list[Item], list[str]]:
    """Return the items and the unreadable files."""
    print("🔎 Casing the joint: looking for photos and videos...")
    media = []
    for root in MEDIA_ROOTS:
        media += await find_media(afc, root)
    groups = group_files(media, await find_media(afc, EDITS_ROOT))

    if not groups:
        return [], []

    items, failed, done = [], [], 0
    bar = ProgressBar("📖 Reading dates", len(groups))
    limit = asyncio.Semaphore(PARALLEL_READS)

    async def one(group: Group) -> None:
        nonlocal done
        async with limit:
            items.extend(await read_group(afc, group, failed))
            done += 1
            bar.update(done, f"{done}/{len(groups)}")

    await asyncio.gather(*(one(g) for g in groups))
    print()
    return items, failed


# ---------- copying ----------

def file_name(item: Item, with_folder: bool) -> str:
    stem = f"{item.folder}_{item.stem}" if with_folder else item.stem
    if item.kind == "edited":
        stem += "_edited"
    return stem + posixpath.splitext(item.path)[1]


def local_names(items: list[Item]) -> dict[str, str]:
    """Names on this computer: IMG_0001.HEIC, IMG_0001.MOV, IMG_0001_edited.HEIC.

    iPhones reuse names (100APPLE/IMG_0001, 101APPLE/IMG_0001): the folder is added to those.
    """
    counts = Counter(stem for _, stem in {(i.folder, i.stem.lower()) for i in items})
    return {item.path: file_name(item, counts[item.stem.lower()] > 1) for item in items}


def already_copied(item: Item, folder: Path) -> bool:
    """Was this file copied here before, even if under its other possible name?

    Copies get the capture date as their file date, so size and date together identify them.
    """
    for with_folder in (False, True):
        target = folder / file_name(item, with_folder)
        if target.exists():
            info = target.stat()
            if info.st_size == item.size and abs(info.st_mtime - item.taken.timestamp()) <= 2:
                return True
    return False


async def copy_file(afc, item: Item, target: Path, progress) -> None:
    """Copy under a temporary name first, so an interrupted copy never looks complete."""
    partial = target.with_name(target.name + ".part")
    handle = await afc.fopen(item.path)
    try:
        with open(partial, "wb") as out:
            left = item.size
            while left > 0:
                data = await afc.fread(handle, min(CHUNK, left))
                if not data:
                    raise OSError("the iPhone sent less data than expected")
                out.write(data)
                left -= len(data)
                progress(len(data))
        timestamp = item.taken.timestamp()
        os.utime(partial, (timestamp, timestamp))
        partial.replace(target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    finally:
        with contextlib.suppress(AfcException, ConnectionTerminatedError):
            await afc.fclose(handle)


async def copy_year(afc, items: list[Item], folder: Path) -> None:
    folder.mkdir(parents=True, exist_ok=True)
    names = local_names(items)
    todo, skipped = [], 0
    for item in sorted(items, key=lambda i: i.path):
        if already_copied(item, folder):
            skipped += 1
            continue
        name = Path(names[item.path])
        target = folder / name
        number = 1
        # A different file already has this name: keep both by adding a number.
        while target.exists() and target.stat().st_size != item.size:
            target = folder / f"{name.stem}_{number}{name.suffix}"
            number += 1
        if target.exists():
            skipped += 1
            continue
        todo.append((item, target))

    needed = sum(item.size for item, _ in todo)
    if needed > shutil.disk_usage(folder).free:
        free = shutil.disk_usage(folder).free
        print(red(f"💾 Not enough disk space: {needed / 1e9:.1f} GB needed, but only {free / 1e9:.1f} GB free. "
                  "Nothing was copied."))
        return

    copied, failed = Counter(), []
    number = received = 0
    bar = ProgressBar("🚚 Copying", needed)

    def progress(size: int) -> None:
        nonlocal received
        received += size
        bar.update(received, f"{number}/{len(todo)} files, {received / 1e9:.2f}/{needed / 1e9:.2f} GB")

    for number, (item, target) in enumerate(todo, 1):
        try:
            await copy_file(afc, item, target, progress)
            copied[item.kind] += 1
        except ConnectionTerminatedError:
            raise
        except (AfcException, OSError) as exc:
            failed.append(f"{item.path}: {exc}")
    if todo:
        print()

    if copied:
        print(f"🎉 Clean getaway! Copied {sum(copied.values())} files to {folder}")
        print(f"   📷 {copied['photo']} photos  🎬 {copied['video']} videos  "
              f"✨ {copied['live']} Live Photo clips  🎨 {copied['edited']} edited versions")
    elif not failed:
        print(f"👌 Nothing new to copy: everything is already in {folder}")
    if skipped:
        print(f"⏩ Skipped {skipped} files that were already there")
    if failed:
        print(red(f"❌ Could not copy {len(failed)} files:"))
        for line in failed:
            print(red("  " + line))


# ---------- deleting from the iPhone ----------

def possible_copies(item: Item, folder: Path) -> list[Path]:
    """Files on this computer that could be the copy of this item, judging by name and size."""
    found = []
    for with_folder in (False, True):
        name = Path(file_name(item, with_folder))
        candidate, number = folder / name, 0
        while candidate.is_file():
            if candidate.stat().st_size == item.size:
                found.append(candidate)
            number += 1
            candidate = folder / f"{name.stem}_{number}{name.suffix}"
    return found


def read_part(path: Path, position: int, size: int) -> bytes:
    with open(path, "rb") as file:
        file.seek(position)
        return file.read(size)


async def has_identical_copy(afc, item: Item, folder: Path, progress) -> bool:
    """Compare every byte on the iPhone with the copies on this computer."""
    copies = possible_copies(item, folder)
    if not copies or item.size == 0:
        progress(item.size)
        return False
    handle = await afc.fopen(item.path)
    try:
        position = 0
        while position < item.size:
            data = await afc.fread(handle, min(CHUNK, item.size - position))
            if data:
                copies = [path for path in copies if read_part(path, position, len(data)) == data]
            if not data or not copies:
                progress(item.size - position)
                return False
            position += len(data)
            progress(len(data))
    finally:
        with contextlib.suppress(AfcException, ConnectionTerminatedError):
            await afc.fclose(handle)
    return True


async def verify(afc, items: list[Item], destination: Path) -> list[Item]:
    """Return the items that are safe to delete.

    Files that belong together are only deleted together: if the clip of a Live Photo
    is not on this computer, the photo stays on the iPhone as well.
    """
    groups = defaultdict(list)
    for item in items:
        groups[item.group].append(item)

    total, checked, safe = sum(item.size for item in items), 0, []
    bar = ProgressBar("🔬 Verifying", total)

    def progress(size: int) -> None:
        nonlocal checked
        checked += size
        bar.update(checked, f"{checked / 1e9:.2f}/{total / 1e9:.2f} GB")

    for group in groups.values():
        has_original = any(item.kind in {"photo", "video"} for item in group)
        identical = has_original and all(item.complete for item in group)
        for item in group:
            if not identical:
                progress(item.size)
                continue
            try:
                identical = await has_identical_copy(afc, item, destination / str(item.taken.year), progress)
            except ConnectionTerminatedError:
                raise
            except (AfcException, OSError):
                identical = False
        if identical:
            safe += group
    print()
    return safe


async def free_space(afc) -> int | None:
    try:
        return int((await afc.get_device_info())["FSFreeBytes"])
    except ConnectionTerminatedError:
        raise
    except (AfcException, KeyError, ValueError):
        return None


async def delete_year(afc, year: int, all_items: list[Item], destination: Path) -> set[str]:
    """Delete the copied files of one year from the iPhone. Returns the paths that are gone."""
    if input("☁️  Is iCloud Photos turned on (iPhone Settings > your name > iCloud > Photos)? [y/n]: "
             ).strip().lower() not in {"n", "no"}:
        print(red("✋ Then iCloud manages these photos and this script should not delete them. Nothing was deleted."))
        print("   Delete them in the Photos app instead. That also removes them from iCloud and your other devices.")
        return set()

    keys = {item.group for item in all_items if item.taken.year == year}
    items = [item for item in all_items if item.group in keys]
    safe = await verify(afc, items, destination)
    kept = len(items) - len(safe)
    if kept:
        print(f"🛟 {kept} files stay on the iPhone: they, or files that belong to them, have no identical copy "
              f"in {destination / str(year)}")
    if not safe:
        print("👌 Nothing to delete.")
        return set()

    size = sum(item.size for item in safe)
    before = await free_space(afc)
    print(f"✅ {len(safe)} files are safely on this computer, byte for byte.")
    print(f"🧹 Deleting them frees about {readable_size(size)} on the iPhone.")
    if before is not None:
        print(f"   Free now: {readable_size(before)}. Afterwards: about {readable_size(before + size)}.")
    print(red("⚠️  This cannot be undone. The files do not go to 'Recently Deleted', and the copies on this\n"
              "   computer may then be the only ones. The Photos app may keep showing previews of them."))
    if input("Type DELETE to delete them from the iPhone, or press Enter to cancel: ").strip() != "DELETE":
        print("👍 Cancelled. Nothing was deleted.")
        return set()

    deleted, failed = {}, []
    bar = ProgressBar("🔥 Destroying the evidence", len(safe))
    for number, item in enumerate(safe, 1):
        try:
            info = await afc.stat(item.path)
            if (info["st_size"], info["st_mtime"]) != (item.size, item.modified):
                failed.append(f"{item.path}: changed since it was checked, so it was kept")
            else:
                await afc.rm_single(item.path)
                deleted[item.path] = item.size
        except ConnectionTerminatedError:
            print(red(f"\n❌ Connection lost after deleting {len(deleted)} of {len(safe)} files."))
            raise
        except AfcException as exc:
            failed.append(f"{item.path}: {exc}")
        bar.update(number, f"{number}/{len(safe)}")
    print()

    print(f"🎉 Deleted {len(deleted)} files from the iPhone: {readable_size(sum(deleted.values()))} freed.")
    after = await free_space(afc)
    if after is not None:
        print(f"   The iPhone now reports {readable_size(after)} free. It can take a while to catch up.")
    if failed:
        print(red(f"❌ Could not delete {len(failed)} files:"))
        for line in failed:
            print(red("  " + line))
    return set(deleted)


# ---------- menu ----------

COLUMNS = {"photo": "📷 Photos", "video": "🎬 Videos", "live": "✨ Live clips", "edited": "🎨 Edited"}
COLUMN_WIDTH = 15


def readable_size(size: int) -> str:
    """Decimal units, the same as Finder shows."""
    return f"{size / 1e9:.1f} GB" if size >= 999_950_000 else f"{size / 1e6:.1f} MB"


def show_years(by_year: dict[int, list[Item]]) -> None:
    def row(label: str, items: list[Item]) -> str:
        counts = Counter(item.kind for item in items)
        return f"{label:<5}" + "".join(
            f"{value:>{COLUMN_WIDTH}}"
            for value in [*(counts[kind] for kind in COLUMNS), len(items), readable_size(sum(i.size for i in items))]
        )

    # An emoji is as wide as two characters but counts as one, hence the -1.
    header = f"{'Year':<5}" + "".join(f"{title:>{COLUMN_WIDTH - 1}}" for title in [*COLUMNS.values(), "🧮 Total", "💾 Size"])
    line = "-" * (5 + COLUMN_WIDTH * (len(COLUMNS) + 2))
    print("\n" + header + "\n" + line)
    any_guessed = False
    for year in sorted(by_year):
        guessed = sum(not i.has_date and i.kind in {"photo", "video"} for i in by_year[year])
        any_guessed = any_guessed or guessed > 0
        print(row(str(year), by_year[year]) + (f"   ⚠️  {guessed} by file date" if guessed else ""))
    print(line)
    print(row("Total", [item for items in by_year.values() for item in items]))
    if any_guessed:
        print("⚠️  'By file date' means the file has no date inside it, so its year may be wrong.")


async def menu(afc, destination: Path) -> None:
    items, failed = await scan(afc)
    if failed:
        print(red(f"❌ {len(failed)} files could not be read and are not counted."))
    if not items:
        print("🤷 No photos or videos found on the iPhone.")
        return
    by_year = defaultdict(list)
    for item in items:
        by_year[item.taken.year].append(item)

    while by_year:
        show_years(by_year)
        print("\n📅 Type a year to copy it, for example 2023")
        print("🧹 Type 'delete 2023' to delete copied files from the iPhone")
        answer = input("👉 Your choice (or q to quit): ").strip().lower()
        if answer in {"q", "quit", ""}:
            print("👋 Bye!")
            return
        match = re.fullmatch(r"(delete\s+)?(\d{1,4})", answer, re.ASCII)
        if not match or int(match[2]) not in by_year:
            print("🤔 There is nothing for that. Type a year from the list, or 'delete' and a year.")
            continue
        year = int(match[2])
        if not match[1]:
            await copy_year(afc, by_year[year], destination / str(year))
            continue
        gone = await delete_year(afc, year, [i for group in by_year.values() for i in group], destination)
        by_year = {y: left for y, group in by_year.items() if (left := [i for i in group if i.path not in gone])}
    print("🏁 There are no photos or videos left on the iPhone.")


async def main() -> None:
    parser = argparse.ArgumentParser(description="Copy photos and videos from a connected iPhone by year, "
                                                 "and optionally delete copied ones from it.")
    parser.add_argument("--dest", type=Path, default=default_destination(),
                        help="destination folder; a subfolder is made for each year")
    args = parser.parse_args()

    devices = [d for d in await usbmux.list_devices() if d.connection_type == "USB"]
    if not devices:
        stop("📵 No iPhone found. Check the cable, unlock the iPhone and try again.")
    if len(devices) > 1:
        stop("📱 More than one device is connected. Leave only the iPhone plugged in and try again.")

    print("🕵️  Grand Theft Photo\n")
    print("🔌 Connecting. If the iPhone asks, tap 'Trust' and enter your passcode.")
    phone = await create_using_usbmux(serial=devices[0].serial, connection_type="USB")
    async with AfcService(phone) as afc:
        await menu(afc, args.dest.expanduser())


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")  # terminals that cannot show emojis
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, EOFError):
        print("\n🛑 Stopped.")
    except (PasswordRequiredError, NotTrustedError, UserDeniedPairingError, PairingError):
        stop("🔒 The iPhone is locked or does not trust this computer. Unlock it, tap 'Trust' and try again.")
    except ConnectionFailedToUsbmuxdError:
        stop("🔌 The Apple USB service on this computer is not reachable. Reconnect the iPhone and try again.")
    except (ConnectionTerminatedError, ConnectionError):
        stop("\n💔 The connection to the iPhone was lost. Reconnect it and run the script again; "
             "files already copied will be skipped.")
