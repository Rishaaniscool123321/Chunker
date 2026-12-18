---
name: chunker
description: Convert Minecraft worlds between Java Edition and Bedrock Edition, or upgrade/downgrade a world to another game version, using Hive Games' Chunker. Use when someone wants to convert, port, upgrade or downgrade a Minecraft world, move a world from Java to Bedrock (Windows, mobile, console, Realms) or back, open or create a .mcworld file, or find out which edition and version a world is.
license: MIT
compatibility: Needs Python 3.8+ and Java 17+ where the skill runs; downloads the Chunker CLI from GitHub releases on first use unless a chunker-cli jar is provided.
metadata:
  source: https://github.com/HiveGamesOSS/Chunker
  version: "0.1.0"
---

# Chunker: Minecraft world converter

Chunker converts Minecraft worlds between **Java Edition** and **Bedrock Edition** and between game versions
(Bedrock 1.12 to 1.26.x, Java 1.8.8 to 26.x). This skill drives it through `scripts/chunker_tool.py`, a
standard-library Python script that prints one JSON object per command.

In the commands below, `TOOL` means `python3 <this skill's folder>/scripts/chunker_tool.py`
(use `python` on Windows if `python3` is missing).

## Workflow

1. **Get the world.** Accept a world folder (the one containing `level.dat`), a `.zip`, or a `.mcworld` file.
   If the user hasn't said where it is, check the usual save locations listed below or ask them to upload it.
2. **Set up once.** Run `TOOL setup`. It checks Java 17+ and finds or downloads `chunker-cli-<version>.jar`.
   If it fails, follow its `hint` field (see "Running in a chat sandbox" below).
3. **Detect** what you have: `TOOL detect "<world>"`. It reports `edition` (java/bedrock), `version`, and the exact `format`.
4. **Pick the target.** If the user didn't say, ask which edition (and version, if it matters: "the version you play
   on" is the best answer). `--format` accepts:
   - `java` or `bedrock` (newest version Chunker supports)
   - `java 1.20.4`, `bedrock 1.21.130`, `java 1.20` (newest 1.20.x)
   - exact ids such as `JAVA_1_20_5` or `BEDROCK_R21_130` (`TOOL formats` lists them all)
   - `INPUT` to rewrite the world in its own format (for example to repair it)
5. **Convert into a NEW path**, never over the original:
   ```bash
   TOOL convert "<world>" "<new output>" --format bedrock
   ```
   - Output ending in `.mcworld` produces a file Bedrock imports with a double-click (Bedrock targets only).
   - Output ending in `.zip` produces an archive with the world folder inside (good for Java worlds or sharing).
   - Any other path produces a plain world folder.
6. **Report back**: what was converted (`from` → `to` in the result), where the output is, how to open it
   (see below), and the limitations. `missing_mappings` lists identifiers Chunker had no mapping for (skipped or
   replaced): entities there are expected; mention blocks or items there, since custom content needs block mappings.
   Deliver the output file to the user if you're in a chat app.

Large worlds can take several minutes. Pass `--memory 8G` (before the command: `TOOL --memory 8G convert ...`)
if a conversion fails with `out_of_memory`.

## Useful options for `convert`

| Need | Option |
|---|---|
| Only part of a big world | `--keep-area X1 Z1 X2 Z2` (block coordinates; `--keep-area-dimension nether`/`end`) |
| Skip map item contents / loot tables / container items | `--skip-maps`, `--skip-loot-tables`, `--skip-items` |
| Skip fence/wall/pane connection fix-ups (faster) | `--skip-block-connections` |
| Drop empty chunks | `--discard-empty-chunks` |
| Keep original NBT (same edition in and out only) | `--keep-original-nbt` |
| Custom block, biome or dimension mappings, world settings, pruning | `--block-mappings`, `--biome-mappings`, `--dimension-mappings`, `--dimension-registry`, `--world-settings`, `--pruning`, `--converter-settings` (JSON text or a `.json` file) |
| Stop after N seconds | `--timeout N` |

See [references/settings.md](references/settings.md) for the JSON formats. Chunker also automatically uses any
`*.chunker.json` settings files placed inside the input world folder (exported from https://chunker.app
under Advanced Settings).

## What does not convert

Tell the user this up front, because it's the most common surprise:
- **Entities** (mobs, villagers, armor stands, ...) except paintings and item frames.
- **Structure data** (village/stronghold/monument bounding boxes), so structure-specific spawns may not happen in old areas.
- Add-ons, resource/behavior packs, mods and plugin data are not translated. Custom blocks need block mappings.

