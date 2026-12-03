"""Check the built offline release with Manager's bundled Linux Python."""
import argparse
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import selectors
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zipfile import ZipFile


def verify(outer, python):
    with TemporaryDirectory() as tmp:
        home = Path(tmp)
        root = home / "installed"
        with ZipFile(outer) as release:
            manifest = json.loads(release.read("demo-release.json"))
            artifact = manifest["platforms"]["linux-x86_64"]
            assert set(release.namelist()) == {"demo-release.json", artifact["file"]}
            inner = release.read(artifact["file"])
            assert hashlib.sha256(inner).hexdigest() == artifact["sha256"]
            assert len(inner) == artifact["bytes"]
            path = home / "inner.zip"
            path.write_bytes(inner)
        with ZipFile(path) as bundle:
            assert ".env" not in bundle.namelist()
            bundle.extractall(root)
        # The host launches standalone Demos with an empty stdin and a limited environment.
        env = {"PATH": os.environ["PATH"], "HOME": str(home), "PYTHONIOENCODING": "utf-8"}
        child = subprocess.Popen([python, "-s", "-B", root / "launch.py"], cwd=home,
                                 env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True)
        try:
            with selectors.DefaultSelector() as events:
                events.register(child.stdout, selectors.EVENT_READ)
                assert events.select(timeout=10), "launcher did not report readiness"
                line = child.stdout.readline().strip()
            assert line.startswith("Demo: http://127.0.0.1:")
            url = line.removeprefix("Demo: ")
            port = urlsplit(url).port
            client = HTTPConnection("127.0.0.1", port, timeout=5)

            def request(method, path, origin=None):
                client.request(method, path, headers={"Origin": origin} if origin else {})
                reply = client.getresponse()
                return reply.status, reply.read()

            assert request("GET", "/index.html")[0] == 200
            status, body = request("GET", "/api/state")
            state = json.loads(body)
            assert status == 200 and not state["can_analyze"] and "配置" in state["errors"]
            assert request("POST", "/api/analysis", url)[0] == 409
            assert request("POST", "/api/quit", "http://outside.invalid")[0] == 403
            assert request("POST", "/api/quit", url)[0] == 200
            client.close()
            assert child.wait(timeout=5) == 0
        finally:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)
            child.stdout.close()
    print("Offline ZIP, launcher, web UI, first-run configuration and graceful exit passed.")


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("offline_zip", type=Path)
    args.add_argument("--python", type=Path, required=True)
    options = args.parse_args()
    verify(options.offline_zip, options.python)
