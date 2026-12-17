#!/usr/bin/env python3
"""A tiny stand-in for the real chunker-cli, used only by the tests in this folder.

It mimics the parts of the real CLI that chunker_tool.py relies on:
  * `-f ?` prints the "should be one of the following values" list and fails
  * `messenger` answers a detect_version request on stdin with a JSON line
  * a normal conversion prints "Converting from ...", percentages and "Conversion complete!"
  * an input without level.dat prints "Failed to find suitable reader for the world." and exits 0
    (this is what the real CLI did before exit codes were fixed)

Set FAKE_CHUNKER_FAIL=oom to simulate an out-of-memory exit (code 12).
"""
import json
import os
import sys
from pathlib import Path

FORMATS = [
    "BEDROCK_R20_80", "BEDROCK_R21_100", "BEDROCK_R21_130", "BEDROCK_R26_70",
    "JAVA_1_12_2", "JAVA_1_20", "JAVA_1_20_4", "JAVA_1_20_5", "JAVA_1_21", "JAVA_1_21_11", "JAVA_26_4",
]


def detect(path: Path):
    if not (path / "level.dat").exists():
        return None
    if (path / "db").is_dir():
        return {"id": "BEDROCK_R20_80", "version": "1.20.80", "type": "BEDROCK", "label": "Bedrock Edition"}
    return {"id": "JAVA_1_20_5", "version": "1.20.5", "type": "JAVA", "label": "Java Edition"}


def messenger():
    for line in sys.stdin:
        request = json.loads(line)
        found = detect(Path(request["inputPath"]))
        if found:
            print(json.dumps({"type": "response", "requestId": request["requestId"],
                              "output": {"input": found, "writers": [], "formats": [], "warnings": None}}))
        else:
            print(json.dumps({"type": "error", "requestId": request["requestId"], "cancelled": False,
                              "error": "World format is not supported."}))
        sys.stdout.flush()


def main(argv):
    argv = [a for a in argv if not a.startswith("-Xm")]
    if argv == ["messenger"]:
        messenger()
        return 0
    opts = dict(zip(argv[::2], argv[1::2]))
    fmt = opts.get("-f")
    if fmt not in FORMATS and fmt != "INPUT":
        print("Invalid value for option '--outputFormat': Invalid value '%s', should be one of the following values: %s"
              % (fmt, ", ".join(["INPUT"] + FORMATS + ["PREVIEW", "SETTINGS"])), file=sys.stderr)
        return 2
    source = Path(opts["-i"])
    found = detect(source)
    if not found:
        print("Failed to find suitable reader for the world.", file=sys.stderr)
        return 0
    if os.environ.get("FAKE_CHUNKER_FAIL") == "oom":
        print("java.lang.OutOfMemoryError: Java heap space", file=sys.stderr)
        return 12
    edition = "Bedrock" if fmt.startswith("BEDROCK") else "Java"
    print("Converting from %s %s to %s %s" % (found["label"].split()[0], found["version"], edition, fmt))
    out = Path(opts["-o"])
    out.mkdir(parents=True, exist_ok=True)
    (out / "level.dat").write_bytes(b"fake")
    (out / ("db" if edition == "Bedrock" else "region")).mkdir(exist_ok=True)
    (out / "converted_with.json").write_text(json.dumps({"args": argv}))
    for pct in ("0.00%", "25.00%", "50.00%", "100.00%"):
        print(pct)
    print("Conversion complete! Took 0h 0m 1s 0ms")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
