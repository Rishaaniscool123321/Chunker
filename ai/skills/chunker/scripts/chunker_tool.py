#!/usr/bin/env python3
"""
chunker_tool.py - an agent-friendly wrapper around the Chunker CLI.

Chunker (https://github.com/HiveGamesOSS/Chunker) converts Minecraft worlds between
Java Edition and Bedrock Edition and between game versions. This script makes it easy
for AI agents (Claude, ChatGPT, Codex, Gemini CLI, Copilot, Cursor, ...) and humans to:

  * set up Chunker  - find Java 17+, find or download the official chunker-cli jar
  * list formats    - every output format the installed Chunker can write
  * detect a world  - which edition/version an input world is
  * convert a world - folders, .zip and .mcworld files in, folders/.zip/.mcworld out

Every command prints a single JSON object to stdout, so the result is easy for a
program or a model to read. Progress and logs go to stderr.

It only uses the Python standard library (Python 3.8+), so it runs anywhere Python and
Java are available, with no pip install.

Usage examples:
  python3 chunker_tool.py setup
  python3 chunker_tool.py formats
  python3 chunker_tool.py detect "My World.mcworld"
  python3 chunker_tool.py convert "My World.mcworld" converted_world --format java
  python3 chunker_tool.py convert world/ out.mcworld --format "bedrock 1.21.130"

Environment variables:
  CHUNKER_CLI        path to a chunker-cli jar or a native chunker-cli executable
  CHUNKER_HOME       directory used to cache the downloaded jar
  CHUNKER_VERSION    release tag to download instead of the latest (e.g. 1.22.1)
  CHUNKER_MEMORY     JVM max heap, e.g. 4G (same as --memory)
  CHUNKER_NO_DOWNLOAD=1  never download; fail with instructions instead
  JAVA_HOME          Java installation to use
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

__version__ = "0.1.0"

GITHUB_REPO = os.environ.get("CHUNKER_GITHUB_REPO", "HiveGamesOSS/Chunker")
GITHUB_URL = "https://github.com"
GITHUB_API = "https://api.github.com"
RELEASES_URL = "%s/%s/releases" % (GITHUB_URL, GITHUB_REPO)
JAR_PATTERN = re.compile(r"^chunker-cli-(\d+(?:\.\d+)*)\.jar$", re.IGNORECASE)
# Writers Chunker lists for its own web app; they don't produce a playable world.
INTERNAL_FORMATS = ("PREVIEW", "SETTINGS")
UPDATE_HINT = ("If the world comes from a Minecraft version newer than this Chunker, run `setup --update` (MCP: chunker_setup with update=true) to get the latest Chunker and try again.")
# Converter.logMissingMapping prints "Missing <type> mapping for <id>" to stderr, once per id.
MISSING_MAPPING = re.compile(r"^Missing (.+?) mapping for (.+)$")
# Messages CLI.java prints before giving up, mapped to an error code and advice.
KNOWN_FAILURES = (
    ("Failed to find suitable reader", "unsupported_world",
     "Chunker could not read this world. Check that it is a complete Java or Bedrock world (Bedrock worlds need their "
     "db folder) from a version this Chunker supports; `detect` gives the same answer faster. " + UPDATE_HINT),
    ("Failed to find suitable writer", "format_not_supported", "Run `formats` and pick one of the listed formats."),
    ("Original NBT is not available", "keep_original_nbt_mismatch",
     "--keep-original-nbt only works when the output is the same edition as the input. Turn it off, or convert to "
     "the input's edition."),
    ("Failed to parse", "invalid_settings",
     "One of the JSON settings was rejected; see `message` and references/settings.md for the expected format."),
)
MIN_JAVA = 17
WORLD_MARKER = "level.dat"
SETTINGS_FILES = {
    "block_mappings": "block_mappings.chunker.json",
    "world_settings": "world_settings.chunker.json",
    "pruning": "pruning.chunker.json",
    "converter_settings": "converter_settings.chunker.json",
    "dimension_registry": "custom_dimensions.chunker.json",
    "dimension_mappings": "dimension_mappings.chunker.json",
    "biome_mappings": "biome_mappings.chunker.json",
}
CLI_FLAGS = {
    "block_mappings": "--blockMappings",
    "world_settings": "--worldSettings",
    "pruning": "--pruning",
    "converter_settings": "--converterSettings",
    "dimension_registry": "--dimensionRegistry",
    "dimension_mappings": "--dimensionMappings",
    "biome_mappings": "--biomeMappings",
}
DIMENSIONS = {
    "overworld": "minecraft:overworld",
    "nether": "minecraft:the_nether",
    "the_nether": "minecraft:the_nether",
    "end": "minecraft:the_end",
    "the_end": "minecraft:the_end",
}

ProgressCallback = Callable[[float, str], None]


# --------------------------------------------------------------------------------------
# Errors and small helpers
# --------------------------------------------------------------------------------------


class ChunkerError(Exception):
    """An error with a machine-readable code and a hint for the user or agent."""

    def __init__(self, code: str, message: str, hint: Optional[str] = None, details: Optional[dict] = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.hint = hint
        self.details = details or {}

    def to_dict(self) -> dict:
        result = {"ok": False, "error": self.code, "message": self.message}
        if self.hint:
            result["hint"] = self.hint
        if self.details:
            result["details"] = self.details
        return result


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def cache_dir() -> Path:
    """Where downloaded jars are kept."""
    if os.environ.get("CHUNKER_HOME"):
        return Path(os.environ["CHUNKER_HOME"]).expanduser()
    system = platform.system()
    if system == "Windows":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    elif system == "Darwin":
        base = Path.home() / "Library" / "Caches"
    else:
        base = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    return base / "chunker-agent"


def version_key(text: str) -> Tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", text))


# --------------------------------------------------------------------------------------
# Java and the Chunker CLI
# --------------------------------------------------------------------------------------


def find_java() -> Tuple[str, int]:
    """Return (java executable, major version), or raise if Java 17+ is missing."""
    candidates = []
    if os.environ.get("JAVA_HOME"):
        exe = "java.exe" if platform.system() == "Windows" else "java"
        candidates.append(str(Path(os.environ["JAVA_HOME"]) / "bin" / exe))
    which = shutil.which("java")
    if which:
        candidates.append(which)

    too_old: Optional[Tuple[str, int]] = None
    for java in candidates:
        if not Path(java).exists():
            continue
        try:
            proc = subprocess.run([java, "-version"], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            continue
        match = re.search(r'version "(\d+)(?:\.(\d+))?', proc.stderr + proc.stdout)
        if not match:
            continue
        major = int(match.group(1))
        if major == 1 and match.group(2):  # Java 8 style "1.8.0"
            major = int(match.group(2))
        if major >= MIN_JAVA:
            return java, major
        too_old = too_old or (java, major)  # e.g. an old JAVA_HOME; a newer java on PATH may still be fine
    if too_old:
        raise ChunkerError(
            "java_too_old",
            "Chunker needs Java %d or newer, but %s is Java %d." % (MIN_JAVA, too_old[0], too_old[1]),
            "Install a newer JDK/JRE (for example Eclipse Temurin 21 from https://adoptium.net) or set JAVA_HOME.",
        )
    raise ChunkerError(
        "java_missing",
        "Java %d or newer was not found." % MIN_JAVA,
        "Install Java (for example Eclipse Temurin 21 from https://adoptium.net, or `sudo apt install openjdk-21-jre-headless`, "
        "`brew install openjdk@21`, `winget install EclipseAdoptium.Temurin.21.JRE`) or use a native chunker-cli build "
        "from %s and set CHUNKER_CLI to it." % RELEASES_URL,
    )


def _jar_search_dirs() -> List[Path]:
    """Places where a user may already have put a chunker-cli jar (e.g. uploaded to a chat sandbox)."""
    here = Path(__file__).resolve().parent
    dirs = [cache_dir(), Path.cwd(), here, here.parent, here.parent / "bin"]
    for extra in ("/mnt/data", "/mnt/user-data/uploads", "/mnt/user-data", "/tmp/inputs"):
        dirs.append(Path(extra))
    return dirs


def find_local_jar(version: Optional[str] = None) -> Optional[Path]:
    best: Optional[Tuple[Tuple[int, ...], Path]] = None
    for directory in _jar_search_dirs():
        try:
            entries = list(directory.iterdir()) if directory.is_dir() else []
        except OSError:
            continue
        for entry in entries:
            match = JAR_PATTERN.match(entry.name)
            if not match or not entry.is_file():
                continue
            if version and match.group(1) != version.lstrip("v"):
                continue
            key = version_key(match.group(1))
            if best is None or key > best[0]:
                best = (key, entry)
    return best[1] if best else None


def _http_get(url: str, accept: str = "application/json", timeout: int = 60, method: str = "GET"):
    headers = {"Accept": accept, "User-Agent": "chunker-agent-tool/%s" % __version__}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and url.startswith(GITHUB_API):
        headers["Authorization"] = "Bearer %s" % token
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers, method=method), timeout=timeout)


def _release_from_api(version: Optional[str]) -> Tuple[str, str, int, Optional[str]]:
    """Ask the GitHub API for the release; return (asset name, download url, size, sha256 or None)."""
    api = "%s/repos/%s/releases/%s" % (GITHUB_API, GITHUB_REPO, ("tags/" + version) if version else "latest")
    with _http_get(api) as response:
        release = json.load(response)
    assets = [a for a in release.get("assets", []) if JAR_PATTERN.match(a.get("name", ""))]
    if not assets:
        raise ChunkerError(
            "no_jar_in_release",
            "Release %s has no chunker-cli jar asset." % release.get("tag_name", "?"),
            "Pick a release that has one at %s and set CHUNKER_VERSION, or set CHUNKER_CLI." % RELEASES_URL,
        )
    asset = assets[0]
    digest = (asset.get("digest") or "").lower()
    sha256 = digest[7:] if digest.startswith("sha256:") else None
    return asset["name"], asset["browser_download_url"], int(asset.get("size") or 0), sha256


def _latest_tags_without_api() -> List[str]:
    """Release tags, newest first, found without the GitHub API (it is rate limited and often blocked in sandboxes)."""
    try:  # github.com/<repo>/releases/latest redirects to .../releases/tag/<tag>
        with _http_get("%s/%s/releases/latest" % (GITHUB_URL, GITHUB_REPO), accept="text/html", method="HEAD") as response:
            match = re.search(r"/releases/tag/v?(\d+(?:\.\d+)*)$", urllib.parse.unquote(response.geturl()))
            if match:  # only version-shaped tags: the tag becomes part of a file name
                return [match.group(1)]
    except (urllib.error.URLError, OSError, ValueError):
        pass
    git = shutil.which("git")
    if git:
        try:
            proc = subprocess.run([git, "ls-remote", "--tags", "--refs", "%s/%s" % (GITHUB_URL, GITHUB_REPO)],
                                  stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
            tags = re.findall(r"refs/tags/v?(\d+(?:\.\d+)*)$", proc.stdout, re.MULTILINE)
            return sorted(set(tags), key=version_key, reverse=True)[:3]
        except (OSError, subprocess.TimeoutExpired):
            pass
    return []


def _fetch(url: str, partial: Path, size: int, progress: Optional[ProgressCallback]) -> str:
    """Download url into partial and return its SHA-256."""
    digest = hashlib.sha256()
    with _http_get(url, accept="application/octet-stream", timeout=300) as response, open(partial, "wb") as handle:
        total = int(response.headers.get("Content-Length") or size or 0)
        done = 0
        while True:
            chunk = response.read(1 << 20)
            if not chunk:
                break
            handle.write(chunk)
            digest.update(chunk)
            done += len(chunk)
            if progress and total:
                progress(min(done / total, 1.0), "Downloading Chunker")
    return digest.hexdigest()


def download_cli(version: Optional[str] = None, progress: Optional[ProgressCallback] = None) -> Path:
    """Download the official chunker-cli jar from GitHub releases into the cache directory."""
    version = (version or os.environ.get("CHUNKER_VERSION") or "").strip()
    version = re.sub(r"^[vV](?=\d)", "", version) or None  # release tags are bare, e.g. 1.22.1
    if version and not re.match(r"^\d+(?:\.\d+)*$", version):
        raise ChunkerError("invalid_argument", "CHUNKER_VERSION must be a release version such as 1.22.1, not %r." % version)
    manual = ("Download chunker-cli-<version>.jar yourself from %s and either put it next to this script, in %s, or "
              "set CHUNKER_CLI to its path. In a chat sandbox without internet, upload the jar into the chat."
              % (RELEASES_URL, cache_dir()))

    # Preferred: the API, which also gives the SHA-256 GitHub computed for the asset. If it is unreachable or rate
    # limited, fall back to the plain download URL (same host, still HTTPS, but no checksum to compare against).
    candidates: List[Tuple[str, str, int, Optional[str]]] = []
    try:
        candidates.append(_release_from_api(version))
    except (urllib.error.URLError, OSError, ValueError) as exc:
        tags = [version] if version else _latest_tags_without_api()
        if not tags:
            raise ChunkerError("download_failed", "Could not reach GitHub to download Chunker (%s)." % exc, manual)
        log("GitHub API unavailable (%s); downloading the release asset directly." % exc)
        for tag in tags:
            name = "chunker-cli-%s.jar" % tag
            candidates.append((name, "%s/download/%s/%s" % (RELEASES_URL, tag, name), 0, None))

    target_dir = cache_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    last_error: Optional[Exception] = None
    for name, url, size, expected in candidates:
        target = target_dir / name
        if target.exists() and zipfile.is_zipfile(target):
            return target
        log("Downloading %s%s from %s ..." % (name, " (%.1f MB)" % (size / 1e6) if size else "", RELEASES_URL))
        partial = target.with_name(target.name + ".part")
        try:
            actual = _fetch(url, partial, size, progress)
        except (urllib.error.URLError, OSError) as exc:
            last_error = exc
            try:
                partial.unlink()
            except OSError:
                pass
            continue
        if expected and expected != actual:
            partial.unlink()
            raise ChunkerError("checksum_mismatch", "The downloaded jar did not match GitHub's SHA-256 checksum.",
                               "Retry the download; if it keeps failing, download the jar manually.")
        if not zipfile.is_zipfile(partial):
            partial.unlink()
            raise ChunkerError("bad_download", "The downloaded file is not a valid jar.", "Retry or download it manually.")
        partial.replace(target)
        log("Saved Chunker to %s (SHA-256 %s%s)" % (target, actual, ", verified" if expected else ""))
        return target
    raise ChunkerError("download_failed", "Downloading Chunker failed (%s)." % last_error, manual)


class CliCommand(list):
    """The command that runs Chunker (e.g. [java, -jar, chunker-cli.jar]) and the environment it needs."""

    def __init__(self, items: Sequence[str], env: Optional[Dict[str, str]] = None):
        super().__init__(items)
        self.env = env


def _env_for(cli: Sequence[str]) -> Optional[Dict[str, str]]:
    return getattr(cli, "env", None)


def _native_launcher(path: Path) -> Path:
    """Accept a native build's executable or the folder/.app it was unzipped to."""
    if not path.is_dir():
        return path
    for relative in ("bin/chunker-cli", "chunker-cli.exe", "Contents/MacOS/chunker-cli",
                     "chunker-cli/bin/chunker-cli", "chunker-cli/chunker-cli.exe", "chunker-cli.app/Contents/MacOS/chunker-cli"):
        candidate = path / relative
        if candidate.is_file():
            return candidate
    raise ChunkerError("cli_not_found", "CHUNKER_CLI points to the folder %s, which has no chunker-cli launcher in it." % path,
                       "Point CHUNKER_CLI at a chunker-cli-<version>.jar or at the chunker-cli executable.")


