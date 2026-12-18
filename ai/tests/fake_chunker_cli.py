#!/usr/bin/env python3
"""A tiny stand-in for the real chunker-cli, used only by the tests in this folder.

It mimics what the real CLI (checked against chunker-cli 1.22.1 and this branch's build) prints, on which stream,
and with which exit code:
  * JAVA_TOOL_OPTIONS set: the JVM prints "Picked up JAVA_TOOL_OPTIONS: ..." on stderr first
  * unknown options or a bad -f value: picocli's message plus usage on stderr, exit code 2; a bad -f lists
    "should be one of the following values: INPUT, ..., PREVIEW, SETTINGS"
  * `messenger` answers a detect_version request on stdin with one JSON line on stdout, exits when stdin closes
  * a conversion prints "Converting from <Edition> <version> to <Edition> <version>" and "NN.NN%" lines on stdout,
    "Missing <type> mapping for <id>" lines on stderr, then "Conversion complete! Took ..." and exits 0
  * an input without level.dat prints "Failed to find suitable reader for the world." on stderr and exits 1
    (FAKE_CHUNKER_LEGACY=1: exit 0, like releases up to 1.22.1)
  * --keepOriginalNBT across editions prints the NBT message on stderr and exits 1 (0 with FAKE_CHUNKER_LEGACY=1)
  * inline JSON that fails to parse: "Failed to parse <name>." plus a stack trace with "Caused by:", exit 1
  * a settings value that isn't "{...}" and isn't a file: picocli conversion error, exit 2

FAKE_CHUNKER_FAIL=oom  -> OutOfMemoryError, exit code 12
FAKE_CHUNKER_FAIL=oom-wrapped -> OutOfMemoryError in a worker thread: wrapped in other exceptions, exit code 1
FAKE_CHUNKER_FAIL=crash -> writes part of the output, then "Failed with exception" and a stack trace, exit 1
FAKE_CHUNKER_SLOW=<seconds> -> pause that long between progress lines
"""
import json
import os
import sys
import time
from pathlib import Path

FORMATS = [
    "BEDROCK_R20_80", "BEDROCK_R21_100", "BEDROCK_R21_130", "BEDROCK_R26_10", "BEDROCK_R26_70",
    "JAVA_1_12_2", "JAVA_1_20", "JAVA_1_20_4", "JAVA_1_20_5", "JAVA_1_21", "JAVA_1_21_11", "JAVA_26_4",
]
JSON_OPTIONS = {
    "-m": "block mappings", "--blockMappings": "block mappings",
    "-s": "world settings", "--worldSettings": "world settings",
    "-p": "pruning settings", "--pruning": "pruning settings",
    "-c": "converter settings", "--converterSettings": "converter settings",
    "-r": "custom dimension", "--dimensionRegistry": "custom dimension",
    "-d": "dimension mappings", "--dimensionMappings": "dimension mappings",
    "-b": "biome mappings", "--biomeMappings": "biome mappings",
}
VALUE_OPTIONS = {"-i", "--inputDirectory", "-o", "--outputDirectory", "-f", "--outputFormat", *JSON_OPTIONS}
FLAG_OPTIONS = {"-k", "--keepOriginalNBT"}
LEGACY = os.environ.get("FAKE_CHUNKER_LEGACY") == "1"
USAGE = "Usage: Chunker [-hkV] [-b=<biomeMappings>] ... -f=<format> -i=<inputDirectory> -o=<outputDirectory>"


