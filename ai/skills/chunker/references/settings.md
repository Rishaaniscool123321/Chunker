# Chunker settings files

Every setting can be passed to `chunker_tool.py convert` as JSON text or as a path to a `.json` file.
If you don't pass one, Chunker looks for the matching file inside the **input world folder**:

| Option | File Chunker auto-loads from the world folder | Raw CLI flag |
|---|---|---|
| `--converter-settings` | `converter_settings.chunker.json` | `-c` |
| `--pruning` | `pruning.chunker.json` | `-p` |
| `--dimension-mappings` | `dimension_mappings.chunker.json` | `-d` |
| `--biome-mappings` | `biome_mappings.chunker.json` | `-b` |
| `--block-mappings` | `block_mappings.chunker.json` | `-m` |
| `--dimension-registry` | `custom_dimensions.chunker.json` | `-r` |
| `--world-settings` | `world_settings.chunker.json` | `-s` |

The easiest way to produce block mappings and world settings is the Chunker web app (https://chunker.app):
load a world, open **Advanced Settings**, change what you need, and export the settings files.

## Converter settings

All keys are optional. Defaults are in brackets.

```json
{
  "mapConversion": true,          // [true]  convert map items' contents      (--skip-maps sets false)
  "lootTableConversion": true,    // [true]  convert loot tables              (--skip-loot-tables)
  "itemConversion": true,         // [true]  convert items in containers etc. (--skip-items)
  "blockConnections": true,       // [true]  fix fence/wall/pane connections  (--skip-block-connections)
  "enableCompact": true,          // [true]  compact the Bedrock LevelDB at the end (--no-compact)
  "discardEmptyChunks": false,    // [false] drop chunks with no blocks       (--discard-empty-chunks)
  "preventYBiomeBlending": false,  // [false]
  "customIdentifiers": true        // [true]  keep unknown/custom identifiers where possible
}
```
(Comments are for explanation only; real JSON can't contain them.)

## Pruning (convert only part of a world)

`--keep-area X1 Z1 X2 Z2` builds this for you from block coordinates. The full format works in **chunk**
coordinates (block coordinate ÷ 16, rounded down) and can list several regions per dimension:

```json
{
  "configs": {
    "minecraft:overworld": {
      "include": true,
      "regions": [
        {"minChunkX": -32, "minChunkZ": -32, "maxChunkX": 31, "maxChunkZ": 31}
      ]
    },
    "minecraft:the_nether": {"include": true, "regions": [{"minChunkX": -4, "minChunkZ": -4, "maxChunkX": 3, "maxChunkZ": 3}]}
  }
}
```

`"include": false` turns the regions into areas to **remove** instead. Dimensions without an entry are converted in full.

## Dimension mappings

Map input dimensions to output dimensions, e.g. to turn the Nether into the Overworld:

```json
{"minecraft:the_nether": "minecraft:overworld"}
```

## Biome mappings

Replace biomes during conversion (vanilla ids use the `minecraft:` prefix; anything else is treated as a custom biome):

```json
{"minecraft:plains": "minecraft:sunflower_plains", "minecraft:desert": "minecraft:badlands"}
```

## Keep original NBT

`--keep-original-nbt` copies NBT that Chunker doesn't understand from input to output. It only works when the
output edition matches the input (for example `--format INPUT` or a different version of the same edition).
For the best result, copy the input world to the output path first; this tool refuses existing outputs, so use
the raw CLI for that advanced case.