def resolve_cli(allow_download: bool = True, memory: Optional[str] = None,
                progress: Optional[ProgressCallback] = None, update: bool = False) -> Tuple[CliCommand, dict]:
    """Return (command prefix, info) used to run Chunker.

    update=True first fetches the latest release (or CHUNKER_VERSION) into the cache, so a jar cached long ago stops
    being used once a newer Chunker exists. It has no effect when CHUNKER_CLI names a specific build.
    """
    memory = memory or os.environ.get("CHUNKER_MEMORY")
    if memory and not re.match(r"^\d+[kKmMgGtT]?$", memory):
        raise ChunkerError("invalid_argument", "Memory must look like 4G, 8G or 4096M, not %r." % memory)
    configured = os.environ.get("CHUNKER_CLI")
    info: Dict[str, object] = {}

    if configured:
        path = Path(configured).expanduser()
        if not path.exists():
            raise ChunkerError("cli_not_found", "CHUNKER_CLI points to %s, which does not exist." % path)
        if path.suffix.lower() != ".jar":
            # Native chunker-cli build (or a test double). Its launcher passes every argument to Chunker, so -Xmx
            # would be rejected as an unknown option; JAVA_TOOL_OPTIONS reaches the bundled JVM instead.
            path = _native_launcher(path)
            info.update(cli=str(path), kind="native")
            prefix = [sys.executable, str(path)] if path.suffix.lower() == ".py" else [str(path)]
            env = None
            if memory:
                env = dict(os.environ)
                options = re.sub(r"\s*-Xmx\S+", "", env.get("JAVA_TOOL_OPTIONS", ""))
                env["JAVA_TOOL_OPTIONS"] = (options + " -Xmx%s" % memory).strip()
            return CliCommand(prefix, env), info
        jar = path
    else:
        if update:
            if not allow_download or os.environ.get("CHUNKER_NO_DOWNLOAD") == "1":
                raise ChunkerError("invalid_argument", "Updating Chunker needs a download, but downloading is disabled.")
            download_cli(progress=progress)  # returns at once when the newest jar is already cached
        jar = find_local_jar(os.environ.get("CHUNKER_VERSION"))
        if jar is None:
            if not allow_download or os.environ.get("CHUNKER_NO_DOWNLOAD") == "1":
                raise ChunkerError(
                    "cli_not_found",
                    "No chunker-cli jar found and downloading is disabled.",
                    "Download chunker-cli-<version>.jar from %s and set CHUNKER_CLI to it." % RELEASES_URL,
                )
            jar = download_cli(progress=progress)

    java, java_major = find_java()
    info.update(cli=str(jar), kind="jar", java=java, java_version=java_major)
    match = JAR_PATTERN.match(jar.name)
    if match:
        info["chunker_version"] = match.group(1)
    prefix = [java]
    if memory:
        prefix.append("-Xmx%s" % memory)
    prefix += ["-jar", str(jar)]
    return CliCommand(prefix), info


