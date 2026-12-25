"""A hidden outage is one file: a zip archive with the files that a program gets, and the answer."""

import json
import zipfile
from pathlib import Path

ANSWER = "expected.json"


def pack(folder: Path, file: Path):
    """The same files always give the same archive."""
    with zipfile.ZipFile(file, "w") as z:
        for p in sorted(folder.iterdir()):
            z.writestr(zipfile.ZipInfo(p.name), p.read_bytes())


def unpack(file: Path, folder: Path):
    """Everything but the answer."""
    with zipfile.ZipFile(file) as z:
        z.extractall(folder, [n for n in z.namelist() if n != ANSWER])


def answer(file: Path) -> dict:
    with zipfile.ZipFile(file) as z:
        return json.loads(z.read(ANSWER))
