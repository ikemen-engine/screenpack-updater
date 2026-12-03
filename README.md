# screenpack-updater

Updates Ikemen GO screenpacks (`system.def`) made for older engine versions to Ikemen GO 1.0. It renames, converts and removes parameters that changed, then sets `[Info]` `ikemenversion = 1.0`. A file that already has `ikemenversion` 1.0 or newer is left alone.

Parameters the file already defines are never overwritten, so updating a file twice keeps its values. The changes are listed in [Updating to 1.0](https://github.com/ikemen-engine/Ikemen-GO/wiki/Updating-to-1.0).

## Usage

### Windows
Run `screenpack-updater.exe`. A file picker opens; select the screenpack's `system.def`. You can also drop the file on the executable.

### macOS / Linux
```bash
./screenpack-updater path/to/system.def
```

### Options
- `--stdout`: print the result instead of changing the file.
- `--quiet`: only print the summary.

Each updated file is saved next to a backup: `system.def.bak`, or `system.def.bak2` and so on if a backup already exists.

Files other than `system.def`, such as `select.def` and `fight.def`, are not changed.
