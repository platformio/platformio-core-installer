# PlatformIO Core Installer

[![CI](https://github.com/platformio/platformio-core-installer/actions/workflows/ci.yml/badge.svg)](https://github.com/platformio/platformio-core-installer/actions/workflows/ci.yml)

One Python file that installs, upgrades and checks
[PlatformIO Core](https://docs.platformio.org/page/core/index.html).

Everything lives in one folder, `~/.platformio`. The installer changes nothing else: no
`PATH`, no other Python, no administrator rights. Remove the folder to remove PlatformIO.

## Usage

Download <https://go.piolabs.com/get-platformio.py>, then run it with Python:

```text
python3 get-platformio.py            make Core ready: install it, or repair it
python3 get-platformio.py upgrade    build a clean new environment with the newest Core
python3 get-platformio.py status     show the state; changes nothing
```

On Windows, the command is `python` instead of `python3`.

| Option | Meaning |
|---|---|
| `--python PATH` | the Python for Core |
| `--core-version VERSION` | an exact version, also a release candidate, or `dev` |
| `--json` | print one JSON object on stdout |
| `--verbose` | show the output of pip on stderr |

- Core needs Python 3.9 or later. When an older Python (3.6 or later) starts the
  installer, it searches a newer one in `PATH`.
- `upgrade` builds a new environment. Packages that you installed into the old one
  yourself are gone after it.
- After any failure, the Core that you had comes back.
- Behind a proxy, set `HTTPS_PROXY`. The variables and the configuration file of pip work
  too, for example `PIP_INDEX_URL` and `PIP_CERT`.
- `PLATFORMIO_CORE_DIR` chooses another folder.
- On Windows, a user name with special letters leads to the folder `C:\.platformio`.

## For other programs

All commands print the same object with `--json`, also after a failure:

```json
{
  "schema": 1,
  "status": "ready",
  "command": ["/home/anna/.platformio/penv/bin/python", "-m", "platformio"],
  "core_version": "7.0.0",
  "core_dir": "/home/anna/.platformio",
  "penv_dir": "/home/anna/.platformio/penv",
  "penv_bin_dir": "/home/anna/.platformio/penv/bin",
  "python_exe": "/home/anna/.platformio/penv/bin/python",
  "python_version": "3.13.18",
  "installer_version": "2.0.0",
  "warning": null,
  "error": null
}
```

- `status` describes Core: `ready`, `missing` or `broken`.
- `command` starts Core. Prefer it to `pio.exe`, which Windows can block.
- `error` describes this run: `code`, `message`, `hint` and `help`. After a failed
  upgrade, `status` is still `ready` when the old Core works.

| Exit code | Meaning |
|---|---|
| 0 | Core is ready |
| 1 | the command failed |
| 2 | wrong command line |
| 3 | only from `status`: Core is missing or broken |

## When something fails

The installer prints the cause, one next step and the address of a help page. The log is
in `~/.platformio/.cache/installer.log`. It stays on your computer.

## Version 1.x

The commands and options of version 1.x do not work any more. The last version is
[1.2.2](https://raw.githubusercontent.com/platformio/platformio-core-installer/v1.2.2/get-platformio.py).

## License

Apache 2.0, see [LICENSE](LICENSE).
