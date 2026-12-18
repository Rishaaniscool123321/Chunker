"""Tests for the Chunker AI integration (tool script + MCP server).

They use fake_chunker_cli.py instead of the real jar, so they run in seconds with only Python.
Run:  python3 -m unittest discover -s ai/tests -v
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
AI_DIR = HERE.parent
REPO = AI_DIR.parent
TOOL = AI_DIR / "skills" / "chunker" / "scripts" / "chunker_tool.py"
MCP = AI_DIR / "mcp" / "chunker_mcp.py"
FAKE = HERE / "fake_chunker_cli.py"
WORLDS = REPO / "cli" / "src" / "test" / "resources" / "integration" / "worlds"

sys.path.insert(0, str(TOOL.parent))
sys.path.insert(0, str(MCP.parent))
import chunker_tool as ct  # noqa: E402


def make_world(base: Path, bedrock: bool) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "level.dat").write_bytes(b"x")
    (base / ("db" if bedrock else "region")).mkdir(exist_ok=True)
    return base


class ToolTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = dict(os.environ, CHUNKER_CLI=str(FAKE), CHUNKER_NO_DOWNLOAD="1")
        os.environ["CHUNKER_CLI"] = str(FAKE)
        self.cli, _ = ct.resolve_cli(allow_download=False)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_tool(self, *args, env=None):
        proc = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, encoding="utf-8",
                              env=env or self.env)  # the tool always writes UTF-8
        return proc.returncode, json.loads(proc.stdout)

    # ---- formats -------------------------------------------------------------------
    def test_formats_grouped_and_sorted(self):
        formats = ct.list_formats(self.cli)
        self.assertEqual(formats["latest"]["java"], "JAVA_26_4")
        self.assertEqual(formats["latest"]["bedrock"], "BEDROCK_R26_70")
        self.assertEqual(formats["other"], ["INPUT"])  # PREVIEW/SETTINGS are internal writers, not worlds

    def test_resolve_format(self):
        f = ct.list_formats(self.cli)
        cases = {
            "java": "JAVA_26_4",
            "Bedrock latest": "BEDROCK_R26_70",
            "java 1.20.4": "JAVA_1_20_4",
            "java-1.20": "JAVA_1_20",            # Chunker has its own 1.20 format
            "java 1.21": "JAVA_1_21",            # exact beats prefix
            "bedrock 1.21": "BEDROCK_R21_130",   # prefix -> newest 1.21.x
            "bedrock 1.21.130": "BEDROCK_R21_130",
            "1.20.85 bedrock": "BEDROCK_R20_80",  # same line, closest lower
            "JAVA_1_12_2": "JAVA_1_12_2",
            "input": "INPUT",
            "bedrock 26.10": "BEDROCK_R26_10",   # Chunker calls it 1.26.10
            "bedrock 1.26.75": "BEDROCK_R26_70",
        }
        for spec, expected in cases.items():
            self.assertEqual(ct.resolve_format(spec, f), expected, spec)
        with self.assertRaises(ct.ChunkerError):
            ct.resolve_format("1.20", f)  # no edition
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.resolve_format("java 1.5", f)
        self.assertEqual(ctx.exception.details["oldest"], "JAVA_1_12_2")
        self.assertIn("JAVA_1_12_2", ctx.exception.details["closest"])
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.resolve_format("PREVIEW", f)
        self.assertEqual(ctx.exception.code, "format_not_supported")

    def test_format_to_version(self):
        self.assertEqual(ct.format_to_version("BEDROCK_R21_130"), "1.21.130")
        self.assertEqual(ct.format_to_version("JAVA_26_1"), "26.1")
        self.assertIsNone(ct.format_to_version("PREVIEW"))

    # ---- worlds and archives -------------------------------------------------------
    def test_prepare_real_test_worlds(self):
        for name in ("BEDROCK_R20_80.zip", "JAVA_1_20_5.zip"):
            archive = WORLDS / name
            if not archive.exists():
                self.skipTest("integration worlds not present")
            with ct.prepare_world(str(archive)) as world:
                self.assertTrue((world.path / "level.dat").is_file())
                temp = world._temp
            self.assertFalse(temp.exists(), "extracted copy should be cleaned up")

    def test_nested_world_and_mcworld(self):
        nested = make_world(self.tmp / "dl" / "Saves" / "My World", bedrock=True)
        with ct.prepare_world(str(self.tmp / "dl")) as world:
            self.assertEqual(world.path, nested)
        archive = self.tmp / "My World.mcworld"
        ct._zip_dir(nested, archive, None)
        with ct.prepare_world(str(archive)) as world:
            self.assertTrue((world.path / "db").is_dir())

    def test_zip_slip_rejected(self):
        evil = self.tmp / "evil.zip"
        with zipfile.ZipFile(evil, "w") as zf:
            zf.writestr("../escape.txt", "x")
            zf.writestr("level.dat", "x")
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.prepare_world(str(evil))
        self.assertEqual(ctx.exception.code, "unsafe_archive")
        self.assertFalse((self.tmp / "escape.txt").exists())

    def test_folder_with_several_worlds_is_ambiguous(self):
        saves = self.tmp / "saves"
        make_world(saves / "Alpha", bedrock=False)
        make_world(saves / "Beta", bedrock=True)
        (saves / "Beta" / "levelname.txt").write_text("Beta Realm", encoding="utf-8")
        make_world(saves / "Alpha" / "backup", bedrock=False)  # deeper copies don't count
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.prepare_world(str(saves))
        self.assertEqual(ctx.exception.code, "multiple_worlds")
        self.assertEqual(ctx.exception.details["worlds"], [{"name": "Alpha", "folder": "Alpha"},
                                                           {"name": "Beta Realm", "folder": "Beta"}])
        code, out = self.run_tool("detect", str(saves))
        self.assertEqual((code, out["error"], len(out["details"]["worlds"])), (1, "multiple_worlds", 2))

    def test_oversized_or_bomb_archives_are_refused(self):
        bomb = self.tmp / "bomb.zip"
        with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
            zf.writestr("level.dat", "x")
            zf.writestr("db/zeros", b"\0" * (101 * 1024 ** 2))  # ~100 KB packed, far over 1000:1
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.prepare_world(str(bomb))
        self.assertEqual(ctx.exception.code, "unsafe_archive")
        saved = ct.MAX_EXTRACTED_BYTES
        ct.MAX_EXTRACTED_BYTES = 10
        try:
            archive = self.tmp / "big.zip"
            with zipfile.ZipFile(archive, "w") as zf:
                zf.writestr("level.dat", "more than ten bytes")
            with self.assertRaises(ct.ChunkerError) as ctx:
                ct.prepare_world(str(archive))
            self.assertEqual(ctx.exception.code, "unsafe_archive")
        finally:
            ct.MAX_EXTRACTED_BYTES = saved

    @unittest.skipIf(os.name == "nt", "uses POSIX shell scripts as fake java")
    def test_old_java_home_falls_back_to_newer_java_on_path(self):
        def fake_java(folder, version):
            exe = folder / "bin" / "java"
            exe.parent.mkdir(parents=True)
            exe.write_text('#!/bin/sh\necho \'openjdk version "%s"\' >&2\n' % version)
            exe.chmod(0o755)
            return exe
        old, new = fake_java(self.tmp / "jdk11", "11.0.2"), fake_java(self.tmp / "jdk21", "21.0.1")
        saved = dict(os.environ)
        try:
            os.environ["JAVA_HOME"] = str(old.parent.parent)
            os.environ["PATH"] = str(new.parent)
            self.assertEqual(ct.find_java(), (str(new), 21))
            os.environ["PATH"] = str(self.tmp)  # nothing newer anywhere
            with self.assertRaises(ct.ChunkerError) as ctx:
                ct.find_java()
            self.assertEqual(ctx.exception.code, "java_too_old")
        finally:
            os.environ.clear()
            os.environ.update(saved)

    def test_unicode_paths_round_trip_through_the_tool(self):
        world = make_world(self.tmp / "Café Wörld ✨", bedrock=False)
        env = dict(self.env, PYTHONIOENCODING="cp1252")  # what Windows pipes default to before Python 3.15
        code, out = self.run_tool("detect", str(world), env=env)
        self.assertEqual(code, 0, out)
        self.assertEqual(out["world"], str(world.resolve()))

    def test_not_a_world(self):
        (self.tmp / "empty").mkdir()
        code, out = self.run_tool("detect", str(self.tmp / "empty"))
        self.assertEqual(code, 1)
        self.assertEqual(out["error"], "not_a_world")

    # ---- detect --------------------------------------------------------------------
    def test_detect(self):
        world = make_world(self.tmp / "w", bedrock=False)
        code, out = self.run_tool("detect", str(world))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["edition"], "java")
        self.assertEqual(out["format"], "JAVA_1_20_5")
        self.assertNotIn("world_folder", out)

    def test_detect_nested_archive(self):
        nested = make_world(self.tmp / "src" / "saves" / "My World", bedrock=True)
        archive = self.tmp / "upload.zip"
        ct._zip_dir(self.tmp / "src", archive, None)
        code, out = self.run_tool("detect", str(archive))
        self.assertEqual(code, 0, out)
        self.assertEqual(out["edition"], "bedrock")
        self.assertEqual(out["world_folder"], "saves/My World")
        self.assertEqual(out["world"], str(archive.resolve()))
        self.assertTrue(nested.exists())

    def test_detect_unsupported(self):
        world = make_world(self.tmp / "w", bedrock=False)
        with self.broken_world() as broken:
            with self.assertRaises(ct.ChunkerError) as ctx:
                ct.detect_world(self.cli, str(broken))
        self.assertEqual(ctx.exception.code, "unsupported_world")
        self.assertTrue(world.exists())

    # ---- convert -------------------------------------------------------------------
    def test_convert_java_to_mcworld(self):
        world = make_world(self.tmp / "java_world", bedrock=False)
        out = self.tmp / "out" / "Converted.mcworld"
        code, result = self.run_tool("convert", str(world), str(out), "--format", "bedrock 1.21.130",
                                     "--skip-maps", "--keep-area", "-100", "-100", "100", "100")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["format"], "BEDROCK_R21_130")
        self.assertEqual(result["output_type"], "mcworld")
        with zipfile.ZipFile(out) as zf:
            names = zf.namelist()
            self.assertIn("level.dat", names)  # .mcworld: world files at the root
            args = json.loads(zf.read("converted_with.json"))["args"]
        settings = dict(zip(args[::2], args[1::2]))
        self.assertEqual(json.loads(settings["--converterSettings"]), {"mapConversion": False})
        pruning = json.loads(settings["--pruning"])
        self.assertEqual(pruning["configs"]["minecraft:overworld"]["regions"][0],
                         {"minChunkX": -7, "minChunkZ": -7, "maxChunkX": 6, "maxChunkZ": 6})

    def test_convert_to_zip_wraps_folder(self):
        world = make_world(self.tmp / "bedrock_world", bedrock=True)
        out = self.tmp / "Java Copy.zip"
        code, result = self.run_tool("convert", str(world), str(out), "-f", "java")
        self.assertEqual(code, 0, result)
        with zipfile.ZipFile(out) as zf:
            self.assertIn("Java Copy/level.dat", zf.namelist())

    def test_convert_from_mcworld_to_folder(self):
        world = make_world(self.tmp / "b", bedrock=True)
        archive = self.tmp / "b.mcworld"
        ct._zip_dir(world, archive, None)
        out = self.tmp / "java_out"
        code, result = self.run_tool("convert", str(archive), str(out), "-f", "JAVA_1_20_5")
        self.assertEqual(code, 0, result)
        self.assertTrue((out / "level.dat").exists())
        self.assertEqual(result["from"], "Bedrock 1.20.80")
        self.assertEqual(result["to"], "Java 1.20.5")

    def test_refuses_existing_output_and_mcworld_for_java(self):
        world = make_world(self.tmp / "w", bedrock=False)
        existing = self.tmp / "existing"
        existing.mkdir()
        (existing / "keep.txt").write_text("precious")
        code, result = self.run_tool("convert", str(world), str(existing), "-f", "bedrock")
        self.assertEqual(result["error"], "output_exists")
        self.assertEqual((existing / "keep.txt").read_text(), "precious")
        code, result = self.run_tool("convert", str(world), str(self.tmp / "x.mcworld"), "-f", "java")
        self.assertEqual(result["error"], "mcworld_needs_bedrock")
        code, result = self.run_tool("convert", str(world), str(world / "inside"), "-f", "bedrock")
        self.assertEqual(result["error"], "output_inside_input")

    @contextmanager
    def broken_world(self):
        """A world that passes our level.dat check but that Chunker can't read."""
        real_prepare = ct.prepare_world

        def prepare_then_break(source):
            prepared = real_prepare(source)
            (prepared.path / "level.dat").unlink()
            return prepared

        ct.prepare_world = prepare_then_break
        try:
            yield make_world(self.tmp / "broken", bedrock=False)
        finally:
            ct.prepare_world = real_prepare

    def test_unreadable_world_fails_with_new_and_legacy_exit_codes(self):
        for legacy in ("0", "1"):  # releases up to 1.22.1 exit 0 here, so the missing "Conversion complete!" matters
            os.environ["FAKE_CHUNKER_LEGACY"] = legacy
            try:
                with self.broken_world() as world, self.assertRaises(ct.ChunkerError) as ctx:
                    ct.convert_world(self.cli, str(world), str(self.tmp / "out"), "JAVA_1_20_5")
            finally:
                del os.environ["FAKE_CHUNKER_LEGACY"]
            self.assertEqual(ctx.exception.code, "unsupported_world")
            self.assertEqual(ctx.exception.details["exit_code"], 0 if legacy == "1" else 1)
            self.assertIn("Failed to find suitable reader", ctx.exception.message)
            self.assertFalse((self.tmp / "out").exists(), "partial output should be removed")

    def test_keep_original_nbt_across_editions(self):
        world = make_world(self.tmp / "w", bedrock=False)
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o"), "-f", "bedrock", "--keep-original-nbt")
        self.assertEqual(code, 1)
        self.assertEqual(result["error"], "keep_original_nbt_mismatch")
        self.assertFalse((self.tmp / "o").exists())
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o2"), "-f", "INPUT", "--keep-original-nbt")
        self.assertEqual(code, 0, result)
        self.assertEqual(result["to"], "Java 1.20.5")

    def test_missing_mappings_summarised_and_progress_parsed(self):
        world = make_world(self.tmp / "w", bedrock=False)
        seen = []
        result = ct.convert_world(self.cli, str(world), str(self.tmp / "o"), "bedrock",
                                  progress=lambda fraction, message: seen.append(fraction))
        self.assertEqual(result["missing_mappings"], {"block_entity": ["minecraft:custom_thing"],
                                                      "entity": ["VILLAGER", "COW"]})
        self.assertNotIn("Missing", result["log_tail"])
        self.assertNotIn("Picked up", result["log_tail"])
        self.assertEqual(seen[-1], 1.0)
        self.assertEqual(sorted(seen), seen)

    def test_settings_rejected_by_chunker(self):
        world = make_world(self.tmp / "w", bedrock=False)
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o"), "-f", "java",
                                     "--biome-mappings", '{"minecraft:nope": "minecraft:plains"}')
        self.assertEqual(result["error"], "invalid_settings")
        self.assertIn("Failed to parse biome mappings.", result["message"])
        self.assertIn('Unknown input biome for mapping "minecraft:nope"', result["message"])

    def test_settings_must_be_objects(self):
        world = make_world(self.tmp / "w", bedrock=False)
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o"), "-f", "java", "--pruning", "[1]")
        self.assertEqual(code, 2)
        self.assertEqual(result["error"], "invalid_argument")

    def test_crash_reports_cause(self):
        world = make_world(self.tmp / "w", bedrock=False)
        env = dict(self.env, FAKE_CHUNKER_FAIL="crash")
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o"), "-f", "java", env=env)
        self.assertEqual(result["error"], "conversion_failed")
        self.assertIn("Region file is corrupt", result["message"])
        self.assertFalse((self.tmp / "o").exists(), "partial output should be removed")

    def test_existing_empty_output_folder_is_used_and_emptied_on_failure(self):
        world = make_world(self.tmp / "w", bedrock=False)
        out = self.tmp / "empty_out"
        out.mkdir()
        env = dict(self.env, FAKE_CHUNKER_FAIL="crash")
        self.run_tool("convert", str(world), str(out), "-f", "java", env=env)
        self.assertTrue(out.is_dir())
        self.assertEqual(list(out.iterdir()), [])
        code, result = self.run_tool("convert", str(world), str(out), "-f", "java")
        self.assertEqual(code, 0, result)

    def test_timeout_and_cancel_stop_chunker(self):
        world = make_world(self.tmp / "w", bedrock=False)
        os.environ["FAKE_CHUNKER_SLOW"] = "3"
        try:
            started = time.monotonic()
            with self.assertRaises(ct.ChunkerError) as ctx:
                ct.convert_world(self.cli, str(world), str(self.tmp / "o1"), "java", timeout=0.5)
            self.assertEqual(ctx.exception.code, "timeout")
            cancel = threading.Event()
            threading.Timer(0.5, cancel.set).start()
            with self.assertRaises(ct.ChunkerError) as ctx:
                ct.convert_world(self.cli, str(world), str(self.tmp / "o2.mcworld"), "bedrock", cancel=cancel)
            self.assertEqual(ctx.exception.code, "cancelled")
            self.assertLess(time.monotonic() - started, 5)
        finally:
            del os.environ["FAKE_CHUNKER_SLOW"]
        self.assertFalse((self.tmp / "o1").exists())
        self.assertFalse((self.tmp / "o2.mcworld").exists())

    def test_native_memory_goes_through_java_tool_options(self):
        world = make_world(self.tmp / "w", bedrock=False)
        env = dict(self.env, JAVA_TOOL_OPTIONS="-Dproxy=1 -Xmx1G")
        code, result = self.run_tool("--memory", "6G", "convert", str(world), str(self.tmp / "o"), "-f", "java", env=env)
        self.assertEqual(code, 0, result)  # the fake rejects unknown options such as -Xmx6G, like picocli
        recorded = json.loads((self.tmp / "o" / "converted_with.json").read_text())
        self.assertEqual(recorded["java_tool_options"], "-Dproxy=1 -Xmx6G")
        before = os.environ.get("JAVA_TOOL_OPTIONS")
        cli, _ = ct.resolve_cli(allow_download=False, memory="2G")
        self.assertIn("-Xmx2G", cli.env["JAVA_TOOL_OPTIONS"])
        self.assertEqual(os.environ.get("JAVA_TOOL_OPTIONS"), before, "must not leak into this process")
        with self.assertRaises(ct.ChunkerError):
            ct.resolve_cli(allow_download=False, memory="lots")

    def test_native_build_folder(self):
        for relative in ("bin/chunker-cli", "chunker-cli.exe", "Contents/MacOS/chunker-cli"):
            folder = self.tmp / relative.replace("/", "_")
            (folder / relative).parent.mkdir(parents=True)
            (folder / relative).write_text("")
            self.assertEqual(ct._native_launcher(folder), folder / relative)
        with self.assertRaises(ct.ChunkerError):
            ct._native_launcher(self.tmp / "bin_chunker-cli" / "bin")

    def test_out_of_memory(self):
        world = make_world(self.tmp / "w", bedrock=False)
        env = dict(self.env, FAKE_CHUNKER_FAIL="oom")
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o"), "-f", "bedrock", env=env)
        self.assertEqual(result["error"], "out_of_memory")
        self.assertIn("--memory", result["hint"])
        # The real CLI exits with 1, not 12, when the OutOfMemoryError is thrown in a worker thread.
        env = dict(self.env, FAKE_CHUNKER_FAIL="oom-wrapped")
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o2"), "-f", "bedrock", env=env)
        self.assertEqual((code, result["error"]), (1, "out_of_memory"), result)
        self.assertFalse((self.tmp / "o2").exists())

    def test_invalid_json_setting(self):
        world = make_world(self.tmp / "w", bedrock=False)
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o"), "-f", "bedrock",
                                     "--world-settings", "{not json")
        self.assertEqual(code, 2)
        self.assertEqual(result["error"], "invalid_argument")

    def test_missing_cli_without_download(self):
        env = {k: v for k, v in self.env.items() if k != "CHUNKER_CLI"}
        env["CHUNKER_HOME"] = str(self.tmp / "cache")
        cwd_before = os.getcwd()
        proc = subprocess.run([sys.executable, str(TOOL), "--no-download", "formats"], capture_output=True,
                              text=True, env=env, cwd=str(self.tmp))
        self.assertEqual(os.getcwd(), cwd_before)
        out = json.loads(proc.stdout)
        self.assertFalse(out["ok"])
        self.assertIn(out["error"], ("cli_not_found", "java_missing", "java_too_old"))


