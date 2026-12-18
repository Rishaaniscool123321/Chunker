#!/usr/bin/env python3
"""Build dist/chunker-skill.zip: the skills/chunker folder, ready to upload to Claude, ChatGPT or other Agent Skills tools."""
import sys
import zipfile
from pathlib import Path

AI_DIR = Path(__file__).resolve().parent.parent
SKILL = AI_DIR / "skills" / "chunker"


def main() -> int:
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else AI_DIR.parent / "dist" / "chunker-skill.zip"
    out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(SKILL.rglob("*")):
            if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
                zf.write(path, "chunker/" + path.relative_to(SKILL).as_posix())
    print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
