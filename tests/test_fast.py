"""Fast tests: no network and no real installation of PlatformIO Core.

Run them with: python -m unittest tests/test_fast.py
"""

import ast
import contextlib
import importlib.util
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPT = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "get-platformio.py"
)
BIN = "Scripts" if os.name == "nt" else "bin"
EXE = ".exe" if os.name == "nt" else ""
JSON_FIELDS = [
    "schema",
    "status",
    "command",
    "core_version",
    "core_dir",
    "penv_dir",
    "penv_bin_dir",
    "python_exe",
    "python_version",
    "installer_version",
    "warning",
    "error",
]
OLD_USAGE = [
    ["check"],
    ["check", "core"],
    ["check", "python"],
    ["check", "core", "--dump-state", "state.json"],
    ["check", "core", "--dump-state=state.json"],
    ["check", "core", "--global"],
    ["check", "core", "--version-spec", ">=6"],
    ["check", "core", "--auto-upgrade"],
    ["check", "core", "--no-auto-upgrade"],
    ["--dev"],
    ["--ignore-python", "/usr/bin/python3"],
    ["--pypi-index-url=https://example.com/simple"],
    ["--shutdown-piohome"],
    ["--no-shutdown-piohome"],
    ["--no-shutdown-piohome", "check", "core", "--json"],
    ["pack"],
]


def load_installer():
    spec = importlib.util.spec_from_file_location("get_platformio", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    with mock.patch.object(sys, "dont_write_bytecode", True):
        spec.loader.exec_module(module)
    return module


installer = load_installer()


def snapshot(folder):
    """Every path below the folder with its size and the time of its last change"""
    result = {}
    for root, dirs, files in os.walk(folder):
        for name in dirs + files:
            path = os.path.join(root, name)
            info = os.lstat(path)
            result[path] = (info.st_size, info.st_mtime_ns)
    return result


class InstallerTestCase(unittest.TestCase):
    def setUp(self):
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="installer-test-"))
        self.addCleanup(shutil.rmtree, self.home)
        self.core_dir = os.path.join(self.home, "core")
        self.penv_dir = os.path.join(self.core_dir, "penv")
        self.python_exe = os.path.join(self.penv_dir, BIN, "python" + EXE)
        self.env = dict(
            os.environ,
            HOME=self.home,
            USERPROFILE=self.home,
            PLATFORMIO_CORE_DIR=self.core_dir,
            # Apple's Python keeps byte code in the home folder, for any program.
            # The installer starts the Python in penv with -I, which ignores this.
            PYTHONDONTWRITEBYTECODE="1",
        )
        patcher = mock.patch.dict(os.environ, self.env)
        patcher.start()
        self.addCleanup(patcher.stop)

    def run_script(self, *args, **kwargs):
        """Run the file as a user does"""
        return subprocess.run(
            [sys.executable, SCRIPT] + list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=kwargs.get("env", self.env),
            cwd=kwargs.get("cwd", self.home),
        )

    def run_main(self, *args):
        """Run main() in this process, so that a test can replace its parts.

        A real hand-over would replace the process of the tests.
        """
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(installer, "start_again"), contextlib.redirect_stdout(
            stdout
        ), contextlib.redirect_stderr(stderr):
            code = installer.main(list(args))
        return code, stdout.getvalue(), stderr.getvalue()

    def create_penv(self, version="6.2.0", starts=True, state=True):
        """A real environment with a tiny package in the place of PlatformIO Core"""
        subprocess.check_call(
            [sys.executable, "-m", "venv", "--without-pip", self.penv_dir]
        )
        site_dir = subprocess.check_output(
            [
                self.python_exe,
                "-c",
                "import sysconfig; print(sysconfig.get_path('purelib'))",
            ],
            universal_newlines=True,
        ).strip()
        package_dir = os.path.join(site_dir, "platformio")
        os.mkdir(package_dir)
        with open(os.path.join(package_dir, "__init__.py"), "w") as fp:
            fp.write("__version__ = %r\n" % version)
        with open(os.path.join(package_dir, "__main__.py"), "w") as fp:
            fp.write(
                "print('PlatformIO Core')\n" if starts else "import no_such_module\n"
            )
        if state:
            # The fields and values that installer 1.2.2 writes
            with open(os.path.join(self.penv_dir, "state.json"), "w") as fp:
                json.dump(
                    {
                        "created_on": 1700000000,
                        "python": {"path": self.python_exe, "version": "3.9.6"},
                        "installer_version": "1.2.2",
                        "platform": {
                            "platform": platform.platform(),
                            "release": platform.release(),
                        },
                    },
                    fp,
                )
        return package_dir


