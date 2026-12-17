"""Discover and run optional, isolated Python tool plugins."""

import fcntl
import hashlib
import io
import json
import os
import re
import selectors
import shutil
import subprocess
import time
import zipfile
from pathlib import Path


ROOT = Path(__file__).resolve().parent
PLUGIN_DIRECTORY = ROOT / "plugins"
MAX_MESSAGE = 100_000
TIMEOUT = 45
MAX_CALLS = 8
MAX_CHUNK_CALLS = 4096
NAME = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
PACKAGE_EXTENSION = ".brainmonkeyplugin"
MAX_PACKAGE_BYTES = 300_000_000
MAX_PACKAGE_EXPANDED = 600_000_000
BOOTSTRAP = """\
import resource, runpy
resource.setrlimit(resource.RLIMIT_AS, (536870912, 536870912))
resource.setrlimit(resource.RLIMIT_CPU, (30, 30))
resource.setrlimit(resource.RLIMIT_FSIZE, (1048576, 1048576))
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))
runpy.run_path('/plugin.py', run_name='__main__')
"""
PACKAGE_BOOTSTRAP = """\
import os, resource, runpy, sys, zipfile
resource.setrlimit(resource.RLIMIT_AS, (1073741824, 1073741824))
cpu_limit = int(sys.argv.pop(1))
resource.setrlimit(resource.RLIMIT_CPU, (cpu_limit, cpu_limit))
resource.setrlimit(resource.RLIMIT_FSIZE, (200000000, 200000000))
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))
os.umask(0o077)
with zipfile.ZipFile('/package.zip') as archive:
    archive.extractall('/tmp/plugin')
sys.path[:0] = ['/tmp/plugin', '/tmp/plugin/deps']
runpy.run_path('/tmp/plugin/main.py', run_name='__main__')
"""
WORKER_BOOTSTRAP = """\
import json, os, resource, sys, zipfile
resource.setrlimit(resource.RLIMIT_AS, (1073741824, 1073741824))
resource.setrlimit(resource.RLIMIT_CPU, (45, 45))
resource.setrlimit(resource.RLIMIT_FSIZE, (60000000, 60000000))
resource.setrlimit(resource.RLIMIT_NOFILE, (64, 64))
resource.setrlimit(resource.RLIMIT_NPROC, (1, 1))
os.umask(0o077)
with zipfile.ZipFile('/package.zip') as archive:
    archive.extractall('/tmp/plugin')
executable = '/tmp/plugin/' + sys.argv[1]
os.chmod(executable, 0o700)
os.environ.update(json.loads(sys.argv[2]))
os.execv(executable, [executable] + sys.argv[3:])
"""


