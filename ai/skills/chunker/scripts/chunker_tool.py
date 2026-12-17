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
import urllib.request
import uuid
import zipfile
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

__version__ = "0.1.0"

GITHUB_REPO = os.environ.get("CHUNKER_GITHUB_REPO", "HiveGamesOSS/Chunker")
RELEASES_URL = "https://github.com/%s/releases" % GITHUB_REPO
JAR_PATTERN = re.compile(r"^chunker-cli-(\d+(?:\.\d+)*)\.jar$", re.IGNORECASE)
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

    for java in candidates:
        if not Path(java).exists():
            continue
        try:
            proc = subprocess.run([java, "-version"], capture_output=True, text=True, timeout=30)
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
        raise ChunkerError(
            "java_too_old",
            "Chunker needs Java %d or newer, but %s is Java %d." % (MIN_JAVA, java, major),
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


def _http_get(url: str, accept: str = "application/json", timeout: int = 60):
    headers = {"Accept": accept, "User-Agent": "chunker-agent-tool/%s" % __version__}
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if token and "api.github.com" in url:
        headers["Authorization"] = "Bearer %s" % token
    return urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout)


def download_cli(version: Optional[str] = None, progress: Optional[ProgressCallback] = None) -> Path:
    """Download the official chunker-cli jar from GitHub releases into the cache directory."""
    version = version or os.environ.get("CHUNKER_VERSION")
    api = "https://api.github.com/repos/%s/releases/%s" % (
        GITHUB_REPO,
        ("tags/" + version) if version else "latest",
    )
    try:
        with _http_get(api) as response:
            release = json.load(response)
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise ChunkerError(
            "download_failed",
            "Could not reach GitHub to download Chunker (%s)." % exc,
            "Download chunker-cli-<version>.jar yourself from %s and either put it next to this script, "
            "in %s, or set CHUNKER_CLI to its path. In a chat sandbox without internet, upload the jar into the chat."
            % (RELEASES_URL, cache_dir()),
        )

    assets = [a for a in release.get("assets", []) if JAR_PATTERN.match(a.get("name", ""))]
    if not assets:
        raise ChunkerError(
            "no_jar_in_release",
            "Release %s has no chunker-cli jar asset." % release.get("tag_name", "?"),
            "Pick a release that has one at %s and set CHUNKER_VERSION, or set CHUNKER_CLI." % RELEASES_URL,
        )
    asset = assets[0]
    target_dir = cache_dir()
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / asset["name"]
    if target.exists() and zipfile.is_zipfile(target):
        return target

    log("Downloading %s (%.1f MB) from %s ..." % (asset["name"], asset.get("size", 0) / 1e6, RELEASES_URL))
    partial = target.with_suffix(".jar.part")
    digest = hashlib.sha256()
    try:
        with _http_get(asset["browser_download_url"], accept="application/octet-stream", timeout=300) as response, open(
            partial, "wb"
        ) as handle:
            total = int(response.headers.get("Content-Length") or asset.get("size") or 0)
            done = 0
            while True:
                chunk = response.read(1 << 20)
                if not chunk:
                    break
                handle.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if progress and total:
                    progress(done / total, "Downloading Chunker")
    except (urllib.error.URLError, OSError) as exc:
        try:
            partial.unlink()
        except OSError:
            pass
        raise ChunkerError("download_failed", "Downloading %s failed (%s)." % (asset["name"], exc),
                           "Retry, or download it manually from %s and set CHUNKER_CLI." % RELEASES_URL)

    expected = (asset.get("digest") or "").lower()
    if expected.startswith("sha256:") and expected[7:] != digest.hexdigest():
        partial.unlink()
        raise ChunkerError("checksum_mismatch", "The downloaded jar did not match GitHub's SHA-256 checksum.",
                           "Retry the download; if it keeps failing, download the jar manually.")
    if not zipfile.is_zipfile(partial):
        partial.unlink()
        raise ChunkerError("bad_download", "The downloaded file is not a valid jar.", "Retry or download it manually.")
    partial.replace(target)
    log("Saved Chunker to %s" % target)
    return target


