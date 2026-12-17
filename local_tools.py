"""Permission-gated local file, ebook, Markdown and PDF operations."""

import json
import os
import stat
from pathlib import Path

MAX_FILE_BYTES = 20_000_000
MAX_RESULT_CHARS = 6000

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "leer_archivo",
            "description": "Lee un archivo local UTF-8 por partes, siempre con autorización del usuario. No modifica archivos. Para PDF usa gestionar_pdf.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ruta": {"type": "string", "description": "Ruta absoluta del archivo"},
                    "inicio": {"type": "integer", "description": "Desplazamiento en caracteres, desde cero"},
                },
                "required": ["ruta"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "crear_markdown",
            "description": "Crea un archivo Markdown nuevo con autorización explícita, sin sobrescribir archivos.",
            "parameters": {
                "type": "object",
                "properties": {
                    "destino": {"type": "string", "description": "Ruta absoluta del nuevo archivo .md"},
                    "texto": {"type": "string", "description": "Contenido completo Markdown"},
                },
                "required": ["destino", "texto"],
            },
        },
    },
]
LOCAL_TOOL_NAMES = frozenset(tool["function"]["name"] for tool in TOOLS)


def canonical_path(value, *, destination=False, extension=".pdf"):
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise ValueError("Invalid local path.")
    path = Path(value)
    if not path.is_absolute():
        raise ValueError("An absolute path is required.")
    if destination:
        if path.suffix.lower() != extension:
            raise ValueError(f"The destination must have a {extension} extension.")
        return path.parent.resolve(strict=True) / path.name
    return path.resolve(strict=True)


def read_bytes(value, authorize):
    path = canonical_path(value)
    fd = os.open(path, os.O_PATH | os.O_NOFOLLOW)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("Only regular files can be read.")
        if info.st_size > MAX_FILE_BYTES:
            raise ValueError("The file exceeds the 20 MB read limit.")
        if os.readlink(f"/proc/self/fd/{fd}") != str(path):
            raise ValueError("The file path changed before authorization.")
        if not authorize("read", str(path)):
            raise PermissionError(f"Reading {path} was denied.")
        read_fd = os.open(f"/proc/self/fd/{fd}", os.O_RDONLY | os.O_NONBLOCK)
        with os.fdopen(read_fd, "rb") as stream:
            data = stream.read(MAX_FILE_BYTES + 1)
        if len(data) > MAX_FILE_BYTES:
            raise ValueError("The file exceeds the 20 MB read limit.")
        return data
    finally:
        os.close(fd)


def read_file(args, authorize):
    start = args.get("inicio", 0)
    if type(start) is not int or start < 0:
        raise ValueError("The start offset must be a non-negative integer.")
    data = read_bytes(args.get("ruta"), authorize)
    if b"\x00" in data:
        raise ValueError("This is not a UTF-8 text file; use the PDF tool for PDFs.")
    text = data.decode("utf-8-sig")
    return {"contenido": text[start:start + MAX_RESULT_CHARS],
            "siguiente_inicio": start + MAX_RESULT_CHARS if start + MAX_RESULT_CHARS < len(text) else None}


def create_markdown(args, authorize):
    destination = canonical_path(args.get("destino"), destination=True, extension=".md")
    text = args.get("texto")
    if not isinstance(text, str) or not text.strip() or len(text) > 10000:
        raise ValueError("Markdown text must contain 1 to 10000 characters.")
    if any((ord(char) < 32 and char not in "\n\r\t") or ord(char) == 127 for char in text):
        raise ValueError("Markdown contains unsupported control characters.")
    directory_info = os.stat(destination.parent, follow_symlinks=False)
    if os.path.lexists(destination):
        raise FileExistsError("The destination already exists; choose a new Markdown path.")
    description = json.dumps({"action": "create Markdown", "text": text}, ensure_ascii=False)
    if not authorize("write", f"{destination}\nOperation: {description}"):
        raise PermissionError(f"Creating {destination} was denied.")
    output = text.encode("utf-8")
    write_new_file(destination, directory_info, output)
    return {"destino": str(destination), "bytes": len(output)}


def write_new_file(destination, directory_info, data):
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        current = os.fstat(directory)
        if (current.st_dev, current.st_ino) != (directory_info.st_dev, directory_info.st_ino):
            raise ValueError("The destination directory changed after authorization.")
        fd = os.open(destination.name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
    finally:
        os.close(directory)


def execute(name, args, authorize):
    if not isinstance(args, dict):
        raise ValueError("Invalid tool arguments.")
    try:
        if name == "leer_archivo":
            return read_file(args, authorize)
        if name == "crear_markdown":
            return create_markdown(args, authorize)
        raise ValueError("Unknown local tool.")
    except UnicodeDecodeError as exc:
        raise ValueError(f"Could not process the local file: {exc}") from exc