class SourceTest(unittest.TestCase):
    def setUp(self):
        with io.open(SCRIPT, encoding="utf-8") as fp:
            self.source = fp.read()

    @unittest.skipIf(sys.version_info < (3, 8), "ast cannot read an older syntax")
    def test_syntax_of_python_3_6(self):
        ast.parse(self.source, feature_version=(3, 6))

    def test_only_ascii(self):
        self.source.encode("ascii")

    def test_no_type_annotations(self):
        for node in ast.walk(ast.parse(self.source)):
            self.assertNotIsInstance(node, ast.AnnAssign)
            if isinstance(node, ast.FunctionDef):
                self.assertIsNone(node.returns, node.name)
            if isinstance(node, ast.arg):
                self.assertIsNone(node.annotation, node.arg)


class CommandLineTest(InstallerTestCase):
    def assert_usage_error(self, args, text):
        result = self.run_script(*args)
        self.assertEqual(result.returncode, 2, args)
        self.assertEqual(result.stdout, "", args)
        self.assertEqual(len(result.stderr.splitlines()), 1, result.stderr)
        self.assertIn(text, result.stderr)
        self.assertFalse(os.path.exists(self.core_dir))

    def test_version(self):
        result = self.run_script("--version")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout, "get-platformio.py 2.0.0\n")

    def test_help(self):
        result = self.run_script("--help")
        self.assertEqual(result.returncode, 0)
        for word in (
            "upgrade",
            "status",
            "--python",
            "--core-version",
            "--json",
            "--verbose",
            "--version",
        ):
            self.assertIn(word, result.stdout)

    def test_wrong_usage(self):
        for args, text in (
            (["install"], "install"),
            (["status", "upgrade"], "upgrade"),
            (["status", "status"], "status"),
            (["--no-such-option"], "--no-such-option"),
            (["--python"], "--python"),
            (["--python", ""], "--python"),
            (["--json=yes"], "--json"),
        ):
            with self.subTest(args=args):
                self.assert_usage_error(args, text)

    def test_wrong_usage_with_json_prints_no_object(self):
        self.assert_usage_error(["install", "--json"], "install")

    def test_options_cannot_be_shortened(self):
        for option in ("--js", "--verb", "--core", "--py"):
            with self.subTest(option=option):
                self.assert_usage_error([option, "status"], option)

    def test_status_refuses_options_of_an_installation(self):
        self.assert_usage_error(["status", "--python", "python3"], "--python")
        self.assert_usage_error(["status", "--core-version", "dev"], "--core-version")

    def test_options_before_and_after_the_command(self):
        for args in (["--json", "status"], ["status", "--json"]):
            with self.subTest(args=args):
                result = self.run_script(*args)
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(json.loads(result.stdout)["status"], "missing")

    def test_core_version(self):
        for version in ("7.0.0", "6.2", "7.0.0rc1", "7.0.0a1", "6.1.19.post1", "dev"):
            with self.subTest(version=version):
                args = installer.parse_args(["--core-version", version])
                self.assertEqual(args.core_version, version)
        for version in ("", ">=6", "latest", "6.*", "7.0.0 --pre", "../x", "7.0.0\n"):
            with self.subTest(version=version):
                self.assert_usage_error(["--core-version", version], "--core-version")

    def test_all_options_together(self):
        args = installer.parse_args(
            ["upgrade", "--python", "py", "--core-version=dev", "--json", "--verbose"]
        )
        self.assertEqual(
            (args.command, args.python, args.core_version, args.json, args.verbose),
            ("upgrade", "py", "dev", True, True),
        )
        self.assertEqual(installer.parse_args([]).command, "install")

    def test_old_usage(self):
        for args in OLD_USAGE:
            with self.subTest(args=args):
                self.assert_usage_error(args, "status --json")
                self.assert_usage_error(
                    args,
                    "https://raw.githubusercontent.com/platformio/"
                    "platformio-core-installer/v1.2.2/get-platformio.py",
                )