def resolve_cli(allow_download: bool = True, memory: Optional[str] = None,
                progress: Optional[ProgressCallback] = None) -> Tuple[List[str], dict]:
    """Return (command prefix, info) used to run Chunker."""
    memory = memory or os.environ.get("CHUNKER_MEMORY")
    configured = os.environ.get("CHUNKER_CLI")
    info: Dict[str, object] = {}

    if configured:
        path = Path(configured).expanduser()
        if not path.exists():
            raise ChunkerError("cli_not_found", "CHUNKER_CLI points to %s, which does not exist." % path)
        if path.suffix.lower() != ".jar":
            # Native chunker-cli executable (or a test double). JVM flags are forwarded as-is.
            info.update(cli=str(path), kind="native")
            prefix = [sys.executable, str(path)] if path.suffix.lower() == ".py" else [str(path)]
            if memory:
                # Native launchers pass arguments to Chunker, not the JVM, so use JAVA_TOOL_OPTIONS instead.
                options = re.sub(r"\s*-Xmx\S+", "", os.environ.get("JAVA_TOOL_OPTIONS", ""))
                os.environ["JAVA_TOOL_OPTIONS"] = (options + " -Xmx%s" % memory).strip()
            return prefix, info
        jar = path
    else:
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
    return prefix, info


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
        proc = subprocess.run(
            list(cli) + ["-i", tmp, "-o", os.path.join(tmp, "out"), "-f", "?"],
            capture_output=True, text=True, timeout=180,
        )
    text = proc.stdout + "\n" + proc.stderr
    match = re.search(r"should be one of the following values:\s*(.+)", text)
    if not match:
        raise ChunkerError("formats_unavailable", "Could not read the list of formats from Chunker.",
                           details={"output_tail": text.strip()[-2000:]})
    ids = [item.strip().rstrip(".") for item in match.group(1).split(",") if item.strip()]
    java = sorted((f for f in ids if f.startswith("JAVA_")), key=_format_sort_key)
    bedrock = sorted((f for f in ids if f.startswith("BEDROCK_")), key=_format_sort_key)
    other = [f for f in ids if f not in java and f not in bedrock]
    return {
        "java": java,
        "bedrock": bedrock,
        "other": other,
        "latest": {"java": java[-1] if java else None, "bedrock": bedrock[-1] if bedrock else None},
    }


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
    exact = [f for f in options if version_key(format_to_version(f) or "") == wanted_parts]
    if exact:
        return exact[-1]
    # Prefix match, e.g. "java 1.20" -> the newest JAVA_1_20_x
    prefixed = [f for f in options if version_key(format_to_version(f) or "")[: len(wanted_parts)] == wanted_parts]
    if prefixed:
        return prefixed[-1]
    # Same minor line but the patch is not listed: use the closest lower one (format versions often
    # cover a range, e.g. BEDROCK_R20_80 covers 1.20.80+).
    lower = [f for f in options if version_key(format_to_version(f) or "") <= wanted_parts]
    same_line = [f for f in lower if version_key(format_to_version(f) or "")[:2] == wanted_parts[:2]]
    if same_line:
        return same_line[-1]
    raise ChunkerError(
        "format_not_supported",
        "No %s output format matches version %s." % (edition.title(), wanted),
        "Run the `formats` command to see the supported versions.",
        {"closest": options[-5:]},
    )


# --------------------------------------------------------------------------------------
# Worlds: folders, .zip and .mcworld
# --------------------------------------------------------------------------------------


def _find_world_root(base: Path) -> Optional[Path]:
    """Find the shallowest folder that contains level.dat."""
    if (base / WORLD_MARKER).is_file():
        return base
    best: Optional[Path] = None
    for marker in base.rglob(WORLD_MARKER):
        if "__MACOSX" in marker.parts:
            continue
        if best is None or len(marker.parent.parts) < len(best.parts):
            best = marker.parent
    return best


