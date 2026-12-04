"""Build Manager Release assets from committed source using the Python standard library."""
import argparse
import hashlib
import io
import sys
import tempfile
import json
from pathlib import Path
import re
import subprocess
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
TARGETS = ("linux-x86_64",)
APP_PATHS = ("LICENSE", "launch.py", "app.json", "web", "demo.py", "hardware.py",
             "media.py", "radar.py", "emotion_api.py", ".env.example")


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def archive(files):
    result = io.BytesIO()
    with ZipFile(result, "w") as bundle:
        for name, data in sorted(files.items()):
            entry = ZipInfo(name, (2020, 1, 1, 0, 0, 0))
            entry.create_system = 3
            entry.external_attr = 0o100644 << 16
            bundle.writestr(entry, data, compress_type=ZIP_DEFLATED)
    return result.getvalue()


def repository_slug():
    origin = git("remote", "get-url", "origin").decode().strip().removesuffix(".git")
    return re.sub(r"^(https://github\.com/|git@github\.com:|ssh://git@github\.com/)", "", origin)


def package(output, repository, tag=None):
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository, re.ASCII):
        raise ValueError("Pass --repository OWNER/REPO")
    commit = git("rev-parse", "HEAD").decode().strip()
    config = json.loads(git("show", f"{commit}:app.json"))
    app_id, version = config["id"], config["version"]
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,47}", app_id) or app_id in {
        "con", "prn", "aux", "nul", "catalog", "led_studio", "rmc_studio"
    } or re.fullmatch(r"(com|lpt)[0-9]", app_id):
        raise ValueError("Choose a unique portable Demo id")
    if not re.fullmatch(r"(0|[1-9][0-9]*)(\.(0|[1-9][0-9]*)){2}", version):
        raise ValueError("Use a stable three-part version")
    if tag is not None and tag != "v" + version:
        raise ValueError("Release tag must match the committed version in app.json")
    # Package only the launcher and its resources. Extend this list when adding modules.
    files = {}
    for record in git("ls-tree", "-rz", commit, "--", *APP_PATHS).split(b"\0"):
        if not record:
            continue
        meta, path = record.split(b"\t", 1)
        mode, kind, obj = meta.split()
        if kind != b"blob" or mode not in (b"100644", b"100755"):
            raise ValueError(f"Unsupported resource: {path!r}")
        files[path.decode()] = git("cat-file", "blob", obj.decode())
    if not {"LICENSE", "launch.py", "app.json", "web/index.html"} <= files.keys():
        raise ValueError("Missing required application files")
    # Lock the actual portable wheels; never package a virtualenv or local .env.
    with tempfile.TemporaryDirectory() as scratch:
        lock = Path(scratch) / "requirements.txt"
        lock.write_bytes(git("show", f"{commit}:tools/manager-requirements.txt"))
        subprocess.run([sys.executable, "-m", "pip", "download", "--disable-pip-version-check",
                        "--no-deps", "--only-binary=:all:", "--platform", "any",
                        "--require-hashes", "-r", str(lock), "--dest", scratch], check=True)
        for wheel in sorted(Path(scratch).glob("*.whl")):
            with ZipFile(wheel) as dependency:
                for name in dependency.namelist():
                    if name.endswith("/") or ".dist-info/" in name and "/licenses/" not in name:
                        continue
                    files["vendor/" + name] = dependency.read(name)
    payload = archive(files)
    output.mkdir(parents=True, exist_ok=True)
    manifest = dict(schema="emoraos.studio.release/1", **config, repository=repository,
                    commit=commit, launcher=1, scope="standalone", platforms={})
    for target in TARGETS:
        name = f"{app_id}-{version}-{target}.emoraos-demo.zip"
        (output/name).write_bytes(payload)
        manifest["platforms"][target] = dict(file=name, bytes=len(payload),
                                             sha256=hashlib.sha256(payload).hexdigest())
    raw = (json.dumps(manifest, ensure_ascii=False, indent=2)+"\n").encode()
    (output/"demo-release.json").write_bytes(raw)
    for target, artifact in manifest["platforms"].items():
        wrapper = archive({"demo-release.json": raw, artifact["file"]: payload})
        (output/f"{app_id}-{version}-{target}-offline.zip").write_bytes(wrapper)
    print(f"{app_id} {version} · {commit} · {output}")


if __name__ == "__main__":
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--output", type=Path, default=ROOT/"dist")
    cli.add_argument("--repository", help="GitHub OWNER/REPO (default: github origin)")
    cli.add_argument("--tag", help="verify e.g. v0.1.0 matches app.json")
    args = cli.parse_args()
    package(args.output, args.repository or repository_slug(), args.tag)
