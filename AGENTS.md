# Working on the installer

## Rules

1. `get-platformio.py` is one file and the source itself. It uses only the standard
   library, is readable for Python 3.6 and has no type annotations.
2. The contract changes only with a decision of the maintainer: commands, options, JSON
   fields, exit codes, error codes, files and addresses. See `README.md` and `HINTS` in
   the file. The names of this repository, of the branch `master` and of the file are
   parts of a public address and never change.
3. A working PlatformIO Core survives every failure. Each change in this part has a
   scenario test.
4. A repair starts with a test that shows the fault.
5. Commit, tag and release only when the maintainer says so.
6. The file has at most 1,300 lines. Above this, ask the maintainer what can go.

Output is plain English and only ASCII. Format the code with `black`.

## Tests

```text
python3 -m unittest tests/test_fast.py         under a minute, no network
python3 -m unittest tests/test_scenarios.py    real installations, about 10 minutes
```

The scenarios use a local package index. Three of them need the real packages. Download
them with the same Python that runs the tests, one folder for each Python:

```text
python3 -m pip download --only-binary=:all: -d FOLDER platformio pip
INSTALLER_TEST_PACKAGES=FOLDER python3 -m unittest tests/test_scenarios.py
```

The tests use temporary folders and never touch `~/.platformio`.

- `ci.yml` runs on every push, with one macOS job because these computers are few. The
  other macOS jobs run every Monday and on `release/*`, `hotfix/*` and `master`.
- `scheduled.yml` installs PlatformIO Core as a user does, from the real addresses.

## Release

1. `feature/*` goes into `develop` with a pull request and green tests.
2. `release/v2.x.y` goes into `master` with a pull request. The version in the file and
   `CHANGELOG.md` are ready there. `hotfix/*` starts from `master`.
3. The maintainer sets the tag `v2.x.y` on `master` and merges back into `develop`.
4. `release.yml` compares the tag with the version in the file, looks for green tests of
   this commit on `master`, and publishes the file and its SHA-256. When the tests are not
   done yet, it fails: run it again after them. A published release never changes, and
   there are no pre-releases.