class CoreDirTest(InstallerTestCase):
    def test_from_the_variable(self):
        self.assertEqual(installer.get_core_dir(), self.core_dir)

    def test_default(self):
        for value in (None, ""):
            with self.subTest(value=value):
                os.environ.pop("PLATFORMIO_CORE_DIR", None)
                if value is not None:
                    os.environ["PLATFORMIO_CORE_DIR"] = value
                self.assertEqual(
                    installer.get_core_dir(), os.path.join(self.home, ".platformio")
                )

    def test_home_sign_and_relative_path_as_in_core(self):
        os.environ["PLATFORMIO_CORE_DIR"] = os.path.join("~", "pio")
        self.assertEqual(installer.get_core_dir(), os.path.join(self.home, "pio"))
        os.environ["PLATFORMIO_CORE_DIR"] = "pio"
        self.assertEqual(installer.get_core_dir(), os.path.abspath("pio"))


class StatusTest(InstallerTestCase):
    def status(self, *args, **kwargs):
        before = snapshot(self.home)
        result = self.run_script("status", "--json", *args, **kwargs)
        self.assertEqual(snapshot(self.home), before, "status changed a file")
        self.assertEqual(result.stderr, "")
        self.assertEqual(len(result.stdout.splitlines()), 1)
        state = json.loads(result.stdout)
        self.assertEqual(list(state), JSON_FIELDS)
        self.assertEqual(state["schema"], 1)
        self.assertEqual(state["core_dir"], self.core_dir)
        self.assertEqual(state["penv_dir"], self.penv_dir)
        self.assertEqual(state["penv_bin_dir"], os.path.join(self.penv_dir, BIN))
        self.assertEqual(state["python_exe"], self.python_exe)
        self.assertEqual(state["command"], [self.python_exe, "-m", "platformio"])
        self.assertEqual(state["installer_version"], "2.0.0")
        self.assertIsNone(state["warning"])
        self.assertIsNone(state["error"])
        if state["status"] != "ready":
            self.assertEqual(result.returncode, 3)
            self.assertIsNone(state["core_version"])
            self.assertIsNone(state["python_version"])
        return result.returncode, state

    def test_missing(self):
        self.assertEqual(self.status()[1]["status"], "missing")
        os.mkdir(self.core_dir)
        self.assertEqual(self.status()[1]["status"], "missing")

    def test_ready_with_an_environment_of_1_2_2(self):
        self.create_penv(version="6.1.18")
        code, state = self.status()
        self.assertEqual(code, 0)
        self.assertEqual(state["status"], "ready")
        self.assertEqual(state["core_version"], "6.1.18")
        self.assertEqual(state["python_version"], platform.python_version())

    def test_broken_without_python(self):
        self.create_penv()
        os.remove(self.python_exe)
        self.assertEqual(self.status()[1]["status"], "broken")

    def test_broken_without_the_package(self):
        shutil.rmtree(self.create_penv())
        self.assertEqual(self.status()[1]["status"], "broken")

    def test_broken_without_a_finished_installation(self):
        self.create_penv(state=False)
        self.assertEqual(self.status()[1]["status"], "broken")
        for text in ("", "[]", "{"):
            with open(os.path.join(self.penv_dir, "state.json"), "w") as fp:
                fp.write(text)
            self.assertEqual(self.status()[1]["status"], "broken")

    def test_broken_when_only_the_old_environment_is_left(self):
        os.makedirs(self.penv_dir + ".old")
        self.assertEqual(self.status()[1]["status"], "broken")

    def test_other_code_does_not_disturb(self):
        self.create_penv()
        project_dir = os.path.join(self.home, "project")
        os.makedirs(os.path.join(project_dir, "platformio"))
        with open(os.path.join(project_dir, "platformio", "__init__.py"), "w") as fp:
            fp.write("raise SystemExit('wrong code')\n")
        env = dict(self.env, PYTHONPATH=project_dir)
        code, state = self.status(cwd=project_dir, env=env)
        self.assertEqual((code, state["core_version"]), (0, "6.2.0"))

    def test_text(self):
        result = self.run_script("status")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core is not installed in %s\n"
            "To install it: get-platformio.py\n" % self.core_dir,
        )
        self.create_penv()
        result = self.run_script("status")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core 6.2.0 is ready.\n"
            "Run it with: %s\n" % os.path.join(self.penv_dir, BIN, "pio" + EXE),
        )
        os.remove(self.python_exe)
        result = self.run_script("status")
        self.assertEqual(result.returncode, 3)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core is broken in %s\n"
            "To repair it: get-platformio.py\n" % self.penv_dir,
        )