def _safe_extract(archive: Path, destination: Path) -> None:
    destination = destination.resolve()
    with zipfile.ZipFile(archive) as zf:
        for member in zf.infolist():
            target = (destination / member.filename).resolve()
            if destination not in target.parents and target != destination:
                raise ChunkerError("unsafe_archive", "The archive contains an unsafe path: %s" % member.filename)
        zf.extractall(destination)


class PreparedWorld:
    """An input world ready for Chunker. Extracted archives are cleaned up by close()."""

    def __init__(self, source: Path, path: Path, temp: Optional[Path]):
        self.source = source
        self.path = path
        self._temp = temp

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
        proc = subprocess.Popen(list(cli) + ["messenger"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, text=True)
        lines: "queue.Queue[Optional[str]]" = queue.Queue()

        def pump() -> None:
            assert proc.stdout is not None
            for line in proc.stdout:
                lines.put(line)
            lines.put(None)

        threading.Thread(target=pump, daemon=True).start()
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(request) + "\n")
        proc.stdin.close()

        deadline = time.monotonic() + timeout
        message = None
        try:
            while time.monotonic() < deadline:
                try:
                    line = lines.get(timeout=max(0.1, deadline - time.monotonic()))
                except queue.Empty:
                    break
                if line is None:
                    break
                line = line.strip()
                if not line.startswith("{"):
                    continue
                try:
                    parsed = json.loads(line)
                except ValueError:
                    continue
                if parsed.get("requestId") in (request_id, None) and parsed.get("type") in ("response", "error"):
                    message = parsed
                    break
        finally:
            if proc.poll() is None:
                proc.kill()
            proc.wait()

        if message is None:
            stderr = proc.stderr.read() if proc.stderr else ""
            raise ChunkerError("detect_failed", "Chunker did not report the world's version.",
                               details={"stderr_tail": stderr.strip()[-2000:]})
        if message.get("type") == "error":
            raise ChunkerError("unsupported_world", message.get("error") or "World format is not supported.",
                               "Check that this is a complete Java or Bedrock world and that this Chunker version supports it.")

        output = message.get("output") or {}
        detected = output.get("input") or {}
        return {
            "ok": True,
            "world": str(world.source),
            "world_root": str(world.path) if world.path != world.source else None,
            "edition": (detected.get("type") or "").lower() or None,
            "format": detected.get("id"),
            "version": detected.get("version"),
            "label": detected.get("label"),
            "warnings": output.get("warnings"),
        }


# --------------------------------------------------------------------------------------
# Convert
# --------------------------------------------------------------------------------------


