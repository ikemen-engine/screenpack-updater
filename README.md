# screenpack-updater

Updates Ikemen GO screenpacks (`system.def`) and storyboards to newer engine versions. It renames, converts and removes parameters that changed, then sets `[Info]` `ikemenversion` to the version it updated to.

A screenpack goes through every update newer than its `ikemenversion`, oldest first. A file without `ikemenversion` counts as older than 1.0. Parameters the file already defines are never overwritten, so updating a file twice keeps its values.

The changes are listed in the Ikemen GO docs: [Updating to 1.0](https://github.com/ikemen-engine/Ikemen-GO/wiki/Updating-to-1.0) and [Updating to 1.1](https://github.com/ikemen-engine/Ikemen-GO/wiki/Updating-to-1.1).

## Usage

### Windows
Run `screenpack-updater.exe`. A file picker opens; select `system.def`, and any storyboards you want to update too. You can also drop the files on the executable.

For each screenpack a menu asks which version to update to. A screenpack without `ikemenversion` that was already made for 1.0 can be updated to 1.1 directly.

### macOS / Linux
```bash
./screenpack-updater path/to/system.def [path/to/intro.def ...]
```

### Options
- `--target 1.0|1.1`: version to update to. Without it, a console run shows the menu, other runs update to the latest version.
- `--from 1.0`: treat the files as this version, for a screenpack without `ikemenversion`.
- `--stdout`: print the result instead of changing the file.
- `--quiet`: only print the summary.

Each updated file is saved next to a backup: `system.def.bak`, or `system.def.bak2` and so on if a backup already exists.

## What 1.1 changes

- `.key` and `.keycode` parameters become `.action` parameters, written commented out. The new defaults then apply: A confirms, B goes back. Uncomment a line to keep the old buttons.
- Movelist layout parameters are written commented out as their `movelist.menu.*` names, so movelists use the pause menu look.
- Removed parameters, such as Key Config's, are deleted.

Files other than `system.def` and storyboards, such as `select.def` and `fight.def`, are not changed.
