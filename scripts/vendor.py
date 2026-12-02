"""Refresh pinned, verified pure Python wheels for the interactive app."""
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from zipfile import ZipFile

PACKAGES = (
    ("rich", "rich", "15.0.0", "33bd4ef74232fb73fe9279a257718407f169c09b78a87ad3d296f548e27de0bb"),
    ("questionary", "questionary", "2.1.1", "a51af13f345f1cdea62347589fbb6df3b290306ab8930713bfae4d475a7d4a59"),
    ("prompt-toolkit", "prompt_toolkit", "3.0.52", "9aac639a3bbd33284347de5ad8d68ecc044b91a762dc39b7c21095fcd6a19955"),
    ("wcwidth", "wcwidth", "0.9.5", "ef205150ff317032d633de2d8ca26d03dc8d5ba6a00294f6acfd1d0cfe1365d6"),
    ("pygments", "pygments", "2.21.0", "2363c69b61c4a97c838da3b130dcd6468f4848992b21a82f2a63ec34377137d9"),
    ("markdown-it-py", "markdown_it", "3.0.0", "355216845c60bd96232cd8d8c40e8f9765cc86f46880e43a8fd22dc1a1a8cab1"),
    ("mdurl", "mdurl", "0.1.2", "84008a41e51615a49fc9966191ff91509e3c40b939176e643fd50a5c2196b8f8"),
)


def refresh():
    dest = Path(__file__).resolve().parents[1] / "claudalyst" / "vendor"
    previous = dest.with_name(".vendor-previous")
    if not dest.exists() and previous.is_dir():
        previous.rename(dest)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        stage = Path(temp) / "vendor"
        stage.mkdir()
        subprocess.run([sys.executable, "-m", "pip", "download", "--no-deps", "--only-binary=:all:",
                        "--python-version", "3.9", "-d", temp,
                        *(name + "==" + version for name, _, version, _ in PACKAGES)], check=True)
        manifest = []
        for name, module, version, digest in PACKAGES:
            wheel, = Path(temp).glob(name.replace("-", "_") + "-*-py3-none-any.whl")
            if hashlib.sha256(wheel.read_bytes()).hexdigest() != digest:
                raise ValueError("Unexpected wheel hash for " + name)
            with ZipFile(wheel) as archive:
                for member in archive.namelist():
                    parts = Path(member).parts
                    if member.endswith("/") or ".." in parts:
                        continue
                    if parts[0] == module or (parts[0].endswith(".dist-info") and parts[-1] == "METADATA"):
                        path = stage / member
                    elif ".dist-info" in parts[0] and parts[-1].upper().startswith(("LICENSE", "COPYING")):
                        path = stage / "LICENSES" / name / parts[-1]
                    else:
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(archive.read(member))
            manifest.append(dict(name=name, module=module, version=version, sha256=digest))
        (stage / "VENDORED.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
        if dest.exists():
            if previous.is_dir() and (dest / "VENDORED.json").is_file():
                # The live tree is complete, even if cleanup only removed part of the old one.
                shutil.rmtree(previous)
            dest.rename(previous)
        try:
            stage.rename(dest)
        except BaseException:
            if not dest.exists() and previous.is_dir():
                previous.rename(dest)
            raise
        if previous.is_dir():
            shutil.rmtree(previous)


if __name__ == "__main__":
    refresh()