# --------------------------------------------------------------------------------------
# Formats
# --------------------------------------------------------------------------------------


def _format_sort_key(format_id: str) -> Tuple[int, ...]:
    return version_key(format_id.replace("_R", "_1_"))


def format_to_version(format_id: str) -> Optional[str]:
    """JAVA_1_20_5 -> 1.20.5, BEDROCK_R21_130 -> 1.21.130, JAVA_26_1 -> 26.1."""
    match = re.match(r"^(JAVA|BEDROCK)_(R?)([\d_]+)$", format_id)
    if not match:
        return None
    version = match.group(3).replace("_", ".")
    return ("1." + version) if match.group(2) else version


def list_formats(cli: Sequence[str]) -> dict:
    """Ask Chunker which output formats it supports (by passing an invalid format)."""
    with tempfile.TemporaryDirectory(prefix="chunker-formats-") as tmp:
        # stdin=DEVNULL everywhere: on Windows, letting a child inherit a stdin pipe that another thread is reading
        # (the MCP server's request loop) can block process creation until that read finishes.
        proc = subprocess.run(
            list(cli) + ["-i", tmp, "-o", os.path.join(tmp, "out"), "-f", "?"], stdin=subprocess.DEVNULL,
            capture_output=True, text=True, errors="replace", timeout=180, env=_env_for(cli),
        )
    # picocli rejects the format before any conversion starts: exit code 2 and, on stderr,
    # "Invalid value '?', should be one of the following values: INPUT, JAVA_1_8_8, ..., PREVIEW, SETTINGS"
    text = proc.stdout + "\n" + proc.stderr
    match = re.search(r"should be one of the following values:\s*(.+)", text)
    if not match:
        raise ChunkerError("formats_unavailable", "Could not read the list of formats from Chunker.",
                           details={"exit_code": proc.returncode, "output_tail": text.strip()[-2000:]})
    ids = [item.strip().rstrip(".") for item in match.group(1).split(",") if item.strip()]
    java = sorted((f for f in ids if f.startswith("JAVA_")), key=_format_sort_key)
    bedrock = sorted((f for f in ids if f.startswith("BEDROCK_")), key=_format_sort_key)
    other = [f for f in ids if f not in java and f not in bedrock and f not in INTERNAL_FORMATS]
    return {
        "java": java,
        "bedrock": bedrock,
        "other": other,
        "latest": {"java": java[-1] if java else None, "bedrock": bedrock[-1] if bedrock else None},
    }


