# Changelog

## 2.0.0 (unreleased)

Written from scratch. The file is now the source itself, without a build step.

- A working PlatformIO Core survives every failure: no network, a full disk, Ctrl+C, or a
  new version that does not start.
- `upgrade` builds a clean new environment. `--core-version` installs an exact version,
  also an older one.
- `status` shows the state and changes nothing.
- `--json` prints the same object for all commands.
- Each failure has a code, one next step and a help page. The details are in a log that
  stays on the computer.
- PlatformIO Core needs Python 3.9 or later. The installer finds a suitable one when an
  older Python starts it.
- The installer works on Debian and Ubuntu without the package `python3-venv`.
- When Windows blocks `pio.exe`, Core is still installed, and a warning shows how to
  start it.
- The installer no longer stops running PIO Home servers.

**Incompatible:** the commands and options of version 1.x are gone: `check`,
`--dump-state`, `--global`, `--version-spec`, `--no-auto-upgrade`, `--dev`,
`--ignore-python`, `--pypi-index-url` and `--no-shutdown-piohome`. Use `status --json`,
`--core-version` and the variables of pip, or stay with
[1.2.2](https://raw.githubusercontent.com/platformio/platformio-core-installer/v1.2.2/get-platformio.py).

## 1.2.2 and earlier

See the [tags](https://github.com/platformio/platformio-core-installer/tags).
