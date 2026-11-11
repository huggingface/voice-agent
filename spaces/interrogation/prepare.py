"""Stage an HF Docker Space from this backend and an approved room directory.

No upload or model call is made. The output is a self-contained Docker build context.
"""

import argparse
import shutil
from pathlib import Path


MODULES = ("__init__.py", "interrogation.py", "realtime.py", "tools.py")
PUBLIC_SUFFIXES = frozenset({
    ".html", ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg", ".gif",
    ".webp", ".avif", ".svg", ".ico", ".woff", ".woff2", ".ttf", ".otf",
    ".wav", ".mp3", ".ogg", ".mp4", ".webm",
})


def prepare(room: Path, output: Path) -> Path:
    room, output = room.resolve(), output.resolve()
    if not (room / "index.html").is_file():
        raise ValueError("The approved room directory must contain index.html")
    if output == room or room in output.parents:
        raise ValueError("The output must be outside the room directory")
    if output.exists():
        raise FileExistsError("Choose a new output directory; existing files are never replaced")
    # The backend and the public static root must remain separate. Do not follow
    # asset symlinks that could unintentionally pull credentials/source into it.
    for path in room.rglob("*"):
        relative = path.relative_to(room)
        if path.is_symlink():
            raise ValueError("Room assets must not contain symbolic links")
        if any(part.startswith(".") for part in relative.parts):
            raise ValueError(f"Only public browser assets may be staged; hidden path: {relative}")
        if not path.is_dir() and (not path.is_file() or path.suffix.lower() not in PUBLIC_SUFFIXES):
            raise ValueError(f"Only public browser assets may be staged; unsupported file: {relative}")
    here = Path(__file__).resolve().parent
    source = here.parents[1] / "src" / "voice_agent"
    for name in MODULES:
        if not (source / name).is_file():
            raise FileNotFoundError(source / name)
    output.mkdir(parents=True)
    try:
        for name in ("Dockerfile", "README.md", "requirements.txt"):
            shutil.copy2(here / name, output / name)
        package = output / "voice_agent"
        package.mkdir()
        for name in MODULES:
            shutil.copy2(source / name, package / name)
        shutil.copytree(room, output / "room")
    except BaseException:
        shutil.rmtree(output)
        raise
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--room", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    try:
        output = prepare(args.room, args.output)
    except (ValueError, OSError) as exc:
        parser.exit(1, f"Cannot prepare Space: {exc}\n")
    print(f"Prepared Docker Space at {output}")


if __name__ == "__main__":
    main()
