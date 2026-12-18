"""End-to-end tests against a real Chunker CLI (a jar or a native build).

Skipped unless CHUNKER_E2E_CLI points at one, for example after `./gradlew :cli:build -x test`:
    CHUNKER_E2E_CLI=build/libs/chunker-cli-<version>.jar python3 -m unittest ai.tests.test_real_cli -v
    (or: python3 -m unittest discover -s ai/tests -p "test_real_cli.py" -v)

They read the zipped worlds in cli/src/test/resources/integration/worlds and write only to temporary folders.
"""
import hashlib
import json
import os
import shutil
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
TOOL = HERE.parent / "skills" / "chunker" / "scripts" / "chunker_tool.py"
WORLDS = HERE.parent.parent / "cli" / "src" / "test" / "resources" / "integration" / "worlds"
REAL_CLI = os.environ.get("CHUNKER_E2E_CLI")

sys.path.insert(0, str(TOOL.parent))
import chunker_tool as ct  # noqa: E402


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@unittest.skipUnless(REAL_CLI, "set CHUNKER_E2E_CLI to a chunker-cli jar or native build to run these")
class RealCliTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.saved_cli = os.environ.get("CHUNKER_CLI")
        os.environ["CHUNKER_CLI"] = str(Path(REAL_CLI).resolve())
        cls.cli, cls.info = ct.resolve_cli(allow_download=False)
        cls.formats = ct.list_formats(cls.cli)
        cls.world_digests = {p.name: digest(p) for p in WORLDS.glob("*.zip")}

    @classmethod
    def tearDownClass(cls):
        if cls.saved_cli is None:
            os.environ.pop("CHUNKER_CLI", None)
        else:
            os.environ["CHUNKER_CLI"] = cls.saved_cli
        # The test worlds must never change
        assert {p.name: digest(p) for p in WORLDS.glob("*.zip")} == cls.world_digests

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="chunker-e2e-"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_formats(self):
        self.assertIn("JAVA_1_20_5", self.formats["java"])
        self.assertIn("BEDROCK_R20_80", self.formats["bedrock"])
        self.assertEqual(self.formats["other"], ["INPUT"])
        self.assertEqual(ct.resolve_format("bedrock 1.21.130", self.formats), "BEDROCK_R21_130")

    def test_detect(self):
        for name in ("JAVA_1_20_5", "BEDROCK_R20_80", "JAVA_1_12_2", "BEDROCK_R12"):
            result = ct.detect_world(self.cli, str(WORLDS / (name + ".zip")))
            self.assertEqual(result["format"], name)
            self.assertEqual(result["edition"], name.split("_")[0].lower())

    def test_java_to_mcworld_with_options(self):
        out = self.tmp / "j2b.mcworld"
        seen = []
        result = ct.convert_world(self.cli, str(WORLDS / "JAVA_1_20_5.zip"), str(out), "bedrock 1.21.130",
                                  converter_flags={"mapConversion": False}, keep_area=[-32, -32, 31, 31],
                                  progress=lambda fraction, message: seen.append(fraction))
        self.assertEqual((result["from"], result["to"]), ("Java 1.20.5", "Bedrock 1.21.130"))
        self.assertEqual(seen[-1], 1.0)
        self.assertIn("entity", result["missing_mappings"])
        self.assertNotIn("Missing", result["log_tail"])
        with zipfile.ZipFile(out) as zf:
            names = zf.namelist()
        self.assertIn("level.dat", names)
        self.assertTrue(any(n.startswith("db/") for n in names))

    def test_bedrock_to_java_folder_and_zip(self):
        result = ct.convert_world(self.cli, str(WORLDS / "BEDROCK_R20_80.zip"), str(self.tmp / "java"), "java 1.20.4")
        self.assertEqual(result["to"], "Java 1.20.4")
        self.assertTrue((self.tmp / "java" / "level.dat").is_file())
        ct.convert_world(self.cli, str(WORLDS / "BEDROCK_R20_80.zip"), str(self.tmp / "Copy.zip"), "INPUT")
        with zipfile.ZipFile(self.tmp / "Copy.zip") as zf:
            self.assertIn("Copy/level.dat", zf.namelist())

    def test_skip_maps(self):
        ct.convert_world(self.cli, str(WORLDS / "JAVA_1_20_5.zip"), str(self.tmp / "maps"), "INPUT")
        ct.convert_world(self.cli, str(WORLDS / "JAVA_1_20_5.zip"), str(self.tmp / "nomaps"), "INPUT",
                         converter_flags={"mapConversion": False})
        self.assertTrue(list((self.tmp / "maps" / "data").glob("map_*.dat")))
        self.assertFalse(list((self.tmp / "nomaps" / "data").glob("map_*.dat")))

    def test_failures(self):
        fake = self.tmp / "fake"
        fake.mkdir()
        (fake / "level.dat").write_text("not nbt")
        cases = [
            (dict(source=str(fake), output_format="java"), "unsupported_world"),
            (dict(source=str(WORLDS / "JAVA_1_20_5.zip"), output_format="bedrock", keep_original_nbt=True),
             "keep_original_nbt_mismatch"),
            (dict(source=str(WORLDS / "JAVA_1_20_5.zip"), output_format="java",
                  settings={"biome_mappings": '{"minecraft:nope": "minecraft:plains"}'}), "invalid_settings"),
        ]
        for index, (kwargs, expected) in enumerate(cases):
            out = self.tmp / ("out%d" % index)
            source = kwargs.pop("source")
            fmt = kwargs.pop("output_format")
            with self.assertRaises(ct.ChunkerError) as ctx:
                ct.convert_world(self.cli, source, str(out), fmt, **kwargs)
            self.assertEqual(ctx.exception.code, expected, ctx.exception.to_dict())
            self.assertFalse(out.exists())

    def test_out_of_memory(self):
        cli, _ = ct.resolve_cli(allow_download=False, memory="24m")
        with self.assertRaises(ct.ChunkerError) as ctx:
            ct.convert_world(cli, str(WORLDS / "BEDROCK_R20_80.zip"), str(self.tmp / "oom"), "java")
        self.assertEqual(ctx.exception.code, "out_of_memory")
        self.assertFalse((self.tmp / "oom").exists())


if __name__ == "__main__":
    unittest.main()