def _nearest(options: Sequence[str], wanted: Tuple[int, ...], count: int = 6) -> List[str]:
    keyed = [(version_key(format_to_version(f) or ""), f) for f in options]
    keyed.sort()
    below = [f for key, f in keyed if key < wanted]
    above = [f for key, f in keyed if key >= wanted]
    half = count // 2
    return below[-half:] + above[: count - min(half, len(below))]


def resolve_format(spec: str, formats: dict) -> str:
    """Turn a friendly format like "java", "bedrock latest", "java 1.20.4", "1.21.130 bedrock"
    or an exact id like "JAVA_1_20_5" into an exact Chunker format id."""
    raw = spec.strip()
    upper = raw.upper().replace("-", "_").replace(" ", "_")
    every = formats["java"] + formats["bedrock"] + formats["other"]
    if upper == "INPUT":
        return "INPUT"
    if upper in every:
        return upper
    if upper in INTERNAL_FORMATS:
        raise ChunkerError("format_not_supported",
                           "%s is an internal format of Chunker's web app and does not produce a playable world." % upper,
                           "Use 'java', 'bedrock' or a specific version such as 'bedrock 1.21.130'.")

    lowered = raw.lower().replace("_", " ").replace("-", " ")
    if "bedrock" in lowered or "mcpe" in lowered or "pocket" in lowered:
        edition = "bedrock"
    elif "java" in lowered:
        edition = "java"
    else:
        raise ChunkerError("ambiguous_format",
                           "Say which edition you want for %r: Java or Bedrock." % spec,
                           "Examples: 'java', 'bedrock', 'java 1.20.4', 'bedrock 1.21.130', 'JAVA_1_20_5'.")
    options = formats[edition]
    if not options:
        raise ChunkerError("format_not_supported", "This Chunker build cannot write %s worlds." % edition)

    version_match = re.search(r"(\d+(?:\.\d+)*)", lowered)
    if not version_match or "latest" in lowered:
        return options[-1]

    wanted = version_match.group(1)
    wanted_parts = version_key(wanted)
    attempts = [wanted_parts]
    if edition == "bedrock" and wanted_parts[0] > 1:
        attempts.append((1,) + wanted_parts)  # "bedrock 26.10" means Chunker's 1.26.10 (BEDROCK_R26_10)
    for parts in attempts:
        exact = [f for f in options if version_key(format_to_version(f) or "") == parts]
        if exact:
            return exact[-1]
        # Prefix match, e.g. "java 1.20" -> the newest JAVA_1_20_x
        prefixed = [f for f in options if version_key(format_to_version(f) or "")[: len(parts)] == parts]
        if prefixed:
            return prefixed[-1]
        # Same minor line but the patch is not listed: use the closest lower one (format versions often
        # cover a range, e.g. BEDROCK_R20_80 covers 1.20.80+).
        lower = [f for f in options if version_key(format_to_version(f) or "") <= parts]
        same_line = [f for f in lower if version_key(format_to_version(f) or "")[:2] == parts[:2]]
        if len(parts) > 2 and same_line:
            return same_line[-1]
    raise ChunkerError(
        "format_not_supported",
        "No %s output format matches version %s." % (edition.title(), wanted),
        "Pick one of the formats in details.closest, or run the `formats` command to see them all.",
        {"closest": _nearest(options, attempts[-1]), "oldest": options[0], "newest": options[-1]},
    )


# --------------------------------------------------------------------------------------
# Worlds: folders, .zip and .mcworld
# --------------------------------------------------------------------------------------


def _world_name(folder: Path) -> str:
    """Bedrock keeps the display name in levelname.txt; Java worlds are named after their folder."""
    try:
        name = (folder / "levelname.txt").read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        name = ""
    return name or folder.name


def _find_world_root(base: Path) -> Optional[Path]:
    """Find the folder that contains level.dat: base itself, or the one world inside it.

    A folder holding several worlds at the same depth (a saves or minecraftWorlds folder) is ambiguous, so that is an
    error listing them rather than a guess.
    """
    if (base / WORLD_MARKER).is_file():
        return base
    roots = [marker.parent for marker in base.rglob(WORLD_MARKER)
             if marker.is_file() and "__MACOSX" not in marker.relative_to(base).parts]
    if not roots:
        return None
    depth = min(len(root.parts) for root in roots)
    shallowest = sorted(root for root in roots if len(root.parts) == depth)
    if len(shallowest) > 1:
        worlds = [{"name": _world_name(root), "folder": root.relative_to(base).as_posix()} for root in shallowest]
        raise ChunkerError("multiple_worlds", "%d worlds were found; say which one to use." % len(worlds),
                           "Ask the user which world they mean, then pass that world's folder.",
                           {"worlds": worlds[:50]})
    return shallowest[0]


MAX_EXTRACTED_BYTES = int(os.environ.get("CHUNKER_MAX_EXTRACT_GB", "50")) * 1024 ** 3
MAX_COMPRESSION_RATIO = 1000  # real worlds compress far less; zip bombs compress far more


