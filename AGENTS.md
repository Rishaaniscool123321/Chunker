# AGENTS.md

Guidance for AI coding agents (Codex, Claude Code, Cursor, Copilot, Gemini CLI, ...) working in this repository.

## What this project is

Chunker converts Minecraft worlds between Java Edition and Bedrock Edition and between game versions.

- `cli/` - the Java converter and command-line interface (Java 17, Gradle, picocli). Entry point:
  `cli/src/main/java/com/hivemc/chunker/cli/CLI.java`. The Electron app talks to it through the JSON-lines
  "messenger" protocol in `cli/.../cli/messenger/Messenger.java` (`java -jar chunker-cli.jar messenger`).
- `cli/src/main/java/com/hivemc/chunker/conversion/encoding/{java,bedrock}/` - readers and writers per edition and version.
- `cli/src/main/java/com/hivemc/chunker/mapping/` - block/biome/item identifier mappings.
- `app/` - Electron desktop app (`app/electron`) and React UI (`app/ui`).
- `ai/` - integrations that let AI assistants run conversions (Agent Skill, MCP server, plugin manifests). See `ai/README.md`.

## Build and test

```bash
./gradlew build                 # everything (CLI jar, native image, app)
./gradlew :cli:build -x test    # just the CLI jar, skip tests -> build/libs/chunker-cli-<version>.jar
./gradlew :cli:test             # unit tests; tests tagged "LongRunning" are excluded by default
python3 -m unittest discover -s ai/tests -v   # AI integration tests (Python only, no Java needed)
CHUNKER_E2E_CLI=build/libs/chunker-cli-<version>.jar python3 -m unittest discover -s ai/tests -p "test_real_cli.py" -v
```

Block identifiers are validated against the Java and Bedrock palettes during tests, so mapping mistakes fail the build.
Integration test worlds live in `cli/src/test/resources/integration/worlds/` (zipped, named by format id).

## Conventions

- Keep pull requests focused on one fix or feature (see `CONTRIBUTING.md`). Entities (other than paintings and item
  frames) and structure data are out of scope upstream.
- Java: match the surrounding style; public methods have Javadoc. Format ids look like `JAVA_1_20_5` and
  `BEDROCK_R21_130` (Bedrock versions drop the leading `1.` and use an `R` prefix).
- The `ai/` code must stay dependency-free (Python standard library only) so it runs inside any agent sandbox.

## Converting worlds (not developing)

If the user wants a world converted rather than code changed, use the skill in `ai/skills/chunker/SKILL.md`:

```bash
python3 ai/skills/chunker/scripts/chunker_tool.py detect "<world folder | .zip | .mcworld>"
python3 ai/skills/chunker/scripts/chunker_tool.py convert "<input>" "<new output path>" --format bedrock
```

Never write the output over the user's original world.