class ReadyCoreTest(InstallerTestCase):
    def test_plain_command_changes_nothing(self):
        self.create_penv()
        before = snapshot(self.home)
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            "PlatformIO Core 6.2.0 is ready.\n"
            "To upgrade: get-platformio.py upgrade\n",
        )
        result = self.run_script("--json")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(json.loads(result.stdout)["status"], "ready")
        self.assertEqual(snapshot(self.home), before)

    def test_plain_command_really_starts_core(self):
        self.create_penv(starts=False)
        with mock.patch.object(installer, "replace_penv") as replace_penv:
            self.run_main()
        replace_penv.assert_called_once()


class FailureTest(InstallerTestCase):
    def fail(self, error, *args):
        with mock.patch.object(installer, "replace_penv", side_effect=error):
            return self.run_main(*args)

    def test_text(self):
        self.create_penv()
        error = installer.InstallerError("network", "cannot reach pypi.org", "Wait.")
        code, stdout, stderr = self.fail(error, "upgrade")
        self.assertEqual((code, stdout), (1, ""))
        self.assertEqual(
            stderr,
            "error: cannot reach pypi.org (network)\n"
            "PlatformIO Core 6.2.0 still works. Nothing changed.\n"
            "Next: Wait.\n"
            "Help: https://go.piolabs.com/install/network\n",
        )

    def test_json(self):
        error = installer.InstallerError("network", "cannot reach pypi.org", "Wait.")
        code, stdout, _ = self.fail(error, "--json")
        state = json.loads(stdout)
        self.assertEqual((code, state["status"]), (1, "missing"))
        self.assertEqual(list(state), JSON_FIELDS)
        self.assertEqual(
            state["error"],
            {
                "code": "network",
                "message": "cannot reach pypi.org",
                "hint": "Wait.",
                "help": "https://go.piolabs.com/install/network",
            },
        )

    def test_core_that_does_not_start_is_not_called_working(self):
        self.create_penv(starts=False)
        error = installer.InstallerError("network", "cannot reach pypi.org", "Wait.")
        _, stdout, stderr = self.fail(error, "--json")
        self.assertEqual(json.loads(stdout)["status"], "broken")
        self.assertNotIn("still works", stderr)

    def test_ctrl_c(self):
        self.create_penv()
        code, stdout, stderr = self.fail(KeyboardInterrupt(), "upgrade", "--json")
        state = json.loads(stdout)
        self.assertEqual(code, 1)
        self.assertEqual(state["error"]["code"], "cancelled")
        self.assertEqual(state["status"], "ready")
        self.assertNotIn("Traceback", stderr)

    def test_unknown_error(self):
        code, stdout, stderr = self.fail(ValueError("surprise"), "--json")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(stdout)["error"]["code"], "internal")
        self.assertNotIn("Traceback", stderr)


def python_info(version=(3, 12, 1), **changes):
    """What probe_python() returns for a good Python"""
    info = {
        "version": list(version),
        "bits": 64,
        "platform": "linux-x86_64",
        "executable": "/py/%d.%d/bin/python3" % tuple(version[:2]),
        "prefix": "/py/%d.%d" % tuple(version[:2]),
        "base_prefix": "/py/%d.%d" % tuple(version[:2]),
        "conda": False,
        "venv": True,
        "ensurepip": True,
    }
    info.update(changes)
    return info


