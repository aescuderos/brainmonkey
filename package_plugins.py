"""Build distributable BrainMonkey plugin archives from local sources."""

import argparse
import os
import re
import shutil
import subprocess
import tempfile
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
DEPENDENCIES = {
    "web_search": (),
    "word_count": (),
    "speech": (
        "piper_tts", "@piper_tts", "onnxruntime", "@onnxruntime",
        "numpy", "numpy.libs", "@numpy",
        "langdetect", "@langdetect", "six.py", "@six",
        "flatbuffers", "@flatbuffers", "google", "@protobuf",
        "packaging", "@packaging", "pathvalidate", "@pathvalidate",
    ),
    "ebook": (
        "defusedxml", "@defusedxml", "mobi", "@mobi", "loguru", "@loguru",
        "imghdr", "@standard_imghdr", "pypdf", "@pypdf",
    ),
    "pdf": (
        "pypdf", "@pypdf", "reportlab", "@reportlab", "PIL", "pillow.libs",
        "@pillow", "charset_normalizer", "@charset_normalizer",
    ),
}


def dependency_path(name):
    root = ROOT / ".deps"
    if not name.startswith("@"):
        return root / name
    prefix = name[1:].lower().replace("-", "_") + "-"
    matches = [path for path in root.glob("*.dist-info") if path.name.lower().startswith(prefix)]
    if len(matches) != 1:
        raise ValueError(f"Expected exactly one installed distribution for {name[1:]}; found {len(matches)}.")
    return matches[0]


def pdf_runtime():
    root = ROOT / ".ocr-runtime" / "root"
    tesseract = root / "usr/bin/tesseract"
    pdftoppm = Path("/usr/bin/pdftoppm")
    font = Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf")
    entries = [(tesseract, "runtime/bin/tesseract"), (pdftoppm, "runtime/bin/pdftoppm"),
               (font, "runtime/DejaVuSans.ttf")]
    for language in ("spa", "eng"):
        entries.append((root / "usr/share/tesseract-ocr/5/tessdata" / f"{language}.traineddata",
                        f"runtime/tessdata/{language}.traineddata"))
    libraries = {}
    for executable in (pdftoppm, tesseract):
        environment = os.environ.copy()
        environment["LD_LIBRARY_PATH"] = str(root / "usr/lib/x86_64-linux-gnu")
        environment["LC_ALL"] = "C"
        result = subprocess.run(["ldd", str(executable)], capture_output=True, text=True,
                                check=True, timeout=15, env=environment)
        if "not found" in result.stdout:
            raise ValueError(f"Unresolved native dependency for {executable}: {result.stdout}")
        for soname, path in re.findall(r"^\s*(\S+)\s+=>\s+(/\S+)\s+\(", result.stdout, re.MULTILINE):
            libraries.setdefault(soname, Path(path))
    for soname, path in sorted(libraries.items()):
        entries.append((path.resolve(strict=True), f"runtime/lib/{soname}"))
    system_paths = [str(path).replace("/lib/", "/usr/lib/", 1)
                    for path in libraries.values() if str(path).startswith("/lib/")]
    if system_paths:
        result = subprocess.run(["dpkg-query", "-S", *system_paths], capture_output=True, text=True,
                                timeout=30, check=True)
        packages = set()
        for line in result.stdout.splitlines():
            if ": " not in line:
                continue
            owners = line.split(": ", 1)[0]
            packages.update(owner.strip().split(":")[0] for owner in owners.split(","))
        for package in sorted(packages | {"poppler-utils", "fonts-dejavu-core"}):
            license_file = Path("/usr/share/doc") / package / "copyright"
            if license_file.is_file():
                entries.append((license_file.resolve(), f"runtime/licenses/{package}.copyright"))
    for license_file in sorted((root / "usr/share/doc").glob("*/copyright")):
        entries.append((license_file, f"runtime/licenses/{license_file.parent.name}.copyright"))
    return entries


def build(name, replace=False):
    source = ROOT / "plugin_sources" / name
    destination = ROOT / "plugins" / f"{name}.brainmonkeyplugin"
    if not source.is_dir() or name not in DEPENDENCIES:
        raise ValueError(f"No packaging definition or source for {name}.")
    if not replace and os.path.lexists(destination):
        raise FileExistsError(f"Package already exists: {destination}")
    inputs = [(source, "")]
    for dependency in DEPENDENCIES[name]:
        path = dependency_path(dependency)
        inputs.append((path, f"deps/{path.name}"))
    if name == "pdf":
        inputs.extend(pdf_runtime())
    if name == "speech":
        for voice in ("es_ES-davefx-medium.onnx", "en_GB-alba-medium.onnx"):
            for suffix in ("", ".json"):
                inputs.append((ROOT / ".voices" / (voice + suffix), f"voices/{voice}{suffix}"))
    for path, _ in inputs:
        if not path.exists():
            raise FileNotFoundError(f"Missing package dependency: {path}")
    fd, temporary = tempfile.mkstemp(prefix=".plugin-build-", dir=destination.parent)
    try:
        with os.fdopen(fd, "w+b") as output, zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED,
                                                             compresslevel=6) as archive:
            for path, prefix in inputs:
                entries = sorted(path.rglob("*")) if path.is_dir() else [path]
                for entry in entries:
                    relative = entry.relative_to(path) if path.is_dir() else Path()
                    if ".git" in relative.parts or "__pycache__" in relative.parts or entry.suffix == ".pyc":
                        continue
                    if entry.is_symlink():
                        raise ValueError(f"Cannot package a symlink: {entry}")
                    if not entry.is_file():
                        continue
                    name_in_archive = str(Path(prefix) / relative) if prefix else str(relative)
                    info = zipfile.ZipInfo(name_in_archive, (1980, 1, 1, 0, 0, 0))
                    info.compress_type = zipfile.ZIP_DEFLATED
                    info.external_attr = 0o100644 << 16
                    with entry.open("rb") as stream, archive.open(info, "w") as target:
                        shutil.copyfileobj(stream, target)
        if replace:
            os.replace(temporary, destination)
            temporary = None
        else:
            os.link(temporary, destination)
    finally:
        if temporary is not None:
            os.unlink(temporary)
    return destination


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("name", choices=sorted(DEPENDENCIES))
    parser.add_argument("--replace", action="store_true", help="replace an existing package")
    args = parser.parse_args()
    print(build(args.name, args.replace))
