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
[GitHub releases](https://github.com/HiveGamesOSS/Chunker/releases) (verifying GitHub's SHA-256 digest) and caches it.
You can instead point `CHUNKER_CLI` at a jar or at a native `chunker-cli` executable from the releases.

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
| `chunker_convert_world` | Convert to a new folder, `.mcworld` or `.zip`. Supports friendly formats (`java`, `bedrock 1.21.130`), area limits, converter toggles and all Chunker settings files. Sends progress notifications. |

## Safety

- The input world is never modified. Archives are extracted to a temporary folder (with zip-slip protection).
- The output must be a new path; existing files are never overwritten.
- If a conversion fails, its partial output is removed.
- Failures come back as JSON with an `error` code and a `hint`, so the assistant can explain them.

## Environment variables

| Variable | Purpose |
|---|---|
| `CHUNKER_CLI` | Path to a `chunker-cli` jar or native executable (skips downloading). |
| `CHUNKER_VERSION` | Release tag to download instead of the latest. |
| `CHUNKER_HOME` | Where the downloaded jar is cached. |
| `CHUNKER_MEMORY` | Java max heap, e.g. `8G`, for big worlds. |
| `CHUNKER_NO_DOWNLOAD=1` | Never download. |
| `JAVA_HOME` | Java installation to use. |

## Development

```bash
python3 -m unittest discover -s ai/tests -v      # uses a fake CLI; runs in seconds
python3 ai/scripts/package_skill.py               # builds dist/chunker-skill.zip for uploads
```