def _safe_extract(archive: Path, destination: Path) -> None:
    destination = destination.resolve()
    with zipfile.ZipFile(archive) as zf:
        members = zf.infolist()
        for member in members:
            target = (destination / member.filename).resolve()
            if destination not in target.parents and target != destination:
                raise ChunkerError("unsafe_archive", "The archive contains an unsafe path: %s" % member.filename)
        total = sum(member.file_size for member in members)
        packed = sum(member.compress_size for member in members)
        if total > MAX_EXTRACTED_BYTES or (total > 100 * 1024 ** 2 and total > packed * MAX_COMPRESSION_RATIO):
            raise ChunkerError("unsafe_archive", "%s would unpack to %.1f GB, which is too large or suspiciously "
                               "compressed for a Minecraft world." % (archive.name, total / 1024 ** 3),
                               "Unzip it yourself and pass the world folder, or set CHUNKER_MAX_EXTRACT_GB.")
        free = shutil.disk_usage(str(destination)).free
        if total > free:
            raise ChunkerError("disk_full", "Unpacking %s needs %.1f GB but the temp folder has %.1f GB free."
                               % (archive.name, total / 1024 ** 3, free / 1024 ** 3),
                               "Free some space, set TMPDIR to a bigger disk, or unzip it yourself and pass the folder.")
        zf.extractall(destination)


class PreparedWorld:
    """An input world ready for Chunker. Extracted archives are cleaned up by close()."""

    def __init__(self, source: Path, path: Path, temp: Optional[Path]):
        self.source = source
        self.path = path
        self._temp = temp

    @property
    def inner_path(self) -> Optional[str]:
        """Where the world (level.dat) sits inside the given folder or archive, e.g. "saves/My World"; None at the top."""
        base = self._temp if self._temp is not None else self.source
        try:
            relative = self.path.relative_to(base).as_posix()
        except ValueError:
            return None
        return None if relative in ("", ".") else relative

    def close(self) -> None:
        if self._temp is not None:
            shutil.rmtree(self._temp, ignore_errors=True)
            self._temp = None

    def __enter__(self) -> "PreparedWorld":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def prepare_world(source: str) -> PreparedWorld:
    path = Path(source).expanduser()
    if not path.exists():
        raise ChunkerError("input_not_found", "The input world %s does not exist." % path)
    if path.is_dir():
        root = _find_world_root(path)
        if root is None:
            raise ChunkerError("not_a_world", "No level.dat was found in %s, so it does not look like a Minecraft world." % path,
                               "Point at the world folder itself (the one with level.dat inside).")
        return PreparedWorld(path, root, None)
    if path.suffix.lower() in (".zip", ".mcworld") or zipfile.is_zipfile(path):
        temp = Path(tempfile.mkdtemp(prefix="chunker-input-"))
        try:
            _safe_extract(path, temp)
            root = _find_world_root(temp)
        except zipfile.BadZipFile:
            shutil.rmtree(temp, ignore_errors=True)
            raise ChunkerError("bad_archive", "%s is not a valid zip/.mcworld archive." % path)
        except Exception:
            shutil.rmtree(temp, ignore_errors=True)
            raise
        if root is None:
            shutil.rmtree(temp, ignore_errors=True)
            raise ChunkerError("not_a_world", "No level.dat was found inside %s." % path)
        return PreparedWorld(path, root, temp)
    raise ChunkerError("unsupported_input", "%s is not a folder, .zip or .mcworld file." % path)


