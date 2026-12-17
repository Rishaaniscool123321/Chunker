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
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
AI_DIR = HERE.parent
REPO = AI_DIR.parent
TOOL = AI_DIR / "skills" / "chunker" / "scripts" / "chunker_tool.py"
MCP = AI_DIR / "mcp" / "chunker_mcp.py"
FAKE = HERE / "fake_chunker_cli.py"
WORLDS = REPO / "cli" / "src" / "test" / "resources" / "integration" / "worlds"

sys.path.insert(0, str(TOOL.parent))
import chunker_tool as ct  # noqa: E402


def make_world(base: Path, bedrock: bool) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    (base / "level.dat").write_bytes(b"x")
    (base / ("db" if bedrock else "region")).mkdir()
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
        proc = subprocess.run([sys.executable, str(TOOL), *args], capture_output=True, text=True, env=env or self.env)
        return proc.returncode, json.loads(proc.stdout)

    # ---- formats -------------------------------------------------------------------
    def test_formats_grouped_and_sorted(self):
        formats = ct.list_formats(self.cli)
        self.assertEqual(formats["latest"]["java"], "JAVA_26_4")
        self.assertEqual(formats["latest"]["bedrock"], "BEDROCK_R26_70")
        self.assertIn("PREVIEW", formats["other"])
        self.assertNotIn("INPUT", formats["java"])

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
        }
        for spec, expected in cases.items():
            self.assertEqual(ct.resolve_format(spec, f), expected, spec)
        with self.assertRaises(ct.ChunkerError):
            ct.resolve_format("1.20", f)  # no edition
        with self.assertRaises(ct.ChunkerError):
            ct.resolve_format("java 1.5", f)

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
        self.assertEqual(result["to"], "Java JAVA_1_20_5")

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

    def test_failure_detected_even_with_exit_code_zero(self):
        # Input with level.dat passes our check, but the fake CLI can't read a world missing in -i
        # Simulate the CLI's "no reader" path by deleting level.dat after preparation.
        world = make_world(self.tmp / "w", bedrock=False)
        real_prepare = ct.prepare_world

        def prepare_then_break(source):
            prepared = real_prepare(source)
            (prepared.path / "level.dat").unlink()
            return prepared

        ct.prepare_world = prepare_then_break
        try:
            with self.assertRaises(ct.ChunkerError) as ctx:
                ct.convert_world(self.cli, str(world), str(self.tmp / "out"), "JAVA_1_20_5")
        finally:
            ct.prepare_world = real_prepare
        self.assertEqual(ctx.exception.code, "conversion_failed")
        self.assertIn("Failed to find suitable reader", ctx.exception.message)
        self.assertFalse((self.tmp / "out").exists(), "partial output should be removed")

    def test_out_of_memory(self):
        world = make_world(self.tmp / "w", bedrock=False)
        env = dict(self.env, FAKE_CHUNKER_FAIL="oom")
        code, result = self.run_tool("convert", str(world), str(self.tmp / "o"), "-f", "bedrock", env=env)
        self.assertEqual(result["error"], "out_of_memory")
        self.assertIn("--memory", result["hint"])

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

    def test_bad_arguments_are_tool_errors(self):
        replies, _ = self.session([
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "chunker_detect_world", "arguments": {}}},
        ])
        self.assertTrue(replies[1]["result"]["isError"])


class ManifestTests(unittest.TestCase):
    def test_json_manifests_parse(self):
        for rel in (".claude-plugin/marketplace.json", "ai/.claude-plugin/plugin.json", "ai/.mcp.json",
                    "gemini-extension.json"):
            path = REPO / rel
            self.assertTrue(path.exists(), rel)
            json.loads(path.read_text())

    def test_skill_frontmatter(self):
        text = (AI_DIR / "skills" / "chunker" / "SKILL.md").read_text()
        self.assertTrue(text.startswith("---\n"))
        front = text.split("---", 2)[1]
        fields = dict(line.split(":", 1) for line in front.strip().splitlines() if ":" in line and not line.startswith(" "))
        self.assertEqual(fields["name"].strip(), "chunker")
        self.assertLessEqual(len(fields["description"].strip()), 1024)


if __name__ == "__main__":
    unittest.main()
