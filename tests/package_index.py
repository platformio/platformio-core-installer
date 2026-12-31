"""A small package index for the tests, with the standard library only.

Run it by hand with: python tests/package_index.py FOLDER
"""

import base64
import hashlib
import http.server
import os
import re
import ssl
import sys
import threading
import zipfile


class PackageIndex:
    """Serve the wheels of a folder. The mode can play a bad server.

    ok           everything works
    forbidden    every answer is 403
    silent       no answer until the server stops
    wrong-file   the files are not what their SHA-256 says
    hold-files   the files wait until release() is called, but not pip itself

    It is also a proxy for the host "index.test". With a login, like "anna:secret",
    it refuses everybody else. A tunnel, for https, only checks the login.
    """

    def __init__(self, folder, certificate=None):
        self.folder = folder
        self.mode = "ok"
        self.proxy_login = None
        self.requests = []
        self.file_requested = threading.Event()
        self.released = threading.Event()
        index = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):  # pylint: disable=invalid-name
                try:
                    index.answer(self)
                except OSError:
                    pass  # the installer was stopped in the middle

            def do_CONNECT(self):  # pylint: disable=invalid-name
                self.send_error(502 if index.is_welcome(self) else 407)

            def log_message(self, *_):  # pylint: disable=arguments-differ
                pass

        class Server(http.server.HTTPServer):
            """ThreadingHTTPServer is new in Python 3.7"""

            def process_request(self, request, client_address):
                threading.Thread(
                    target=self.handle_request_in_thread,
                    args=(request, client_address),
                    daemon=True,
                ).start()

            def handle_request_in_thread(self, request, client_address):
                try:
                    self.finish_request(request, client_address)
                except OSError:
                    pass  # pip did not accept the certificate
                finally:
                    self.shutdown_request(request)

        self.server = Server(("127.0.0.1", 0), Handler)
        self.address = "127.0.0.1:%d" % self.server.server_port
        self.url = "http://%s/simple" % self.address
        if certificate:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.load_cert_chain(certificate)
            self.server.socket = context.wrap_socket(
                self.server.socket, server_side=True
            )
            self.url = "https://localhost:%d/simple" % self.server.server_port
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self.release()
        self.server.shutdown()
        self.server.server_close()

    def release(self):
        self.released.set()

    def is_welcome(self, request):
        if not self.proxy_login:
            return True
        login = base64.b64encode(self.proxy_login.encode()).decode()
        return request.headers.get("Proxy-Authorization") == "Basic " + login

    def answer(self, request):
        self.requests.append(request.path)
        if request.path.startswith("http://index.test/"):
            if not self.is_welcome(request):
                request.send_error(407)
                return
            request.path = request.path[len("http://index.test") :]
        if self.mode == "silent":
            self.released.wait()
            return
        parts = request.path.strip("/").split("/")
        body = None
        if self.mode == "forbidden":
            request.send_error(403)
            return
        if parts[0] == "simple" and len(parts) == 2:
            body = self.project_page(parts[1])
        elif parts[0] == "files" and len(parts) == 2:
            body = self.file(parts[1])
        if body is None:
            request.send_error(404)
            return
        request.send_response(200)
        is_page = parts[0] == "simple"
        request.send_header(
            "Content-Type", "text/html" if is_page else "application/octet-stream"
        )
        request.send_header("Content-Length", str(len(body)))
        request.end_headers()
        request.wfile.write(body)

    def project_page(self, project):
        links = []
        for name in sorted(os.listdir(self.folder)):
            if re.sub(r"[-_.]+", "-", name.split("-")[0]).lower() != project:
                continue
            requires = re.search(
                r"^Requires-Python: *(.+?)\s*$", self.metadata(name), re.MULTILINE
            )
            links.append(
                '<a href="/files/%s#sha256=%s"%s>%s</a>'
                % (
                    name,
                    hashlib.sha256(self.read(name)).hexdigest(),
                    (
                        ' data-requires-python="%s"'
                        % requires.group(1).replace(">", "&gt;").replace("<", "&lt;")
                        if requires
                        else ""
                    ),
                    name,
                )
            )
        if not links:
            return None
        return (
            "<!DOCTYPE html><html><body>%s</body></html>" % "\n".join(links)
        ).encode()

    def file(self, name):
        if not os.path.isfile(os.path.join(self.folder, name)):
            return None
        if not name.startswith("pip-"):
            self.file_requested.set()
            if self.mode == "hold-files":
                self.released.wait()
        return b"wrong" if self.mode == "wrong-file" else self.read(name)

    def read(self, name):
        with open(os.path.join(self.folder, name), "rb") as fp:
            return fp.read()

    def metadata(self, name):
        with zipfile.ZipFile(os.path.join(self.folder, name)) as wheel:
            for item in wheel.namelist():
                if item.endswith(".dist-info/METADATA"):
                    return wheel.read(item).decode("utf-8")
        return ""


def create_core_wheel(folder, version, starts=True):
    """A tiny package in the place of PlatformIO Core, with its two programs"""
    info = "platformio-%s.dist-info/" % version
    files = {
        "platformio/__init__.py": "__version__ = %r\n" % version,
        "platformio/__main__.py": "from platformio.cli import main\n\nmain()\n",
        "platformio/cli.py": (
            "def main():\n    print('PlatformIO Core, version %s')\n" % version
            if starts
            else "import no_such_module\n"
        ),
        info
        + "METADATA": "Metadata-Version: 2.1\nName: platformio\nVersion: %s\n"
        % version,
        info + "WHEEL": "Wheel-Version: 1.0\nGenerator: tests\n"
        "Root-Is-Purelib: true\nTag: py3-none-any\n",
        info + "entry_points.txt": "[console_scripts]\n"
        "pio = platformio.cli:main\nplatformio = platformio.cli:main\n",
    }
    record = "".join("%s,,\n" % name for name in files) + info + "RECORD,,\n"
    path = os.path.join(folder, "platformio-%s-py3-none-any.whl" % version)
    with zipfile.ZipFile(path, "w") as wheel:
        for name, text in files.items():
            wheel.writestr(name, text)
        wheel.writestr(info + "RECORD", record)
    return path


if __name__ == "__main__":
    with PackageIndex(sys.argv[1]) as package_index:
        print("PIP_INDEX_URL=" + package_index.url, flush=True)
        package_index.thread.join()
