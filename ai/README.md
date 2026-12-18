# Chunker for AI assistants

This folder lets AI assistants and coding agents convert Minecraft worlds with Chunker. You can ask things like
"convert my Java world to Bedrock so I can play it on my phone", "downgrade this world to 1.20.4", or
"what version is this .mcworld?" and the assistant does the work.

It ships in three forms that share one implementation:

| Piece | Path | Used by |
|---|---|---|
| **Agent Skill** (`SKILL.md` + script) | [`skills/chunker/`](skills/chunker) | Claude (claude.ai, desktop, Claude Code), ChatGPT, OpenAI Codex, Gemini CLI, GitHub Copilot, Cursor, OpenCode, and other [Agent Skills](https://agentskills.io) tools |
| **MCP server** | [`mcp/chunker_mcp.py`](mcp/chunker_mcp.py) | Claude Desktop, Claude Code, Codex, Gemini CLI, Cursor, VS Code, Windsurf, Goose, Zed, and any MCP client that runs local stdio servers |
| **Plugin / extension manifests** | [`.claude-plugin/`](.claude-plugin), [`.mcp.json`](.mcp.json), repo-root [`../.claude-plugin/marketplace.json`](../.claude-plugin/marketplace.json) and [`../gemini-extension.json`](../gemini-extension.json) | Claude Code plugin marketplace, Gemini CLI extensions |

Everything is plain Python 3.8+ standard library: no `pip install`. Chunker itself needs **Java 17+**. On first use the
script downloads the official `chunker-cli-<version>.jar` from this repository's
[GitHub releases](https://github.com/HiveGamesOSS/Chunker/releases) and caches it. It checks the file against the
SHA-256 digest from GitHub's API; where the API is blocked or rate limited it downloads the release asset directly from
github.com instead (set `GITHUB_TOKEN` to raise the API limit). You can instead point `CHUNKER_CLI` at a jar or at a
native `chunker-cli` build from the releases (the executable, or the folder/`.app` it unzips to).

Replace `OWNER` below with the GitHub account that hosts this repository (`HiveGamesOSS` upstream, or your fork).

## Install

### Claude Code (plugin: skill + MCP tools)
```
/plugin marketplace add OWNER/Chunker
/plugin install chunker@chunker
```

### Claude apps (claude.ai, desktop, mobile)
Zip the `skills/chunker` folder (or download `chunker-skill.zip` if a release provides it) and upload it as a skill in
Claude's settings. Conversions run in Claude's code sandbox, so Java must be available there; if the sandbox can't
download from GitHub, upload the `chunker-cli` jar in the chat too.

For **Claude Desktop** with local files, add the MCP server to `claude_desktop_config.json`:
```json
{
  "mcpServers": {
    "chunker": { "command": "python3", "args": ["/absolute/path/to/Chunker/ai/mcp/chunker_mcp.py"] }
  }
}
```

### ChatGPT
Where your plan offers Skills: **Skills → Add/Create → Upload from your computer**, and choose the zipped
`skills/chunker` folder. The same Java requirement applies to ChatGPT's sandbox (upload the jar if it has no internet).
For local files, use the MCP server with a ChatGPT client that supports local MCP servers, or use Codex below.

### OpenAI Codex CLI
```bash
mkdir -p ~/.agents/skills && cp -r ai/skills/chunker ~/.agents/skills/      # skill
codex mcp add chunker -- python3 /absolute/path/to/Chunker/ai/mcp/chunker_mcp.py   # optional MCP tools
```

### Gemini CLI
```bash
gemini extensions install https://github.com/OWNER/Chunker   # MCP tools via gemini-extension.json
mkdir -p ~/.agents/skills && cp -r ai/skills/chunker ~/.agents/skills/   # skill
```

### Cursor, VS Code / GitHub Copilot, Windsurf, OpenCode and others
- Skill: copy `ai/skills/chunker` into your tool's skills folder (`.agents/skills/` works for most;
  Copilot also reads `.github/skills/`), or run `npx skills add OWNER/Chunker`.
- MCP: add a stdio server with command `python3` and argument `/absolute/path/to/Chunker/ai/mcp/chunker_mcp.py`
  (for example in `.cursor/mcp.json` or `.vscode/mcp.json`).

### Windows: `python3` may not exist
The plugin, the Gemini extension and the examples above start the server with `python3`. The python.org installer for
Windows only creates `python` and the `py` launcher, and `python3` can be a Microsoft Store placeholder. If the
chunker tools don't appear, run `py -3 --version` to check Python works, then register the server with `py -3` instead:
```bash
claude mcp add chunker -- py -3 C:\path\to\Chunker\ai\mcp\chunker_mcp.py
```
For JSON configs (Claude Desktop, Cursor, VS Code, Gemini's `gemini-extension.json`), use `"command": "py"` and put
`"-3"` before the script path in `args`. If you installed the Claude Code plugin, disable its MCP server in `/mcp` so
the two don't clash; the skill itself keeps working.

### Any terminal, no AI
```bash
python3 ai/skills/chunker/scripts/chunker_tool.py detect "My World.mcworld"
python3 ai/skills/chunker/scripts/chunker_tool.py convert "My World.mcworld" "My World (Java)" --format java
python3 ai/skills/chunker/scripts/chunker_tool.py convert ~/.minecraft/saves/Survival Survival.mcworld --format "bedrock 1.21.130"
```

## MCP tools

| Tool | What it does |
|---|---|
| `chunker_setup` | Check Java 17+; find or download the Chunker CLI. |
| `chunker_list_formats` | Every output format, grouped by edition, with the latest of each. |
| `chunker_detect_world` | Edition, version and exact format of a world folder, `.zip` or `.mcworld`. |
| `chunker_convert_world` | Convert to a new folder, `.mcworld` or `.zip`. Supports friendly formats (`java`, `bedrock 1.21.130`), area limits, converter toggles and all Chunker settings files. Sends progress notifications; cancelling the request stops Chunker and removes the partial output. The result lists `missing_mappings` (identifiers Chunker could not map). |

## Safety

- The input world is never modified. Archives are extracted to a temporary folder (with zip-slip protection).
- The output must be a new path; existing files are never overwritten.
- If a conversion fails, times out or is cancelled, its partial output is removed.
- Failures come back as JSON with an `error` code and a `hint`, so the assistant can explain them.

## Environment variables

| Variable | Purpose |
|---|---|
| `CHUNKER_CLI` | Path to a `chunker-cli` jar, or a native build's executable or folder (skips downloading). |
| `CHUNKER_VERSION` | Release tag to download instead of the latest. |
| `CHUNKER_HOME` | Where the downloaded jar is cached. |
| `CHUNKER_MEMORY` | Java max heap, e.g. `8G`, for big worlds (passed as `-Xmx`, or through `JAVA_TOOL_OPTIONS` for native builds, whose launcher doesn't accept JVM flags). |
| `GITHUB_TOKEN` | Optional; used for the GitHub API call that finds the latest release. |
| `CHUNKER_NO_DOWNLOAD=1` | Never download. |
| `JAVA_HOME` | Java installation to use. |

## Development

```bash
python3 -m unittest discover -s ai/tests -v      # uses a fake CLI; runs in seconds
./gradlew :cli:build -x test                      # then run the same code against the real CLI:
CHUNKER_E2E_CLI=build/libs/chunker-cli-<version>.jar python3 -m unittest discover -s ai/tests -p "test_real_cli.py" -v
python3 ai/scripts/package_skill.py               # builds dist/chunker-skill.zip for uploads
```