class PythonProbeTest(InstallerTestCase):
    def test_running_python(self):
        info = installer.probe_python(sys.executable)
        self.assertEqual(info["version"], list(sys.version_info[:3]))
        self.assertEqual(info["prefix"], info["base_prefix"])
        self.assertTrue(info["venv"])

    def test_environment_gives_the_python_outside(self):
        self.create_penv()
        info = installer.probe_python(self.python_exe)
        self.assertEqual(info["version"], list(sys.version_info[:3]))
        self.assertEqual(info["prefix"], info["base_prefix"])
        self.assertFalse(info["executable"].startswith(self.home))

    def test_environment_inside_an_environment(self):
        self.create_penv()
        inner = os.path.join(self.home, "inner")
        subprocess.check_call([self.python_exe, "-m", "venv", "--without-pip", inner])
        info = installer.probe_python(os.path.join(inner, BIN, "python" + EXE))
        self.assertFalse(info["executable"].startswith(self.home))

    def test_not_a_python(self):
        text_file = os.path.join(self.home, "python3")
        with open(text_file, "w") as fp:
            fp.write("no program")
        os.chmod(text_file, 0o755)
        for path in ("", self.home, text_file, os.path.join(self.home, "nothing")):
            with self.subTest(path=path):
                self.assertIsNone(installer.probe_python(path))

    def test_variables_of_another_python_do_not_disturb(self):
        os.environ["PYTHONHOME"] = self.home
        self.assertIsNotNone(installer.probe_python(sys.executable))

    def test_unsuitable(self):
        self.assertIsNone(installer.why_unsuitable(python_info((3, 9, 0))))
        self.assertIsNone(installer.why_unsuitable(python_info((3, 20, 0))))
        self.assertIsNone(installer.why_unsuitable(python_info((4, 0, 0))))
        for info, text in (
            (python_info((3, 8, 20)), "3.8.20"),
            (python_info((2, 7, 18)), "2.7.18"),
            (python_info(conda=True), "Conda"),
            (python_info(platform="mingw_x86_64_ucrt_gnu"), "MSYS2"),
            (python_info(platform="msys-3.5-x86_64"), "MSYS2"),
            (python_info(platform="cygwin-3.5-x86_64"), "Cygwin"),
            (python_info(platform="win32", bits=32), "32-bit"),
            (python_info(venv=False), "venv"),
        ):
            with self.subTest(info=info):
                self.assertIn(text, installer.why_unsuitable(info))
        # Raspberry Pi OS has a 32-bit variant
        self.assertIsNone(
            installer.why_unsuitable(python_info(platform="linux-armv7l", bits=32))
        )