Player inventories, containers, signs, maps, and most block entities do convert.

## Opening the result

- **Bedrock (Windows, mobile, consoles):** double-click or "open with Minecraft" on the `.mcworld`, or copy the
  world folder into `minecraftWorlds`. For consoles, import on a device first and upload to a Realm.
- **Java:** copy the world folder into `.minecraft/saves`, then pick it in Singleplayer. For a server, replace
  the server's `world` folder (with the server stopped and the old world backed up).
- Always tell the user to keep their original world as a backup.

## Usual save locations (local agents)

| Edition | Location |
|---|---|
| Java, Windows | `%APPDATA%\.minecraft\saves\<world>` |
| Java, macOS | `~/Library/Application Support/minecraft/saves/<world>` |
| Java, Linux | `~/.minecraft/saves/<world>` |
| Bedrock, Windows (newer releases) | `%APPDATA%\Minecraft Bedrock\Users\<id>\games\com.mojang\minecraftWorlds\<id>` |
| Bedrock, Windows (older releases) | `%LOCALAPPDATA%\Packages\Microsoft.MinecraftUWP_8wekyb3d8bbwe\LocalState\games\com.mojang\minecraftWorlds\<id>` |
| Bedrock, Android/iOS | export a `.mcworld` from the game's world settings ("Export World") |

Bedrock world folders have random names; `levelname.txt` inside each one holds the display name.
Close Minecraft before converting a world it has open.

## Running in a chat sandbox (ChatGPT, Claude.ai, other hosted code tools)

- The sandbox needs **Java 17+**. Check with `java -version`. If Java is missing and can't be installed, say so and
  suggest a local agent (Claude Code, Codex CLI, Gemini CLI), the desktop Chunker app, or https://chunker.app.
- The tool downloads from `api.github.com` (with checksum) or, if only `github.com` is reachable, straight from the
  release download URL. If the sandbox can't reach GitHub at all, ask the user to upload `chunker-cli-<version>.jar` from
  https://github.com/HiveGamesOSS/Chunker/releases. The tool finds jars in the working directory, next to the
  script, and in common upload folders such as `/mnt/data` and `/mnt/user-data/uploads`. You can also set `CHUNKER_CLI=/path/to/jar`.
- Upload limits make huge worlds impractical in chat; suggest `--keep-area` or a local run for those.
- Give the user the output file (`.mcworld` for Bedrock, `.zip` for Java) when done.

## Errors

Every failure prints `{"ok": false, "error": <code>, "message": ..., "hint": ...}` and exits non-zero.

| `error` | What to do |
|---|---|
| `java_missing`, `java_too_old` | Install Java 17+ (Temurin 21 recommended) or set `JAVA_HOME`. |
| `download_failed`, `cli_not_found` | Provide the jar manually (see above) or set `CHUNKER_CLI`. |
| `not_a_world`, `unsupported_world`, `bad_archive` | Check the path points at a real world (has `level.dat`); Bedrock needs its `db` folder. If the world is from a newer Minecraft than Chunker supports, run `TOOL setup --update` and retry. |
| `multiple_worlds` | The folder holds several worlds (`details.worlds`). Ask the user which one, then pass that world's folder. |
| `unsafe_archive`, `disk_full` | The archive is too big, suspiciously compressed, or doesn't fit on disk. Ask the user to unzip it themselves and pass the folder. |
| `ambiguous_format`, `format_not_supported` | Ask which edition/version; `details.closest` lists nearby formats, `TOOL formats` lists all. |
| `keep_original_nbt_mismatch` | `--keep-original-nbt` only works when input and output are the same edition; drop it. |
| `invalid_argument`, `invalid_settings`, `settings_not_found` | Fix the option or JSON named in `message` (settings must be JSON objects; see references/settings.md). |
| `timeout`, `cancelled` | The conversion was stopped and its partial output removed; rerun if wanted. |
| `output_exists`, `output_inside_input` | Pick a fresh output path. Never delete the user's files to make room without asking. |
| `out_of_memory` | Retry with `--memory 8G` (or more), or convert part of the world with `--keep-area`. |
| `conversion_failed` | Read `details.log_tail`; check the world opens in the game; report the problem upstream if it's a Chunker bug. |

## Other ways to run it

- **MCP server** (`../../mcp/chunker_mcp.py` in the Chunker repo) exposes the same actions as tools for Claude
  Desktop, Claude Code, Codex, Gemini CLI, Cursor, VS Code and other MCP clients.
- **Raw CLI:** `java -jar chunker-cli-<version>.jar -i <in> -o <out> -f <FORMAT>`.