def discover(directory, reserved, capabilities):
    directory = Path(directory)
    if not directory.exists():
        return {}
    if not directory.is_dir():
        raise ValueError(f"Plugin directory is not a directory: {directory}")
    result = {}
    for folder in sorted(directory.iterdir()):
        if folder.name.startswith("."):
            continue
        if folder.is_symlink():
            raise ValueError(f"Plugin directory cannot be a symlink: {folder}")
        is_package = folder.is_file() and folder.name.endswith(PACKAGE_EXTENSION)
        if not folder.is_dir() and not is_package:
            continue
        try:
            archive_data = None
            package_files = None
            if is_package:
                with folder.open("rb") as stream:
                    archive_data = stream.read(MAX_PACKAGE_BYTES + 1)
                if len(archive_data) > MAX_PACKAGE_BYTES:
                    raise ValueError("plugin package exceeds its size limit")
                with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
                    entries = archive.infolist()
                    if len(entries) > 30_000 or sum(entry.file_size for entry in entries) > MAX_PACKAGE_EXPANDED:
                        raise ValueError("expanded plugin package exceeds its size or entry limit")
                    package_files = {}
                    seen = set()
                    for entry in entries:
                        name = entry.filename
                        parts = name.rstrip("/").split("/")
                        mode = (entry.external_attr >> 16) & 0o170000
                        if (not name or name != entry.orig_filename or name.startswith("/") or "\\" in name
                                or any(part in ("", ".", "..") for part in parts)
                                or mode not in (0, 0o100000, 0o040000)
                                or entry.flag_bits & 1 or name in seen
                                or entry.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
                            raise ValueError(f"unsafe or duplicate package entry: {name}")
                        seen.add(name)
                        if not entry.is_dir():
                            package_files[name] = entry
                    if "plugin.json" not in package_files or "main.py" not in package_files:
                        raise ValueError("package must contain plugin.json and main.py")
                    if package_files["plugin.json"].file_size > 32_000 or package_files["main.py"].file_size > 200_000:
                        raise ValueError("manifest or script exceeds its size limit")
                    manifest_data = archive.read(package_files["plugin.json"])
                    script = archive.read(package_files["main.py"])
            else:
                manifest_path = folder / "plugin.json"
                script_path = folder / "main.py"
                if (manifest_path.is_symlink() or script_path.is_symlink()
                        or not manifest_path.is_file() or not script_path.is_file()):
                    raise ValueError("plugin must contain plugin.json and main.py")
                with manifest_path.open("rb") as stream:
                    manifest_data = stream.read(32_001)
                with script_path.open("rb") as stream:
                    script = stream.read(200_001)
            if len(manifest_data) > 32_000 or len(script) > 200_000:
                raise ValueError("manifest or script exceeds its size limit")
            manifest = json.loads(manifest_data)
            if not isinstance(manifest, dict) or manifest.get("version") != 1:
                raise ValueError("unsupported plugin manifest version")
            name, label = manifest.get("name"), manifest.get("label")
            kind = manifest.get("kind", "tool")
            definition = manifest.get("definition")
            allowed = manifest.get("capabilities", [])
            workers = manifest.get("workers", {})
            if not isinstance(name, str) or not NAME.fullmatch(name) or name in reserved or name in result:
                raise ValueError("invalid or duplicate tool name")
            if not isinstance(label, str) or not label.strip() or len(label) > 80 or not label.isprintable():
                raise ValueError("invalid label")
            if kind not in ("tool", "speech") or (kind == "speech") != (name == "hablar"):
                raise ValueError("invalid plugin kind")
            if kind == "speech" and definition is not None:
                raise ValueError("speech plugins cannot define a model tool")
            if kind == "tool" and (not isinstance(definition, dict) or definition.get("name") != name
                    or not isinstance(definition.get("description"), str)
                    or not definition["description"].strip()
                    or not isinstance(definition.get("parameters"), dict)
                    or definition["parameters"].get("type") != "object"):
                raise ValueError("invalid tool definition")
            if (not isinstance(allowed, list) or len(allowed) != len(set(allowed))
                    or any(not isinstance(item, str) or item not in capabilities for item in allowed)):
                raise ValueError("invalid capabilities")
            if not isinstance(workers, dict) or len(workers) > 8:
                raise ValueError("invalid workers")
            for worker_name, worker in workers.items():
                if (not isinstance(worker_name, str) or not NAME.fullmatch(worker_name)
                        or not isinstance(worker, dict) or not isinstance(worker.get("path"), str)
                        or package_files is None or worker["path"] not in package_files):
                    raise ValueError("invalid packaged worker")
                environment = worker.get("env", {})
                if (not isinstance(environment, dict) or len(environment) > 16
                        or any(not isinstance(key, str) or not re.fullmatch(r"[A-Z_][A-Z0-9_]{0,63}", key)
                               or not isinstance(value, str) or len(value) > 1024 or "\x00" in value
                               for key, value in environment.items())):
                    raise ValueError("invalid worker environment")
            names = manifest.get("resources", [])
            if (not isinstance(names, list) or len(names) != len(set(names))
                    or any(not isinstance(item, str) or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,80}", item)
                           for item in names)):
                raise ValueError("invalid resource names")
            resources = {}
            for resource_name in names:
                if is_package:
                    entry = package_files.get(resource_name)
                    if entry is None or entry.file_size > 200_000:
                        raise ValueError(f"invalid resource: {resource_name}")
                    with zipfile.ZipFile(io.BytesIO(archive_data)) as archive:
                        resource_data = archive.read(entry)
                else:
                    resource_path = folder / resource_name
                    if resource_path.is_symlink() or not resource_path.is_file():
                        raise ValueError(f"invalid resource: {resource_name}")
                    with resource_path.open("rb") as stream:
                        resource_data = stream.read(200_001)
                if len(resource_data) > 200_000 or sum(map(len, resources.values())) + len(resource_data) > 400_000:
                    raise ValueError("plugin resources exceed size limit")
                resources[resource_name] = resource_data
            fingerprint = hashlib.sha256(
                json.dumps(manifest, sort_keys=True, ensure_ascii=False).encode("utf-8") + b"\0" + script
            )
            for resource_name, resource_data in sorted(resources.items()):
                fingerprint.update(b"\0" + resource_name.encode("utf-8") + b"\0" + resource_data)
            if archive_data is not None:
                fingerprint.update(b"\0archive\0")
                fingerprint.update(archive_data)
            result[name] = {
                "label": label,
                "kind": kind,
                "definition": {"type": "function", "function": definition} if kind == "tool" else None,
                "capabilities": frozenset(allowed),
                "script": script,
                "resources": resources,
                "archive": archive_data,
                "workers": workers,
                "digest": fingerprint.hexdigest(),
            }
        except (OSError, UnicodeError, ValueError, TypeError, zipfile.BadZipFile) as exc:
            raise ValueError(f"Invalid plugin {folder.name}: {exc}") from exc
    return result