class PythonSearchTest(InstallerTestCase):
    def setUp(self):
        super().setUp()
        self.pythons = {}
        self.probed = []
        patcher = mock.patch.object(installer, "probe_python", side_effect=self.probe)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The stub of Apple in /usr/bin has its own test
        os.environ["PATH"] = ""

    def probe(self, path):
        self.probed.append(path)
        return self.pythons.get(path)

    def add(self, folder, name, info):
        """Put a program into a folder of PATH"""
        folder = os.path.join(self.home, folder)
        if not os.path.isdir(folder):
            os.mkdir(folder)
            os.environ["PATH"] += os.pathsep + folder
        path = os.path.join(folder, name + EXE)
        with open(path, "w"):
            pass
        self.pythons[path] = info
        return path

    def choose(self, running, wished=None):
        self.pythons[sys.executable] = running
        return installer.choose_python(wished)

    def assert_no_python(self, texts, running, wished=None):
        with self.assertRaises(installer.InstallerError) as context:
            self.choose(running, wished)
        self.assertEqual(context.exception.code, "python")
        for text in texts:
            self.assertIn(text, context.exception.message)
        self.assertIn("3.9", context.exception.hint)
        self.assertIn("--python", context.exception.hint)

    def test_the_running_python_wins_over_a_newer_one(self):
        self.add("a", "python3.14", python_info((3, 14, 0)))
        self.assertEqual(self.choose(python_info((3, 9, 6)))["version"], [3, 9, 6])
        self.assertEqual(self.probed, [sys.executable])

    def test_the_wished_python_wins(self):
        path = self.add("a", "python3.10", python_info((3, 10, 1)))
        chosen = self.choose(python_info((3, 14, 0)), path)
        self.assertEqual(chosen["version"], [3, 10, 1])

    def test_an_unsuitable_wished_python_is_not_replaced(self):
        path = self.add("a", "python3", python_info((3, 8, 1)))
        self.assert_no_python([path, "3.8.1"], python_info(), path)
        self.assert_no_python(["/no/python"], python_info(), "/no/python")

    def test_the_newest_in_path(self):
        self.add("a", "python", python_info((2, 7, 18)))
        self.add("a", "python3", python_info((3, 6, 8)))
        self.add("a", "python3.9", python_info((3, 9, 1)))
        self.add("b", "python3.14", python_info((3, 14, 2)))
        self.add("b", "python3.15", python_info((3, 15, 0), conda=True))
        self.add("c", "python3.10", python_info((3, 10, 1)))
        for running in (
            python_info((3, 6, 8)),
            python_info((3, 14, 0), conda=True),
            None,
        ):
            with self.subTest(running=running):
                self.assertEqual(self.choose(running)["version"], [3, 14, 2])

    def test_the_first_of_two_equal_versions(self):
        first = self.add("a", "python3", python_info((3, 12, 1), executable="first"))
        self.add("b", "python3", python_info((3, 12, 1), executable="second"))
        self.assertTrue(first)
        self.assertEqual(self.choose(None)["executable"], "first")

    def test_names(self):
        good = {
            self.add("a", name, None)
            for name in ("python", "python3", "python3.9", "python3.123")
        }
        for name in ("python2", "python3-config", "python3.9-config", "pythonw", "py"):
            self.add("a", name, None)
        self.assert_no_python([], None)
        self.assertEqual(set(self.probed) - {sys.executable}, good)

    def test_folders_that_are_not_absolute(self):
        os.mkdir(os.path.join(self.home, "rel"))
        self.add("rel", "python3", python_info())
        old = os.getcwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.home)
        with open("python3" + EXE, "w"):
            pass
        os.environ["PATH"] = os.pathsep.join(["rel", ".", "", "/no/such/folder"])
        self.assert_no_python([], None)
        self.assertEqual(self.probed, [sys.executable])

    @unittest.skipIf(os.name == "nt", "links need more rights on Windows")
    def test_links_to_the_same_python_are_probed_once(self):
        path = self.add("a", "python3.12", python_info())
        for name in ("python", "python3"):
            link = os.path.join(os.path.dirname(path), name)
            os.symlink(path, link)
            self.pythons[link] = python_info()
        self.choose(None)
        self.assertEqual(len(self.probed), 2)

    def test_nothing_suitable(self):
        self.add("a", "python3.8", python_info((3, 8, 1)))
        self.assert_no_python(["3.9", "3.6.8"], python_info((3, 6, 8)))
        self.assert_no_python(["Conda"], python_info(conda=True))

    def test_stub_of_apple_opens_no_window(self):
        with mock.patch.object(installer.sys, "platform", "darwin"):
            with mock.patch.object(installer.subprocess, "call", return_value=2):
                self.assertTrue(installer.is_apple_stub("/usr/bin/python3"))
                self.assertFalse(installer.is_apple_stub("/usr/local/bin/python3"))
            with mock.patch.object(installer.subprocess, "call", return_value=0):
                self.assertFalse(installer.is_apple_stub("/usr/bin/python3"))
        with mock.patch.object(installer.sys, "platform", "linux"):
            self.assertFalse(installer.is_apple_stub("/usr/bin/python3"))


