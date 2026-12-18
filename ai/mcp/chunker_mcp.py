#!/usr/bin/env python3
"""
Chunker MCP server - exposes Minecraft world conversion as Model Context Protocol tools.

Works with any MCP client that can launch a local stdio server: Claude Desktop, Claude Code,
OpenAI Codex CLI, Gemini CLI, Cursor, VS Code / GitHub Copilot, Windsurf, Goose, Zed, and more.

Tools:
  chunker_setup          check Java and download the Chunker CLI if needed
  chunker_list_formats   list every output format Chunker can write
  chunker_detect_world   detect a world's edition and version
  chunker_convert_world  convert a world (folder, .zip or .mcworld) to another edition/version

Pure Python standard library (3.8+). Logs go to stderr; stdout carries only JSON-RPC.

Run it directly to test:  python3 chunker_mcp.py
"""

from __future__ import annotations

import json
import os
import sys
import threading
import traceback
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / "skills" / "chunker" / "scripts"))

import chunker_tool as ct  # noqa: E402

SERVER_NAME = "chunker"
SERVER_VERSION = ct.__version__
SUPPORTED_PROTOCOLS = ["2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"]

_write_lock = threading.Lock()
_workers = []
_cancel_events = {}  # request id -> threading.Event, set by notifications/cancelled

SETTINGS_SCHEMA = {
    "type": "object",
    "description": "Advanced Chunker settings. Each value is JSON text or an absolute path to a .json file "
                   "(the same files the Chunker web app exports from Advanced Settings).",
    "properties": {key: {"type": "string"} for key in ct.CLI_FLAGS},
    "additionalProperties": False,
}

TOOLS = [
    {
        "name": "chunker_setup",
        "title": "Set up Chunker",
        "description": "Check that Java 17+ is installed and that the Chunker CLI is available, downloading the "
                       "official chunker-cli jar from GitHub releases if needed. Call this first if another tool "
                       "reports that Java or Chunker is missing. Pass update=true to fetch the latest Chunker "
                       "release when a world is from a newer Minecraft version than the cached Chunker supports.",
        "inputSchema": {"type": "object", "properties": {
            "update": {"type": "boolean", "description": "Download the latest Chunker release if the cached one is "
                                                         "older. Default false."},
        }, "additionalProperties": False},
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True, "openWorldHint": True},
    },
    {
        "name": "chunker_list_formats",
        "title": "List Minecraft world formats",
        "description": "List every Minecraft world format Chunker can write, grouped by edition, with the latest "
                       "Java and Bedrock formats.",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "chunker_detect_world",
        "title": "Detect a Minecraft world's version",
        "description": "Detect whether a Minecraft world is Java or Bedrock Edition and which game version it is. "
                       "Accepts a world folder (the one containing level.dat), a .zip, or a .mcworld file.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "world_path": {"type": "string", "description": "Absolute path to the world folder, .zip or .mcworld."},
            },
            "required": ["world_path"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "chunker_convert_world",
        "title": "Convert a Minecraft world",
        "description": (
            "Convert a Minecraft world between Java Edition and Bedrock Edition, or upgrade/downgrade it to another "
            "game version, using Chunker. The input is never modified. The output must be a NEW path: a folder, or a "
            "file ending in .mcworld (Bedrock) or .zip. Entities other than paintings/item frames and structure "
            "data (villages, strongholds) are not converted. Large worlds can take minutes; consider passing more memory."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "input_path": {"type": "string", "description": "Absolute path to the world folder, .zip or .mcworld."},
                "output_path": {"type": "string", "description": "Absolute path for the result. Must not exist yet. "
                                "Use a folder, or a .mcworld file for Bedrock, or a .zip file."},
                "output_format": {"type": "string", "description": "Target format: 'java' or 'bedrock' (latest), "
                                  "'java 1.20.4', 'bedrock 1.21.130', an exact id like 'JAVA_1_20_5' / "
                                  "'BEDROCK_R21_130', or 'INPUT' to keep the same format."},
                "memory": {"type": "string", "description": "Max Java heap such as '4G' or '8G' for big worlds."},
                "keep_area": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4,
                              "description": "Only convert this rectangle, in block coordinates [x1, z1, x2, z2]."},
                "keep_area_dimension": {"type": "string", "enum": ["overworld", "nether", "end"], "default": "overworld"},
                "skip_maps": {"type": "boolean", "description": "Don't convert map items' contents."},
                "skip_loot_tables": {"type": "boolean"},
                "skip_items": {"type": "boolean", "description": "Don't convert items in containers/inventories."},
                "skip_block_connections": {"type": "boolean", "description": "Skip fence/wall/pane connection fix-ups."},
                "discard_empty_chunks": {"type": "boolean"},
                "no_compact": {"type": "boolean", "description": "Skip the final LevelDB compaction of Bedrock output "
                               "(faster, larger files)."},
                "keep_original_nbt": {"type": "boolean", "description": "Only when the output edition equals the input."},
                "settings": SETTINGS_SCHEMA,
            },
            "required": ["input_path", "output_path", "output_format"],
            "additionalProperties": False,
        },
        "annotations": {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
    },
]


def send(message: dict) -> None:
    data = json.dumps(message, ensure_ascii=False)
    with _write_lock:
        sys.stdout.write(data + "\n")
        sys.stdout.flush()


def result_content(payload: dict, is_error: bool = False) -> dict:
    return {
        "content": [{"type": "text", "text": json.dumps(payload, indent=2, ensure_ascii=False)}],
        "structuredContent": payload,
        "isError": is_error,
    }


