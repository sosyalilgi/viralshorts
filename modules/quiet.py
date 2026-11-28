"""Windows'ta arka plan süreçlerinin konsol penceresi açmasını engeller.

pythonw.exe ile çalışan bir süreç bile `subprocess` ile PowerShell/ffmpeg
çağırdığında kısa bir konsol penceresi açılabilir. Bu sarmalayıcı tüm çağrılara
CREATE_NO_WINDOW bayrağını ekler; mevcut creationflags verilmişse onu ezmez.

Linux/macOS'ta hiçbir şey değiştirmez (bayrak eklenmez).
"""

import os
import subprocess

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)


def _flags(kwargs):
    if IS_WINDOWS and "creationflags" not in kwargs:
        kwargs["creationflags"] = CREATE_NO_WINDOW
    return kwargs


def run(*args, **kwargs):
    return subprocess.run(*args, **_flags(kwargs))


def check_output(*args, **kwargs):
    return subprocess.check_output(*args, **_flags(kwargs))


def call(*args, **kwargs):
    return subprocess.call(*args, **_flags(kwargs))


def Popen(*args, **kwargs):
    return subprocess.Popen(*args, **_flags(kwargs))


def patch_ffmpeg():
    """ffmpeg-python'ın Popen çağrısını penceresiz yapar (tek seferlik).

    ffmpeg-python'in run()/run_async() fonksiyonları keyfi kwargs kabul etmez;
    creationflags geçirmek 'unexpected keyword argument' hatası verir. Bu
    yüzden kendi modülündeki `subprocess` nesnesini proxy ile sarıyoruz.
    """
    if not IS_WINDOWS or getattr(patch_ffmpeg, "_done", False):
        return
    try:
        import ffmpeg._run as ffmpeg_run
    except ImportError:
        return

    original = ffmpeg_run.subprocess

    class _QuietSubprocess:
        @staticmethod
        def Popen(*args, **kwargs):
            return Popen(*args, **kwargs)

        def __getattr__(self, name):
            return getattr(original, name)

    ffmpeg_run.subprocess = _QuietSubprocess()
    patch_ffmpeg._done = True
