"""Make sure ffmpeg/ffprobe are discoverable in every entry point."""

import glob
import os


def ensure_ffmpeg_on_path():
    """Prepend a known ffmpeg bin directory to PATH when needed.

    Windows installs ffmpeg via winget in a versioned folder that is not always
    inherited by long-running processes (e.g. the Flask web UI), so relying on
    the user's shell PATH is fragile. FFMPEG_BIN_DIR in .env wins; otherwise we
    look in the usual winget/chocolatey/system locations.
    """
    current = os.environ.get("PATH", "").split(os.pathsep)
    candidates = []

    configured = (os.getenv("FFMPEG_BIN_DIR") or "").strip()
    if configured:
        candidates.append(configured)

    local = os.getenv("LOCALAPPDATA", "")
    if local:
        winget_root = os.path.join(local, "Microsoft", "WinGet", "Packages")
        candidates.extend(sorted(glob.glob(os.path.join(
            winget_root, "Gyan.FFmpeg_*", "ffmpeg-*-full_build", "bin"
        )), reverse=True))

    candidates.extend([
        os.path.join(local, "Microsoft", "WinGet", "Links"),
        r"C:\ffmpeg\bin",
        r"C:\Program Files\ffmpeg\bin",
        r"C:\ProgramData\chocolatey\bin",
    ])

    for directory in candidates:
        if not directory or not os.path.isdir(directory):
            continue
        exe = "ffmpeg.exe" if os.name == "nt" else "ffmpeg"
        if not os.path.isfile(os.path.join(directory, exe)):
            continue
        normalized = os.path.normcase(os.path.abspath(directory))
        if any(os.path.normcase(os.path.abspath(p)) == normalized for p in current):
            return directory
        os.environ["PATH"] = directory + os.pathsep + os.environ.get("PATH", "")
        print(f"🎬 ffmpeg added to PATH: {directory}")
        return directory

    return None