def _json_option(value: Optional[str]) -> Optional[str]:
    """Accept a JSON string or a path to a JSON file; return what Chunker's CLI expects."""
    if value is None:
        return None
    if isinstance(value, (dict, list)):
        return json.dumps(value)
    stripped = value.strip()
    if stripped.startswith("{") or stripped.startswith("["):
        json.loads(stripped)  # validate early with a readable error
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
    if converter_flags:
        base = _load_json_object(settings.get("converter_settings"))
        base.update(converter_flags)
        settings["converter_settings"] = json.dumps(base)
    if keep_area:
        if settings.get("pruning"):
            raise ChunkerError("conflicting_options", "Use either keep_area or a pruning settings file, not both.")
        settings["pruning"] = build_pruning(keep_area, keep_area_dimension)

    with prepare_world(source) as world:
        work_dir = Path(tempfile.mkdtemp(prefix="chunker-output-")) if archive_kind else None
        target_dir = (work_dir / "world") if work_dir else out_path
        target_dir.parent.mkdir(parents=True, exist_ok=True)

        args = list(cli) + ["-i", str(world.path), "-o", str(target_dir), "-f", resolved_format]
        for key, flag in CLI_FLAGS.items():
            value = _json_option(settings.get(key))
            if value is not None:
                args += [flag, value]
        if keep_original_nbt:
            args.append("--keepOriginalNBT")

        log("Running: %s" % " ".join(a if len(a) < 120 else a[:117] + "..." for a in args))
        started = time.monotonic()
        tail: List[str] = []
        summary_line = None
        completed = False
        proc = subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
        timed_out = threading.Event()
        watchdog = None
        if timeout:
            def stop() -> None:
                timed_out.set()
                proc.kill()
            watchdog = threading.Timer(timeout, stop)
            watchdog.daemon = True
            watchdog.start()

        def cleanup_partial() -> None:
            if work_dir:
                shutil.rmtree(work_dir, ignore_errors=True)
            elif not existed_before and out_path.is_dir():
                shutil.rmtree(out_path, ignore_errors=True)

        try:
            assert proc.stdout is not None
            for raw in proc.stdout:
                line = raw.rstrip()
                if not line or line.startswith("Picked up "):  # JVM environment notices
                    continue
                pct = re.match(r"^(\d+(?:[.,]\d+)?)%$", line)  # "45.23%" (or "45,23%" in some locales)
                if pct:
                    if progress:
                        progress(float(pct.group(1).replace(",", ".")) / 100.0, "Converting")
                    continue
                tail.append(line)
                del tail[:-60]
                log(line)
                if line.startswith("Converting from "):
                    summary_line = line
                    if progress:
                        progress(0.0, line)
                if line.startswith("Conversion complete!"):
                    completed = True
            code = proc.wait()
        except BaseException:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
            cleanup_partial()
            raise
        finally:
            if watchdog:
                watchdog.cancel()

        elapsed = round(time.monotonic() - started, 1)
        log_tail = "\n".join(tail[-25:])
        if timed_out.is_set():
            cleanup_partial()
            raise ChunkerError("timeout", "The conversion took longer than %s seconds and was stopped." % timeout)
        if code == 12:
            cleanup_partial()
            hint = "Give Java more memory, e.g. --memory 8G (or CHUNKER_MEMORY=8G)."
            raise ChunkerError("out_of_memory", "Chunker ran out of memory.", hint, {"log_tail": log_tail})
        if code != 0 or not completed:
            cleanup_partial()
            message = "Chunker could not convert the world."
            for line in tail:
                if line.startswith("Failed") or "not available" in line or "Exception" in line:
                    message = line
                    break
            raise ChunkerError("conversion_failed", message,
                               "Run `detect` on the input to check it is a supported world, and read log_tail.",
                               {"exit_code": code, "log_tail": log_tail})

        result_path = out_path
        if archive_kind:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            wrap = None if archive_kind == ".mcworld" else out_path.stem
            _zip_dir(target_dir, out_path, wrap)
            shutil.rmtree(work_dir, ignore_errors=True)

        size = out_path.stat().st_size if out_path.is_file() else sum(
            f.stat().st_size for f in out_path.rglob("*") if f.is_file())
        source_desc = target_desc = None
        if summary_line:
            match = re.match(r"^Converting from (\S+) (\S+) to (\S+) (\S+)", summary_line)
            if match:
                source_desc = "%s %s" % (match.group(1), match.group(2))
                target_desc = "%s %s" % (match.group(3), match.group(4))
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
            "log_tail": log_tail,
            "notes": [
                "Entities (except paintings and item frames) and structure data (villages, strongholds) are not converted.",
                "Open the converted world in a copy first and check it before replacing anything.",
            ],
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


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="chunker_tool.py",
        description="Convert Minecraft worlds between Java and Bedrock with Chunker. Prints JSON.",
    )
    parser.add_argument("--memory", help="Max Java heap, e.g. 4G or 8G (default: Java's default).")
    parser.add_argument("--no-download", action="store_true", help="Never download Chunker.")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("setup", help="Check Java and get the Chunker CLI (downloads it if needed).")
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
        cli, info = resolve_cli(allow_download=not args.no_download, memory=args.memory, progress=progress)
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