def err(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


def detect(path: Path):
    if not (path / "level.dat").exists():
        return None
    if (path / "db").is_dir():
        return {"id": "BEDROCK_R20_80", "version": "1.20.80", "type": "BEDROCK", "label": "Bedrock Edition"}
    return {"id": "JAVA_1_20_5", "version": "1.20.5", "type": "JAVA", "label": "Java Edition"}


def format_version(fmt: str) -> str:
    edition, _, rest = fmt.partition("_")
    if edition == "BEDROCK":
        return "1." + rest.lstrip("R").replace("_", ".")
    return rest.replace("_", ".")


def messenger() -> int:
    for line in sys.stdin:
        request = json.loads(line)
        found = detect(Path(request["inputPath"]))
        if found:
            print(json.dumps({"output": {"input": found, "writers": [], "formats": [], "warnings": None},
                              "type": "response", "requestId": request["requestId"]}), flush=True)
        else:
            print(json.dumps({"cancelled": False, "error": "World format is not supported.", "errorId": "",
                              "type": "error", "requestId": request["requestId"]}), flush=True)
    return 0


def usage_error(message: str) -> int:
    err(message)
    err(USAGE)
    return 2


def main(argv) -> int:
    if os.environ.get("JAVA_TOOL_OPTIONS"):
        err("Picked up JAVA_TOOL_OPTIONS: %s" % os.environ["JAVA_TOOL_OPTIONS"])
    if argv == ["messenger"]:
        return messenger()

    opts, flags, i = {}, set(), 0
    while i < len(argv):
        arg = argv[i]
        if arg in FLAG_OPTIONS:
            flags.add(arg)
            i += 1
        elif arg in VALUE_OPTIONS and i + 1 < len(argv):
            opts[arg] = argv[i + 1]
            i += 2
        else:
            return usage_error("Unknown option: '%s'" % arg)
    fmt = opts.get("-f")
    if fmt not in FORMATS + ["INPUT", "PREVIEW", "SETTINGS"]:
        return usage_error("Invalid value for option '--outputFormat': Invalid value '%s', should be one of the "
                           "following values: %s" % (fmt, ", ".join(["INPUT"] + FORMATS + ["PREVIEW", "SETTINGS"])))
    for option, value in opts.items():
        if option in JSON_OPTIONS and not value.strip().startswith("{") and not Path(value).is_file():
            return usage_error("Invalid value for option '%s': cannot convert '%s' to JsonObjectOrFile "
                               "(java.lang.IllegalArgumentException: java.nio.file.NoSuchFileException: %s)"
                               % (option, value, value))

    # Settings are parsed (and can fail) before the world is read
    for option, value in opts.items():
        if option not in JSON_OPTIONS:
            continue
        text = Path(value).read_text() if not value.strip().startswith("{") else value
        try:
            parsed = json.loads(text)
            if any(str(key).startswith("minecraft:nope") for key in parsed):
                raise ValueError('Unknown input biome for mapping "minecraft:nope": "minecraft:plains"')
        except ValueError as exc:
            err("Failed to parse %s." % JSON_OPTIONS[option])
            err("java.lang.RuntimeException: java.lang.IllegalArgumentException: %s" % exc)
            err("\tat com.hivemc.chunker.cli.CLI.run(CLI.java:300)")
            err("Caused by: java.lang.IllegalArgumentException: %s" % exc)
            err("\t... 9 more")
            return 1

    found = detect(Path(opts["-i"]))
    if not found:
        err("Failed to find suitable reader for the world.")
        return 0 if LEGACY else 1
    if fmt == "INPUT":
        fmt = found["id"]
    edition = "Bedrock" if fmt.startswith("BEDROCK") else "Java"
    print("Converting from %s %s to %s %s" % (found["label"].split()[0], found["version"], edition, format_version(fmt)),
          flush=True)
    if flags & FLAG_OPTIONS and edition.upper() != found["type"]:
        err("Original NBT is not available for this conversion due to differing formats. Please disable it to continue.")
        return 0 if LEGACY else 1
    if os.environ.get("FAKE_CHUNKER_FAIL") == "oom":
        err("java.lang.OutOfMemoryError: Java heap space")
        return 12

    out = Path(opts["-o"])
    out.mkdir(parents=True, exist_ok=True)
    (out / "level.dat").write_bytes(b"fake")
    (out / ("db" if edition == "Bedrock" else "region")).mkdir(exist_ok=True)
    (out / "converted_with.json").write_text(json.dumps({"args": argv, "java_tool_options": os.environ.get("JAVA_TOOL_OPTIONS")}))
    slow = float(os.environ.get("FAKE_CHUNKER_SLOW") or 0)
    for pct in ("0.00%", "25.00%", "50.00%"):
        print(pct, flush=True)
        time.sleep(slow)
    err("Missing entity mapping for VILLAGER")
    err("Missing entity mapping for COW")
    err("Missing block entity mapping for minecraft:custom_thing")
    if os.environ.get("FAKE_CHUNKER_FAIL") == "oom-wrapped":
        err("Failed with exception")
        err("java.util.concurrent.CompletionException: com.google.common.util.concurrent.ExecutionError: "
            "java.lang.OutOfMemoryError: Java heap space")
        err("\tat java.base/java.util.concurrent.CompletableFuture.completeExceptionally(CompletableFuture.java:2162)")
        err("Caused by: java.lang.OutOfMemoryError: Java heap space")
        return 1
    if os.environ.get("FAKE_CHUNKER_FAIL") == "crash":
        err("Failed with exception")
        err("java.util.concurrent.CompletionException: java.lang.IllegalStateException: Region file is corrupt")
        err("\tat java.base/java.util.concurrent.CompletableFuture.encodeThrowable(CompletableFuture.java:315)")
        err("Caused by: java.lang.IllegalStateException: Region file is corrupt")
        return 1
    print("100.00%", flush=True)
    print("Conversion complete! Took 0h 0m 1s 0ms", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