class FakeGitHub(BaseHTTPRequestHandler):
    """Serves the two GitHub endpoints download_cli uses: the releases API and the asset download."""
    jar = b""
    digest = ""
    api_status = 200

    def do_GET(self):
        if self.path.startswith("/repos/"):
            if self.api_status != 200:
                self.send_error(self.api_status)
                return
            body = json.dumps({"tag_name": "9.9.9", "assets": [
                {"name": "chunker-cli-9.9.9.jar", "size": len(self.jar), "digest": "sha256:" + self.digest,
                 "browser_download_url": "http://%s:%d/download/9.9.9/chunker-cli-9.9.9.jar" % self.server.server_address}
            ]}).encode()
        elif self.path == "/download/9.9.9/chunker-cli-9.9.9.jar":
            body = self.jar
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class DownloadTests(unittest.TestCase):
    def setUp(self):
        import hashlib
        import io
        self.tmp = Path(tempfile.mkdtemp())
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as zf:
            zf.writestr("META-INF/MANIFEST.MF", "Main-Class: x\n")
        FakeGitHub.jar = buffer.getvalue()
        FakeGitHub.digest = hashlib.sha256(FakeGitHub.jar).hexdigest()
        FakeGitHub.api_status = 200
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % self.server.server_address[1]
        self.saved = (ct.GITHUB_API, ct.GITHUB_URL, ct.RELEASES_URL, dict(os.environ))
        ct.GITHUB_API, ct.GITHUB_URL, ct.RELEASES_URL = base, base, base
        os.environ["CHUNKER_HOME"] = str(self.tmp / "cache")
        os.environ.pop("CHUNKER_VERSION", None)

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        ct.GITHUB_API, ct.GITHUB_URL, ct.RELEASES_URL, environ = self.saved
        os.environ.clear()
        os.environ.update(environ)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_download_verifies_checksum_and_caches(self):
        path = ct.download_cli()
        self.assertEqual(path, self.tmp / "cache" / "chunker-cli-9.9.9.jar")
        self.assertEqual(path.read_bytes(), FakeGitHub.jar)
        self.assertEqual(ct.find_local_jar(), path)
        self.assertEqual(ct.download_cli(), path)  # cached: no second download

    def test_update_replaces_an_old_cached_jar(self):
        cache = self.tmp / "cache"
        cache.mkdir()
        old = cache / "chunker-cli-1.0.0.jar"
        old.write_bytes(FakeGitHub.jar)
        saved_find_java = ct.find_java
        ct.find_java = lambda: ("java", 21)
        try:
            self.assertEqual(ct.resolve_cli()[1]["cli"], str(old))  # no update: the cached jar is used
            cli, info = ct.resolve_cli(update=True)
            self.assertEqual((info["cli"], info["chunker_version"]), (str(cache / "chunker-cli-9.9.9.jar"), "9.9.9"))
            self.assertEqual(ct.resolve_cli()[1]["chunker_version"], "9.9.9")  # newest is preferred from now on
        finally:
            ct.find_java = saved_find_java
        self.assertIn("setup --update", ct.UPDATE_HINT)

    def test_checksum_mismatch(self):
        FakeGitHub.digest = "0" * 64
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.download_cli()
        self.assertEqual(ctx.exception.code, "checksum_mismatch")
        self.assertEqual(list((self.tmp / "cache").iterdir()), [])

    def test_falls_back_to_direct_download_when_api_is_blocked(self):
        FakeGitHub.api_status = 403  # rate limited, or a sandbox that only allows github.com downloads
        path = ct.download_cli(version="v9.9.9")  # a leading v is tolerated; tags are bare
        self.assertEqual(path.name, "chunker-cli-9.9.9.jar")
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.download_cli(version="1.0.0")
        self.assertEqual(ctx.exception.code, "download_failed")


class McpTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.env = dict(os.environ, CHUNKER_CLI=str(FAKE), CHUNKER_NO_DOWNLOAD="1")

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def session(self, messages):
        payload = "".join(json.dumps(m) + "\n" for m in messages)
        proc = subprocess.run([sys.executable, str(MCP)], input=payload, capture_output=True, text=True,
                              env=self.env, timeout=60)
        replies = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        return {r.get("id"): r for r in replies if "id" in r}, [r for r in replies if "id" not in r]

    def test_handshake_list_and_convert(self):
        world = make_world(self.tmp / "w", bedrock=False)
        out = self.tmp / "w_bedrock.mcworld"
        replies, notes = self.session([
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "chunker_detect_world", "arguments": {"world_path": str(world)}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "chunker_convert_world", "_meta": {"progressToken": "p1"},
                        "arguments": {"input_path": str(world), "output_path": str(out), "output_format": "bedrock"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "nope"},
        ])
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-06-18")
        names = [t["name"] for t in replies[2]["result"]["tools"]]
        self.assertEqual(names, ["chunker_setup", "chunker_list_formats", "chunker_detect_world", "chunker_convert_world"])
        self.assertEqual(replies[3]["result"]["structuredContent"].get("edition"), "java", replies[3])
        convert = replies[4]["result"]
        self.assertFalse(convert["isError"], convert)
        self.assertEqual(convert["structuredContent"]["format"], "BEDROCK_R26_70")
        self.assertTrue(out.exists())
        self.assertTrue(any(n["method"] == "notifications/progress" for n in notes))
        self.assertEqual(replies[6]["error"]["code"], -32601)

    def test_progress_never_goes_backwards_across_phases(self):
        import chunker_mcp
        sent = []
        saved = chunker_mcp.send
        chunker_mcp.send = sent.append
        try:
            report = chunker_mcp.make_progress("t")
            for fraction in (0.0, 0.5, 1.0):
                report(fraction, "Downloading Chunker")
            report(0.0, "Converting from Java 1.20.5 to Bedrock 1.21.130")
            for fraction in (0.0, 0.25, 0.25, 1.0):
                report(fraction, "Converting")
        finally:
            chunker_mcp.send = saved
        values = [m["params"]["progress"] for m in sent]
        self.assertEqual(values, sorted(set(values)), values)
        self.assertTrue(all(m["params"]["progress"] <= m["params"]["total"] for m in sent))
        self.assertEqual(sent[-1]["params"]["progress"], sent[-1]["params"]["total"])

    def test_unicode_over_stdio(self):
        world = make_world(self.tmp / "Café Wörld ✨", bedrock=False)
        payload = (json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "chunker_detect_world", "arguments": {"world_path": str(world)}}}, ensure_ascii=False) + "\n")
        env = dict(self.env, PYTHONIOENCODING="cp1252")
        proc = subprocess.run([sys.executable, str(MCP)], input=payload.encode("utf-8"), capture_output=True,
                              env=env, timeout=60)
        reply = json.loads(proc.stdout.decode("utf-8"))
        self.assertFalse(reply["result"]["isError"], reply)
        self.assertEqual(reply["result"]["structuredContent"]["world"], str(world.resolve()))

    def test_bad_arguments_are_tool_errors(self):
        replies, _ = self.session([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "chunker_detect_world", "arguments": {}}},
        ])
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertEqual(replies[1]["result"]["structuredContent"]["message"], "Missing required argument: world_path")


    def test_cancel_stops_conversion_and_sends_no_result(self):
        world = make_world(self.tmp / "w", bedrock=False)
        out = self.tmp / "cancelled.mcworld"
        env = dict(self.env, FAKE_CHUNKER_SLOW="3")
        proc = subprocess.Popen([sys.executable, str(MCP)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, text=True, env=env)
        try:
            def send(message):
                proc.stdin.write(json.dumps(message) + "\n")
                proc.stdin.flush()

            send({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
                "name": "chunker_convert_world", "_meta": {"progressToken": 7},
                "arguments": {"input_path": str(world), "output_path": str(out), "output_format": "bedrock",
                              "no_compact": True}}})
            first = json.loads(proc.stdout.readline())  # progress shows the conversion is running
            self.assertEqual(first.get("method"), "notifications/progress", first)
            send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
            send({"jsonrpc": "2.0", "id": 2, "method": "ping"})
            proc.stdin.close()
            rest = [json.loads(line) for line in proc.stdout]
        finally:
            if not proc.stdin.closed:
                proc.stdin.close()  # lets the server exit even if an assertion failed above
            try:
                proc.wait(timeout=30)
            finally:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait()
                proc.stdout.close()
        self.assertEqual([m.get("id") for m in rest if "id" in m], [2])
        self.assertFalse(out.exists())