def make_progress(token):
    if token is None:
        return None
    state = {"last": -1, "message": None, "base": 0}

    def report(fraction: float, message: str) -> None:
        # MCP requires progress to increase for a token, but one call can have several phases (downloading Chunker,
        # then converting), each running 0..1. Each new phase continues from where the last one stopped, on a total
        # that grows with it, so the value never goes backwards.
        if message != state["message"] and state["message"] is not None:
            state["base"] = state["last"] + 1
        state["message"] = message
        pct = state["base"] + int(max(0.0, min(1.0, fraction)) * 100)
        if pct <= state["last"]:
            return
        state["last"] = pct
        send({"jsonrpc": "2.0", "method": "notifications/progress",
              "params": {"progressToken": token, "progress": pct, "total": state["base"] + 100, "message": message}})

    return report


def call_tool(name: str, args: dict, progress, cancel=None) -> dict:
    memory = args.get("memory")
    cli, info = ct.resolve_cli(memory=memory, progress=progress,
                               update=name == "chunker_setup" and bool(args.get("update")))

    if name == "chunker_setup":
        return dict(ok=True, **info, cache_dir=str(ct.cache_dir()))
    if name == "chunker_list_formats":
        return dict(ok=True, **ct.list_formats(cli))
    if name == "chunker_detect_world":
        return ct.detect_world(cli, args["world_path"])
    if name == "chunker_convert_world":
        flags = {}
        mapping = {
            "skip_maps": ("mapConversion", False),
            "skip_loot_tables": ("lootTableConversion", False),
            "skip_items": ("itemConversion", False),
            "skip_block_connections": ("blockConnections", False),
            "discard_empty_chunks": ("discardEmptyChunks", True),
        }
        for arg, (key, value) in mapping.items():
            if args.get(arg):
                flags[key] = value
        if args.get("no_compact"):
            flags["enableCompact"] = False
        return ct.convert_world(
            cli,
            args["input_path"],
            args["output_path"],
            args["output_format"],
            settings=args.get("settings") or {},
            converter_flags=flags or None,
            keep_area=args.get("keep_area"),
            keep_area_dimension=args.get("keep_area_dimension") or "overworld",
            keep_original_nbt=bool(args.get("keep_original_nbt")),
            progress=progress,
            cancel=cancel,
        )
    raise ct.ChunkerError("unknown_tool", "Unknown tool: %s" % name)


def handle_tool_call(request_id, params: dict, cancel: threading.Event) -> None:
    name = params.get("name")
    args = params.get("arguments") or {}
    progress = make_progress((params.get("_meta") or {}).get("progressToken"))
    try:
        payload = call_tool(name, args, progress, cancel)
        response = result_content(payload)
    except ct.ChunkerError as error:
        response = result_content(error.to_dict(), is_error=True)
    except KeyError as error:
        response = result_content({"ok": False, "error": "invalid_argument",
                                   "message": "Missing required argument: %s" % error.args[0]}, is_error=True)
    except (TypeError, ValueError) as error:
        response = result_content({"ok": False, "error": "invalid_argument", "message": str(error)}, is_error=True)
    except Exception as error:  # keep the server alive whatever happens
        traceback.print_exc(file=sys.stderr)
        response = result_content({"ok": False, "error": "internal_error", "message": str(error)}, is_error=True)
    finally:
        _cancel_events.pop(request_id, None)
    if cancel.is_set():
        return  # the client cancelled this request, so it expects no response
    send({"jsonrpc": "2.0", "id": request_id, "result": response})


def handle(message: dict) -> None:
    method = message.get("method")
    request_id = message.get("id")
    params = message.get("params") or {}

    if request_id is None:
        if method == "notifications/cancelled":
            event = _cancel_events.get(params.get("requestId"))
            if event is not None:
                event.set()  # stops the Chunker process and removes partial output
        return  # notifications need no reply

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else SUPPORTED_PROTOCOLS[0]
        send({"jsonrpc": "2.0", "id": request_id, "result": {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "title": "Chunker (Minecraft world converter)", "version": SERVER_VERSION},
            "instructions": (
                "Chunker converts Minecraft worlds between Java and Bedrock editions and between versions. "
                "Typical flow: chunker_detect_world on the input, then chunker_convert_world with a NEW output path. "
                "Use absolute paths. Never overwrite the user's original world. Bedrock worlds can be delivered as "
                ".mcworld files that open in Minecraft with a double-click."
            ),
        }})
    elif method == "ping":
        send({"jsonrpc": "2.0", "id": request_id, "result": {}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": request_id, "result": {"tools": TOOLS}})
    elif method == "tools/call":
        # Conversions can take minutes, so run them off the read loop to keep answering pings.
        cancel = threading.Event()
        _cancel_events[request_id] = cancel
        worker = threading.Thread(target=handle_tool_call, args=(request_id, params, cancel), daemon=True)
        _workers.append(worker)
        worker.start()
    elif method in ("resources/list", "prompts/list"):
        key = "resources" if method.startswith("resources") else "prompts"
        send({"jsonrpc": "2.0", "id": request_id, "result": {key: []}})
    else:
        send({"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": "Method not found: %s" % method}})


def main() -> int:
    ct.use_utf8_stdio()
    ct.log("Chunker MCP server %s ready (stdio)." % SERVER_VERSION)
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except ValueError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        batch = message if isinstance(message, list) else [message]
        for item in batch:
            if isinstance(item, dict):
                handle(item)
    for worker in _workers:  # let running tool calls finish before exiting
        worker.join()
    return 0


if __name__ == "__main__":
    sys.exit(main())