def run_worker(plugin, worker_name, arguments, data, stop=None):
    if not isinstance(worker_name, str):
        raise ValueError("Invalid packaged worker name.")
    worker = plugin.get("workers", {}).get(worker_name)
    if not worker or plugin.get("archive") is None:
        raise ValueError("The requested packaged worker is not available.")
    if (not isinstance(arguments, list) or len(arguments) > 32
            or any(not isinstance(arg, str) or len(arg) > 4096 or "\x00" in arg for arg in arguments)):
        raise ValueError("Invalid isolated worker arguments.")
    sandbox = shutil.which("bwrap")
    if not sandbox:
        raise ValueError("Plugin execution requires bubblewrap (bwrap).")
    with os.fdopen(os.memfd_create("brainmonkey-worker-package", os.MFD_ALLOW_SEALING), "w+b") as package, \
            os.fdopen(os.memfd_create("brainmonkey-worker-output", os.MFD_CLOEXEC), "w+b") as output, \
            os.fdopen(os.memfd_create("brainmonkey-worker-error", os.MFD_CLOEXEC), "w+b") as errors:
        package.write(plugin["archive"])
        package.flush()
        package.seek(0)
        fcntl.fcntl(package.fileno(), fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        process = subprocess.Popen(
            [sandbox, "--unshare-all", "--die-with-parent", "--new-session", "--clearenv", "--cap-drop", "ALL",
             "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib", "--ro-bind-try", "/lib64", "/lib64",
             "--proc", "/proc", "--dev", "/dev", "--size", "734003200", "--tmpfs", "/tmp",
             "--ro-bind-data", str(package.fileno()), "/package.zip", "--setenv", "LANG", "C.UTF-8",
             "--chdir", "/tmp", "/usr/bin/python3", "-I", "-S", "-c", WORKER_BOOTSTRAP,
             worker["path"], json.dumps(worker.get("env", {})), *arguments],
            stdin=subprocess.PIPE, stdout=output, stderr=errors, pass_fds=(package.fileno(),),
        )
        try:
            deadline = time.monotonic() + 60
            pending = data
            while True:
                try:
                    process.communicate(input=pending, timeout=0.25)
                    break
                except subprocess.TimeoutExpired:
                    pending = None
                    if stop is not None and stop.is_set():
                        raise ValueError("Plugin worker interrupted.")
                    if time.monotonic() >= deadline:
                        raise ValueError("Plugin worker timed out.")
            if process.returncode:
                errors.seek(max(0, errors.tell() - 1500))
                detail = errors.read().decode("utf-8", errors="replace").strip()
                raise ValueError(f"Plugin worker failed: {detail or process.returncode}")
            output.seek(0)
            result = output.read(60_000_001)
            if len(result) > 60_000_000:
                raise ValueError("Plugin worker output exceeds the size limit.")
            return result
        finally:
            if process.poll() is None:
                process.kill()
                try:
                    process.communicate(timeout=3)
                except subprocess.TimeoutExpired as exc:
                    raise ValueError("Plugin worker did not terminate.") from exc


def run(plugin, arguments, broker, stop=None):
    sandbox = shutil.which("bwrap")
    if not sandbox:
        raise ValueError("Plugin execution requires bubblewrap (bwrap).")
    if not isinstance(arguments, dict):
        raise ValueError("Invalid plugin arguments.")
    script_fd = os.memfd_create("brainmonkey-plugin", os.MFD_ALLOW_SEALING)
    try:
        package = plugin.get("archive")
        data = memoryview(package if package is not None else plugin["script"])
        while data:
            written = os.write(script_fd, data)
            if not written:
                raise OSError("Could not write the plugin snapshot.")
            data = data[written:]
        os.lseek(script_fd, 0, os.SEEK_SET)
        fcntl.fcntl(script_fd, fcntl.F_ADD_SEALS,
                    fcntl.F_SEAL_WRITE | fcntl.F_SEAL_GROW | fcntl.F_SEAL_SHRINK | fcntl.F_SEAL_SEAL)
        with os.fdopen(os.memfd_create("brainmonkey-plugin-error", os.MFD_CLOEXEC), "w+b") as errors:
            process = subprocess.Popen(
                [sandbox, "--unshare-all", "--die-with-parent", "--new-session", "--clearenv",
                 "--cap-drop", "ALL", "--ro-bind", "/usr", "/usr", "--ro-bind", "/lib", "/lib",
                 "--ro-bind-try", "/lib64", "/lib64", "--proc", "/proc", "--dev", "/dev",
                 "--size", "734003200" if package is not None else "16777216", "--tmpfs", "/tmp",
                 "--ro-bind-data", str(script_fd), "/package.zip" if package is not None else "/plugin.py",
                 "--setenv", "LANG", "C.UTF-8", "--chdir", "/tmp",
                 "/usr/bin/python3", "-I", "-S", "-u", "-c",
                 PACKAGE_BOOTSTRAP if package is not None else BOOTSTRAP,
                 *([str(300 if plugin["kind"] == "speech" else 60)] if package is not None else [])],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=errors, pass_fds=(script_fd,),
            )
            try:
                result = exchange(process, plugin, arguments, broker, stop, errors)
                try:
                    exit_code = process.wait(timeout=2)
                except subprocess.TimeoutExpired as exc:
                    raise ValueError("Plugin did not exit after returning its result.") from exc
                if exit_code:
                    errors.seek(0)
                    detail = errors.read(1000).decode("utf-8", errors="replace").strip()
                    raise ValueError(f"Plugin exited with status {exit_code}: {detail}")
                return result
            finally:
                if process.poll() is None:
                    process.kill()
                try:
                    process.communicate(timeout=3)
                except subprocess.TimeoutExpired as exc:
                    raise ValueError("Plugin process did not terminate.") from exc
    finally:
        os.close(script_fd)


def exchange(process, plugin, arguments, broker, stop, errors):
    def encode(value):
        data = (json.dumps(value, ensure_ascii=False) + "\n").encode("utf-8")
        if len(data) > MAX_MESSAGE:
            raise ValueError("Plugin message exceeds the size limit.")
        return data

    pending = encode({"arguments": arguments})
    received = bytearray()
    calls = 0
    chunk_calls = 0
    deadline = time.monotonic() + (600 if plugin["kind"] == "speech" else TIMEOUT)
    with selectors.DefaultSelector() as selector:
        os.set_blocking(process.stdin.fileno(), False)
        os.set_blocking(process.stdout.fileno(), False)
        selector.register(process.stdout, selectors.EVENT_READ)
        selector.register(process.stdin, selectors.EVENT_WRITE)
        while True:
            if stop is not None and stop.is_set():
                raise ValueError("Plugin execution interrupted.")
            if time.monotonic() >= deadline:
                raise ValueError("Plugin execution timed out.")
            for key, _ in selector.select(timeout=0.2):
                if key.fileobj is process.stdin:
                    try:
                        written = os.write(process.stdin.fileno(), pending)
                    except BrokenPipeError as exc:
                        raise ValueError("Plugin closed its input unexpectedly.") from exc
                    pending = pending[written:]
                    if not pending:
                        selector.unregister(process.stdin)
                    continue
                chunk = os.read(process.stdout.fileno(), 8192)
                if not chunk:
                    errors.seek(0)
                    detail = errors.read(1000).decode("utf-8", errors="replace").strip()
                    raise ValueError(f"Plugin exited without a result: {detail or process.poll()}")
                received.extend(chunk)
                if len(received) > MAX_MESSAGE:
                    raise ValueError("Plugin message exceeds the size limit.")
                while b"\n" in received:
                    line, _, remaining = received.partition(b"\n")
                    received = bytearray(remaining)
                    try:
                        message = json.loads(line)
                    except (ValueError, UnicodeDecodeError) as exc:
                        raise ValueError("Plugin sent invalid JSON.") from exc
                    if not isinstance(message, dict):
                        raise ValueError("Plugin message must be an object.")
                    if "result" in message and len(message) == 1:
                        return json.dumps(message["result"], ensure_ascii=False)
                    if "error" in message and len(message) == 1 and isinstance(message["error"], str):
                        raise ValueError(f"Plugin error: {message['error'][:1000]}")
                    if set(message) != {"call", "arguments"} or not isinstance(message["arguments"], dict):
                        raise ValueError("Invalid plugin request.")
                    if pending or received:
                        raise ValueError("Plugin sent overlapping requests.")
                    capability = message["call"]
                    if not isinstance(capability, str) or capability not in plugin["capabilities"]:
                        raise ValueError("Plugin requested an undeclared capability.")
                    if capability in ("binary_chunk", "write_chunk", "audio_chunk"):
                        chunk_calls += 1
                        if chunk_calls > MAX_CHUNK_CALLS:
                            raise ValueError("Plugin binary chunk limit reached.")
                    else:
                        calls += 1
                        if calls > (128 if plugin.get("archive") is not None else MAX_CALLS):
                            raise ValueError("Plugin capability call limit reached.")
                    started = time.monotonic()
                    response = broker(capability, message["arguments"])
                    deadline += time.monotonic() - started
                    pending = encode({"response": response})
                    if process.stdin not in selector.get_map():
                        selector.register(process.stdin, selectors.EVENT_WRITE)
