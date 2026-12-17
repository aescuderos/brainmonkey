"""Permission-gated, bounded binary input for isolated plugins."""

import base64
import json
import os
from pathlib import Path

import local_tools


CHUNK_SIZE = 60_000
MAX_TOTAL_BYTES = 120_000_000


class BinaryReader:
    def __init__(self, authorize, original_arguments=None, plugin=None, stop=None):
        self.authorize = authorize
        self.original_arguments = original_arguments or {}
        self.plugin = plugin
        self.stop = stop
        self.files = []
        self.total = 0
        self.output = None
        self.worker_calls = 0

    def add(self, data):
        if self.total + len(data) > MAX_TOTAL_BYTES:
            raise ValueError("Combined plugin data exceeds the 120 MB limit.")
        self.total += len(data)
        self.files.append([data, 0])
        return {"handle": len(self.files) - 1, "size": len(data)}

    def call(self, capability, arguments):
        if capability == "read_binary":
            data = local_tools.read_bytes(arguments.get("path"), self.authorize)
            return json.dumps(self.add(data))
        if capability == "binary_chunk":
            handle = arguments.get("handle")
            offset = arguments.get("offset")
            if (type(handle) is not int or not 0 <= handle < len(self.files)
                    or type(offset) is not int or offset != self.files[handle][1]):
                raise ValueError("Invalid binary input handle or offset.")
            data = self.files[handle][0]
            chunk = data[offset:offset + CHUNK_SIZE]
            self.files[handle][1] += len(chunk)
            return json.dumps({"data": base64.b64encode(chunk).decode("ascii")})
        if capability == "create_binary":
            path = arguments.get("path")
            size = arguments.get("size")
            if self.output is not None or path != self.original_arguments.get("destino"):
                raise ValueError("The output must match the requested destination.")
            if type(size) is not int or not 0 <= size <= 60_000_000:
                raise ValueError("The output exceeds the 60 MB limit.")
            suffix = Path(path).suffix.lower() if isinstance(path, str) else ""
            if not suffix:
                raise ValueError("The output must have a filename extension.")
            destination = local_tools.canonical_path(path, destination=True, extension=suffix)
            directory = os.stat(destination.parent, follow_symlinks=False)
            if os.path.lexists(destination):
                raise FileExistsError("The destination already exists; choose a new path.")
            description = json.dumps(self.original_arguments, ensure_ascii=False, sort_keys=True)
            if len(description) > 12000:
                raise ValueError("The operation is too large to confirm.")
            if not self.authorize("write", f"{destination}\nOperation: {description}"):
                raise PermissionError(f"Creating {destination} was denied.")
            self.output = [destination, directory, size, bytearray()]
            return json.dumps({"ready": True})
        if capability == "write_chunk":
            if self.output is None:
                raise ValueError("No binary output is open.")
            offset, encoded = arguments.get("offset"), arguments.get("data")
            if (type(offset) is not int or offset != len(self.output[3])
                    or not isinstance(encoded, str) or len(encoded) > 80_000):
                raise ValueError("Invalid binary output chunk.")
            try:
                chunk = base64.b64decode(encoded, validate=True)
            except ValueError as exc:
                raise ValueError("Invalid binary output encoding.") from exc
            if not chunk or len(self.output[3]) + len(chunk) > self.output[2]:
                raise ValueError("Invalid binary output length.")
            self.output[3].extend(chunk)
            return json.dumps({"written": len(chunk)})
        if capability == "finish_binary":
            if self.output is None or len(self.output[3]) != self.output[2]:
                raise ValueError("The binary output is incomplete.")
            destination, directory, size, data = self.output
            self.output = None
            local_tools.write_new_file(destination, directory, data)
            return json.dumps({"path": str(destination), "bytes": size})
        if capability == "run_isolated":
            if self.worker_calls >= 8:
                raise ValueError("Plugin worker call limit reached.")
            handle = arguments.get("handle")
            if type(handle) is not int or not 0 <= handle < len(self.files):
                raise ValueError("Invalid binary input handle.")
            if self.plugin is None:
                raise ValueError("No isolated plugin package is available.")
            import plugin_manager
            self.worker_calls += 1
            result = plugin_manager.run_worker(self.plugin, arguments.get("worker"),
                                               arguments.get("arguments", []), self.files[handle][0], self.stop)
            return json.dumps(self.add(result))
        raise ValueError("Unknown binary input capability.")