def _zip_dir(folder: Path, archive: Path, wrap_name: Optional[str]) -> None:
    tmp_archive = archive.with_name(archive.name + ".part")
    with zipfile.ZipFile(tmp_archive, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for entry in sorted(folder.rglob("*")):
            relative = entry.relative_to(folder).as_posix()
            name = (wrap_name + "/" + relative) if wrap_name else relative
            if entry.is_file():
                zf.write(entry, name)
            elif entry.is_dir() and not any(entry.iterdir()):
                zf.writestr(name + "/", b"")  # keep empty folders (e.g. an empty Bedrock db/)
    tmp_archive.replace(archive)


def _is_inside(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


# --------------------------------------------------------------------------------------
# Running Chunker
# --------------------------------------------------------------------------------------


def _run_streaming(args: Sequence[str], env: Optional[Dict[str, str]], on_line: Callable[[str, str], None],
                   stdin_text: Optional[str] = None, timeout: Optional[float] = None,
                   cancel: Optional[threading.Event] = None, stop: Optional[threading.Event] = None) -> Tuple[Optional[int], Optional[str]]:
    """Run Chunker, calling on_line(stream, line) for every stdout/stderr line as it arrives.

    The streams are read separately: the JVM writes them independently, so a shared pipe interleaves them mid-line.
    Returns (exit code, None), or (None, "timeout" | "cancelled" | "stopped") if the process was killed.
    `stop` is for callers that got what they needed (on_line sets it) and want the process gone.
    """
    proc = subprocess.Popen(list(args), stdin=subprocess.PIPE if stdin_text is not None else subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, errors="replace", bufsize=1, env=env)
    lines: "queue.Queue[Tuple[str, Optional[str]]]" = queue.Queue()

    def pump(stream, name: str) -> None:
        try:
            for line in stream:
                lines.put((name, line))
        except (OSError, ValueError):
            pass
        finally:
            lines.put((name, None))

    readers = [threading.Thread(target=pump, args=(proc.stdout, "stdout"), daemon=True),
               threading.Thread(target=pump, args=(proc.stderr, "stderr"), daemon=True)]
    for reader in readers:
        reader.start()
    if stdin_text is not None:
        assert proc.stdin is not None
        try:
            proc.stdin.write(stdin_text)
            proc.stdin.close()
        except OSError:
            pass

    deadline = time.monotonic() + timeout if timeout else None
    killed: Optional[str] = None
    open_streams = 2
    try:
        while open_streams:
            if cancel is not None and cancel.is_set():
                killed = "cancelled"
            elif stop is not None and stop.is_set():
                killed = "stopped"
            elif deadline is not None and time.monotonic() > deadline:
                killed = "timeout"
            if killed:
                proc.kill()
                break
            try:
                name, line = lines.get(timeout=0.2)
            except queue.Empty:
                continue
            if line is None:
                open_streams -= 1
            else:
                on_line(name, line.rstrip("\r\n"))
    finally:
        if proc.poll() is None:
            proc.kill()
        code = proc.wait()
        for reader in readers:
            reader.join(timeout=5)
        for stream in (proc.stdout, proc.stderr, proc.stdin):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
    return (None, killed) if killed else (code, None)


def _is_jvm_notice(line: str) -> bool:
    # "Picked up JAVA_TOOL_OPTIONS: ..." / "Picked up _JAVA_OPTIONS: ..." are printed by the JVM, not Chunker.
    return line.startswith("Picked up ")


# --------------------------------------------------------------------------------------
# Detect
# --------------------------------------------------------------------------------------


def detect_world(cli: Sequence[str], source: str, timeout: float = 180) -> dict:
    """Use Chunker's messenger protocol to detect the edition/version of a world."""
    with prepare_world(source) as world:
        request_id = str(uuid.uuid4())
        request = {
            "type": "detect_version",
            "requestId": request_id,
            "anonymousId": str(uuid.uuid4()),
            "inputPath": str(world.path),
        }
        found: Dict[str, dict] = {}
        stderr_tail: List[str] = []
        answered = threading.Event()

        def on_line(stream: str, line: str) -> None:
            if stream == "stderr":
                if not _is_jvm_notice(line):
                    stderr_tail.append(line)
                    del stderr_tail[:-40]
                return
            if not line.startswith("{"):
                return
            try:
                parsed = json.loads(line)
            except ValueError:
                return
            # Messenger answers {"type":"response","requestId":...,"output":{"input":{...},...}}
            # or {"type":"error","requestId":...,"error":"World format is not supported.",...}
            if parsed.get("requestId") == request_id and parsed.get("type") in ("response", "error"):
                found["message"] = parsed
                answered.set()

        # The messenger exits by itself when stdin closes; stop it as soon as it has answered anyway.
        code, killed = _run_streaming(list(cli) + ["messenger"], _env_for(cli), on_line,
                                      stdin_text=json.dumps(request) + "\n", timeout=timeout, stop=answered)
        message = found.get("message")
        if message is None:
            if killed == "timeout":
                raise ChunkerError("timeout", "Chunker did not answer within %s seconds." % timeout)
            raise ChunkerError("detect_failed", "Chunker did not report the world's version.",
                               details={"exit_code": code, "stderr_tail": "\n".join(stderr_tail)[-2000:]})
        if message.get("type") == "error":
            raise ChunkerError("unsupported_world", message.get("error") or "World format is not supported.",
                               "Check that this is a complete Java or Bedrock world (Bedrock worlds need their db "
                               "folder). " + UPDATE_HINT)

        output = message.get("output") or {}
        detected = output.get("input") or {}
        result = {
            "ok": True,
            "world": str(world.source.resolve()),
            "edition": (detected.get("type") or "").lower() or None,
            "format": detected.get("id"),
            "version": detected.get("version"),
            "label": detected.get("label"),
            "warnings": output.get("warnings"),
        }
        if world.inner_path:
            result["world_folder"] = world.inner_path
        return result


# --------------------------------------------------------------------------------------
# Convert
# --------------------------------------------------------------------------------------


def _json_option(value) -> Optional[str]:
    """Accept a JSON object (as text or a dict) or a path to a JSON file; return what Chunker's CLI expects.

    Chunker treats an argument as inline JSON only if it starts with "{"; anything else is read as a file path.
    """
    if value is None:
        return None
    if isinstance(value, dict):
        return json.dumps(value)
    if not isinstance(value, str):
        raise ValueError("Settings must be a JSON object or a path to a .json file, not %s." % type(value).__name__)
    stripped = value.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        if not isinstance(json.loads(stripped), dict):  # validate early with a readable error
            raise ValueError("Settings must be a JSON object ({...}), not %s." % stripped[:40])
        return stripped
    path = Path(stripped).expanduser()
    if not path.is_file():
        raise ChunkerError("settings_not_found", "Settings file %s does not exist." % path)
    return str(path.resolve())


def _load_json_object(value) -> dict:
    """Load a JSON object given as a dict, JSON text or a path to a .json file."""
    if not value:
        return {}
    if isinstance(value, dict):
        return dict(value)
    resolved = _json_option(value)
    text = resolved if resolved.lstrip().startswith("{") else Path(resolved).read_text(encoding="utf-8")
    loaded = json.loads(text)
    if not isinstance(loaded, dict):
        raise ValueError("Expected a JSON object")
    return loaded


def build_pruning(keep_area: Sequence[int], dimension: str = "overworld") -> str:
    """Keep only the chunks inside a block-coordinate rectangle (x1, z1, x2, z2) of one dimension."""
    if len(keep_area) != 4:
        raise ChunkerError("bad_keep_area", "keep_area needs four block coordinates: x1, z1, x2, z2.")
    x1, z1, x2, z2 = (int(v) for v in keep_area)
    dim = DIMENSIONS.get(dimension.lower(), dimension)
    region = {
        "minChunkX": min(x1, x2) // 16,
        "minChunkZ": min(z1, z2) // 16,
        "maxChunkX": max(x1, x2) // 16,
        "maxChunkZ": max(z1, z2) // 16,
    }
    return json.dumps({"configs": {dim: {"include": True, "regions": [region]}}})


def _mapping_key(kind: str) -> str:
    return kind.strip().lower().replace(" ", "_")


def convert_world(
    cli: Sequence[str],
    source: str,
    output: str,
    output_format: str,
    *,
    settings: Optional[Dict[str, Optional[str]]] = None,
    converter_flags: Optional[Dict[str, bool]] = None,
    keep_area: Optional[Sequence[int]] = None,
    keep_area_dimension: str = "overworld",
    keep_original_nbt: bool = False,
    timeout: Optional[float] = None,
    progress: Optional[ProgressCallback] = None,
    cancel: Optional[threading.Event] = None,
) -> dict:
    """Convert a world. `output` may be a folder, or a .mcworld/.zip file to create."""
    out_path = Path(output).expanduser()
    archive_kind = out_path.suffix.lower() if out_path.suffix.lower() in (".mcworld", ".zip") else None

    existed_before = out_path.exists()
    if existed_before and not (out_path.is_dir() and not archive_kind and not any(out_path.iterdir())):
        raise ChunkerError("output_exists", "The output %s already exists." % out_path,
                           "Choose a new output path; Chunker never overwrites an existing world.")
    src_path = Path(source).expanduser()
    if src_path.exists() and (_is_inside(out_path, src_path) if src_path.is_dir() else out_path.resolve() == src_path.resolve()):
        raise ChunkerError("output_inside_input", "The output must not be inside the input world.")

    if output_format.upper() == "INPUT" or re.match(r"^(JAVA|BEDROCK)_[R\d_]+$", output_format.upper()):
        resolved_format = output_format.upper()
    else:
        resolved_format = resolve_format(output_format, list_formats(cli))

    if archive_kind == ".mcworld" and resolved_format.startswith("JAVA_"):
        raise ChunkerError("mcworld_needs_bedrock", ".mcworld files are Bedrock worlds, but the output format is Java.",
                           "Use a folder or a .zip output for Java worlds.")

    settings = dict(settings or {})
    unknown = sorted(set(settings) - set(CLI_FLAGS))
    if unknown:
        raise ValueError("Unknown settings %s; expected some of %s." % (", ".join(unknown), ", ".join(CLI_FLAGS)))
    if converter_flags:
        base = _load_json_object(settings.get("converter_settings"))
        base.update(converter_flags)
        settings["converter_settings"] = json.dumps(base)
    if keep_area:
        if settings.get("pruning"):
            raise ChunkerError("conflicting_options", "Use either keep_area or a pruning settings file, not both.")
        settings["pruning"] = build_pruning(keep_area, keep_area_dimension)
    option_args: List[str] = []
    for key, flag in CLI_FLAGS.items():
        value = _json_option(settings.get(key))
        if value is not None:
            option_args += [flag, value]
    if keep_original_nbt:
        option_args.append("--keepOriginalNBT")

    with prepare_world(source) as world:
        work_dir = Path(tempfile.mkdtemp(prefix="chunker-output-")) if archive_kind else None
        target_dir = (work_dir / "world") if work_dir else out_path
        target_dir.parent.mkdir(parents=True, exist_ok=True)

        args = list(cli) + ["-i", str(world.path), "-o", str(target_dir), "-f", resolved_format] + option_args
        log("Running: %s" % " ".join(a if len(a) < 120 else a[:117] + "..." for a in args))
        started = time.monotonic()
        tail: List[str] = []
        state: Dict[str, Optional[str]] = {"summary": None, "failure": None, "cause": None, "first_error": None,
                                           "oom": None}
        missing: Dict[str, List[str]] = {}
        completed = threading.Event()

        def on_line(stream: str, line: str) -> None:
            if not line.strip() or _is_jvm_notice(line):
                return
            if stream == "stdout":
                pct = re.match(r"^(\d+(?:[.,]\d+)?)%$", line.strip())  # "45.23%" ("45,23%" in some locales)
                if pct:
                    if progress:
                        progress(float(pct.group(1).replace(",", ".")) / 100.0, "Converting")
                    return
                if line.startswith("Converting from "):
                    state["summary"] = line
                    if progress:
                        progress(0.0, line)
                elif line.startswith("Conversion complete!"):
                    completed.set()
            else:
                gap = MISSING_MAPPING.match(line)
                if gap:  # expected noise: summarised in the result instead of flooding the log
                    ids = missing.setdefault(_mapping_key(gap.group(1)), [])
                    identifier = gap.group(2) if len(gap.group(2)) <= 160 else gap.group(2)[:157] + "..."
                    if identifier not in ids:
                        ids.append(identifier)
                    return
                if state["failure"] is None and any(line.startswith(known) for known, _, _ in KNOWN_FAILURES):
                    state["failure"] = line
                if "java.lang.OutOfMemoryError" in line:
                    state["oom"] = line
                if line.startswith("Caused by: "):
                    state["cause"] = line[len("Caused by: "):]
                elif state["first_error"] is None and not line.startswith(("\tat ", "\t...", "Usage:", " ")):
                    state["first_error"] = line
            tail.append(line)
            del tail[:-60]
            log(line)

        def cleanup_partial() -> None:
            if work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)
            elif not existed_before and out_path.is_dir():
                shutil.rmtree(out_path, ignore_errors=True)
            elif existed_before and out_path.is_dir():  # the user's empty folder: empty it again
                for child in out_path.iterdir():
                    shutil.rmtree(child, ignore_errors=True) if child.is_dir() else child.unlink()

        try:
            code, killed = _run_streaming(args, _env_for(cli), on_line, timeout=timeout, cancel=cancel)
        except BaseException:
            cleanup_partial()
            raise

        elapsed = round(time.monotonic() - started, 1)
        log_tail = "\n".join(tail[-25:])
        if killed == "timeout":
            cleanup_partial()
            raise ChunkerError("timeout", "The conversion took longer than %s seconds and was stopped." % timeout,
                               "Run it again with a longer (or no) timeout, or convert part of the world with keep_area.")
        if killed == "cancelled":
            cleanup_partial()
            raise ChunkerError("cancelled", "The conversion was cancelled.")
        # CLI.java exits with 12 on OutOfMemoryError, but one thrown in a worker thread arrives wrapped in other
        # exceptions and the CLI exits with 1, so the error text counts too.
        if code == 12 or (code != 0 and state["oom"]):
            cleanup_partial()
            hint = "Give Java more memory, e.g. --memory 8G (or CHUNKER_MEMORY=8G), or convert part of the world with --keep-area."
            raise ChunkerError("out_of_memory", "Chunker ran out of memory.", hint, {"log_tail": log_tail})
        if code != 0 or not completed.is_set():
            # Chunker releases up to 1.22.1 exit with 0 even when they find no reader, so a missing
            # "Conversion complete!" line counts as a failure too.
            cleanup_partial()
            error, message, hint = "conversion_failed", "Chunker could not convert the world.", \
                "Read details.log_tail. If the world opens fine in Minecraft, this may be a Chunker bug worth reporting."
            if state["failure"]:
                message = state["failure"]
                for known, known_error, known_hint in KNOWN_FAILURES:
                    if message.startswith(known):
                        error, hint = known_error, known_hint
                        break
                if error == "invalid_settings" and state["cause"]:
                    message = "%s %s" % (message, state["cause"].split(": ", 1)[-1])
            elif code == 2 and state["first_error"]:  # picocli rejected an argument
                error, message, hint = "invalid_argument", state["first_error"], "Check the options passed to Chunker."
            elif state["cause"] or state["first_error"]:
                message = "Chunker failed: %s" % (state["cause"] or state["first_error"])
            raise ChunkerError(error, message, hint, {"exit_code": code, "log_tail": log_tail})

        result_path = out_path
        if archive_kind:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            wrap = None if archive_kind == ".mcworld" else out_path.stem
            _zip_dir(target_dir, out_path, wrap)
            shutil.rmtree(work_dir, ignore_errors=True)

        size = out_path.stat().st_size if out_path.is_file() else sum(
            f.stat().st_size for f in out_path.rglob("*") if f.is_file())
        source_desc = target_desc = None
        if state["summary"]:
            match = re.match(r"^Converting from (.+?) (\S+) to (.+?) (\S+)$", state["summary"])
            if match:
                source_desc = "%s %s" % (match.group(1), match.group(2))
                target_desc = "%s %s" % (match.group(3), match.group(4))
        notes = [
            "Entities (except paintings and item frames) and structure data (villages, strongholds) are not converted.",
            "Open the converted world in a copy first and check it before replacing anything.",
        ]
        if missing:
            notes.append("missing_mappings lists identifiers Chunker had no mapping for; those things were skipped or "
                         "replaced. Entities are expected there; custom blocks need block_mappings.")
        return {
            "ok": True,
            "input": str(world.source.resolve()),
            "output": str(result_path.resolve()),
            "output_type": archive_kind.lstrip(".") if archive_kind else "folder",
            "format": resolved_format,
            "from": source_desc,
            "to": target_desc,
            "seconds": elapsed,
            "output_bytes": size,
            "missing_mappings": {kind: ids[:50] for kind, ids in sorted(missing.items())},
            "log_tail": log_tail,
            "notes": notes,
        }


# --------------------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------------------


def _print(result: dict) -> None:
    print(json.dumps(result, indent=2, ensure_ascii=False))


def _stderr_progress() -> ProgressCallback:
    state = {"last": -1.0}

    def report(fraction: float, message: str) -> None:
        pct = round(fraction * 100)
        if pct != state["last"] and (pct % 5 == 0 or pct >= 100):
            state["last"] = pct
            log("[%3d%%] %s" % (pct, message))

    return report


def use_utf8_stdio() -> None:
    """Agents and MCP clients exchange UTF-8; Windows otherwise uses the legacy code page for pipes (until Python 3.15)."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None and (getattr(stream, "encoding", "") or "").lower().replace("-", "") != "utf8":
            try:
                reconfigure(encoding="utf-8", errors="replace" if stream is not sys.stdin else "strict")
            except (ValueError, OSError):
                pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    use_utf8_stdio()
    parser = argparse.ArgumentParser(
        prog="chunker_tool.py",
        description="Convert Minecraft worlds between Java and Bedrock with Chunker. Prints JSON.",
    )
    parser.add_argument("--memory", help="Max Java heap, e.g. 4G or 8G (default: Java's default).")
    parser.add_argument("--no-download", action="store_true", help="Never download Chunker.")
    sub = parser.add_subparsers(dest="command", required=True)

    setup = sub.add_parser("setup", help="Check Java and get the Chunker CLI (downloads it if needed).")
    setup.add_argument("--update", action="store_true",
                       help="Download the latest Chunker release if the cached one is older (needed for worlds from "
                            "newer Minecraft versions).")
    sub.add_parser("formats", help="List every output format this Chunker can write.")

    p_detect = sub.add_parser("detect", help="Detect the edition and version of a world.")
    p_detect.add_argument("world", help="World folder, .zip or .mcworld")

    p_resolve = sub.add_parser("resolve-format", help="Turn 'java 1.20.4' etc. into an exact format id.")
    p_resolve.add_argument("format")

    p_convert = sub.add_parser("convert", help="Convert a world.")
    p_convert.add_argument("input", help="World folder, .zip or .mcworld")
    p_convert.add_argument("output", help="New folder, or a .mcworld/.zip file to create")
    p_convert.add_argument("--format", "-f", required=True,
                           help="'java', 'bedrock', 'java 1.20.4', 'bedrock 1.21.130', an exact id like JAVA_1_20_5, or INPUT")
    for key, flag in CLI_FLAGS.items():
        p_convert.add_argument("--" + key.replace("_", "-"), dest=key, metavar="JSON_OR_FILE",
                               help="Chunker %s (JSON text or a .json file)" % flag.lstrip("-"))
    p_convert.add_argument("--keep-original-nbt", action="store_true",
                           help="Copy original NBT (only when output edition == input edition)")
    p_convert.add_argument("--keep-area", nargs=4, type=int, metavar=("X1", "Z1", "X2", "Z2"),
                           help="Only convert this block-coordinate rectangle")
    p_convert.add_argument("--keep-area-dimension", default="overworld", help="overworld, nether or end")
    p_convert.add_argument("--skip-maps", action="store_true")
    p_convert.add_argument("--skip-loot-tables", action="store_true")
    p_convert.add_argument("--skip-items", action="store_true")
    p_convert.add_argument("--skip-block-connections", action="store_true")
    p_convert.add_argument("--discard-empty-chunks", action="store_true")
    p_convert.add_argument("--no-compact", action="store_true", help="Skip LevelDB compaction (Bedrock output)")
    p_convert.add_argument("--timeout", type=float, help="Stop after this many seconds")

    args = parser.parse_args(argv)
    progress = _stderr_progress()
    try:
        cli, info = resolve_cli(allow_download=not args.no_download, memory=args.memory, progress=progress,
                                update=getattr(args, "update", False))
        if args.command == "setup":
            _print(dict(ok=True, **info, cache_dir=str(cache_dir()), tool_version=__version__))
        elif args.command == "formats":
            _print(dict(ok=True, **list_formats(cli)))
        elif args.command == "resolve-format":
            _print({"ok": True, "format": resolve_format(args.format, list_formats(cli))})
        elif args.command == "detect":
            _print(detect_world(cli, args.world))
        elif args.command == "convert":
            flags = {}
            if args.skip_maps:
                flags["mapConversion"] = False
            if args.skip_loot_tables:
                flags["lootTableConversion"] = False
            if args.skip_items:
                flags["itemConversion"] = False
            if args.skip_block_connections:
                flags["blockConnections"] = False
            if args.discard_empty_chunks:
                flags["discardEmptyChunks"] = True
            if args.no_compact:
                flags["enableCompact"] = False
            result = convert_world(
                cli, args.input, args.output, args.format,
                settings={key: getattr(args, key) for key in CLI_FLAGS},
                converter_flags=flags or None,
                keep_area=args.keep_area,
                keep_area_dimension=args.keep_area_dimension,
                keep_original_nbt=args.keep_original_nbt,
                timeout=args.timeout,
                progress=progress,
            )
            _print(result)
        return 0
    except ChunkerError as error:
        _print(error.to_dict())
        return 1
    except ValueError as error:  # e.g. invalid JSON in a settings option
        _print({"ok": False, "error": "invalid_argument", "message": str(error)})
        return 2


if __name__ == "__main__":
    sys.exit(main())