class ManifestTests(unittest.TestCase):
    def test_json_manifests_parse(self):
        for rel in (".claude-plugin/marketplace.json", "ai/.claude-plugin/plugin.json", "ai/.mcp.json",
                    "gemini-extension.json"):
            path = REPO / rel
            self.assertTrue(path.exists(), rel)
            json.loads(path.read_text())

    def test_children_never_inherit_stdin(self):
        # On Windows, a child inheriting the MCP server's stdin pipe while the request loop reads it can hang.
        import ast
        tree = ast.parse(TOOL.read_text(encoding="utf-8"))
        calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call)
                 and isinstance(node.func, ast.Attribute) and node.func.attr in ("run", "Popen", "check_output", "call")
                 and getattr(node.func.value, "id", None) == "subprocess"]
        self.assertGreaterEqual(len(calls), 4)
        for call in calls:
            self.assertIn("stdin", [kw.arg for kw in call.keywords], "subprocess call on line %d" % call.lineno)

    def test_skill_frontmatter(self):
        text = (AI_DIR / "skills" / "chunker" / "SKILL.md").read_text()
        self.assertTrue(text.startswith("---\n"))
        front = text.split("---", 2)[1]
        fields = dict(line.split(":", 1) for line in front.strip().splitlines() if ":" in line and not line.startswith(" "))
        self.assertEqual(fields["name"].strip(), "chunker")
        self.assertLessEqual(len(fields["description"].strip()), 1024)


if __name__ == "__main__":
    unittest.main()