class HandOverTest(InstallerTestCase):
    """Real processes: a Python inside an environment hands over to the one outside"""

    def setUp(self):
        super().setUp()
        self.create_penv()
        # A copy that tells what arrives at the installation
        self.script = os.path.join(self.home, "J\u00f6rg's files", "get-platformio.py")
        os.mkdir(os.path.dirname(self.script))
        with open(SCRIPT) as fp:
            source = fp.read()
        with open(self.script, "w") as fp:
            fp.write(
                source.replace(
                    'if __name__ == "__main__":',
                    "def replace_penv(core_dir, args, info, lock):\n"
                    "    seen = dict(vars(args), exe=sys.executable, core=core_dir)\n"
                    "    seen['pid'] = os.getpid()\n"
                    "    print(json.dumps(seen))\n"
                    "    sys.exit(7)\n\n\n"
                    'if __name__ == "__main__":',
                )
            )

    def start(self, python, *args, **env):
        return subprocess.run(
            [python, self.script] + list(args),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=dict(self.env, **env),
            cwd=self.home,
        )

    def test_options_and_exit_code(self):
        result = self.start(
            self.python_exe, "upgrade", "--core-version", "7.0.0rc1", "--json"
        )
        self.assertEqual(result.returncode, 7, result.stderr)
        seen = json.loads(result.stdout)
        self.assertFalse(seen["exe"].startswith(self.home), seen["exe"])
        self.assertEqual(seen["core"], self.core_dir)
        self.assertEqual(
            (seen["command"], seen["core_version"], seen["json"], seen["verbose"]),
            ("upgrade", "7.0.0rc1", True, False),
        )
        # The user did not ask for a certain Python
        self.assertIsNone(seen["python"])

    def test_without_a_replaced_process_as_on_windows(self):
        with mock.patch.object(installer, "IS_WINDOWS", True):
            with self.assertRaises(SystemExit) as context:
                installer.start_again(
                    [sys.executable, "-c", "raise SystemExit(7)"], self.env
                )
        self.assertEqual(context.exception.code, 7)

    @unittest.skipIf(
        installer.why_unsuitable(installer.probe_python(sys.executable)),
        "the Python that runs the tests is not suitable for Core",
    )
    def test_wished_python(self):
        result = self.start(sys.executable, "upgrade", "--python", self.python_exe)
        self.assertEqual(result.returncode, 7, result.stderr)
        seen = json.loads(result.stdout)
        self.assertEqual(seen["python"], self.python_exe)
        self.assertFalse(seen["exe"].startswith(self.home), seen["exe"])

    def test_same_python_does_not_start_again(self):
        with mock.patch.object(installer, "start_again") as start_again:
            info = installer.probe_python(sys.executable)
            installer.hand_over(info, [])
            start_again.assert_not_called()
            installer.hand_over(python_info(), [])
            start_again.assert_called_once()

    def test_two_versions_in_the_same_folder(self):
        """On many Linux systems, all versions of Python live in /usr"""
        info = installer.probe_python(sys.executable)
        info["version"] = [3, info["version"][1] + 1, 0]
        with mock.patch.object(installer, "start_again") as start_again:
            installer.hand_over(info, [])
        start_again.assert_called_once()

    def test_variables_of_the_old_python_stay_behind(self):
        result = self.start(self.python_exe, "upgrade", PYTHONPATH=self.home)
        self.assertEqual(result.returncode, 7, result.stderr)
        with open(os.path.join(self.home, "argparse.py"), "w") as fp:
            fp.write("raise SystemExit('wrong code')\n")
        with mock.patch.object(installer, "start_again") as start_again:
            os.environ["PYTHONPATH"] = os.environ["PYTHONHOME"] = self.home
            installer.hand_over(python_info(), [])
        env = start_again.call_args[0][1]
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONHOME", env)

    def test_healthy_core_needs_no_other_python(self):
        with mock.patch.object(installer, "choose_python") as choose_python:
            code, stdout, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("is ready", stdout)
        choose_python.assert_not_called()

    def test_without_a_file(self):
        """python -c "$(curl ...)" works, but cannot start the file again"""
        with open(SCRIPT) as fp:
            source = fp.read()
        result = subprocess.run(
            [self.python_exe, "-c", source, "upgrade"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
            env=self.env,
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("(python)", result.stderr)
        self.assertIn("save get-platformio.py", result.stderr)
        self.assertNotIn("Traceback", result.stderr)

    def test_error_after_a_wrong_python(self):
        result = self.start(sys.executable, "--python", "/no/python", "--json")
        self.assertEqual(result.returncode, 1)
        state = json.loads(result.stdout)
        self.assertEqual(state["error"]["code"], "python")
        self.assertEqual(state["status"], "ready")


class VersionTest(unittest.TestCase):
    def test_same_version(self):
        for first, second, same in (
            ("7.0.0", "7.0.0", True),
            ("7.0", "7.0.0", True),
            ("7.0.0rc1", "7.0rc1", True),
            ("6.1.19.post1", "6.1.19.post1", True),
            ("7.0.0rc1", "7.0.0", False),
            ("6.1.19.post1", "6.1.19", False),
            ("6.1.1", "6.1.10", False),
        ):
            with self.subTest(first=first, second=second):
                self.assertEqual(
                    installer.version_key(first) == installer.version_key(second), same
                )


class PipTest(InstallerTestCase):
    PAGE = """
        <a href="../../files/pip-9.0.3-py2.py3-none-any.whl#sha256=aa"
           data-requires-python="&gt;=2.6,!=3.0.*">pip-9.0.3-py2.py3-none-any.whl</a>
        <a href="/files/pip-26.0.1-py3-none-any.whl#sha256=bb"
           data-requires-python="&gt;=3.9">pip-26.0.1-py3-none-any.whl</a>
        <a href="/files/pip-26.4b1-py3-none-any.whl#sha256=cc">beta</a>
        <a href="/files/pip-26.3.1-py3-none-any.whl#sha256=dd"
           data-requires-python="&gt;=3.10">pip-26.3.1-py3-none-any.whl</a>
        <a href="/files/pip-26.4-py3-none-any.whl#sha256=ee" data-yanked="bad">y</a>
        <a href="/files/pip-27.0.tar.gz#sha256=ff">source</a>
    """

    def test_newest_pip_for_a_python(self):
        for version, name, digest in (
            ([3, 9, 6], "pip-26.0.1", "bb"),
            ([3, 10, 0], "pip-26.3.1", "dd"),
            ([3, 8, 0], "pip-9.0.3", "aa"),
        ):
            with self.subTest(version=version):
                url, sha256 = installer.find_pip(
                    self.PAGE, "https://u:p@example.com/a/simple/pip/", version
                )
                self.assertIn(name, url)
                self.assertTrue(url.startswith("https://u:p@example.com/"), url)
                self.assertEqual(sha256, digest)
        self.assertIsNone(installer.find_pip("<html>", "https://x/", [3, 9, 0]))

    def test_options_of_pip(self):
        config = os.path.join(self.home, "pip.conf")
        with open(config, "w") as fp:
            fp.write("[global]\nindex-url = https://a/simple\n[install]\ncert = c\n")
        with mock.patch.dict(os.environ, {"PIP_CONFIG_FILE": config}):
            os.environ.pop("PIP_INDEX_URL", None)
            self.assertEqual(installer.read_pip_option("index-url"), "https://a/simple")
            self.assertEqual(installer.read_pip_option("cert"), "c")
            self.assertIsNone(installer.read_pip_option("proxy"))
            os.environ["PIP_INDEX_URL"] = "https://b/simple"
            self.assertEqual(installer.read_pip_option("index-url"), "https://b/simple")

    def test_development_version(self):
        self.assertEqual(installer.core_requirement(None), "platformio")
        self.assertEqual(installer.core_requirement("7.0.0"), "platformio==7.0.0")
        self.assertEqual(
            installer.core_requirement("dev"),
            "https://github.com/platformio/platformio-core/archive/develop.zip",
        )


class RemoveTreeTest(InstallerTestCase):
    @unittest.skipIf(os.name == "nt", "links need more rights on Windows")
    def test_links_and_files_without_the_right_to_write(self):
        outside = os.path.join(self.home, "outside")
        os.mkdir(outside)
        with open(os.path.join(outside, "file"), "w"):
            pass
        os.chmod(os.path.join(outside, "file"), 0o444)
        tree = os.path.join(self.home, "tree")
        os.makedirs(os.path.join(tree, "locked"))
        os.symlink(outside, os.path.join(tree, "locked", "folder"))
        os.symlink(os.path.join(outside, "file"), os.path.join(tree, "locked", "file"))
        os.chmod(os.path.join(tree, "locked"), 0o555)
        installer.remove_tree(tree)
        self.assertFalse(os.path.lexists(tree))
        mode = os.stat(os.path.join(outside, "file")).st_mode & 0o777
        self.assertEqual(mode, 0o444)
        os.symlink(outside, tree)
        installer.remove_tree(tree)
        self.assertFalse(os.path.lexists(tree))
        self.assertTrue(os.path.isfile(os.path.join(outside, "file")))
        installer.remove_tree(tree)


class OutputTest(InstallerTestCase):
    def test_path_with_letters_that_the_console_cannot_show(self):
        core_dir = os.path.join(self.home, "J\u00f6rg")
        for encoding, shown in (("utf-8", "J\u00f6rg"), ("ascii", "J\\xf6rg")):
            env = dict(self.env, PLATFORMIO_CORE_DIR=core_dir)
            env["PYTHONIOENCODING"] = encoding
            result = subprocess.run(
                [sys.executable, SCRIPT, "status"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
            self.assertEqual(result.returncode, 3, result.stderr)
            self.assertIn(shown, result.stdout.decode(encoding))

    def test_json_is_ascii(self):
        core_dir = os.path.join(self.home, "J\u00f6rg")
        env = dict(self.env, PLATFORMIO_CORE_DIR=core_dir)
        result = self.run_script("status", "--json", env=env)
        self.assertIsNone(re.search(r"[^\x00-\x7f]", result.stdout))
        self.assertEqual(json.loads(result.stdout)["core_dir"], core_dir)


if __name__ == "__main__":
    unittest.main()
